"""GPT-5.6 and GPT-6 routes retain the subscription/cache cost heuristics."""

import pytest
from gptme_usage.harness_models import (
    HarnessQuotaConfig,
    estimate_session_cost,
    estimate_tokens_from_duration,
)

pytestmark = pytest.mark.parametrize(
    ("harness", "model"),
    [
        (harness, model)
        for harness in ("codex", "gptme")
        for model in ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna")
    ]
    + [
        ("codex", "gpt-6-astra"),
        ("codex", "gpt-6.1-sol"),
        ("codex", "gpt-6.2-sol"),
        ("gptme", "gpt-6.1-sol"),
        ("gptme", "gpt-6.2-sol"),
    ],
)


@pytest.fixture()
def config(harness: str, model: str) -> HarnessQuotaConfig:
    # Deliberately synthetic prices and throughput: test the cost contract,
    # independent of any agent's config or current vendor rates.
    return HarnessQuotaConfig(
        price_table={(harness, model): (4.0, 20.0)},
        tps_table={(harness, model): 1000.0},
        model_routes={model: f"openai-subscription/{model}"},
    )


def _cached_price(model: str) -> float:
    return 0.20 if model in {"gpt-6.1-sol", "gpt-6.2-sol"} else 2.0


def test_total_only_uses_subscription_heuristic(
    harness: str, model: str, config: HarnessQuotaConfig
) -> None:
    assert estimate_session_cost(
        harness, model, token_count=1_000_000, config=config
    ) == pytest.approx(_cached_price(model))


def test_duration_tokens_use_subscription_heuristic(
    harness: str, model: str, config: HarnessQuotaConfig
) -> None:
    tokens = estimate_tokens_from_duration(harness, model, 60, config=config)
    assert tokens == 60_000
    assert estimate_session_cost(
        harness, model, token_count=tokens, config=config
    ) == pytest.approx(0.06 * _cached_price(model))


def test_observed_breakdown_discounts_only_cache_reads(
    harness: str, model: str, config: HarnessQuotaConfig
) -> None:
    # $4 input + $20 output + model-specific cache writes and reads.
    # An inconsistent total must not override the observed breakdown.
    # codex input_tokens already include the 1M cache reads, so its uncached
    # input is 0 and the full-price $4 must not be charged again.
    write = 5.0 if model in {"gpt-6.1-sol", "gpt-6.2-sol"} else 4.0
    expected = (20.0 if harness == "codex" else 24.0) + write + _cached_price(model)
    assert estimate_session_cost(
        harness,
        model,
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_creation_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        token_count=99_000_000,
        config=config,
    ) == pytest.approx(expected)


def test_provider_route_uses_same_cost(
    harness: str, model: str, config: HarnessQuotaConfig
) -> None:
    routed_model = f"openai-subscription/{model}" if harness == "gptme" else model
    assert estimate_session_cost(
        harness, routed_model, cache_read_tokens=1_000_000, config=config
    ) == pytest.approx(_cached_price(model))
