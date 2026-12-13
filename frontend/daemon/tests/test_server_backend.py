"""P1.4 tests: server-mode transcriber backend (REQUIREMENTS §6.1).

A local fake HTTP server captures every ``POST /inference`` request so the
tests can verify the exact wire contract — multipart fields, ``beam_size=1``
always explicit, per-request hotwords, WAV wrapping of raw PCM — and the
client's error/timeout mapping against the shapes verified live on v0.8.58:

* success: ``{"backend", "duration", "segments": [{t0, t1, text, tokens}], "text"}``
* failure: ``{"error": {"message", "type"}}`` + HTTP status
"""

from __future__ import annotations

import io
import json
import socket
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from atcaption_daemon.stt.server_backend import (
    InferenceError,
    InferenceTimeout,
    ServerTranscriber,
    ServerUnavailable,
)

CANNED = {
    "backend": "cohere_v2",
    "duration": 1.5,
    "segments": [
        {"t0": 130, "t1": 1480, "text": "roger that", "tokens": [{"text": "▁roger"}]},
    ],
    "text": "roger that",
}


class _FakeServer(ThreadingHTTPServer):
    daemon_threads = True
    mode = "ok"
    slow_sec = 1.0
    requests: list[dict] = []


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 — http.server naming
        srv: _FakeServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        srv.requests.append(
            {
                "path": self.path,
                "content_type": self.headers.get("Content-Type", ""),
                "body": body,
            }
        )
        if srv.mode == "error400":
            self._send(
                400,
                json.dumps(
                    {
                        "error": {
                            "message": "no 'file' field in multipart upload",
                            "type": "invalid_request_error",
                        }
                    }
                ).encode(),
            )
        elif srv.mode == "error500":
            self._send(500, b"upstream exploded (not json)")
        elif srv.mode == "reset":
            # Server dies mid-request: hang up without answering. The client
            # sees RemoteDisconnected (⊂ ConnectionResetError), NOT a URLError.
            self.close_connection = True
            try:
                self.wfile.close()
            except OSError:
                pass
            return
        elif srv.mode == "slow":
            time.sleep(srv.slow_sec)
            self._send(200, json.dumps(CANNED).encode())
        else:
            self._send(200, json.dumps(CANNED).encode())

    def _send(self, code: int, payload: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_server():
    srv = _FakeServer(("127.0.0.1", 0), _Handler)
    srv.requests = []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    t.join(timeout=2)


def parse_multipart(body: bytes, content_type: str):
    """Minimal multipart/form-data parser for the assertions below."""
    assert content_type.startswith("multipart/form-data; boundary=")
    boundary = content_type.split("boundary=", 1)[1].encode()
    fields: dict[str, str] = {}
    file_part: dict | None = None
    for chunk in body.split(b"--" + boundary):
        chunk = chunk.strip(b"\r\n")
        if not chunk or chunk == b"--":
            continue
        head, _, data = chunk.partition(b"\r\n\r\n")
        headers = {}
        for line in head.split(b"\r\n"):
            k, _, v = line.partition(b": ")
            headers[k.decode().lower()] = v.decode()
        disp = headers.get("content-disposition", "")
        name = disp.split('name="', 1)[1].split('"', 1)[0] if 'name="' in disp else None
        if name == "file":
            file_part = {
                "filename": disp.split('filename="', 1)[1].split('"', 1)[0],
                "content_type": headers.get("content-type", ""),
                "data": data,
            }
        elif name is not None:
            fields[name] = data.decode()
    return fields, file_part


def pcm(seconds: float = 0.5, amp: int = 4000) -> bytes:
    import array

    a = array.array("h", [amp] * int(seconds * 16000))
    return a.tobytes()


# ---------------------------------------------------------------------------
# happy path + wire contract
# ---------------------------------------------------------------------------


def test_transcribe_sends_full_contract_fields(fake_server):
    tr = ServerTranscriber(f"http://127.0.0.1:{fake_server.server_address[1]}")
    result = tr.transcribe(
        pcm(),
        hotwords=["clearline", "  ", "downwind"],
        hotwords_boost=1.5,
    )
    assert len(fake_server.requests) == 1
    req = fake_server.requests[0]
    assert req["path"] == "/inference"
    fields, file_part = parse_multipart(req["body"], req["content_type"])

    # file part: WAV-wrapped s16le mono at 16 kHz
    assert file_part is not None
    assert file_part["filename"] == "utterance.wav"
    assert file_part["content_type"] == "audio/x-wav"
    with wave.open(io.BytesIO(file_part["data"])) as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == 16000
        assert w.getnframes() == len(pcm()) // 2

    # scalar fields
    assert fields["hotwords"] == "clearline,downwind"  # whitespace-only entry dropped
    assert fields["hotwords_boost"] == "1.5"
    assert fields["beam_size"] == "1"  # ALWAYS explicit (§6.1)
    assert fields["language"] == "en"

    # response parsing
    assert result.text == "roger that"
    assert len(result.segments) == 1
    seg = result.segments[0]
    assert (seg.t0_ms, seg.t1_ms, seg.text) == (130, 1480, "roger that")
    assert result.audio_duration_sec == pytest.approx(1.5)
    assert result.backend == "cohere_v2"
    assert result.latency_sec > 0


def test_beam_size_explicit_even_without_hotwords(fake_server):
    tr = ServerTranscriber(f"http://127.0.0.1:{fake_server.server_address[1]}")
    tr.transcribe(pcm(0.1))
    fields, file_part = parse_multipart(
        fake_server.requests[0]["body"], fake_server.requests[0]["content_type"]
    )
    assert fields["beam_size"] == "1"
    assert fields["language"] == "en"
    assert "hotwords" not in fields  # omitted when not provided (server default)
    assert "hotwords_boost" not in fields
    assert file_part is not None and len(file_part["data"]) > 44


def test_sample_rate_honored(fake_server):
    tr = ServerTranscriber(
        f"http://127.0.0.1:{fake_server.server_address[1]}", sample_rate=8000
    )
    tr.transcribe(pcm(0.2))
    _, file_part = parse_multipart(
        fake_server.requests[0]["body"], fake_server.requests[0]["content_type"]
    )
    with wave.open(io.BytesIO(file_part["data"])) as w:
        assert w.getframerate() == 8000


def test_empty_pcm_rejected(fake_server):
    tr = ServerTranscriber(f"http://127.0.0.1:{fake_server.server_address[1]}")
    with pytest.raises(ValueError, match="empty PCM"):
        tr.transcribe(b"")
    assert fake_server.requests == []  # nothing sent


# ---------------------------------------------------------------------------
# error / timeout mapping (shapes verified live on v0.8.58)
# ---------------------------------------------------------------------------


def test_http_error_parses_server_error_shape(fake_server):
    fake_server.mode = "error400"
    tr = ServerTranscriber(f"http://127.0.0.1:{fake_server.server_address[1]}")
    with pytest.raises(InferenceError) as ei:
        tr.transcribe(pcm(0.1))
    assert ei.value.status == 400
    assert "no 'file' field" in ei.value.message
    assert ei.value.error_type == "invalid_request_error"


def test_http_error_non_json_body(fake_server):
    fake_server.mode = "error500"
    tr = ServerTranscriber(f"http://127.0.0.1:{fake_server.server_address[1]}")
    with pytest.raises(InferenceError) as ei:
        tr.transcribe(pcm(0.1))
    assert ei.value.status == 500
    assert ei.value.error_type is None


def test_timeout_maps_to_inference_timeout(fake_server):
    fake_server.mode = "slow"
    fake_server.slow_sec = 1.0
    tr = ServerTranscriber(
        f"http://127.0.0.1:{fake_server.server_address[1]}", timeout=0.25
    )
    t0 = time.monotonic()
    with pytest.raises(InferenceTimeout):
        tr.transcribe(pcm(0.1))
    assert time.monotonic() - t0 < 0.9  # gave up promptly, didn't wait out the slow handler


def test_connection_refused_maps_to_server_unavailable():
    # Grab a port, close the listener → nothing accepts on it.
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    tr = ServerTranscriber(f"http://127.0.0.1:{port}", timeout=2.0)
    with pytest.raises(ServerUnavailable):
        tr.transcribe(pcm(0.1))


def test_connection_reset_mid_response_maps_to_server_unavailable(fake_server):
    """Live-found case: server SIGKILLed while responding → reset, not URLError."""
    fake_server.mode = "reset"
    tr = ServerTranscriber(
        f"http://127.0.0.1:{fake_server.server_address[1]}", timeout=5.0
    )
    with pytest.raises(ServerUnavailable):
        tr.transcribe(pcm(0.1))


def test_base_url_trailing_slash_tolerated(fake_server):
    url = f"http://127.0.0.1:{fake_server.server_address[1]}/"
    tr = ServerTranscriber(url)
    assert tr.transcribe(pcm(0.05)).text == "roger that"
    assert fake_server.requests[0]["path"] == "/inference"


def test_keep_alive_reuses_connection_and_recovers_from_stale_close():
    conns_accepted = 0
    drop_next_once = {"flag": False}

    class KeepAliveHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            nonlocal conns_accepted
            conns_accepted += 1
            super().setup()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", 0))
            _ = self.rfile.read(length)
            if drop_next_once["flag"]:
                drop_next_once["flag"] = False
                self.close_connection = True
                self.connection.close()
                return
            body = json.dumps(CANNED).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    tr = ServerTranscriber(f"http://127.0.0.1:{srv.server_address[1]}", timeout=3.0)
    try:
        assert tr.transcribe(pcm(0.05)).text == "roger that"
        assert tr.transcribe(pcm(0.05)).text == "roger that"
        assert conns_accepted == 1  # single TCP connection reused

        # Simulate server dropping the idle keep-alive socket before req 3:
        # client retries once transparently on a fresh socket.
        drop_next_once["flag"] = True
        assert tr.transcribe(pcm(0.05)).text == "roger that"
        assert conns_accepted == 2
    finally:
        tr.close()
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_wav_header_matches_stdlib_wave_and_hotword_cache(fake_server):
    from atcaption_daemon.stt.server_backend import _pcm_to_wav

    raw = pcm(0.1)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(raw)
    assert _pcm_to_wav(raw, sample_rate=16000) == buf.getvalue()

    tr = ServerTranscriber(f"http://127.0.0.1:{fake_server.server_address[1]}")
    hw1 = ("alpha", "bravo")
    hw2 = ("charlie",)
    tr.transcribe(raw, hotwords=hw1)
    assert tr._hw_cache_csv == "alpha,bravo"
    tr.transcribe(raw, hotwords=hw1)
    assert tr._hw_cache_ref is hw1
    tr.transcribe(raw, hotwords=hw2)
    assert tr._hw_cache_csv == "charlie"
    tr.close()


def test_runtime_stop_closes_transcriber(tmp_path):
    from atcaption_daemon.hotwords.stack import HotwordStackManager
    from atcaption_daemon.runtime import DaemonRuntime
    from atcaption_daemon.settings import SettingsStore

    class FakeSource:
        diagnostics_hook = None
        def open(self): pass
        def frames(self): return iter(())
        def close(self): pass
        def describe(self): return "fake"

    class ClosableTranscriber:
        closed = False
        def transcribe(self, pcm, *, hotwords=None, hotwords_boost=None):
            raise AssertionError("not called")
        def close(self):
            self.closed = True

    tr = ClosableTranscriber()
    rt = DaemonRuntime(
        source=FakeSource(),
        transcriber=tr,
        settings_store=SettingsStore(tmp_path / "settings.json"),
        stack_manager=HotwordStackManager(load_index=False),
    )
    rt.start()
    rt.stop()
    assert tr.closed is True
