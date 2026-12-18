"""Tests for HarnessQuotaConfig, load_quota_config, and merge_with_module_defaults."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from gptme_usage.config import merge_with_module_defaults
from gptme_usage.harness_models import (
    CC_ALIAS_PINS,
    CC_MODEL_IDS,
    CC_MODEL_VERSIONS,
    CLAUDE_AGENT_SDK_CREDIT_CHANGE_PAUSED,
    DEFAULT_OUTPUT_TOKEN_SHARE,
    FLOATING_CC_ALIASES,
    GPTME_MODEL_ROUTES,
    GPTME_QUOTA_SOURCE,
    HARNESS_PRICE_USD_PER_1M,
    TOKENS_PER_SECOND,
    HarnessQuotaConfig,
    blended_token_price,
    cc_dispatch_model_id,
    estimate_session_cost,
    estimate_tokens_from_duration,
    gptme_openrouter_context,
    is_floating_cc_alias,
    is_post_agent_sdk_credit_change,
    load_quota_config,
    local_models,
    openrouter_models,
    pricing_key_for_model,
    quota_pool_label,
    resolve_cc_version,
    resolve_copilot_version,
    resolve_gptme_model,
)

TOML_FIXTURE = """\
claude_plan_tier = "max-5x"

[prices.claude-code]
opus   = [5.0, 25.0]
sonnet = [3.0, 15.0]

[prices.gptme]
"deepseek-v4-pro" = [1.74, 3.48]

[tps.claude-code]
opus   = 10000
sonnet = 8000

[quota_sources]
"gpt-5.4" = "chatgpt"
"deepseek-v4-pro" = "openrouter"

[model_routes]
"deepseek-v4-pro" = "openrouter/deepseek/deepseek-v4-pro@deepseek"

