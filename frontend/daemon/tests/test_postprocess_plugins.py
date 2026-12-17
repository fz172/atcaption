"""Tests for the plugin-based ATC transcript post-processing pipeline."""

from __future__ import annotations

import pytest

from atcaption_daemon import shared

pp = shared.postprocess_module()
Stage = pp.Stage
PostProcessContext = pp.PostProcessContext
BasePostProcessor = pp.BasePostProcessor
PluginRegistry = pp.PluginRegistry
PostProcessPipeline = pp.PostProcessPipeline


# ---------------------------------------------------------------------------
# Framework: registry, discovery, sorting, filtering, tracing, extensibility
# ---------------------------------------------------------------------------


def test_builtin_plugins_auto_discovered_and_sorted():
    names = pp.list_plugins()
    for expected in (
        "transcript_clean",
        "atc_lexical",
        "spoken_numbers",
        "awos_dewpoint",
        "runway_validator",
        "atc_phrase_cleanup",
        "airport_name_repair",
        "adsb_callsign_cleanup",
        "taxiway_validator",
        "atc_physics_grammar",
        "frequency_validator",
        "altimeter_format",
        "altitude_format",
        "frequency_format",
        "display_case",
        "callsign_taxiway_compact",
    ):
        assert expected in names

    pipe = pp.default_pipeline()
    stages = [int(p.stage) for p in pipe.plugins]
    assert stages == sorted(stages)


def test_registry_register_duplicate_replace_and_unregister():
    class DummyPlugin(BasePostProcessor):
        name = "dummy_plugin"
        stage = Stage.DOMAIN
        order = 99

        def process(self, text: str, ctx: PostProcessContext) -> str:
            return text + " [ok]"

    reg = PluginRegistry()
    p1 = DummyPlugin()
    reg.register(p1)
    assert reg.get("dummy_plugin") is p1
    assert reg.names() == ("dummy_plugin",)

    with pytest.raises(ValueError, match="duplicate"):
        reg.register(DummyPlugin())

    p2 = DummyPlugin()
    reg.register(p2, replace=True)
    assert reg.get("dummy_plugin") is p2

    removed = reg.unregister("dummy_plugin")
    assert removed is p2
    assert reg.get("dummy_plugin") is None


def test_pipeline_filters_and_custom_plugin_extension():
    class TagPlugin(BasePostProcessor):
        name = "custom_tag"
        stage = Stage.DISPLAY
        order = 99
        modes = frozenset({"display"})

        def process(self, text: str, ctx: PostProcessContext) -> str:
            return f"{text} [ATC]"

    pipe = pp.default_pipeline(
        disabled=("display_case",),
        extra_plugins=(TagPlugin(),),
    )
    assert "display_case" not in [p.name for p in pipe.plugins]
    out, trace = pipe.run_with_trace(
        "Maintain two seven zero.",
        PostProcessContext(mode="display"),
    )
    assert out == "maintain 270. [ATC]"
    assert [name for name, _, _ in trace] == ["atc_lexical", "spoken_numbers", "custom_tag"]

    # Custom display-only plugin is skipped in eval mode.
    eval_out = pipe.run("Maintain two seven zero.", PostProcessContext(mode="eval"))
    assert eval_out == "maintain 270."


def test_all_builtin_plugins_are_idempotent():
    samples = [
        "San Martin Airport. Automated weather observation 1850 Zulu weather. Temperature 12 Celsius. 2.1 Celsius. Altimeter 3029 inches of mercury.",
        "Hotel runway 31 contact tower 13362, climb and maintain 12000 feet, Cessna 123ab.",
        "San Martin traffic experimental 532 Sierra Lima departing runway 414 left close traffic.",
        "San Martin traffic, experimental 532 Sierra leva on the right downwind Runway 32.",
        "San Martin traffic entering 324 high speed, maneuvering to enter 245, for left traffic, contact tower eighteen six.",
        "Zulu Yankee 2, Juliett, 2 Alpha Lima, hold short of Runway 25 left on Bravo.",
        "I think I've done this one time before, one more time, the last one.",
    ]
    ctx = PostProcessContext(
        mode="display",
        active_airport="San Martin",
        nearby_airports=("San Martin", "Reid-Hillview"),
        active_runways=("14", "32"),
        active_frequencies=("122.7", "118.35", "118.6"),
        callsign="N532SL",
        nearby_callsigns=("N532SL", "N6539H", "N3151E"),
    )
    for sample in samples:
        once = pp.run_postprocess(sample, context=ctx)
        twice = pp.run_postprocess(once, context=ctx)
        assert twice == once


