"""Server-mode transcriber backend (REQUIREMENTS §6.1, §6.5, task P1.4).

Talks to the supervised ``crispasr --server`` child over HTTP:

* ``POST /inference`` — multipart form: ``file`` (WAV-wrapped gated clip),
  ``hotwords`` / ``hotwords_boost`` (per request — the hotword stack can
  change whenever location/radius/callsign change, §5), ``beam_size=1``
  **always explicit** (hotword biasing is ignored under beam search, §6.1),
  ``language=en``.
* Response (verified live against v0.8.58 + v7 model):
  ``{"backend": "cohere_v2", "duration": <audio sec>, "segments":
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

import io
import json
import logging
import os
import time
import urllib.error
import urllib.request
import wave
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
        self._timeout = timeout
        self._language = language
        self._sample_rate = sample_rate
        self._log = logger or _LOG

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
        body, content_type = _encode_multipart(
            wav_bytes=_pcm_to_wav(pcm, sample_rate=self._sample_rate),
            hotwords=hotwords,
            hotwords_boost=hotwords_boost,
            language=self._language,
        )
        t0 = time.monotonic()
        try:
            doc = self._post("/inference", body, content_type)
        except TimeoutError as exc:  # socket.timeout IS TimeoutError since 3.10
            raise InferenceTimeout(f"/inference timed out after {self._timeout}s") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise InferenceTimeout(f"/inference timed out after {self._timeout}s") from exc
            raise ServerUnavailable(f"server unreachable: {exc.reason}") from exc
        except ConnectionError as exc:
            # Mid-transport failures (server died while responding):
            # ConnectionResetError / BrokenPipeError / RemoteDisconnected are
            # NOT wrapped in URLError once the connection is established.
            raise ServerUnavailable(f"connection lost: {exc}") from exc
        latency = time.monotonic() - t0
        result = _parse_response(doc, latency_sec=latency)
        self._log.debug(
            "transcribed %d PCM bytes in %.3fs → %r", len(pcm), latency, result.text[:60]
        )
        return result

    # -- internals ---------------------------------------------------------------

    def _post(self, path: str, body: bytes, content_type: str) -> dict[str, Any]:
        req = urllib.request.Request(
            self._base_url + path, data=body, method="POST",
            headers={"Content-Type": content_type, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise _http_error(exc) from exc


def _pcm_to_wav(pcm: bytes, *, sample_rate: int) -> bytes:
    """Wrap raw s16le mono PCM in a WAV container (stdlib ``wave``)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)  # s16le
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _encode_multipart(
    *,
    wav_bytes: bytes,
    hotwords: Sequence[str] | None,
    hotwords_boost: float | None,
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
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="utterance.wav"\r\n'
        "Content-Type: audio/x-wav\r\n\r\n".encode("utf-8")
        + wav_bytes
        + b"\r\n"
    )
    if hotwords:
        # Comma-separated list — the format the server documents (§6.1).
        field("hotwords", ",".join(h.strip() for h in hotwords if h and h.strip()))
    if hotwords_boost is not None:
        field("hotwords_boost", repr(float(hotwords_boost)))
    field("beam_size", "1")  # ALWAYS explicit (§6.1: hotwords ignored under beam search)
    field("language", language)
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _http_error(exc: urllib.error.HTTPError) -> InferenceError:
    """Parse the server's ``{"error": {"message", "type"}}`` shape (verified live)."""
    try:
        doc = json.loads(exc.read().decode("utf-8", "replace"))
        err = doc.get("error") if isinstance(doc, dict) else None
        if isinstance(err, dict):
            return InferenceError(
                exc.code, str(err.get("message", exc.reason)), err.get("type")
            )
        message = str(err) if err else str(exc.reason)
    except (ValueError, OSError):
        message = str(exc.reason)
    return InferenceError(exc.code, message)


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
    )