[openrouter_key_contexts]
default = "autonomous"
"deepseek-v4-pro" = "autonomous_deepseek"
"""


@pytest.fixture()
def toml_path(tmp_path: Path) -> Path:
    p = tmp_path / "harness-quota.toml"
    p.write_text(TOML_FIXTURE, encoding="utf-8")
    return p


def test_load_quota_config_basic(toml_path: Path) -> None:
    cfg = load_quota_config(toml_path)
    assert isinstance(cfg, HarnessQuotaConfig)
    assert cfg.claude_plan_tier == "max-5x"
    assert cfg.price_table[("claude-code", "opus")] == (5.0, 25.0)
    assert cfg.price_table[("gptme", "deepseek-v4-pro")] == (1.74, 3.48)
    assert cfg.tps_table[("claude-code", "opus")] == 10000.0
    assert cfg.quota_sources["gpt-5.4"] == "chatgpt"
    assert (
        cfg.model_routes["deepseek-v4-pro"]
        == "openrouter/deepseek/deepseek-v4-pro@deepseek"
    )
    assert cfg.openrouter_key_contexts["default"] == "autonomous"
    assert cfg.openrouter_key_contexts["deepseek-v4-pro"] == "autonomous_deepseek"


def test_load_quota_config_missing_file(tmp_path: Path) -> None:
    cfg = load_quota_config(tmp_path / "nonexistent.toml")
    assert isinstance(cfg, HarnessQuotaConfig)
    assert cfg.price_table == {}
    assert cfg.tps_table == {}


def test_load_quota_config_empty_file(tmp_path: Path) -> None:
    p = tmp_path / "harness-quota.toml"
    p.write_text("", encoding="utf-8")
    cfg = load_quota_config(p)
    assert isinstance(cfg, HarnessQuotaConfig)
    assert cfg.price_table == {}
    assert cfg.claude_plan_tier is None  # unconfigured = unknown, not a Bob default


def test_estimate_session_cost_with_config(toml_path: Path) -> None:
    cfg = load_quota_config(toml_path)
    # opus: input=$5/1M, output=$25/1M — cache_read = 0.1x input = $0.5/1M
    # 1M cache reads * $0.5/1M = $0.50
    cost = estimate_session_cost(
        "claude-code",
        "opus",
        cache_read_tokens=1_000_000,
        config=cfg,
    )
    assert cost is not None
    assert abs(cost - 0.5) < 0.001, f"expected ~0.5, got {cost}"


def test_module_ships_no_agent_data() -> None:
    """The shared module must ship EMPTY tables — no agent's data baked in.

    Per-agent data lives in harness-quota.toml; the package carries none.
    """
    assert HARNESS_PRICE_USD_PER_1M == {}
    assert TOKENS_PER_SECOND == {}
    assert GPTME_QUOTA_SOURCE == {}
    assert GPTME_MODEL_ROUTES == {}


def test_estimate_session_cost_without_config_returns_none() -> None:
    """With no config and an empty module table, there is no price -> None."""
    cost = estimate_session_cost(
        "claude-code", "opus", cache_read_tokens=1_000_000, config=None
    )
    assert cost is None


def test_estimate_session_cost_config_overrides_price(toml_path: Path) -> None:
    # Compare two configs (the module ships no default to compare against).
    cfg = load_quota_config(toml_path)  # opus = [5, 25]
    cfg_2x = load_quota_config(toml_path)
    cfg_2x.price_table[("claude-code", "opus")] = (10.0, 50.0)  # 2x
    cost_base = estimate_session_cost(
        "claude-code", "opus", cache_read_tokens=1_000_000, config=cfg
    )
    cost_2x = estimate_session_cost(
        "claude-code", "opus", cache_read_tokens=1_000_000, config=cfg_2x
    )
    assert cost_base is not None and cost_2x is not None
    assert (
        abs(cost_2x / cost_base - 2.0) < 0.01
    ), f"expected 2x ratio, got {cost_2x}/{cost_base}"


def test_config_price_table_replaces_not_merges(toml_path: Path) -> None:
    """A non-empty config.price_table is authoritative — no other data leaks in.

    A model absent from the agent's config gets no price (None), even though the
    config does price other models.
    """
    cfg = load_quota_config(toml_path)  # prices opus, sonnet, deepseek-v4-pro...
    # opus IS in this config -> priced.
    assert (
        estimate_session_cost(
            "claude-code", "opus", cache_read_tokens=1_000_000, config=cfg
        )
        is not None
    )
    # A model NOT in this config -> None (no fallback to any other table).
    assert (
        estimate_session_cost(
            "claude-code", "nonexistent-model", cache_read_tokens=1_000_000, config=cfg
        )
        is None
    )


def test_config_tps_table_replaces_not_merges(toml_path: Path) -> None:
    """A non-empty config.tps_table is authoritative; unlisted models -> None."""
    cfg = load_quota_config(toml_path)  # has claude-code/opus TPS
    assert (
        estimate_tokens_from_duration("claude-code", "opus", 10, config=cfg) is not None
    )
    assert (
        estimate_tokens_from_duration(
            "claude-code", "nonexistent-model", 10, config=cfg
        )
        is None
    )


def test_estimate_tokens_from_duration_with_config(toml_path: Path) -> None:
    cfg = load_quota_config(toml_path)
    tokens = estimate_tokens_from_duration("claude-code", "opus", 10, config=cfg)
    assert tokens == 100_000  # 10s * 10000 TPS


def test_estimate_tokens_from_duration_without_config_returns_none() -> None:
    """Empty module table + no config -> no TPS data -> None."""
    assert estimate_tokens_from_duration("claude-code", "opus", 10, config=None) is None


def test_estimate_tokens_from_duration_empty_config_returns_none() -> None:
    """An empty config has no TPS table and the module ships none -> None."""
    cfg = HarnessQuotaConfig()  # empty
    assert estimate_tokens_from_duration("claude-code", "opus", 10, config=cfg) is None


def test_load_quota_config_toml_round_trip(tmp_path: Path) -> None:
    p = tmp_path / "harness-quota.toml"
    p.write_text(TOML_FIXTURE, encoding="utf-8")
    cfg = load_quota_config(p)
    assert ("claude-code", "sonnet") in cfg.price_table
    assert cfg.price_table[("claude-code", "sonnet")] == (3.0, 15.0)


def test_config_model_routes_drive_pricing_key() -> None:
    """config.model_routes resolves a provider string back to its short name.

    The module ships no routes, so resolution is fully config-driven; a provider
    string absent from the config stays unnormalized.
    """
    cfg = HarnessQuotaConfig(
        model_routes={"deepseek-v4-pro": "openrouter/deepseek/deepseek-v4-pro@deepseek"}
    )
    # The configured provider string normalizes to the short name.
    assert pricing_key_for_model(
        "gptme", "openrouter/deepseek/deepseek-v4-pro@deepseek", config=cfg
    ) == ("gptme", "deepseek-v4-pro")
    # A provider string not in the config stays unnormalized.
    assert pricing_key_for_model("gptme", "openrouter/other/model", config=cfg) == (
        "gptme",
        "openrouter/other/model",
    )


def test_pricing_key_for_model_ignores_openrouter_provider_pin() -> None:
    """An OpenRouter ``@provider[,provider...]`` pin is routing, not a model change.

    2026-09-10: the deepseek-v4-flash route was re-pinned from
    ``...-0731@deepseek`` to ``...-0731@together,fireworks,inceptron`` after
    OpenRouter dropped the official endpoint. Sessions recorded under the old
    pin (or with no pin at all) must still resolve to the same pricing key as
    the currently configured route, or cost analysis silently drops them.
    """
    cfg = HarnessQuotaConfig(
        model_routes={
            "deepseek-v4-flash": (
                "openrouter/deepseek/deepseek-v4-flash-0731@together,fireworks,inceptron"
            )
        }
    )
    # The exact current route still matches directly.
    assert pricing_key_for_model(
        "gptme",
        "openrouter/deepseek/deepseek-v4-flash-0731@together,fireworks,inceptron",
        config=cfg,
    ) == ("gptme", "deepseek-v4-flash")
    # The old pin normalizes to the same short name via the pin-insensitive fallback.
    assert pricing_key_for_model(
        "gptme",
        "openrouter/deepseek/deepseek-v4-flash-0731@deepseek",
        config=cfg,
    ) == ("gptme", "deepseek-v4-flash")
    # An unpinned record also normalizes to the same short name.
    assert pricing_key_for_model(
        "gptme",
        "openrouter/deepseek/deepseek-v4-flash-0731",
        config=cfg,
    ) == ("gptme", "deepseek-v4-flash")


def test_pricing_key_for_model_exact_match_wins_over_pin_fallback() -> None:
    """When multiple routes share a base model, an exact match is preferred.

    The pin-insensitive fallback only runs when no route matches exactly
    (Python's ``for``/``else``), so a route that is currently pinned still
    wins outright over stripping pins on every candidate.
    """
    cfg = HarnessQuotaConfig(
        model_routes={
            "deepseek-v4-pro": "openrouter/deepseek/deepseek-v4-pro@deepseek",
            "deepseek-v4-pro-together": (
                "openrouter/deepseek/deepseek-v4-pro@together"
            ),
        }
    )
    assert pricing_key_for_model(
        "gptme", "openrouter/deepseek/deepseek-v4-pro@deepseek", config=cfg
    ) == ("gptme", "deepseek-v4-pro")


def test_pricing_key_for_model_ambiguous_pin_fallback_stays_unnormalized() -> None:
    """If two short names share a stripped route base, do not pick by dict order."""
    cfg = HarnessQuotaConfig(
        model_routes={
            "foo-a": "openrouter/acme/foo@together",
            "foo-b": "openrouter/acme/foo@fireworks",
        }
    )
    recorded = "openrouter/acme/foo@inceptron"
    assert pricing_key_for_model("gptme", recorded, config=cfg) == (
        "gptme",
        recorded,
    )


def test_config_aware_model_source_helpers() -> None:
    """openrouter_models / local_models / gptme_openrouter_context read config."""
    cfg = HarnessQuotaConfig(
        quota_sources={
            "deepseek-v4-pro": "openrouter",
            "kimi-k2.6": "openrouter",
            "qwen3.6": "local",
        },
        openrouter_key_contexts={
            "default": "autonomous",
            "deepseek-v4-pro": "autonomous_deepseek",
        },
    )
    assert set(openrouter_models(cfg)) == {"deepseek-v4-pro", "kimi-k2.6"}
    assert local_models(cfg) == ["qwen3.6"]
    assert gptme_openrouter_context("deepseek-v4-pro", cfg) == "autonomous_deepseek"
    assert gptme_openrouter_context("kimi-k2.6", cfg) == "autonomous"  # default
    # Empty/no config: module ships no sources -> empty lists.
    assert openrouter_models() == []
    assert local_models() == []
    # No config -> legacy deepseek heuristic still applies.
    assert gptme_openrouter_context("deepseek-v4-pro") == "autonomous_deepseek"
    assert gptme_openrouter_context("kimi-k2.6") == "autonomous"


# ---------------------------------------------------------------------------
# merge_with_module_defaults
# ---------------------------------------------------------------------------


def test_merge_with_module_defaults_caller_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Caller-supplied entries take priority over module defaults."""
    import gptme_usage.config as config_mod

    # Inject non-empty module defaults so the test is non-vacuous.
    fake_defaults: dict[tuple[str, str], tuple[float, float]] = {
        ("claude-code", "opus"): (3.0, 15.0),  # will be overridden by caller
        ("gptme", "base-model"): (1.0, 5.0),  # unlisted in caller's config
    }
    monkeypatch.setattr(config_mod, "HARNESS_PRICE_USD_PER_1M", fake_defaults)

    caller_price: dict[tuple[str, str], tuple[float, float]] = {
        ("claude-code", "opus"): (99.0, 99.0),  # overrides the module default
    }
    cfg = HarnessQuotaConfig(price_table=caller_price)
    merged = merge_with_module_defaults(cfg)

    # Caller's entry must win over the module default.
    assert merged.price_table[("claude-code", "opus")] == (99.0, 99.0)
    # Unlisted model from module defaults must also appear.
    assert merged.price_table[("gptme", "base-model")] == (1.0, 5.0)
    # Combined table contains both the caller's entry and the module default.
    assert len(merged.price_table) == len(fake_defaults)


def test_merge_with_module_defaults_fallback_for_unlisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Module defaults appear for models NOT in the caller's config."""
    import gptme_usage.config as config_mod

    # Inject non-empty module defaults so the for-loop actually executes.
    fake_defaults: dict[tuple[str, str], tuple[float, float]] = {
        ("gptme", "base-model"): (1.0, 5.0),
        ("claude-code", "sonnet"): (3.0, 15.0),
    }
    monkeypatch.setattr(config_mod, "HARNESS_PRICE_USD_PER_1M", fake_defaults)

    cfg = HarnessQuotaConfig()  # caller has no custom prices
    merged = merge_with_module_defaults(cfg)

    # All module defaults must appear in the merged result.
    for key, val in fake_defaults.items():
        assert merged.price_table[key] == val, f"missing/wrong default for {key}"


def test_merge_with_module_defaults_preserves_caller_metadata() -> None:
    """Non-table fields (openrouter_key_contexts, claude_plan_tier) pass through."""
    cfg = HarnessQuotaConfig(
        openrouter_key_contexts={"default": "my-ctx", "special": "other-ctx"},
        claude_plan_tier="max-5x",
    )
    merged = merge_with_module_defaults(cfg)

    assert merged.claude_plan_tier == "max-5x"
    assert merged.openrouter_key_contexts == {
        "default": "my-ctx",
        "special": "other-ctx",
    }


def test_merge_with_module_defaults_does_not_mutate_input() -> None:
    """merge_with_module_defaults returns a new object; it must not mutate *config*."""
    cfg = HarnessQuotaConfig()
    original_len = len(cfg.price_table)
    merge_with_module_defaults(cfg)
    assert len(cfg.price_table) == original_len, "input config was mutated"


# ---------------------------------------------------------------------------
# resolve_cc_version
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "input_model,expected",
    [
        # Floating aliases resolve to their validated pin, never "latest".
        # CC_ALIAS_PINS is the source of truth: a pin bump must update this
        # list and the cc_dispatch_model_id list below in the same change.
        ("opus", "opus-5"),
        ("sonnet", "sonnet-4-6"),
        ("haiku", "haiku-5-5"),
        ("fable", "fable-5-1"),
        # Explicit Fable versions stay distinct
        ("fable-5", "fable-5"),
        ("claude-fable-5", "fable-5"),
        ("claude-fable-5-1", "fable-5-1"),
        # claude- prefix stripped
        ("claude-opus", "opus-5"),
        ("claude-sonnet", "sonnet-4-6"),
        # Successors are distinct explicit versions, never collapsed
        ("claude-opus-5-5", "opus-5-5"),
        ("claude-sonnet-5-5", "sonnet-5-5"),
        ("claude-haiku-5-5", "haiku-5-5"),
        ("claude-sonnet-4-5", "sonnet-4-5"),
        # Dotted (copilot-style) and dated ids
        ("claude-opus-4.6", "opus-4-6"),
        ("claude-haiku-4-5-20251001", "haiku-4-5"),
        # Concrete versioned IDs from the docstring
        ("claude-opus-4-7-20251014", "opus-4-7"),
        ("claude-opus-4-7", "opus-4-7"),
        ("opus-4-7", "opus-4-7"),
        # Already-resolved version passes through
        ("opus-4-8", "opus-4-8"),
        ("sonnet-4-6", "sonnet-4-6"),
        # Unknown input passes through unchanged
        ("gpt-5.4", "gpt-5.4"),
        ("unknown-model-xyz", "unknown-model-xyz"),
    ],
)
def test_resolve_cc_version(input_model: str, expected: str) -> None:
    assert (
        resolve_cc_version(input_model) == expected
    ), f"resolve_cc_version({input_model!r}) -> {resolve_cc_version(input_model)!r}, want {expected!r}"


