"""Server-mode transcriber backend (REQUIREMENTS §6.1, §6.5, task P1.4).

Talks to the supervised ``crispasr --server`` child over HTTP:

* ``POST /inference`` — multipart form: ``file`` (WAV-wrapped gated clip),
  ``hotwords`` / ``hotwords_boost`` (per request — the hotword stack can
  change whenever location/radius/callsign change, §5), ``beam_size=1``
  **always explicit** (hotword biasing is ignored under beam search, §6.1),
  ``language=en``.
* Response (verified live against the CrispASR 0.8.x server + the release
  model): ``{"backend": "cohere_v2", "duration": <audio sec>, "segments":
  [{"t0": ms, "t1": ms, "text": …, "tokens": […]}], "text": <full>}``.

This backend **replaces** the per-clip CLI path inside the daemon: the model
stays resident between requests (no reload observable — the done-when). The
old subprocess-per-clip transcriber in the shared ``atcaption`` package
remains only for one-off batch use outside the daemon (§6.1).

Raw s16le PCM (the gate's output format) is wrapped in a WAV header in
memory before upload — ``wave`` is stdlib, and the server natively supports
WAV. Per-request wall-clock latency is returned for the timing hooks (§6.4,
diagnostics §9).

Pure stdlib (``urllib``, ``wave``, ``io``) — §12.4.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import struct
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Sequence

__all__ = [
    "InferenceError",
    "InferenceTimeout",
    "ServerTranscriber",
    "ServerUnavailable",
    "TranscriptSegment",
    "TranscriptionResult",
]

_LOG = logging.getLogger("atcaption_daemon.stt.backend")

DEFAULT_TIMEOUT_SEC = 30.0
"""Upper bound for one /inference call. Pi 5 target is ~4 s per 5 s clip
(§6.4); 30 s leaves headroom for a cold request right after (re)start while
still bounding a hung server."""


class InferenceError(RuntimeError):
    """The server rejected or failed a request (HTTP error)."""

    def __init__(self, status: int, message: str, error_type: str | None = None) -> None:
        super().__init__(f"HTTP {status}: {message}" + (f" ({error_type})" if error_type else ""))
        self.status = status
        self.message = message
        self.error_type = error_type


class InferenceTimeout(RuntimeError):
    """The request exceeded its timeout (server possibly hung)."""


class ServerUnavailable(RuntimeError):
    """Connection refused / transport failure — the server process is down.

    Distinct from :class:`InferenceError`: the pipeline should poke the
    supervisor (immediate recovery check) and retry, not surface the failure
    to the user as a transcription error.
    """


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    """One server-side segment (times in milliseconds, §6.1 response)."""

    t0_ms: int
    t1_ms: int
    text: str


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    """Parsed /inference response + client-side timing.

    ``latency_sec`` is wall clock around the HTTP call (the per-request
    timing hook, §6.4/§9); ``audio_duration_sec`` is the server's own
    ``duration`` field (processed audio length).
    """

    text: str
    segments: tuple[TranscriptSegment, ...]
    audio_duration_sec: float | None
    latency_sec: float
    backend: str | None = None
    candidates: tuple[tuple[str, float], ...] = ()


class ServerTranscriber:
    """HTTP client for one supervised ``crispasr --server`` instance.

    Stateless per request → safe to call from the inference thread while the
    supervisor's watchdog runs on its own thread.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        language: str = "en",
        sample_rate: int = 16000,
        logger: logging.Logger | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlsplit(self._base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"invalid server base URL: {base_url!r}")
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._timeout = timeout
        self._language = language
        self._sample_rate = sample_rate
        self._log = logger or _LOG
        self._conn_lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._hw_cache_ref: Sequence[str] | None = None
        self._hw_cache_csv: str = ""

    def close(self) -> None:
        """Close any cached keep-alive HTTP connection."""
        with self._conn_lock:
            self._close_conn_locked()

    # -- public API ------------------------------------------------------------

    def transcribe(
        self,
        pcm: bytes,
        *,
        hotwords: Sequence[str] | None = None,
        hotwords_boost: float | None = None,
    ) -> TranscriptionResult:
        """Transcribe one gated utterance (raw s16le mono PCM).

        ``hotwords``/``hotwords_boost`` ride on this request only — the server
        keeps no per-client state, so a location/radius/callsign change needs
        no server restart (§6.1). ``beam_size=1`` is sent on **every**
        request, explicit or not.
        """
        if not pcm:
            raise ValueError("empty PCM — nothing to transcribe")
        hotwords_csv: str | None = None
        if hotwords:
            if hotwords is self._hw_cache_ref:
                hotwords_csv = self._hw_cache_csv
            else:
                hotwords_csv = ",".join(h.strip() for h in hotwords if h and h.strip())
                self._hw_cache_ref = hotwords
                self._hw_cache_csv = hotwords_csv
        body, content_type = _encode_multipart(
            wav_header=_wav_header(len(pcm), sample_rate=self._sample_rate),
            pcm=pcm,
            hotwords_csv=hotwords_csv,
            hotwords_boost=hotwords_boost,
            language=self._language,
        )
        t0 = time.monotonic()
        doc = self._post("/inference", body, content_type)
        latency = time.monotonic() - t0
        result = _parse_response(doc, latency_sec=latency)
        self._log.debug(
            "transcribed %d PCM bytes in %.3fs → %r", len(pcm), latency, result.text[:60]
        )
        return result

    # -- internals ---------------------------------------------------------------

    def _new_conn(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(self._host, self._port, timeout=self._timeout)
        return http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)

    def _close_conn_locked(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def _post(self, path: str, body: bytes, content_type: str) -> dict[str, Any]:
        req_path = f"{self._base_path}{path}" if self._base_path else path
        headers = {
            "Content-Type": content_type,
            "Accept": "application/json",
            "Connection": "keep-alive",
        }
        with self._conn_lock:
            for attempt in range(2):
                reused = self._conn is not None
                conn = self._conn or self._new_conn()
                self._conn = conn
                try:
                    conn.request("POST", req_path, body=body, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                except TimeoutError as exc:
                    self._close_conn_locked()
                    raise InferenceTimeout(f"/inference timed out after {self._timeout}s") from exc
                except (ConnectionError, http.client.HTTPException, OSError) as exc:
                    self._close_conn_locked()
                    if reused and attempt == 0:
                        continue  # stale keep-alive socket → reconnect once transparently
                    raise ServerUnavailable(f"server unreachable: {exc}") from exc

                if resp.will_close:
                    self._close_conn_locked()
                if resp.status >= 400:
                    raise _http_error(resp.status, resp.reason, raw)
                try:
                    return json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise InferenceError(resp.status, f"invalid JSON response: {exc}") from exc
            raise ServerUnavailable("server unreachable")  # pragma: no cover


def _wav_header(data_len: int, *, sample_rate: int) -> bytes:
    """Build a 44-byte RIFF/WAVE header for 16-bit mono PCM."""
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_len,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        1,  # mono
        sample_rate,
        sample_rate * 2,
        2,  # block align
        16,  # bits per sample
        b"data",
        data_len,
    )


def _pcm_to_wav(pcm: bytes, *, sample_rate: int) -> bytes:
    """Wrap raw s16le mono PCM in a WAV container."""
    return _wav_header(len(pcm), sample_rate=sample_rate) + pcm


def _encode_multipart(
    *,
    wav_bytes: bytes | None = None,
    wav_header: bytes | None = None,
    pcm: bytes | None = None,
    hotwords: Sequence[str] | None = None,
    hotwords_csv: str | None = None,
    hotwords_boost: float | None = None,
    language: str,
) -> tuple[bytes, str]:
    """Build a multipart/form-data body (stdlib only — no requests/httpx)."""
    boundary = f"----atcaption{os.urandom(12).hex()}"
    parts: list[bytes] = []

    def field(name: str, value: str) -> None:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    parts.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="utterance.wav"\r\n'
            "Content-Type: audio/x-wav\r\n\r\n"
        ).encode("utf-8")
    )
    if wav_header is not None and pcm is not None:
        parts.append(wav_header)
        parts.append(pcm)
    elif wav_bytes is not None:
        parts.append(wav_bytes)
    else:
        raise ValueError("either wav_bytes or (wav_header, pcm) is required")
    parts.append(b"\r\n")

    if hotwords_csv is None and hotwords:
        hotwords_csv = ",".join(h.strip() for h in hotwords if h and h.strip())
    if hotwords_csv:
        # Comma-separated list — the format the server documents (§6.1).
        field("hotwords", hotwords_csv)
    if hotwords_boost is not None:
        field("hotwords_boost", repr(float(hotwords_boost)))
    field("beam_size", "1")  # ALWAYS explicit (§6.1: hotwords ignored under beam search)
    field("language", language)
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _http_error(status: int, reason: str, raw: bytes) -> InferenceError:
    """Parse the server's ``{"error": {"message", "type"}}`` shape (verified live)."""
    try:
        doc = json.loads(raw.decode("utf-8", "replace"))
        err = doc.get("error") if isinstance(doc, dict) else None
        if isinstance(err, dict):
            return InferenceError(
                status, str(err.get("message", reason)), err.get("type")
            )
        message = str(err) if err else reason
    except ValueError:
        message = reason
    return InferenceError(status, message)