# ---------------------------------------------------------------------------
# Built-in plugins: lexical, numbers, domain, context, display
# ---------------------------------------------------------------------------


def test_atc_lexical_fixes_and_guards():
    assert pp.run_postprocess("Hotel runway 31 contact tower.", mode="eval") == (
        "hold short runway 31 contact tower."
    )
    assert pp.run_postprocess("Hotel Yankee 1 contact tower.", mode="eval") == (
        "hold short yankee 1 contact tower."
    )
    assert pp.run_postprocess("To alpha lima cleared to land.", mode="eval") == (
        "2 alpha lima cleared to land."
    )
    # Single NATO word after "to" must NOT become "2".
    assert pp.run_postprocess("Taxi to alpha via bravo.", mode="eval") == (
        "taxi to alpha via bravo."
    )
    assert pp.run_postprocess("Making left close traffic, clear to land.", mode="eval") == (
        "making left closed traffic, cleared to land."
    )
    assert pp.run_postprocess("Runoff checklist, fly controls free.", mode="eval") == (
        "run-up checklist, flight controls free."
    )


def test_spoken_numbers_niner_and_prose_one_guard():
    assert pp.run_postprocess("November niner two victor.", mode="eval") == "november 92 victor."
    # Prose idioms keep "one"
    assert pp.run_postprocess("Do it one more time, the last one.", mode="eval") == (
        "do it one more time, the last one."
    )
    assert pp.run_postprocess("Done one time before, this one.", mode="eval") == (
        "done one time before, this one."
    )
    # Aviation numbers still convert "one" -> "1"
    assert pp.run_postprocess("Runway one, number one, yankee one.", mode="eval") == (
        "runway 1, number 1, yankee 1."
    )


def test_awos_dewpoint_post_temp_and_mid_broadcast():
    assert pp.run_postprocess("2.7 Celsius altimeter 3018 inches of mercury.", mode="eval") == (
        "dew point 7 celsius altimeter 3018 inches of mercury."
    )
    assert pp.run_postprocess("Temperature 12 Celsius. 2.1 Celsius. Altimeter 3029.", mode="eval") == (
        "temperature 12 celsius. dew point 1 celsius. altimeter 3029."
    )
    assert pp.run_postprocess("Temperature 2.1 Celsius.", mode="eval") == "temperature 2.1 celsius."


def test_location_context_runway_validator():
    ctx = PostProcessContext(mode="display", active_runways=("14", "32"))
    assert pp.run_postprocess("Going to runway 414.", context=ctx) == "Going to Runway 14."
    assert pp.run_postprocess("Turning right base 325.", context=ctx) == "Turning right base 32."

    kpao = PostProcessContext(mode="display", active_runways=("13", "31"))
    assert pp.run_postprocess("Right base 10331.", context=kpao) == "Right base 31."

    # Ambiguous or empty runways must stay untouched.
    ambiguous = PostProcessContext(mode="display", active_runways=("14", "32"))
    assert pp.run_postprocess("Runway 1432.", context=ambiguous) == "Runway 1432."
    no_ctx = PostProcessContext(mode="display")
    assert pp.run_postprocess("Going to runway 414.", context=no_ctx) == "Going to Runway 414."


def test_location_context_airport_name_repair():
    ctx = PostProcessContext(
        mode="display",
        active_airport="San Martin",
        nearby_airports=("San Martin", "Reid-Hillview", "Palo Alto"),
    )
    assert pp.run_postprocess("San martine traffic, downwind.", context=ctx) == (
        "San Martin traffic, downwind."
    )
    assert pp.run_postprocess("Saint martin airport weather.", context=ctx) == (
        "San Martin Airport weather."
    )
    # Unrelated airports or generic phrases must NOT be clobbered.
    assert pp.run_postprocess("San Carlos tower, inbound.", context=ctx) == (
        "San carlos tower, inbound."
    )
    assert pp.run_postprocess("RV traffic 6539 hotel.", context=ctx) == (
        "RV traffic 6539H."
    )
    assert pp.run_postprocess("Contact tower.", context=ctx) == "Contact tower."


