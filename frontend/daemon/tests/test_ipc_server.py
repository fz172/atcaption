"""Integration tests for the AF_UNIX JSONL IPC server (REQUIREMENTS §7.1, task P1.9).

P1.9 done-when, exercised over real sockets: connect, receive events, issue
every command, ``get_state`` returns the buffer. Plus the transport
robustness rules: multiple clients, malformed frames, disconnects, stale
socket files, second-daemon guard, oversize lines.
"""

from __future__ import annotations

import json
import socket
import tempfile
import time
from pathlib import Path

import pytest

from atcaption_daemon.ipc.contract import (
    CONTRACT_VERSION,
    Ack,
    Diagnostics,
    GetState,
    SetCallsign,
    SetHotwordRadius,
    SetLocation,
    SetLogging,
    SetSquelch,
    State,
    Status,
    TranscriptFinal,
    decode_line,
    encode_frame,
)
from atcaption_daemon.ipc.server import IpcServer, IpcServerError


# ---------------------------------------------------------------------------
# test client (raw contract client over AF_UNIX)
# ---------------------------------------------------------------------------


class ContractClient:
    """Minimal UI-side client: connect, read/write JSONL frames."""

    def __init__(self, path: Path, timeout: float = 3.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(str(path))
        self._buf = b""

    def read_frame(self, timeout: float = 3.0):
        """One JSONL line → decoded frame (raises on timeout/EOF)."""
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("no frame within timeout")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("server closed the connection")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return decode_line(line.decode("utf-8"))

    def read_frames(self, n: int, timeout: float = 3.0):
        return [self.read_frame(timeout) for _ in range(n)]

    def send(self, frame) -> None:
        self.sock.sendall((encode_frame(frame) + "\n").encode("utf-8"))

    def send_raw(self, data: bytes) -> None:
        self.sock.sendall(data)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def wait_until(predicate, timeout: float = 3.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# ---------------------------------------------------------------------------
# fixture: server + a fake "runtime" that acks and records commands
# ---------------------------------------------------------------------------


@pytest.fixture
def server_path(tmp_path: Path) -> Path:
    # AF_UNIX paths are capped at ~104 bytes (macOS); pytest's tmp_path is
    # much longer, so sockets live in a short /tmp dir instead.
    short = Path(tempfile.mkdtemp(prefix="atc-", dir="/tmp"))
    path = short / "daemon.sock"
    yield path
    import shutil

    shutil.rmtree(short, ignore_errors=True)


@pytest.fixture
def recorded() -> dict:
    return {"commands": [], "clients": []}


@pytest.fixture
def server(server_path: Path, recorded: dict):
    messages = [
        {
            "id": "1a2b3c4d5e6f4a7b8c9d0e1f2a3b4c5d",
            "utc_start": "2026-12-11T12:35:10Z",
            "text": "Tower tower, Cessna 123AB, your landing is cleared.",
            "is_ownship": False,
            "latency_ms": None,
        }
    ]

    def on_command(client, cmd):
        recorded["commands"].append((client.cid, cmd))
        recorded["clients"].append(client.cid)
        srv.send(client, Ack(cmd=cmd.TYPE, ok=True))

    def state_provider():
        return State(
            rx="listening",
            version="test+model",
            settings={"location": "KPAO", "radius_nm": 50},
            messages=list(messages),
        )

    srv = IpcServer(server_path, on_command=on_command, state_provider=state_provider)
    srv.start()
    yield srv
    srv.stop()


# ---------------------------------------------------------------------------
# P1.9 done-when
# ---------------------------------------------------------------------------


def test_connect_pushes_state_snapshot(server, server_path):
    client = ContractClient(server_path)
    try:
        frame = client.read_frame()  # pushed on (re)connect (§10)
        assert isinstance(frame, State)
        assert frame.rx == "listening"
        assert frame.version == "test+model"
        assert frame.messages[0]["text"].startswith("Tower tower")
    finally:
        client.close()


def test_every_command_roundtrips(server, server_path, recorded):
    client = ContractClient(server_path)
    try:
        client.read_frame()  # initial state push
        commands = [
            SetLocation(ident="KPAO"),
            SetLocation(lat=37.4611, lon=-122.2061),
            SetHotwordRadius(nm=75),
            SetSquelch(threshold=0.035),
            SetCallsign(tail="N532SL"),
            SetLogging(enabled=True),
        ]
        for cmd in commands:
            client.send(cmd)
            ack = client.read_frame()
            assert isinstance(ack, Ack)
            assert ack.cmd == cmd.TYPE
            assert ack.ok is True
            assert ack.error is None

        # get_state is answered by the server itself (state frame, not an ack)
        client.send(GetState())
        state = client.read_frame()
        assert isinstance(state, State)
        assert len(state.messages) == 1  # the buffer came back (B8)

        assert [c.TYPE for _, c in recorded["commands"]] == [c.TYPE for c in commands]
    finally:
        client.close()


def test_pause_resume_commands_reach_handler(server, server_path, recorded):
    from atcaption_daemon.ipc.contract import Pause, Resume

    client = ContractClient(server_path)
    try:
        client.read_frame()
        for cmd in (Pause(), Resume()):
            client.send(cmd)
            ack = client.read_frame()
            assert isinstance(ack, Ack) and ack.ok
        assert [c.TYPE for _, c in recorded["commands"]] == ["pause", "resume"]
    finally:
        client.close()


def test_broadcast_events_reach_client(server, server_path):
    client = ContractClient(server_path)
    try:
        client.read_frame()  # state push
        server.broadcast(TranscriptFinal(id="f" * 32, utc_start="2026-12-11T12:34:52Z",
                                         text="Cessna 123AB, runway 32L, maintain 270.",
                                         is_ownship=True, latency_ms=3120))
        server.broadcast(Status(state="transcribing", detail="gate open"))
        frames = client.read_frames(2)
        assert isinstance(frames[0], TranscriptFinal)
        assert frames[0].text == "Cessna 123AB, runway 32L, maintain 270."
        assert isinstance(frames[1], Status)
        assert frames[1].state == "transcribing"
    finally:
        client.close()


def test_frames_on_wire_match_contract(server, server_path):
    """Raw wire bytes: one compact JSON object per line, valid per the contract."""
    client = ContractClient(server_path)
    try:
        client.read_frame()
        server.broadcast(Status(state="paused", detail=""))
        client.sock.settimeout(3.0)
        deadline = time.monotonic() + 3.0
        while b"\n" not in client._buf:
            client._buf += client.sock.recv(65536)
            assert time.monotonic() < deadline
        line = client._buf.split(b"\n", 1)[0]
        doc = json.loads(line)
        assert doc["v"] == CONTRACT_VERSION
        assert doc["type"] == "status"
        assert b" " not in line  # compact separators (no spaces outside strings)
    finally:
        client.close()


# ---------------------------------------------------------------------------
# multi-client + lifecycle
# ---------------------------------------------------------------------------


def test_multiple_clients_all_receive_broadcasts(server, server_path, recorded):
    c1 = ContractClient(server_path)
    c2 = ContractClient(server_path)
    try:
        assert wait_until(lambda: server.client_count == 2)
        c1.read_frame()
        c2.read_frame()
        server.broadcast(Status(state="listening", detail="alsa: hw:2,0"))
        for c in (c1, c2):
            frame = c.read_frame()
            assert isinstance(frame, Status) and frame.state == "listening"
        # acks are per-client: only c2 gets its ack
        c2.send(SetSquelch(threshold=0.03))
        ack = c2.read_frame()
        assert isinstance(ack, Ack) and ack.ok
    finally:
        c1.close()
        c2.close()


def test_client_disconnect_is_cleaned_up(server, server_path):
    c1 = ContractClient(server_path)
    c1.read_frame()
    assert wait_until(lambda: server.client_count == 1)
    c1.close()
    assert wait_until(lambda: server.client_count == 0)
    # server still serves a new client afterwards
    c2 = ContractClient(server_path)
    try:
        assert wait_until(lambda: server.client_count == 1)
        assert isinstance(c2.read_frame(), State)
    finally:
        c2.close()


def test_broadcast_to_zero_clients_is_noop(server):
    server.broadcast(Status(state="listening"))  # must not raise


def test_stop_is_idempotent_and_joins(server, server_path):
    client = ContractClient(server_path)
    client.read_frame()
    server.stop()
    server.stop()  # idempotent
    with pytest.raises((ConnectionError, OSError)):
        # listener gone: new connections fail
        ContractClient(server_path, timeout=0.5)


# ---------------------------------------------------------------------------
# robustness
# ---------------------------------------------------------------------------


def test_malformed_frames_do_not_kill_server(server, server_path):
    client = ContractClient(server_path)
    try:
        client.read_frame()
        client.send_raw(b"not json at all\n")
        client.send_raw(json.dumps({"v": 999, "type": "pause"}).encode() + b"\n")
        client.send_raw(json.dumps({"v": 1, "type": "no_such_frame"}).encode() + b"\n")
        # the server survives and still answers commands…
        client.send(SetLogging(enabled=True))
        ack = client.read_frame(timeout=3.0)
        # …possibly after the malformed-frame diagnostics warns
        while isinstance(ack, Diagnostics):
            assert "malformed" in ack.msg
            ack = client.read_frame()
        assert isinstance(ack, Ack) and ack.ok
    finally:
        client.close()


def test_event_frame_from_client_is_rejected(server, server_path):
    client = ContractClient(server_path)
    try:
        client.read_frame()
        client.send(Status(state="paused"))  # events are daemon→ui only
        deadline = time.monotonic() + 3.0
        saw_warn = False
        while time.monotonic() < deadline:
            frame = client.read_frame(timeout=1.0)
            if isinstance(frame, Diagnostics) and "event frame" in frame.msg:
                saw_warn = True
                break
        assert saw_warn
    finally:
        client.close()


def test_oversize_line_disconnects_client(server_path):
    srv = IpcServer(
        server_path,
        on_command=lambda c, cmd: None,
        max_line_bytes=1024,
    )
    srv.start()
    try:
        client = ContractClient(server_path)
        client.send_raw(b"x" * 5000 + b"\n")
        # The server retires the client: recv hits EOF (or a reset).
        client.sock.settimeout(3.0)
        gone = False
        try:
            while client.sock.recv(65536):
                pass  # drain anything sent before the close
            gone = True  # clean EOF
        except (ConnectionError, OSError):
            gone = True  # reset also means "gone"
        assert gone
        assert wait_until(lambda: srv.client_count == 0)
        # …and the server keeps serving new clients
        c2 = ContractClient(server_path)
        c2.close()
        assert wait_until(lambda: srv.client_count == 0, timeout=2.0)
    finally:
        srv.stop()


def test_stale_socket_file_is_replaced(server_path: Path):
    # A socket file with no listener (previous daemon crashed).
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(server_path))
    stale.close()  # file remains; nobody accepts
    assert server_path.exists()

    srv = IpcServer(server_path)
    srv.start()  # must not raise
    try:
        client = ContractClient(server_path)
        client.close()  # no state provider: connect + immediate close is enough
        assert wait_until(lambda: srv.client_count == 0, timeout=2.0)
    finally:
        srv.stop()
    assert not server_path.exists()  # stop() unlinks its own socket file


def test_live_socket_blocks_second_server(server, server_path):
    with pytest.raises(IpcServerError, match="already listening"):
        IpcServer(server_path).start()


def test_socket_path_too_long_is_rejected(tmp_path: Path):
    long_path = tmp_path / ("x" * 120) / "daemon.sock"
    with pytest.raises(IpcServerError, match="too long"):
        IpcServer(long_path)


def test_handler_exception_becomes_error_ack(server_path, recorded):
    def exploding(client, cmd):
        raise RuntimeError("boom")

    srv = IpcServer(server_path, on_command=exploding, state_provider=None)
    srv.start()
    client = ContractClient(server_path)
    try:
        client.send(SetSquelch(threshold=0.02))
        ack = client.read_frame()
        assert isinstance(ack, Ack)
        assert ack.cmd == "set_squelch"
        assert ack.ok is False
        assert "boom" in (ack.error or "")
    finally:
        client.close()
        srv.stop()


def test_client_threads_cleaned_up_on_disconnect(server, server_path):
    for _ in range(5):
        c = ContractClient(server_path)
        c.read_frame()
        c.close()
    assert wait_until(lambda: server.client_count == 0 and len(server._client_threads) == 0, timeout=3.0)


def test_unterminated_oversize_buffer_disconnects_client(server_path):
    srv = IpcServer(server_path, max_line_bytes=128)
    srv.start()
    raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        raw.connect(str(server_path))
        raw.settimeout(3.0)
        raw.sendall(b"x" * 512)  # no newline
        assert wait_until(lambda: srv.client_count == 0, timeout=3.0)
    finally:
        raw.close()
        srv.stop()