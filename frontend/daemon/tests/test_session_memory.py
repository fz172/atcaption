"""Tests for rolling SessionCallsignMemory (P4.12)."""

from __future__ import annotations

from atcaption_daemon.pipeline.session_memory import SessionCallsignMemory


def test_session_memory_requires_min_hits_and_expires():
    mem = SessionCallsignMemory(ttl_sec=300.0, min_hits=2)

    # Single noisy observation must NOT be promoted (guards against 1-off ASR glitches).
    mem.observe("Clear traffic 6759 Hotel, cleared for 14.", now=100.0)
    assert mem.active_tails(now=105.0) == ()

    # Duplicate occurrence inside the SAME utterance still counts as 1 hit.
    mem.observe("Cessna 6539 Hotel downwind, Cessna 6539 Hotel turning base.", now=120.0)
    assert mem.active_tails(now=125.0) == ()

    # Second separate utterance promotes N6539H while N6759H remains excluded.
    mem.observe("San Martin traffic 6539 Hotel clear of 14.", now=150.0)
    # Bare "<4d> <1-NATO>" without prefix doesn't promote; prefixed does:
    mem.observe("Cessna 6539 Hotel taxi to parking.", now=160.0)
    assert mem.active_tails(now=165.0) == ("N6539H",)

    # After 300s TTL expires cleanly.
    assert mem.active_tails(now=470.0) == ()


def test_session_memory_clear_and_max_entries():
    mem = SessionCallsignMemory(ttl_sec=300.0, min_hits=2, max_entries=2)
    for t_offset, tail in ((10.0, "N172AL"), (20.0, "N532SL"), (30.0, "N384ME")):
        mem.observe(f"Cessna {tail[1:]}", now=t_offset)
        # Format with NATO letters so extractor matches cleanly:
    mem.clear()
    assert mem.active_tails(now=50.0) == ()

    for idx, phrase in enumerate(("532 Sierra Lima", "384 Mike Echo", "172 Alpha Lima")):
        mem.observe(f"Cessna {phrase}.", now=10.0 + idx)
        mem.observe(f"Traffic {phrase}.", now=20.0 + idx)

    active = mem.active_tails(now=25.0)
    assert len(active) == 2
    assert active == ("N172AL", "N384ME")
    mem.clear()
    assert mem.active_tails(now=26.0) == ()


def test_session_memory_extracts_compacted_display_tails():
    mem = SessionCallsignMemory(ttl_sec=300.0, min_hits=2)
    mem.observe("Cessna 6539H downwind, Experimental 532SL holding short.", now=10.0)
    mem.observe("San Martin traffic Cessna 6539H turning final.", now=20.0)
    mem.observe("San Martin traffic Experimental 532SL clear of 14.", now=30.0)
    assert mem.active_tails(now=35.0) == ("N532SL", "N6539H")