def test_display_format_altimeter_altitude_frequency_and_casing():
    ctx = PostProcessContext(
        mode="display",
        active_airport="San Martin",
        callsign="N532SL",
    )
    out = pp.run_postprocess(
        "san martin airport. automated weather observation 1850 zulu weather. "
        "sky condition clear below 12000 feet. temperature 12 celsius. 2.1 celsius. "
        "altimeter 3029 inches of mercury.",
        context=ctx,
    )
    assert out == (
        "San Martin Airport. Automated weather observation 1850 Zulu weather. "
        "Sky condition clear below 12,000 feet. Temperature 12 Celsius. Dew point 1 Celsius. "
        "Altimeter 30.29 inches of mercury."
    )

    out2 = pp.run_postprocess(
        "cessna 123ab, climb and maintain 3500, squawk 1200, contact tower 13362, atis on 1227.",
        context=ctx,
    )
    assert out2 == (
        "Cessna 123AB, climb and maintain 3,500, squawk 1200, "
        "contact tower 133.62, ATIS on 122.7."
    )

    # Ordinals and unit suffixes must NOT be uppercased as tail numbers.
    out3 = pp.run_postprocess("1st time 12kt 10ft n532sl runway 9l.", context=ctx)
    assert out3 == "1st time 12kt 10ft N532SL Runway 9L."


def test_adsb_callsign_faa_parser_and_nato_similarity():
    from atcaption.postprocess.plugins.adsb_callsign import nato_similarity, parse_faa_n_tail

    assert parse_faa_n_tail("N532SL") == ("N532SL", "532", "SL", "2", "32")
    assert parse_faa_n_tail("N6539H") == ("N6539H", "6539", "H", "39", None)
    assert parse_faa_n_tail("N12345") == ("N12345", "12345", "", "345", None)
    for invalid in ("N5761696", "N032SL", "N123IO", "SWA123", "N12345A"):
        assert parse_faa_n_tail(invalid) is None

    assert nato_similarity("leva", "lima") >= 0.70
    assert nato_similarity("max", "mike") >= 0.70
    assert nato_similarity("sarah", "sierra") >= 0.70
    for stopword, target in (("left", "lima"), ("downwind", "delta"), ("turning", "tango")):
        assert nato_similarity(stopword, target) == 0.0


