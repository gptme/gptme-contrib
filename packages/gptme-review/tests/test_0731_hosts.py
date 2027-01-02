"""A 0731 review that has to skip one host must have another to go to."""

from gptme_review import core

MODEL = "deepseek/deepseek-v4-flash-0731"


def test_skipping_wafer_leaves_deepinfra():
    block, _ = core.build_provider_routing(MODEL, structured=True, ignore=["Wafer"])
    assert block is not None
    assert block["only"] == ["wafer", "deepinfra/fp8"]
    assert block["ignore"] == ["Wafer"]
    assert block["allow_fallbacks"] is False


def test_openrouters_name_for_deepinfra_counts_as_the_pinned_host():
    """OpenRouter blames "DeepInfra"; the list holds "deepinfra/fp8"."""
    assert not core._pin_blocks_reroute(MODEL, "DeepInfra", [])
    assert core._pin_blocks_reroute(MODEL, "DeepInfra", ["Wafer"])
