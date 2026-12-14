"""Claude throughput selection is independent of configured price rows."""

import pytest
from gptme_usage.harness_models import HarnessQuotaConfig, estimate_tokens_from_duration


@pytest.mark.parametrize(
    "model",
    ["opus-5-5", "claude-opus-5-5", "claude-opus-5.5", "claude-opus-5-5-20261001"],
)
@pytest.mark.parametrize("family_tps", [False, True])
@pytest.mark.parametrize("version_price", [False, True])
def test_version_tps_does_not_depend_on_version_price(
    model: str, family_tps: bool, version_price: bool
) -> None:
    cfg = HarnessQuotaConfig(
        price_table={("claude-code", "opus"): (5.0, 25.0)},
        tps_table={("claude-code", "opus-5-5"): 200.0},
    )
    if family_tps:
        cfg.tps_table[("claude-code", "opus")] = 100.0
    if version_price:
        cfg.price_table[("claude-code", "opus-5-5")] = (5.0, 25.0)
    assert estimate_tokens_from_duration("claude-code", model, 10, config=cfg) == 2000


@pytest.mark.parametrize("model", ["opus-5-5", "claude-opus-5-5", "opus"])
def test_family_tps_remains_the_fallback(model: str) -> None:
    cfg = HarnessQuotaConfig(tps_table={("claude-code", "opus"): 100.0})
    assert estimate_tokens_from_duration("claude-code", model, 10, config=cfg) == 1000


def test_zero_version_tps_does_not_fall_back_to_family() -> None:
    cfg = HarnessQuotaConfig(
        tps_table={("claude-code", "opus-5-5"): 0.0, ("claude-code", "opus"): 100.0}
    )
    assert (
        estimate_tokens_from_duration("claude-code", "claude-opus-5-5", 10, config=cfg)
        == 0
    )