def test_adsb_callsign_cleanup_rules_and_guards():
    # R1: canonicalize NATO spelling only when active tail matches.
    kpao_ctx = PostProcessContext(mode="display", nearby_callsigns=("N172AL", "N912VM", "N530SZ"))
    no_compact = pp.default_pipeline(disabled=("callsign_taxiway_compact",))
    assert pp.run_postprocess("Cessna 172 Alfa Lima.", context=kpao_ctx, pipeline=no_compact) == "Cessna 172 Alpha Lima."
    assert pp.run_postprocess("Cessna 172 Alfa Lima.", mode="display", pipeline=no_compact) == "Cessna 172 Alfa Lima."
    assert pp.run_postprocess("Cessna 172 Alfa Lima.", context=kpao_ctx) == "Cessna 172AL."

    # R2a & R2b: garbled trailing NATO word + homophone; ATC stopword veto blocks "left".
    e16_ctx = PostProcessContext(mode="display", nearby_callsigns=("N532SL", "N6539H", "N3151E"))
    assert pp.run_postprocess(
        "experimental 532 Sierra leva", context=e16_ctx
    ) == "Experimental 532SL"
    assert pp.run_postprocess(
        "Midfield, right downwind runway 31 to Victor max.", context=kpao_ctx
    ) == "Midfield, right downwind Runway 31 2VM."
    assert pp.run_postprocess(
        "532 Sierra left downwind.", context=e16_ctx, pipeline=no_compact
    ) == "532 Sierra left downwind."
    assert pp.run_postprocess(
        "532 Sierra left downwind.", context=e16_ctx
    ) == "532S left downwind."

    # R3: garbled digit token inside active tail.
    assert pp.run_postprocess(
        "New traffic 653 ine Hotel left base 14.", context=e16_ctx
    ) == "New traffic 6539H left base 14."
    assert pp.run_postprocess(
        "Cessna 315 line Echo.", context=e16_ctx
    ) == "Cessna 3151E."

    # R4a & R4b: FAA >5-char length cap + ATIS/unknown guards.
    assert pp.run_postprocess("696539 Hotel.", context=e16_ctx) == "6539H."
    assert pp.run_postprocess("7530, Sierra Zulu.", context=kpao_ctx) == "530SZ."
    all_digit_ctx = PostProcessContext(mode="display", nearby_callsigns=("N12345",))
    assert pp.run_postprocess("November 1234529.", context=all_digit_ctx) == "N12345 29."
    assert pp.run_postprocess(
        "with information November 1234529.", context=all_digit_ctx
    ) == "With information November 1234529."
    assert pp.run_postprocess("November 5761696.", context=e16_ctx) == "November 5761696."

    # R5: anchored 1-digit near-miss, 1-letter cue requirement, and tie-break no-op.
    assert pp.run_postprocess("032 Sierra Lima.", context=e16_ctx) == "532SL."
    assert pp.run_postprocess("Cessna 2151 Echo.", context=e16_ctx) == "Cessna 3151E."
    assert pp.run_postprocess("2151 Echo.", context=e16_ctx) == "2151E."
    tied_ctx = PostProcessContext(mode="display", nearby_callsigns=("N3151E", "N4151E"))
    assert pp.run_postprocess("Cessna 2151 Echo.", context=tied_ctx) == "Cessna 2151E."

    # Ownship callsign works without nearby_callsigns; mode="eval" skips display plugin.
    ownship_ctx = PostProcessContext(mode="display", callsign="N532SL")
    assert pp.run_postprocess("532 Sierra leva.", context=ownship_ctx) == "532SL."
    eval_ctx = PostProcessContext(mode="eval", nearby_callsigns=("N532SL",))
    assert pp.run_postprocess("532 Sierra leva.", context=eval_ctx) == "532 sierra leva."


def test_tier1_phrase_cleanup_and_callsign_extra_rules():
    # Preposition & pattern-entry rules (AtcPhraseCleanupPlugin)
    e16_ctx = PostProcessContext(
        mode="display",
        active_runways=("14", "32"),
        nearby_callsigns=("N532SL", "N384ME"),
    )
    assert pp.run_postprocess(
        "downwind 4 runway 14.", context=e16_ctx
    ) == "Downwind for Runway 14."
    assert pp.run_postprocess(
        "entering 324 high speed test.", context=e16_ctx
    ) == "Entering 32 for high speed test."
    assert pp.run_postprocess(
        "maneuvering to enter 245, for left traffic.", context=e16_ctx
    ) == "Maneuvering to enter the 45, for left traffic."
    assert pp.run_postprocess(
        "cleared 2 land, over 2 ground.", context=e16_ctx
    ) == "Cleared to land, over to ground."
    assert pp.run_postprocess(
        "test 2 alpha lima traffic.", context=e16_ctx
    ) == "Cessna 2AL traffic."

    # R3_lead & R6_cessna7 (AdsbCallsignCleanupPlugin)
    assert pp.run_postprocess(
        "cleared to fly 32, Sierra Lima.", context=e16_ctx
    ) == "Cleared to 532SL."
    assert pp.run_postprocess(
        "74 Mike Echo Runway 31 cleared to land.", context=e16_ctx
    ) == "Cessna 4ME Runway 31 cleared to land."
    # If an active tail literally starts with 74, R6_cessna7 must NOT strip the 7.
    active_74_ctx = PostProcessContext(mode="display", nearby_callsigns=("N74ME", "N384ME"))
    assert pp.run_postprocess(
        "74 Mike Echo Runway 31 cleared to land.", context=active_74_ctx
    ) == "74ME Runway 31 cleared to land."

    # extract_high_confidence_n_tails ignores ATIS "information November" & short abbrevs.
    tails = pp.extract_high_confidence_n_tails(
        "San Martin traffic Cessna 6539 Hotel, with information November 1234, "
        "Cessna 22 Papa, experimental 532 Sierra Lima."
    )
    assert tails == ("N6539H", "N532SL")


