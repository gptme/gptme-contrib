"""Standard short-context list prices per million tokens, including write TTL."""

import pytest
from gptme_usage.harness_models import HarnessQuotaConfig, estimate_session_cost


@pytest.mark.parametrize(
    "harness,model,base,read,write",
    [
        ("gptme", "gpt-6.1-sol", 2, 0.1, 2.5),
        ("gptme", "gpt-6.2-sol", 2, 0.1, 2.5),
        ("codex", "gpt-6.1-sol", 2, 0.1, 2.5),
        ("codex", "gpt-6.2-sol", 2, 0.1, 2.5),
        ("claude-code", "opus-5-5", 4, 0.2, 5),
        ("claude-code", "sonnet-5-5", 2, 0.1, 2.5),
        ("claude-code", "opus-5-6", 4, 0.2, 5),
        ("claude-code", "sonnet-5-6", 2, 0.1, 2.5),
    ],
)
def test_standard_rates(
    harness: str, model: str, base: float, read: float, write: float
) -> None:
    key = (harness, model)
    cfg = HarnessQuotaConfig(price_table={key: (base, 5 * base)})
    assert (
        estimate_session_cost(harness, model, config=cfg, cache_read_tokens=1_000_000)
        == read
    )
    assert (
        estimate_session_cost(
            harness, model, config=cfg, cache_creation_tokens=1_000_000
        )
        == write
    )
    cfg.cache_read_price_table[key] = 0.0
    assert (
        estimate_session_cost(harness, model, config=cfg, cache_read_tokens=1_000_000)
        == 0
    )
    assert (
        estimate_session_cost(
            harness, model, config=HarnessQuotaConfig(), cache_read_tokens=1_000_000
        )
        is None
    )


@pytest.mark.parametrize("release", ["5-5", "5-6"])
@pytest.mark.parametrize("model,base", [("opus", 4), ("sonnet", 2)])
def test_family_fallback_preserves_version_and_write_split(
    model: str, base: float, release: str
) -> None:
    key = ("claude-code", model)
    cfg = HarnessQuotaConfig(price_table={key: (base, 5 * base)})
    version = f"claude-{model}-{release}"
    assert (
        estimate_session_cost(
            "claude-code", version, config=cfg, cache_read_tokens=1_000_000
        )
        == base * 0.05
    )
    assert estimate_session_cost(
        "claude-code",
        version,
        config=cfg,
        cache_creation_tokens=1_000_000,
        cache_creation_1h_tokens=250_000,
    ) == base * (0.75 * 1.25 + 0.25 * 2)
    cfg.cache_read_price_table[key] = 0.0
    assert (
        estimate_session_cost(
            "claude-code", version, config=cfg, cache_read_tokens=1_000_000
        )
        == 0
    )
