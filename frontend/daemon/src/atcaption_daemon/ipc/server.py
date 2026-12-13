"""AF_UNIX JSONL IPC server (REQUIREMENTS §7.1, task P1.9).

Serves the full P0.3 contract over a Unix domain socket: one UTF-8 JSON
object per line, events daemon→UI and commands UI→daemon (see
:mod:`atcaption_daemon.ipc.contract`). The server itself is transport-only —
command semantics live in the runtime (:mod:`atcaption_daemon.runtime`),
which is injected as callbacks:

* ``on_command(client, command)`` — called for every received command frame.
* ``state_provider()`` — returns the :class:`~atcaption_daemon.ipc.State`
  snapshot; the server uses it to (a) answer ``get_state`` and (b) push a
  state frame to every client on (re)connect (§10).

Per-connection threading: one reader thread (recv → split on ``\\n`` →
decode → dispatch) and one writer thread (outbound queue → ``sendall``) per
client. A slow UI can never block the daemon: broadcasts enqueue per client
and **drop the oldest frame** when a client's queue overflows (a transcript
feed degrades to "skip stale partials", never "daemon stalls").

Robustness rules:

* Malformed frames (bad JSON, wrong ``v``, unknown type, oversize line)
  produce a ``diagnostics`` warn broadcast and never kill the server or the
  offending connection (oversize lines excepted — those disconnect the client).
* Handler exceptions are contained: the client gets an ``ack`` with
  ``ok=false`` instead of a dead socket.
* A stale socket file (previous daemon crashed) is detected by probe-connect
  and replaced; a *live* socket makes ``start()`` raise
  :class:`IpcServerError` (second-daemon guard).
* ``stop()`` is idempotent and always terminates: sockets are shut down,
  threads joined with a timeout, all threads are daemons.

Pure stdlib (``socket``, ``threading``, ``queue``) — §12.4.
"""

from __future__ import annotations

import logging
import queue
import socket
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from atcaption_daemon.ipc.contract import (
    Ack,
    ContractError,
    Diagnostics,
    Event,
    Frame,
    GetState,
    decode_line,
    encode_frame,
)

__all__ = ["ClientHandle", "IpcServerError", "IpcServer"]

_LOG = logging.getLogger("atcaption_daemon.ipc.server")

#: macOS ``sun_path`` is 104 bytes, Linux 108 — stay under both.
_MAX_SOCKET_PATH_BYTES = 100

#: Default per-client outbound queue depth (frames).
_DEFAULT_QUEUE_MAXSIZE = 256

#: Lines longer than this are a protocol violation → disconnect the client.
_DEFAULT_MAX_LINE_BYTES = 1 << 20  # 1 MiB

#: Command callback: (client, decoded command frame).
CommandHandler = Callable[["ClientHandle", Any], None]
#: State snapshot provider (returns a ``State`` frame or None).
StateProvider = Callable[[], "Frame | None"]


class IpcServerError(RuntimeError):
    """The server could not be started (socket live elsewhere, path issues)."""