def test_frequency_validator_plugin():
    kpao_ctx = PostProcessContext(
        mode="display",
        active_frequencies=("118.6", "125.0", "120.6", "118.275"),
    )
    assert pp.run_postprocess("contact tower 18.6.", context=kpao_ctx) == "Contact tower 118.6."
    assert pp.run_postprocess("contact tower eighteen six.", context=kpao_ctx) == "Contact tower 118.6."
    assert pp.run_postprocess("contact tower 186.", context=kpao_ctx) == "Contact tower 118.6."
    assert pp.run_postprocess("contact tower 118.5.", context=kpao_ctx) == "Contact tower 118.6."
    # Preserves intermediate connector words ("on"/"is").
    assert pp.run_postprocess("atis on 118.270.", context=kpao_ctx) == "ATIS on 118.275."

    # Negative guards: callsigns, non-frequency digits, ambiguous ties, empty context.
    assert pp.run_postprocess("contact tower 20 Lima.", context=kpao_ctx) == "Contact tower 20L."
    assert pp.run_postprocess("tower 14452.", context=kpao_ctx) == "Tower 14452."
    tied_ctx = PostProcessContext(mode="display", active_frequencies=("118.4", "118.6"))
    assert pp.run_postprocess("contact tower 118.5.", context=tied_ctx) == "Contact tower 118.5."
    assert pp.run_postprocess("contact tower 18.6.", mode="display") == "Contact tower 18.6."


def test_callsign_and_taxiway_compaction_and_guards():
    # Callsign compaction
    assert pp.run_postprocess("November 6539 Hotel, right downwind.", mode="display") == "N6539H, right downwind."
    assert pp.run_postprocess("Cessna 6539 Hotel left base 14.", mode="display") == "Cessna 6539H left base 14."
    assert pp.run_postprocess("Experimental 532 Sierra Lima.", mode="display") == "Experimental 532SL."
    assert pp.run_postprocess("Cessna 2 Alpha Lima.", mode="display") == "Cessna 2AL."
    assert pp.run_postprocess("November 86 Whiskey Tango squawk 0430.", mode="display") == "N86WT squawk 0430."
    assert pp.run_postprocess("4 Hotel Papa.", mode="display") == "4HP."
    assert pp.run_postprocess("November 61696.", mode="display") == "N61696."

    # Taxiway compaction
    assert pp.run_postprocess("25 left taxi via Charlie cross 33.", mode="display") == "25 left taxi via C cross 33."
    assert pp.run_postprocess("Hold short of Runway 25 left on Bravo.", mode="display") == "Hold short of Runway 25 left on B."
    assert pp.run_postprocess("Hold short Yankee 1 contact tower.", mode="display") == "Hold short Y1 contact tower."
    assert pp.run_postprocess("Zulu Yankee 2, Juliett, 2 Alpha Lima.", mode="display") == "Z Y2, J, 2AL."
    assert pp.run_postprocess("Taxi via Alpha, Bravo and Charlie.", mode="display") == "Taxi via A, B and C."
    assert pp.run_postprocess("Exit on taxiway Delta 2.", mode="display") == "Exit on taxiway D2."

    # Negative guards
    assert pp.run_postprocess("Automated weather 1850 Zulu weather.", mode="display") == "Automated weather 1850 Zulu weather."
    assert pp.run_postprocess("Inbound with information Sierra.", mode="display") == "Inbound with information Sierra."
    assert pp.run_postprocess("Delta 25 heavy contact tower.", mode="display") == "Delta 25 heavy contact tower."
    assert pp.run_postprocess("Turn left on a downwind for 14.", mode="display") == "Turn left on a downwind for 14."
    assert pp.run_postprocess("1st time 12kt 10ft.", mode="display") == "1st time 12kt 10ft."
    assert pp.run_postprocess("Cessna 6539 Hotel via Charlie.", mode="eval") == "cessna 6539 hotel via charlie."

    # Idempotency across compacted callsigns & taxiways
    for s in (
        "N6539H, Cessna 6539H, experimental 532SL, Cessna 2AL, 4HP.",
        "Hold short of Runway 25 left on B, taxi via A, B and C.",
        "Taxi to parking Z Y2, J, 2AL, hold short Y1.",
    ):
        assert pp.run_postprocess(s, mode="display") == s

    # expand_compact_display inverse helper for WER scoring
    assert pp.expand_compact_display("N86WT squawk 0430.") == "November 86 Whiskey Tango squawk 0430."
    assert pp.expand_compact_display("Milwaukee Skyhawk 23MZ, 4HP.") == "Milwaukee Skyhawk 23 Mike Zulu, 4 Hotel Papa."
    assert pp.expand_compact_display("Hold short of Runway 14L on B, taxi via C.") == (
        "Hold short of Runway 14L on Bravo, taxi via Charlie."
    )
    assert pp.expand_compact_display("Taxi Z Y2, J, 2AL.") == "Taxi Zulu Yankee 2, Juliett, 2 Alpha Lima."