# ---------------------------------------------------------------------------
# is_post_agent_sdk_credit_change
# ---------------------------------------------------------------------------


def test_is_post_agent_sdk_credit_change_paused() -> None:
    """While the credit change is paused, the function must always return False."""
    assert CLAUDE_AGENT_SDK_CREDIT_CHANGE_PAUSED, (
        "Update this test when the pause is lifted: set PAUSED=False and "
        "restore date-based assertions (see skeleton below)."
    )
    before = datetime(2026, 6, 14, 23, 59, 59, tzinfo=timezone.utc)
    at_cutover = datetime(2026, 6, 15, 0, 0, 0, tzinfo=timezone.utc)
    after = datetime(2026, 6, 16, 12, 0, 0, tzinfo=timezone.utc)
    for ts in (before, at_cutover, after, None):
        assert not is_post_agent_sdk_credit_change(
            ts
        ), f"Expected False while paused, got True for ts={ts!r}"


# ---------------------------------------------------------------------------
# blended_token_price
# ---------------------------------------------------------------------------


def test_blended_token_price_pure_input() -> None:
    assert blended_token_price(10.0, 30.0, output_share=0.0) == 10.0


def test_blended_token_price_pure_output() -> None:
    assert blended_token_price(10.0, 30.0, output_share=1.0) == 30.0


