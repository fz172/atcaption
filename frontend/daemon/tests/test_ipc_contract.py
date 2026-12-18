"""Contract tests for the daemon↔UI IPC wire format (REQUIREMENTS §7.1).

Parses the golden samples in ``frontend/ipc/contract.json`` — the same file
the Dart test suite consumes — so both sides are held to one wire format.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from atcaption_daemon.ipc import (
    COMMAND_TYPES,
    CONTRACT_VERSION,
    EVENT_TYPES,
    Ack,
    ContractError,
    Diagnostics,
    GetState,
    Pause,
    Resume,
    SetCallsign,
    SetFontSize,
    SetHotwordRadius,
    SetLocation,
    SetLogging,
    SetSquelch,
    State,
    Status,
    TranscriptFinal,
    TranscriptPartial,
    decode_line,
    encode_frame,
)

CONTRACT_JSON = Path(__file__).resolve().parents[2] / "ipc" / "contract.json"


@pytest.fixture(scope="module")
def samples() -> list[dict]:
    doc = json.loads(CONTRACT_JSON.read_text(encoding="utf-8"))
    assert doc["version"] == CONTRACT_VERSION
    return doc["samples"]


# --------------------------------------------------------------------------
# golden samples
# --------------------------------------------------------------------------


def test_golden_samples_all_parse(samples):
    frames = [decode_line(json.dumps(s)) for s in samples]
    assert len(frames) == len(samples) >= 14


def test_golden_samples_roundtrip(samples):
    for s in samples:
        line = encode_frame(decode_line(json.dumps(s)))
        assert "\n" not in line  # one frame per line
        again = decode_line(line)
        assert again.to_dict() == decode_line(json.dumps(s)).to_dict()


def test_sample_coverage(samples):
    types = {s["type"] for s in samples}
    assert types == EVENT_TYPES | COMMAND_TYPES, "every frame type needs a golden sample"


def test_type_spaces_are_disjoint():
    assert not (EVENT_TYPES & COMMAND_TYPES)


# --------------------------------------------------------------------------
# constructed frames round-trip
# --------------------------------------------------------------------------


def _all_frames():
    return [
        TranscriptPartial(id="a1", utc_start="2026-12-11T12:34:52Z", text="hello", is_ownship=True),
        TranscriptFinal(id="a1", utc_start="2026-12-11T12:34:52Z", text="hello.", is_ownship=False, latency_ms=1234),
        TranscriptFinal(id="a2", utc_start="2026-12-11T12:34:52Z", text="x", latency_ms=None),
        Status(state="transcribing", detail="clip 3/5"),
        Diagnostics(level="error", msg="alsa open failed"),
        State(
            rx="paused",
            version="deadbeef+model-v9",
            settings={"font_size_pt": 24},
            messages=[{"id": "a1", "text": "hello."}],
        ),
        Ack(cmd="pause", ok=True, error=None),
        Ack(cmd="set_location", ok=False, error="bad ident"),
        SetLocation(ident="KPAO"),
        SetLocation(lat=37.4611, lon=-122.2061),
        SetHotwordRadius(nm=50.0),
        SetSquelch(threshold=0.035),
        SetCallsign(tail="N532SL"),
        SetLogging(enabled=True),
        SetFontSize(pt=24),
        Pause(),
        Resume(),
        GetState(),
    ]


@pytest.mark.parametrize("frame", _all_frames(), ids=lambda f: f.TYPE)
def test_frame_roundtrip(frame):
    decoded = decode_line(encode_frame(frame))
    assert decoded == frame


# --------------------------------------------------------------------------
# rejection cases
# --------------------------------------------------------------------------


def test_rejects_non_json():
    with pytest.raises(ContractError, match="not valid JSON"):
        decode_line("{oops")


def test_rejects_non_object():
    with pytest.raises(ContractError, match="JSON object"):
        decode_line("[1,2,3]")


def test_rejects_empty_line():
    with pytest.raises(ContractError, match="empty"):
        decode_line("   ")


@pytest.mark.parametrize("v", [0, 2, "1", None])
def test_rejects_wrong_contract_version(v):
    with pytest.raises(ContractError, match="contract version"):
        decode_line(json.dumps({"v": v, "type": "pause"}))


def test_rejects_unknown_type():
    with pytest.raises(ContractError, match="unknown frame type"):
        decode_line(json.dumps({"v": CONTRACT_VERSION, "type": "fly_away"}))


def test_rejects_missing_required_field():
    with pytest.raises(ContractError, match="missing field 'text'"):
        decode_line(
            json.dumps({"v": 1, "type": "transcript.partial", "id": "x", "utc_start": "2026-12-11T12:00:00Z"})
        )


def test_rejects_non_bool_flag():
    with pytest.raises(ContractError, match="must be a bool"):
        decode_line(
            json.dumps(
                {
                    "v": 1,
                    "type": "transcript.partial",
                    "id": "x",
                    "utc_start": "2026-12-11T12:00:00Z",
                    "text": "t",
                    "is_ownship": 1,
                }
            )
        )


def test_rejects_bad_utc():
    with pytest.raises(ContractError, match="Z' suffix"):
        decode_line(
            json.dumps(
                {"v": 1, "type": "transcript.partial", "id": "x", "utc_start": "2026-12-11 12:00:00", "text": ""}
            )
        )
    with pytest.raises(ContractError, match="ISO-8601"):
        decode_line(
            json.dumps(
                {"v": 1, "type": "transcript.partial", "id": "x", "utc_start": "not-a-dateZ", "text": ""}
            )
        )


def test_rejects_invalid_status_state():
    with pytest.raises(ContractError, match="status.state"):
        decode_line(json.dumps({"v": 1, "type": "status", "state": "vibing", "detail": ""}))


def test_set_location_requires_exactly_one_form():
    with pytest.raises(ContractError, match="exactly one of"):
        decode_line(json.dumps({"v": 1, "type": "set_location"}))  # neither
    with pytest.raises(ContractError, match="exactly one of"):
        decode_line(json.dumps({"v": 1, "type": "set_location", "ident": "KPAO", "lat": 1.0, "lon": 2.0}))  # both


def test_set_location_rejects_out_of_range_coords():
    with pytest.raises(ContractError, match="out of range"):
        decode_line(json.dumps({"v": 1, "type": "set_location", "lat": 999.0, "lon": 0.0}))


def test_set_hotword_radius_rejects_nonpositive():
    with pytest.raises(ContractError, match="> 0"):
        decode_line(json.dumps({"v": 1, "type": "set_hotword_radius", "nm": 0}))


def test_set_squelch_rejects_negative():
    with pytest.raises(ContractError, match=">= 0"):
        decode_line(json.dumps({"v": 1, "type": "set_squelch", "threshold": -0.1}))


def test_set_font_size_rejects_invalid():
    for bad in (0, -4, 24.5, True):
        with pytest.raises(ContractError):
            decode_line(json.dumps({"v": 1, "type": "set_font_size", "pt": bad}))


def test_ack_rejects_unknown_cmd():
    with pytest.raises(ContractError, match="not a known command"):
        decode_line(json.dumps({"v": 1, "type": "ack", "cmd": "explode", "ok": True, "error": None}))


def test_lenient_reader_ignores_unknown_fields():
    frame = decode_line(
        json.dumps({"v": 1, "type": "pause", "future_field": {"anything": True}})
    )
    assert frame == Pause()


def test_encoder_emits_only_contract_fields():
    line = encode_frame(TranscriptPartial(id="x", utc_start="2026-12-11T12:00:00Z", text="t"))
    d = json.loads(line)
    assert set(d) == {"v", "type", "id", "utc_start", "text", "is_ownship"}


def test_immutable_frames():
    f = TranscriptPartial(id="x", utc_start="2026-12-11T12:00:00Z", text="t")
    with pytest.raises(AttributeError):
        f.text = "changed"  # type: ignore[misc]
    assert replace(f, text="ok").text == "ok"


def test_rejects_bool_version_and_non_finite_floats():
    with pytest.raises(ContractError, match="contract version"):
        decode_line(json.dumps({"v": True, "type": "pause"}))
    for bad in ("NaN", "Infinity", "-Infinity"):
        with pytest.raises(ContractError, match="finite"):
            decode_line(f'{{"v": 1, "type": "set_hotword_radius", "nm": {bad}}}')
        with pytest.raises(ContractError, match="finite"):
            decode_line(f'{{"v": 1, "type": "set_squelch", "threshold": {bad}}}')


def test_status_and_state_queue_fields_roundtrip_and_validate():
    st = decode_line(encode_frame(Status(state="transcribing", detail="", queue_depth=3, queue_capacity=8, queue_dropped=1)))
    assert isinstance(st, Status)
    assert (st.queue_depth, st.queue_capacity, st.queue_dropped) == (3, 8, 1)

    sn = decode_line(encode_frame(State(rx="listening", version="v", settings={}, messages=[], queue_depth=0, queue_capacity=8, queue_dropped=4)))
    assert isinstance(sn, State)
    assert (sn.queue_depth, sn.queue_capacity, sn.queue_dropped) == (0, 8, 4)

    for bad in (
        {"v": 1, "type": "status", "state": "listening", "detail": "", "queue_depth": -1},
        {"v": 1, "type": "status", "state": "listening", "detail": "", "queue_capacity": 0},
        {"v": 1, "type": "state", "rx": "listening", "version": "v", "settings": {}, "messages": [], "queue_dropped": -2},
    ):
        with pytest.raises(ContractError):
            decode_line(json.dumps(bad))


def test_state_gdl90_fields_roundtrip_and_validate():
    sn = decode_line(
        encode_frame(
            State(
                rx="listening",
                version="v",
                settings={},
                messages=[],
                gdl90_available=True,
                gdl90_traffic_count=7,
            )
        )
    )
    assert isinstance(sn, State)
    assert sn.gdl90_available is True
    assert sn.gdl90_traffic_count == 7

    for bad in (
        {"v": 1, "type": "state", "rx": "listening", "version": "v", "settings": {}, "messages": [], "gdl90_available": 1},
        {"v": 1, "type": "state", "rx": "listening", "version": "v", "settings": {}, "messages": [], "gdl90_traffic_count": -1},
    ):
        with pytest.raises(ContractError):
            decode_line(json.dumps(bad))


def test_state_hotwords_optional_and_validated():
    """§8 Diagnostics: state.hotwords carries the live stack snapshot."""
    base = {
        "v": 1,
        "type": "state",
        "rx": "listening",
        "version": "v",
        "settings": {},
        "messages": [],
    }
    hw = {
        "version": 2,
        "boost": 2.0,
        "overlay_id": "ab12cd34ef56",
        "static_atc": ["roger"],
        "static_airlines": ["Cessna 172"],
        "overlay": ["Palo Alto Airport"],
        "callsign": "N532SL",
    }
    ev = decode_line(json.dumps({**base, "hotwords": hw}))
    assert isinstance(ev, State)
    assert ev.hotwords == hw
    # The key is optional: absent and explicit null both decode to None.
    assert decode_line(json.dumps(base)).hotwords is None
    assert decode_line(json.dumps({**base, "hotwords": None})).hotwords is None

    for bad in (
        {"static_atc": "roger"},          # not an array
        {"overlay": ["a", 3]},            # non-string entry
        {"version": "2"},                 # not an int
        {"boost": "high"},                # not a number
        {"callsign": 7},                  # not a string
    ):
        with pytest.raises(ContractError):
            decode_line(json.dumps({**base, "hotwords": bad}))