def test_p413_airline_flight_repair_and_guards():
    ctx = PostProcessContext(
        mode="display",
        nearby_callsigns=("SWA1423", "SWA1226", "UAL512", "DAL1253", "SKW4401"),
    )
    assert pp.run_postprocess("Southwest 1428, climb and maintain 5000.", context=ctx) == (
        "Southwest 1423, climb and maintain 5,000."
    )
    assert pp.run_postprocess("Southwest 14 23 turn left heading 270.", context=ctx) == (
        "Southwest 1423 turn left heading 270."
    )
    assert pp.run_postprocess("United 5120 contact departure.", context=ctx) == (
        "United 512 contact departure."
    )
    # FrequencyFormatPlugin must not corrupt airline flight numbers preceded by "Tower"
    assert pp.run_postprocess("Tower southwest 1226 with you, 30.", context=ctx) == (
        "Tower Southwest 1226 with you, 30."
    )
    # Decimal-split flight numbers recover against live ADS-B while valid VHF frequencies stay safe
    assert pp.run_postprocess("Have a great day southwest 12.6.", context=ctx) == (
        "Have a great day Southwest 1226."
    )
    assert pp.run_postprocess("Contact Delta 125.35.", context=ctx) == "Contact Delta 125.35."
    # 5-digit VHF frequencies must still format even if preceded by an airline/NATO word like "Delta"
    assert pp.run_postprocess("Contact Delta 12535 9WC.", context=ctx) == "Contact Delta 125.35 9WC."
    # Cross-airline safety: SWA1423 never mutates United
    assert pp.run_postprocess("United 1428 contact tower.", context=ctx) == (
        "United 1428 contact tower."
    )
    # Ambiguous candidates: leave untouched
    amb_ctx = PostProcessContext(
        mode="display",
        nearby_callsigns=("SWA1423", "SWA1425"),
    )
    assert pp.run_postprocess("Southwest 1428 contact tower.", context=amb_ctx) == (
        "Southwest 1428 contact tower."
    )


def test_p413_guarded_two_digit_runway_repair():
    ctx = PostProcessContext(
        mode="display",
        active_airport="San Martin",
        nearby_airports=("San Martin", "Frazier Lake"),
        active_runways=("14", "32"),
    )
    assert pp.run_postprocess("San Martin traffic, runway 13 full stop.", context=ctx) == (
        "San Martin traffic, Runway 14 full stop."
    )
    # Runs after AirportNameRepairPlugin (order 55 -> 56) so repaired airport names unlock repair
    assert pp.run_postprocess("San Martine traffic, runway 13 full stop.", context=ctx) == (
        "San Martin traffic, Runway 14 full stop."
    )
    # Negative guards: shared CTAF without airport name, neighboring airport present, or ambiguous tie
    assert pp.run_postprocess("Runway 13 full stop.", context=ctx) == "Runway 13 full stop."
    assert pp.run_postprocess("Frazier Lake traffic, runway 23.", context=ctx) == (
        "Frazier Lake traffic, Runway 23."
    )
    # 12 is edit distance 1 from BOTH 14? Wait: 12 vs 14 (1) and 12 vs 32 (1)!
    assert pp.run_postprocess("San Martin traffic, runway 12.", context=ctx) == (
        "San Martin traffic, Runway 12."
    )