def test_blended_token_price_default_share() -> None:
    expected = round(
        10.0 * (1 - DEFAULT_OUTPUT_TOKEN_SHARE) + 30.0 * DEFAULT_OUTPUT_TOKEN_SHARE, 3
    )
    assert blended_token_price(10.0, 30.0) == expected


def test_blended_token_price_clamps_high() -> None:
    """output_share > 1.0 is clamped to 1.0."""
    assert blended_token_price(10.0, 30.0, output_share=1.5) == 30.0


def test_blended_token_price_clamps_low() -> None:
    """output_share < 0.0 is clamped to 0.0."""
    assert blended_token_price(10.0, 30.0, output_share=-0.5) == 10.0


# ---------------------------------------------------------------------------
# quota_pool_label
# ---------------------------------------------------------------------------


def test_quota_pool_label_claude_code() -> None:
    assert quota_pool_label("claude-code", "sonnet") == "claude-max"


def test_quota_pool_label_grok_build() -> None:
    assert quota_pool_label("grok-build", "heavy") == "supergrok-heavy"


def test_quota_pool_label_copilot_cli() -> None:
    assert quota_pool_label("copilot-cli", "opus") == "copilot"


def test_quota_pool_label_codex() -> None:
    assert quota_pool_label("codex", "gpt-4") == "chatgpt-sub (shared)"


