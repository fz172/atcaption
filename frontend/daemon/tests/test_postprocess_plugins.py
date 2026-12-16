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
        "airport_name_repair",
        "altimeter_format",
        "altitude_format",
        "frequency_format",
        "display_case",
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
        "I think I've done this one time before, one more time, the last one.",
    ]
    ctx = PostProcessContext(
        mode="display",
        active_airport="San Martin",
        nearby_airports=("San Martin", "Reid-Hillview"),
        active_runways=("14", "32"),
        callsign="N532SL",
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
        "RV traffic 6539 Hotel."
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