def test_p413_prefix_guarded_two_digit_abbreviated_tail():
    ctx = PostProcessContext(mode="display", nearby_callsigns=("N532SL", "N86P"))
    assert pp.run_postprocess("Cessna 22 Sierra Lima, cleared to land.", context=ctx) == (
        "Cessna 32SL, cleared to land."
    )
    # 2-digit + 1-letter tails must NOT mutate (KLGB regression guard: N96P vs N86P)
    assert pp.run_postprocess("Cessna 96 Papa, extend downwind.", context=ctx) == (
        "Cessna 96P, extend downwind."
    )
    # Without a strong prefix cue, 2-digit abbreviated tail is untouched
    assert pp.run_postprocess("22 Sierra Lima, cleared to land.", context=ctx) == (
        "22SL, cleared to land."
    )
    # Ambiguous two-digit candidates leave untouched
    amb_ctx = PostProcessContext(mode="display", nearby_callsigns=("N532SL", "N542SL"))
    assert pp.run_postprocess("Cessna 22 Sierra Lima, cleared to land.", context=amb_ctx) == (
        "Cessna 22SL, cleared to land."
    )


def test_p413_atc_physics_grammar_headings_squawks_and_altimeters():
    # Heading zero-padding
    assert pp.run_postprocess("Turn left heading 60.", mode="display") == "Turn left heading 060."
    assert pp.run_postprocess("Fly heading 05.", mode="display") == "Fly heading 005."
    assert pp.run_postprocess("Heading 270 assigned.", mode="display") == "Heading 270 assigned."

    # Mode-A octal squawks
    assert pp.run_postprocess("Squawk 430 and ident.", mode="display") == "Squawk 0430 and ident."
    assert pp.run_postprocess("Squawk 12009.", mode="display") == "Squawk 1200."
    assert pp.run_postprocess("Squawk 81200.", mode="display") == "Squawk 1200."
    assert pp.run_postprocess("Squawk 12000.", mode="display") == "Squawk 1200."
    # Impossible non-octal 4-digit squawk must never be guessed
    assert pp.run_postprocess("Squawk 5182.", mode="display") == "Squawk 5182."

    # Clipped 5-digit altimeters
    assert pp.run_postprocess("Altimeter 30299.", mode="display") == "Altimeter 30.29."
    assert pp.run_postprocess("Altimeter 33029.", mode="display") == "Altimeter 30.29."
    assert pp.run_postprocess("Altimeter 12992.", mode="display") == "Altimeter 29.92."


def test_p414_sierra_zero_confusion_and_guards():
    ctx = PostProcessContext(mode="display", nearby_callsigns=("N5200Z",))
    assert pp.run_postprocess("Sierra Sierra Zulu runway 31 clear to land.", context=ctx) == (
        "00Z Runway 31 cleared to land."
    )
    assert pp.run_postprocess("0 Sierra Zulu runway 31 clear to land.", context=ctx) == (
        "00Z Runway 31 cleared to land."
    )
    assert pp.run_postprocess("Sierra 0 Zulu holding short.", context=ctx) == (
        "00Z holding short."
    )
    assert pp.run_postprocess("520 Sierra Zulu inbound.", context=ctx) == "5200Z inbound."

    # Guard: never corrupt genuine <digits>SZ tail when N530SZ is active
    ctx_sz = PostProcessContext(mode="display", nearby_callsigns=("N5200Z", "N530SZ"))
    assert pp.run_postprocess("530 Sierra Zulu inbound.", context=ctx_sz) == "530SZ inbound."

    # Guard: no active 00Z tail, ambiguous 00Z tails, or ATIS cue -> leave unchanged
    assert (
        pp.run_postprocess(
            "Sierra Sierra Zulu runway 31.",
            context=PostProcessContext(mode="display", nearby_callsigns=("N172EL",)),
        )
        == "Sierra Sierra Zulu Runway 31."
    )
    assert (
        pp.run_postprocess(
            "Sierra Sierra Zulu runway 31.",
            context=PostProcessContext(mode="display", nearby_callsigns=("N5200Z", "N700Z")),
        )
        == "Sierra Sierra Zulu Runway 31."
    )
    assert pp.run_postprocess("With information Sierra Zulu inbound.", context=ctx) == (
        "With information Sierra Zulu inbound."
    )