def test_quota_pool_label_gptme_openrouter(toml_path: Path) -> None:
    cfg = load_quota_config(toml_path)
    assert quota_pool_label("gptme", "deepseek-v4-pro", cfg) == "openrouter"


def test_quota_pool_label_gptme_chatgpt(toml_path: Path) -> None:
    cfg = load_quota_config(toml_path)
    assert quota_pool_label("gptme", "gpt-5.4", cfg) == "chatgpt-sub (shared)"


def test_quota_pool_label_gptme_unknown_model() -> None:
    assert quota_pool_label("gptme", "no-such-model") == "unknown"


def test_quota_pool_label_unknown_harness() -> None:
    assert quota_pool_label("unknown-harness", "model") == "unknown"


# ---------------------------------------------------------------------------
# harness_cost_rows
# ---------------------------------------------------------------------------

_FAKE_PRICES: dict[tuple[str, str], tuple[float, float]] = {
    ("claude-code", "opus"): (5.0, 25.0),
    ("claude-code", "sonnet"): (3.0, 15.0),
    ("gptme", "deepseek-v4-pro"): (1.74, 3.48),
}


def test_harness_cost_rows_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each row has all required fields."""
    import gptme_usage.harness_models as hm

    monkeypatch.setattr(hm, "HARNESS_PRICE_USD_PER_1M", _FAKE_PRICES)
    monkeypatch.setattr(
        hm,
        "HARNESS_COST",
        {k: blended_token_price(i, o) for k, (i, o) in _FAKE_PRICES.items()},
    )
    required_keys = {
        "backend",
        "model",
        "input_usd_per_1m",
        "output_usd_per_1m",
        "blended_usd_per_1m",
        "quota_pool",
    }
    rows = hm.harness_cost_rows()
    assert len(rows) == len(_FAKE_PRICES)
    for row in rows:
        assert required_keys <= set(row.keys()), f"missing keys in row {row}"


def test_harness_cost_rows_blended_matches_computation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """blended_usd_per_1m must equal blended_token_price(input, output)."""
    import gptme_usage.harness_models as hm

    monkeypatch.setattr(hm, "HARNESS_PRICE_USD_PER_1M", _FAKE_PRICES)
    monkeypatch.setattr(
        hm,
        "HARNESS_COST",
        {k: blended_token_price(i, o) for k, (i, o) in _FAKE_PRICES.items()},
    )
    for row in hm.harness_cost_rows():
        key = (row["backend"], row["model"])
        inp, out = _FAKE_PRICES[key]
        assert row["blended_usd_per_1m"] == blended_token_price(inp, out)


def test_harness_cost_rows_sorted_descending_by_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows are sorted by descending blended price."""
    import gptme_usage.harness_models as hm

    monkeypatch.setattr(hm, "HARNESS_PRICE_USD_PER_1M", _FAKE_PRICES)
    monkeypatch.setattr(
        hm,
        "HARNESS_COST",
        {k: blended_token_price(i, o) for k, (i, o) in _FAKE_PRICES.items()},
    )
    rows = hm.harness_cost_rows()
    prices = [row["blended_usd_per_1m"] for row in rows]
    assert prices == sorted(prices, reverse=True), "rows not sorted by descending price"