@dataclass
class ClientHandle:
    """One connected UI client (opaque to handlers except as an ack target)."""

    cid: int
    sock: socket.socket
    out: "queue.Queue[bytes | None]"
    _closed: bool = field(default=False, init=False, repr=False)
    _close_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def close(self) -> None:
        """Idempotent: shut the socket down and retire the outbound queue."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            # Retire the writer thread (None is the poison pill).
            try:
                self.out.put_nowait(None)
            except queue.Full:
                pass


class IpcServer:
    """Multi-client AF_UNIX JSONL server for the daemon↔UI contract (§7.1).

    Usage::

        srv = IpcServer(path, on_command=handle, state_provider=build_state)
        srv.start()            # non-blocking; bind + accept thread
        ...
        srv.broadcast(frame)   # events to every client
        srv.stop()             # also a context manager

    ``get_state`` is answered by the server itself (via ``state_provider``);
    every other command goes to ``on_command``. Nothing else in this class
    knows about contract semantics beyond dispatch.
    """

    def __init__(
        self,
        path: Path | str,
        *,
        on_command: CommandHandler | None = None,
        state_provider: StateProvider | None = None,
        logger: logging.Logger | None = None,
        queue_maxsize: int = _DEFAULT_QUEUE_MAXSIZE,
        max_line_bytes: int = _DEFAULT_MAX_LINE_BYTES,
    ) -> None:
        self._path = Path(path)
        path_bytes = str(self._path).encode("utf-8")
        if len(path_bytes) > _MAX_SOCKET_PATH_BYTES:
            raise IpcServerError(
                f"socket path too long for AF_UNIX ({len(path_bytes)} bytes > "
                f"{_MAX_SOCKET_PATH_BYTES}): {self._path}"
            )
        self._on_command = on_command
        self._state_provider = state_provider
        self._log = logger or _LOG
        self._queue_maxsize = max(1, queue_maxsize)
        self._max_line_bytes = max(64, max_line_bytes)

        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._clients: dict[int, ClientHandle] = {}
        self._client_threads: dict[int, tuple[threading.Thread, threading.Thread]] = {}
        self._next_cid = 0
        self._lock = threading.Lock()  # guards _clients / _next_cid
        self._stopping = threading.Event()
        self._stopped = False
        self._bound = False  # we created the socket file → we unlink it on stop

    # -- lifecycle -------------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set()

    def start(self) -> None:
        """Bind the socket and start accepting. Non-blocking; idempotent."""
        if self._stopping.is_set():
            raise IpcServerError("server was stopped and cannot be restarted")
        with self._lock:
            if self._listener is not None:
                return
            self._bind_locked()
            self._accept_thread = threading.Thread(
                target=self._accept_loop, name="ipc-accept", daemon=True
            )
            self._accept_thread.start()
        self._log.info("IPC server listening on %s", self._path)

    def stop(self, join_timeout: float = 3.0) -> None:
        """Close the listener and every client; join threads. Idempotent."""
        if self._stopped:
            return
        self._stopping.set()
        with self._lock:
            listener, self._listener = self._listener, None
            clients = list(self._clients.values())
            self._clients.clear()
            client_threads = list(self._client_threads.values())
            self._client_threads.clear()
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        for c in clients:
            c.close()  # unblocks reader recv and retires each writer
        threads_to_join: list[threading.Thread | None] = [self._accept_thread]
        for reader, writer in client_threads:
            threads_to_join.extend((reader, writer))
        for t in threads_to_join:
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=join_timeout)
        self._accept_thread = None
        if self._bound:
            # Clean up our own socket file (a stale file would confuse doctor).
            self._bound = False
            try:
                self._path.unlink(missing_ok=True)
            except OSError:
                pass
        self._stopped = True
        self._log.info("IPC server stopped")

    def serve_forever(self) -> None:
        """Block until :meth:`stop` (convenience for the daemon main thread)."""
        self.start()
        try:
            while not self._stopping.is_set():
                self._stopping.wait(0.1)
            # stop() already joined the threads; wait for the accept thread too.
            if self._accept_thread is not None:
                self._accept_thread.join(timeout=1.0)
        except BaseException:
            self.stop()
            raise

    def __enter__(self) -> "IpcServer":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- sending ------------------------------------------------------------------

    def broadcast(self, frame: Frame) -> None:
        """Queue ``frame`` for every connected client (drop-oldest on overflow)."""
        line = (encode_frame(frame) + "\n").encode("utf-8")
        with self._lock:
            clients = list(self._clients.values())
        for c in clients:
            self._enqueue(c, line, drop_oldest=True)

    def send(self, client: ClientHandle, frame: Frame) -> None:
        """Queue ``frame`` for one client (drop-oldest on overflow)."""
        line = (encode_frame(frame) + "\n").encode("utf-8")
        self._enqueue(client, line, drop_oldest=True)

    def _enqueue(self, client: ClientHandle, line: bytes, *, drop_oldest: bool) -> None:
        try:
            client.out.put_nowait(line)
        except queue.Full:
            if not drop_oldest:
                return
            try:
                client.out.get_nowait()  # drop the oldest frame
            except queue.Empty:
                pass
            try:
                client.out.put_nowait(line)
            except queue.Full:
                pass
            self._log.warning("client %d queue overflow; dropped oldest frame", client.cid)

    # -- internals: accept / connect ------------------------------------------------

    def _bind_locked(self) -> None:
        parent = self._path.parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        if self._path.exists() or self._path.is_symlink():
            if self._probe_alive():
                raise IpcServerError(
                    f"another daemon is already listening on {self._path}"
                )
            self._log.warning("removing stale socket file %s", self._path)
            try:
                self._path.unlink()
            except OSError as exc:
                raise IpcServerError(f"cannot remove stale socket {self._path}: {exc}") from exc
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(self._path))
            sock.listen(16)
        except OSError as exc:
            raise IpcServerError(f"cannot bind {self._path}: {exc}") from exc
        self._bound = True
        try:
            self._path.chmod(0o600)  # same-user UI only
        except OSError:
            pass
        self._listener = sock

    def _probe_alive(self) -> bool:
        """True when something is accepting connections on the socket path."""
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(1.0)
        try:
            probe.connect(str(self._path))
            return True
        except OSError:
            # ConnectionRefused (stale file) / ENOENT / anything else → not alive.
            return False
        finally:
            try:
                probe.close()
            except OSError:
                pass

    def _accept_loop(self) -> None:
        while not self._stopping.is_set():
            listener = self._listener
            if listener is None:
                return
            try:
                conn, _ = listener.accept()
            except OSError:
                return  # listener closed by stop()
            self._add_client(conn)

    def _add_client(self, conn: socket.socket) -> None:
        with self._lock:
            if self._stopping.is_set() or self._listener is None:
                try:
                    conn.close()
                except OSError:
                    pass
                return
            self._next_cid += 1
            cid = self._next_cid
            client = ClientHandle(
                cid=cid,
                sock=conn,
                out=queue.Queue(maxsize=self._queue_maxsize),
            )
            self._clients[cid] = client
        # Push the state snapshot on (re)connect (§10: "pushed on UI (re)connect").
        if self._state_provider is not None:
            try:
                snapshot = self._state_provider()
            except Exception:  # noqa: BLE001 — a bad snapshot must not drop the client
                self._log.exception("state_provider raised for new client %d", cid)
                snapshot = None
            if snapshot is not None:
                self.send(client, snapshot)
        reader = threading.Thread(
            target=self._read_loop, args=(client,), name=f"ipc-read-{cid}", daemon=True
        )
        writer = threading.Thread(
            target=self._write_loop, args=(client,), name=f"ipc-write-{cid}", daemon=True
        )
        with self._lock:
            self._client_threads[cid] = (reader, writer)
        reader.start()
        writer.start()
        self._log.info("client %d connected (%d active)", cid, self.client_count)

    # -- internals: per-client loops ------------------------------------------------

    def _read_loop(self, client: ClientHandle) -> None:
        buf = b""
        try:
            while not self._stopping.is_set():
                try:
                    chunk = client.sock.recv(65536)
                except OSError:
                    break  # closed by stop() or the client vanished
                if not chunk:
                    break  # EOF — the client disconnected
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not self._handle_line(client, line):
                        return  # oversize line → client retired
                if len(buf) > self._max_line_bytes:
                    self._log.warning(
                        "client %d sent an oversize unterminated frame (%d bytes); disconnecting",
                        client.cid,
                        len(buf),
                    )
                    self._broadcast_raw(
                        Diagnostics(level="warn", msg="disconnecting client: frame exceeded size limit")
                    )
                    client.close()
                    return
        finally:
            self._remove_client(client)

    def _handle_line(self, client: ClientHandle, line: bytes) -> bool:
        """Process one wire line; False means the client must be disconnected."""
        if len(line) > self._max_line_bytes:
            self._log.warning("client %d sent an oversize line (%d bytes); disconnecting",
                              client.cid, len(line))
            self._broadcast_raw(
                Diagnostics(level="warn", msg="disconnecting client: frame exceeded size limit")
            )
            client.close()
            return False
        line = line.strip()
        if not line:
            return True  # blank keep-alive line: ignore
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            self._warn_bad_frame(client, "frame is not valid UTF-8")
            return True
        try:
            frame = decode_line(text)
        except ContractError as exc:
            self._warn_bad_frame(client, str(exc))
            return True
        if isinstance(frame, Event):
            self._warn_bad_frame(client, f"client sent event frame '{frame.TYPE}'; expected a command")
            return True
        if isinstance(frame, GetState):
            self._answer_get_state(client)
            return True
        if self._on_command is not None:
            try:
                self._on_command(client, frame)
            except Exception as exc:  # noqa: BLE001 — contain handler bugs
                self._log.exception("on_command handler raised for '%s'", frame.TYPE)
                self.send(client, Ack(cmd=frame.TYPE, ok=False, error=f"daemon error: {exc}"))
        return True

    def _warn_bad_frame(self, client: ClientHandle, reason: str) -> None:
        self._log.warning("client %d: malformed frame: %s", client.cid, reason)
        self._broadcast_raw(
            Diagnostics(level="warn", msg=f"ignored malformed frame from client: {reason}")
        )

    def _answer_get_state(self, client: ClientHandle) -> None:
        if self._state_provider is None:
            return
        try:
            snapshot = self._state_provider()
        except Exception:  # noqa: BLE001
            self._log.exception("state_provider raised for get_state")
            return
        if snapshot is not None:
            self.send(client, snapshot)

    def _write_loop(self, client: ClientHandle) -> None:
        while True:
            item = client.out.get()
            if item is None:
                return
            try:
                client.sock.sendall(item)
            except OSError:
                return  # client gone / server stopping

    def _remove_client(self, client: ClientHandle) -> None:
        client.close()
        with self._lock:
            self._clients.pop(client.cid, None)
            self._client_threads.pop(client.cid, None)
        self._log.info("client %d disconnected (%d active)", client.cid, self.client_count)

    def _broadcast_raw(self, frame: Frame) -> None:
        try:
            self.broadcast(frame)
        except Exception:  # noqa: BLE001 — diagnostics must never raise
            self._log.exception("diagnostics broadcast failed")