def test_p414_taxiway_validator_and_guards():
    ctx_kpao = PostProcessContext(
        mode="display",
        active_airport="Palo Alto",
        nearby_airports=("Palo Alto", "San Carlos"),
        active_taxiways=(
            "B", "C", "E", "F", "G", "H", "J", "K", "L", "M", "N",
            "P", "Q", "R", "S", "T", "U", "V", "W", "Y", "Y1", "Y2", "Z",
        ),
    )
    assert pp.run_postprocess("Zulu X-ray 2 monitor ground.", context=ctx_kpao) == (
        "Z Y2 monitor ground."
    )
    assert pp.run_postprocess("Juliett 2 Juliett over to ground.", context=ctx_kpao) == (
        "Y2 J over to ground."
    )
    assert pp.run_postprocess("Hold short Yankee 1.", context=ctx_kpao) == "Hold short Y1."
    # Airport-scope guard: other airport named -> do not snap using KPAO taxiways
    assert pp.run_postprocess("San Carlos taxi via X-ray 2.", context=ctx_kpao) == (
        "San Carlos taxi via X2."
    )
    # Tail numbers and non-taxiway cues untouched
    assert pp.run_postprocess("November 2 X-ray monitor ground.", context=ctx_kpao) == (
        "N2X monitor ground."
    )

    # Airline callsign "Delta 30" untouched while explicit taxiway "turn left Delta 4" valid
    ctx_klgb = PostProcessContext(
        mode="display",
        active_airport="Long Beach",
        active_taxiways=("A", "B", "C", "C1", "C2", "D", "D1", "D2", "D3", "D4", "D5", "E", "J", "K", "L"),
    )
    assert pp.run_postprocess("Traffic Delta 30 on final.", context=ctx_klgb) == (
        "Traffic Delta 30 on final."
    )
    assert pp.run_postprocess("Turn left on Delta 4 contact ground.", context=ctx_klgb) == (
        "Turn left on D4 contact ground."
    )
    # Ambiguous digit with multiple phonetic neighbors untouched
    assert pp.run_postprocess("Taxi via Quebec 2.", context=ctx_klgb) == "Taxi via Q2."
    # Without active_taxiways, X-ray 2 is not rewritten
    assert pp.run_postprocess(
        "Zulu X-ray 2 monitor ground.", context=PostProcessContext(mode="display")
    ) == "Z X2 monitor ground."


def test_p414_nbest_reranker_and_daemon_wiring():
    from atcaption_daemon.pipeline.output import process_final
    from atcaption_daemon.stt.server_backend import _parse_response

    ctx = PostProcessContext(
        mode="display",
        active_airport="Palo Alto",
        active_runways=("13", "31"),
        active_frequencies=("118.6", "125.0"),
        active_taxiways=("Y", "Y1", "Y2", "Z"),
        nearby_callsigns=("N5200Z", "SWA1226"),
    )
    res1 = pp.rerank_candidates(
        [
            ("Palo Alto runway 25 taxi via Bravo 3", -0.1),
            ("Palo Alto runway 31 taxi via Yankee 2", -0.3),
        ],
        ctx,
    )
    assert res1.best_index == 1
    assert res1.best_text == "Palo Alto Runway 31 taxi via Y2"

    res2 = pp.rerank_candidates(
        [
            ("Tower southwest 1280 contact 118.5", -0.1),
            ("Tower Southwest 1226 contact 118.6", -0.2),
        ],
        ctx,
    )
    assert res2.best_index == 1
    assert res2.best_text == "Tower Southwest 1226 contact 118.6"

    # Penalize non-octal squawk vs valid octal squawk
    res_sq = pp.rerank_candidates(
        [("Squawk 5182", -0.1), ("Squawk 5142", -0.2)],
        PostProcessContext(mode="display"),
    )
    assert res_sq.best_index == 1

    # Equal domain scores break ties in favor of lowest original index
    res_tie = pp.rerank_candidates(
        [("Roger wilco", -0.5), ("Wilco roger", -0.5)],
        ctx,
    )
    assert res_tie.best_index == 0

    parsed = _parse_response(
        {
            "text": "runway 21",
            "candidates": [
                {"text": "runway 21", "score": -0.1},
                {"text": "runway 31", "score": -0.2},
            ],
        },
        latency_sec=0.05,
    )
    assert parsed.candidates == (("runway 21", -0.1), ("runway 31", -0.2))
    assert _parse_response({"text": "hello"}, latency_sec=0.01).candidates == ()

    final = process_final("runway 21", context=ctx, candidates=parsed.candidates)
    assert final.text == "Runway 31"
    assert final.raw == "runway 31"