# ---------------------------------------------------------------------------
# resolve_gptme_model
# ---------------------------------------------------------------------------


def test_resolve_gptme_model_passthrough_when_no_route() -> None:
    """Unknown short names pass through unchanged when no routes are configured."""
    assert resolve_gptme_model("short-name") == "short-name"


def test_resolve_gptme_model_with_config_routes(toml_path: Path) -> None:
    cfg = load_quota_config(toml_path)
    assert (
        resolve_gptme_model("deepseek-v4-pro", cfg)
        == "openrouter/deepseek/deepseek-v4-pro@deepseek"
    )


def test_resolve_gptme_model_config_unknown_passthrough(toml_path: Path) -> None:
    cfg = load_quota_config(toml_path)
    assert resolve_gptme_model("not-in-routes", cfg) == "not-in-routes"


# ---------------------------------------------------------------------------
# resolve_copilot_version
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model,expected",
    [
        ("claude-opus-4.6", "opus"),
        ("claude-opus-4", "opus"),
        ("claude-sonnet-4.6", "sonnet"),
        ("claude-sonnet-4", "sonnet"),
        ("gpt-5.4", "gpt-5.4"),
        ("opus", "opus"),  # already short — idempotent
        ("sonnet", "sonnet"),  # already short — idempotent
        ("  claude-opus-4.6  ", "opus"),  # whitespace stripped
        ("CLAUDE-OPUS-4.6", "opus"),  # case-insensitive
    ],
)
def test_resolve_copilot_version(model: str, expected: str) -> None:
    assert (
        resolve_copilot_version(model) == expected
    ), f"resolve_copilot_version({model!r}) -> {resolve_copilot_version(model)!r}, want {expected!r}"


FABLE_TOML_FIXTURE = """\
[prices.claude-code]
opus      = [5.0, 25.0]
sonnet    = [3.0, 15.0]
"fable-5" = [15.0, 75.0]

[tps.claude-code]
"fable-5" = 18000
"""