def _parse_candidates(doc: dict[str, Any]) -> tuple[tuple[str, float], ...]:
    raw = doc.get("candidates")
    if raw is None:
        raw = doc.get("alternatives")
    if not isinstance(raw, list):
        return ()
    out: list[tuple[str, float]] = []
    for item in raw:
        if isinstance(item, dict):
            text = str(item.get("text", "")).strip()
            raw_score = item.get("score", item.get("logprob", 0.0))
            score = float(raw_score) if isinstance(raw_score, (int, float)) else 0.0
            if text:
                out.append((text, score))
        elif isinstance(item, str) and item.strip():
            out.append((item.strip(), 0.0))
    return tuple(out)


def _parse_response(doc: dict[str, Any], *, latency_sec: float) -> TranscriptionResult:
    if not isinstance(doc, dict):
        raise InferenceError(200, f"unexpected response shape: {type(doc).__name__}")
    segments = tuple(
        TranscriptSegment(
            t0_ms=int(s.get("t0", 0)),
            t1_ms=int(s.get("t1", 0)),
            text=str(s.get("text", "")),
        )
        for s in doc.get("segments") or []
        if isinstance(s, dict)
    )
    duration = doc.get("duration")
    return TranscriptionResult(
        text=str(doc.get("text", "")),
        segments=segments,
        audio_duration_sec=float(duration) if isinstance(duration, (int, float)) else None,
        latency_sec=latency_sec,
        backend=str(doc["backend"]) if doc.get("backend") else None,
        candidates=_parse_candidates(doc),
    )