@pytest.fixture()
def fable_toml_path(tmp_path: Path) -> Path:
    p = tmp_path / "harness-quota-fable.toml"
    p.write_text(FABLE_TOML_FIXTURE, encoding="utf-8")
    return p


def test_estimate_session_cost_fable_token_count_path(fable_toml_path: Path) -> None:
    """CC:fable-5 sessions with only token_count use the subscription-backed path.

    Regression: before the fix, ('claude-code', 'fable-5') was absent from both
    SUBSCRIPTION_BACKED_MODELS and _CACHE_PRICING_PROVIDER, so token_count-only
    fable sessions returned None instead of a real estimate.
    """
    cfg = load_quota_config(fable_toml_path)
    # 1M tokens, cache_read rate for anthropic = 0.1x, fable input = $15/1M
    # expected = 1_000_000 * 15.0 * 0.1 / 1_000_000 = $1.50
    cost = estimate_session_cost(
        "claude-code", "fable-5", token_count=1_000_000, config=cfg
    )
    assert cost is not None, "fable-5 token_count path should return a cost estimate"
    assert abs(cost - 1.5) < 0.001, f"expected ~$1.50, got {cost}"


def test_estimate_session_cost_fable_alias_resolves(fable_toml_path: Path) -> None:
    """'fable-5' and 'claude-fable-5' share one pricing key ('claude-code', 'fable-5')."""
    cfg = load_quota_config(fable_toml_path)
    cost_alias = estimate_session_cost(
        "claude-code", "claude-fable-5", cache_read_tokens=1_000_000, config=cfg
    )
    cost_versioned = estimate_session_cost(
        "claude-code", "fable-5", cache_read_tokens=1_000_000, config=cfg
    )
    assert cost_alias is not None and cost_versioned is not None
    assert (
        abs(cost_alias - cost_versioned) < 0.000001
    ), f"'claude-fable-5' and 'fable-5' should resolve to the same cost; got {cost_alias} vs {cost_versioned}"


# Skeleton tests to restore when CLAUDE_AGENT_SDK_CREDIT_CHANGE_PAUSED is set back to False.
# Uncomment and adjust CREDIT_CHANGE_DATE if the cutover date changes.
#
# def test_is_post_agent_sdk_credit_change_before_cutover() -> None:
#     before = datetime(2026, 6, 14, 23, 59, 59, tzinfo=timezone.utc)
#     assert not is_post_agent_sdk_credit_change(before)
#
# def test_is_post_agent_sdk_credit_change_at_exact_cutover() -> None:
#     at_cutover = datetime(2026, 6, 15, 0, 0, 0, tzinfo=timezone.utc)
#     assert is_post_agent_sdk_credit_change(at_cutover)
#
# def test_is_post_agent_sdk_credit_change_after_cutover() -> None:
#     after = datetime(2026, 6, 16, 12, 0, 0, tzinfo=timezone.utc)
#     assert is_post_agent_sdk_credit_change(after)


# ---------------------------------------------------------------------------
# Explicit Claude Code model identity (no floating aliases)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "input_model,expected",
    [
        # Same source of truth as the resolve_cc_version list above.
        ("opus", "claude-opus-5"),
        ("sonnet", "claude-sonnet-4-6"),
        ("haiku", "claude-haiku-5-5"),
        ("fable", "claude-fable-5-1"),
        ("opus-5-5", "claude-opus-5-5"),
        ("sonnet-5-5", "claude-sonnet-5-5"),
        ("fable-5-1", "claude-fable-5-1"),
        ("haiku-4-5", "claude-haiku-4-5-20251001"),
        ("haiku-5-5", "claude-haiku-5-5"),
        ("claude-opus-5", "claude-opus-5"),
        ("claude-opus-4-7-20251014", "claude-opus-4-7-20251014"),
        ("opus-5-7", "claude-opus-5-7"),  # unregistered but explicit
        ("gpt-5.4", "gpt-5.4"),  # non-Claude passes through
    ],
)
def test_cc_dispatch_model_id(input_model: str, expected: str) -> None:
    assert cc_dispatch_model_id(input_model) == expected


def test_no_floating_alias_is_ever_dispatched_or_keyed() -> None:
    """Every accepted name dispatches an explicit id and keys a versioned arm."""
    names = set(CC_MODEL_VERSIONS) | set(CC_MODEL_IDS.values())
    for name in names:
        assert not is_floating_cc_alias(cc_dispatch_model_id(name)), name
        assert not is_floating_cc_alias(resolve_cc_version(name)), name
        assert resolve_cc_version(name) in CC_MODEL_IDS, name


def test_alias_pins_target_registered_versions() -> None:
    for alias, version in CC_ALIAS_PINS.items():
        assert alias in FLOATING_CC_ALIASES
        assert version in CC_MODEL_IDS, f"{alias} pinned to unregistered {version}"


def test_dispatch_and_arm_key_agree() -> None:
    """The id we dispatch resolves back to the arm the selector keyed."""
    for name in set(CC_MODEL_VERSIONS):
        assert resolve_cc_version(cc_dispatch_model_id(name)) == resolve_cc_version(
            name
        ), name


def test_default_config_path_is_home_and_does_not_import_gptme(tmp_path):
    """The default lookup must not pay for importing the whole gptme package."""
    import os
    import subprocess
    import sys

    probe = (
        "import sys; from gptme_usage.harness_models import _resolve_config_path;"
        " print(_resolve_config_path(None), 'gptme' in sys.modules)"
    )
    env = {**os.environ, "HOME": str(tmp_path)}
    out = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout.split()
    assert out == [str(tmp_path / ".config" / "gptme" / "harness-quota.toml"), "False"]


def test_load_quota_config_caches_by_stat_and_isolates_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated loads on an unchanged file avoid re-parsing TOML, isolate mutations,
    and invalidate when the file changes or is removed."""
    import os
    import sys
    import time

    from gptme_usage import harness_models

    # Patch the module the loader actually imports (tomli below 3.11).
    tomllib = pytest.importorskip("tomllib" if sys.version_info >= (3, 11) else "tomli")

    cfg_path = tmp_path / "harness-quota.toml"
    cfg_path.write_text('claude_plan_tier = "max-5x"\n')
    # Age the file past the racy-timestamp window so it is cacheable.
    old_ns = time.time_ns() - 60_000_000_000
    os.utime(cfg_path, ns=(old_ns, old_ns))

    parse_count = 0
    real_load = tomllib.load

    def counting_load(*args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(tomllib, "load", counting_load)

    first = load_quota_config(cfg_path)
    second = load_quota_config(cfg_path)
    assert parse_count == 1
    assert first.claude_plan_tier == "max-5x"
    assert second.claude_plan_tier == "max-5x"

    # Mutating a returned copy must not leak into subsequent cached loads.
    first.price_table[("gptme", "mutated")] = (1.0, 2.0)
    third = load_quota_config(cfg_path)
    assert parse_count == 1
    assert ("gptme", "mutated") not in third.price_table

    # A same-size rewrite with the original mtime restored (atomic replace, so a
    # new inode) must still invalidate: mtime+size alone would call it a hit.
    st = cfg_path.stat()
    replacement = tmp_path / "harness-quota.toml.new"
    replacement.write_text('claude_plan_tier = "max-2x"\n')
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(replacement, cfg_path)
    assert cfg_path.stat().st_size == st.st_size
    fourth = load_quota_config(cfg_path)
    assert parse_count == 2
    assert fourth.claude_plan_tier == "max-2x"

    # A freshly written file (mtime inside the racy window) is never cached, so
    # an in-place same-size rewrite in the same timestamp tick is still seen.
    fresh_path = tmp_path / "fresh.toml"
    fresh_path.write_text('claude_plan_tier = "max-5x"\n')
    before = parse_count
    assert load_quota_config(fresh_path).claude_plan_tier == "max-5x"
    fresh_path.write_text('claude_plan_tier = "max-2x"\n')
    os.utime(fresh_path, ns=(time.time_ns(), time.time_ns()))
    assert load_quota_config(fresh_path).claude_plan_tier == "max-2x"
    assert parse_count == before + 2
    assert fresh_path not in harness_models._QUOTA_CONFIG_CACHE

    # Removing the file evicts the cache entry and returns an empty config.
    assert cfg_path in harness_models._QUOTA_CONFIG_CACHE
    cfg_path.unlink()
    fifth = load_quota_config(cfg_path)
    assert fifth.claude_plan_tier is None
    assert cfg_path not in harness_models._QUOTA_CONFIG_CACHE
