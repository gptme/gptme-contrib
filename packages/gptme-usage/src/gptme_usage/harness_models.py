"""Harness model registry and per-agent quota configuration.

Provides:
- Generic cost math (estimate_session_cost, estimate_tokens_from_duration)
- HarnessQuotaConfig dataclass + load_quota_config() for per-agent model config
- Agent SDK credit facts (dates, plan table)
- Cache pricing multipliers

Agent-specific data (price tables, TPS, model routes, quota sources) lives in
~/.config/gptme/harness-quota.toml and is loaded via load_quota_config(). The
module-level tables (HARNESS_PRICE_USD_PER_1M etc.) ship EMPTY — this package
carries no single agent's config. Callers pass a loaded config; without one the
cost/lookup helpers return None/empty. See harness-quota.example.toml.
"""

from __future__ import annotations

import math
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

# Approximate agent-session token mix used to blend input/output list prices into
# a single $/1M-token-equivalent floor. Agent runs are usually prompt-heavy due
# to large context and tool transcripts, so we keep output share conservative.
DEFAULT_OUTPUT_TOKEN_SHARE = 0.05

# --- Agent SDK credit change (June 15, 2026) — PAUSED ---
# Originally announced to take effect June 15, 2026: `claude -p` / Agent SDK
# usage would move from subscription rate limits to a separate monthly credit:
#   Max 5x:  $100/month
#   Max 20x: $200/month
# Source: https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan
#
# On June 16, 2026, Anthropic sent an email pausing the change indefinitely:
# "We're working to update the plan to better support how users build with
#  Claude subscriptions. Nothing changes for now."
# CLAUDE_AGENT_SDK_CREDIT_CHANGE_PAUSED must be set to False and the date
# updated once Anthropic announces a new effective date.
CLAUDE_AGENT_SDK_CREDIT_CHANGE_DATE = datetime(2026, 6, 15, tzinfo=timezone.utc)
CLAUDE_AGENT_SDK_CREDIT_CHANGE_PAUSED = True

# Monthly Agent SDK credit by subscription plan (USD).
# After CLAUDE_AGENT_SDK_CREDIT_CHANGE_DATE, agent sessions draw from this
# credit pool instead of the subscription usage limits.
CLAUDE_AGENT_SDK_MONTHLY_CREDIT_USD: dict[str, float] = {
    "pro": 20.0,
    "max-5x": 100.0,
    "max-20x": 200.0,
    "team-standard": 20.0,
    "team-premium": 100.0,
    "enterprise-usage": 20.0,
    "enterprise-premium": 200.0,
}
# Conservative default credit — callers that have a claude_plan_tier loaded
# should use CLAUDE_AGENT_SDK_MONTHLY_CREDIT_USD[config.claude_plan_tier] instead.
CLAUDE_AGENT_SDK_ASSUMED_MONTHLY_CREDIT_USD = CLAUDE_AGENT_SDK_MONTHLY_CREDIT_USD[
    "max-20x"
]


def is_post_agent_sdk_credit_change(now: datetime | None = None) -> bool:
    """Return True if the Anthropic Agent SDK credit change has taken effect.

    Returns False while CLAUDE_AGENT_SDK_CREDIT_CHANGE_PAUSED is True, regardless
    of the date.  Update PAUSED=False and CREDIT_CHANGE_DATE when Anthropic
    announces a new effective date.
    """
    if CLAUDE_AGENT_SDK_CREDIT_CHANGE_PAUSED:
        return False
    if now is None:
        now = datetime.now(timezone.utc)
    return now >= CLAUDE_AGENT_SDK_CREDIT_CHANGE_DATE


# ---------------------------------------------------------------------------
# Per-agent quota configuration
# ---------------------------------------------------------------------------


@dataclass
class HarnessQuotaConfig:
    """Per-agent quota configuration loaded from harness-quota.toml.

    Holds the agent-specific model registry: prices, TPS estimates,
    quota source map, model routing, and OpenRouter key contexts.
    Cost functions (estimate_session_cost, estimate_tokens_from_duration)
    accept an optional HarnessQuotaConfig and fall back to the module-level
    defaults when None is passed.

    Load via load_quota_config(); do not construct directly in most cases.
    """

    price_table: dict[tuple[str, str], tuple[float, float]] = field(
        default_factory=dict
    )
    tps_table: dict[tuple[str, str], float] = field(default_factory=dict)
    quota_sources: dict[str, str] = field(default_factory=dict)
    model_routes: dict[str, str] = field(default_factory=dict)
    openrouter_key_contexts: dict[str, str] = field(default_factory=dict)
    # Agent's Claude plan tier (e.g. "max-5x", "max-20x"). None = unconfigured;
    # callers must not assume a specific agent's plan as a generic default.
    claude_plan_tier: str | None = None
    # Absolute USD per 1M cached tokens; zero is an explicit free rate.
    cache_read_price_table: dict[tuple[str, str], float] = field(default_factory=dict)


def _resolve_config_path(path: Path | None) -> Path:
    """Return the harness-quota.toml path (``~/.config/gptme`` when path is None).

    This used to ask ``gptme.config.get_config()`` for a ``config_dir``, but that
    ``Config`` never defined one, so the lookup always fell through to the home
    path while importing the whole ``gptme`` package (~0.3 s on every call).
    """
    if path is not None:
        return path
    return Path.home() / ".config" / "gptme" / "harness-quota.toml"


_QUOTA_CONFIG_CACHE_MAX = 32
# Files modified more recently than this are re-parsed (coarse-timestamp race).
_QUOTA_CONFIG_RACY_NS = 2_000_000_000
_QUOTA_CONFIG_CACHE: dict[
    Path, tuple[tuple[int, int, int, int], HarnessQuotaConfig]
] = {}


def _copy_quota_config(cfg: HarnessQuotaConfig) -> HarnessQuotaConfig:
    return HarnessQuotaConfig(
        price_table=dict(cfg.price_table),
        cache_read_price_table=dict(cfg.cache_read_price_table),
        tps_table=dict(cfg.tps_table),
        quota_sources=dict(cfg.quota_sources),
        model_routes=dict(cfg.model_routes),
        openrouter_key_contexts=dict(cfg.openrouter_key_contexts),
        claude_plan_tier=cfg.claude_plan_tier,
    )


def load_quota_config(path: Path | None = None) -> HarnessQuotaConfig:
    """Load per-agent quota configuration from a TOML file.

    Looks for ``~/.config/gptme/harness-quota.toml`` by default.  Returns an empty
    HarnessQuotaConfig when the file is absent, unreadable, or Python < 3.11
    (no stdlib tomllib) and tomli is not installed.

    TOML schema::

        claude_plan_tier = "max-20x"  # optional; omit when unknown (default None)

        [prices.claude-code]
        opus    = [5.0, 25.0]   # [input_$/1M, output_$/1M]
        sonnet  = [3.0, 15.0]

        [prices.gptme]
        "deepseek-v4-pro" = [1.74, 3.48]

        [tps.claude-code]
        opus   = 18899          # tokens per second (empirical)
        sonnet = 12804

        [quota_sources]
        "gpt-5.4"          = "chatgpt"
        "deepseek-v4-pro"  = "openrouter"
        "qwen3.6"          = "local"

        [model_routes]
        "deepseek-v4-pro" = "openrouter/deepseek/deepseek-v4-pro@deepseek"

        [openrouter_key_contexts]
        default           = "autonomous"
        "deepseek-v4-pro" = "autonomous_deepseek"
    """
    toml_path = _resolve_config_path(path)

    try:
        st = toml_path.stat()
    except OSError:
        _QUOTA_CONFIG_CACHE.pop(toml_path, None)
        return HarnessQuotaConfig()

    # The inode catches atomic-replace rewrites that keep size and mtime. ctime
    # shares mtime's coarse clock, so it cannot catch an in-place same-size
    # rewrite inside one tick; ``cacheable`` below handles that case.
    sig = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    cached = _QUOTA_CONFIG_CACHE.get(toml_path)
    if cached is not None and cached[0] == sig:
        return _copy_quota_config(cached[1])

    if sys.version_info >= (3, 11):
        import tomllib
    else:
        try:
            import tomli as tomllib  # type: ignore[import-not-found,no-redef]
        except ModuleNotFoundError:
            return HarnessQuotaConfig()

    try:
        with open(toml_path, "rb") as fh:
            raw = tomllib.load(fh)
    except Exception:
        return HarnessQuotaConfig()

    def _table(name: str) -> dict[str, Any]:
        # A mistyped section (``prices = 5``) is ignored like an unparsable
        # file, rather than crashing every caller of the loader.
        value = raw.get(name)
        return value if isinstance(value, dict) else {}

    def _finite_nonneg(value: Any) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            # OverflowError: TOML accepts integers too large for a float.
            return None
        return number if math.isfinite(number) and number >= 0 else None

    price_table: dict[tuple[str, str], tuple[float, float]] = {}
    for backend, models in _table("prices").items():
        if not isinstance(models, dict):
            continue
        for model, pair in models.items():
            if isinstance(pair, list) and len(pair) == 2:
                inp, out = _finite_nonneg(pair[0]), _finite_nonneg(pair[1])
                if inp is not None and out is not None:
                    price_table[(backend, model)] = (inp, out)

    cache_read_price_table: dict[tuple[str, str], float] = {}
    for backend, models in _table("cache_read_prices").items():
        if not isinstance(models, dict):
            continue
        for model, value in models.items():
            rate = _finite_nonneg(value)
            if rate is not None:
                cache_read_price_table[(backend, model)] = rate

    tps_table: dict[tuple[str, str], float] = {}
    for backend, models in _table("tps").items():
        if not isinstance(models, dict):
            continue
        for model, tps in models.items():
            rate = _finite_nonneg(tps)
            if rate is not None:
                tps_table[(backend, model)] = rate

    quota_sources: dict[str, str] = {}
    for model, src in _table("quota_sources").items():
        if isinstance(src, str):
            quota_sources[model] = src

    model_routes: dict[str, str] = {}
    for model, route in _table("model_routes").items():
        if isinstance(route, str):
            model_routes[model] = route

    openrouter_key_contexts: dict[str, str] = {}
    for key, ctx in _table("openrouter_key_contexts").items():
        if isinstance(ctx, str):
            openrouter_key_contexts[key] = ctx

    raw_tier = raw.get("claude_plan_tier")
    claude_plan_tier = str(raw_tier) if isinstance(raw_tier, str) and raw_tier else None

    cfg = HarnessQuotaConfig(
        price_table=price_table,
        cache_read_price_table=cache_read_price_table,
        tps_table=tps_table,
        quota_sources=quota_sources,
        model_routes=model_routes,
        openrouter_key_contexts=openrouter_key_contexts,
        claude_plan_tier=claude_plan_tier,
    )
    # Racy-timestamp guard (as in git's index): a file modified within the last
    # _QUOTA_CONFIG_RACY_NS could be rewritten in place, same size, in the same
    # timestamp tick as what we just parsed, leaving an identical signature.
    # Only cache once the mtime is old enough that any later rewrite must differ.
    if time.time_ns() - st.st_mtime_ns > _QUOTA_CONFIG_RACY_NS:
        if len(_QUOTA_CONFIG_CACHE) >= _QUOTA_CONFIG_CACHE_MAX:
            _QUOTA_CONFIG_CACHE.clear()
        _QUOTA_CONFIG_CACHE[toml_path] = (sig, cfg)
    else:
        _QUOTA_CONFIG_CACHE.pop(toml_path, None)
    return _copy_quota_config(cfg)


# --- Agent-specific configuration ---
# HARNESS_TIERS (capability judgments), NON_AGENTIC_MODELS, SUPERSEDED_ARMS,
# tier_for_model, tier_grade_data, tier_adjusted_bandit_score, and _default_db_path
# are agent-specific (empirical bandit data, model selection decisions, session DB paths).
# These live in the agent's own brain repo (e.g. ErikBjare/bob) and should be layered on
# top of this generic pricing infrastructure in gptme-contrib.
# See: ErikBjare/bob#1088

# Sources checked 2026-04-24:
# - Anthropic docs: Opus 4.5+ = $5/$25, Opus 4.0-4.1 = $15/$75
#   (https://docs.anthropic.com/en/docs/about-claude/pricing)
# - OpenAI API pricing for GPT-5.4: $2.50/$15; GPT-5.5: $5/$30 (API not yet live, sub only)
#   (https://openai.com/index/introducing-gpt-5-5/)
# - OpenRouter: DeepSeek V4 Pro ($1.74/$3.48), DeepSeek V4 Flash ($0.14/$0.28),
#   GLM-5 ($0.72/$2.30), Grok 4.20 ($2/$6), MiniMax M2.7 ($0.30/$1.20),
#   Kimi K2.6 ($0.7448/$4.655) (https://openrouter.ai/deepseek/deepseek-v4-pro,
#   https://openrouter.ai/deepseek/deepseek-v4-flash, https://openrouter.ai/moonshotai/kimi-k2.6)
# Copilot-backed models use the same underlying provider price floors as their
# API equivalents so selector ordering stays anchored to real model cost.
# Per-agent data — supplied via ~/.config/gptme/harness-quota.toml ([prices.*])
# and loaded into HarnessQuotaConfig.price_table. The module ships EMPTY so it
# carries no single agent's config (see harness-quota.example.toml for the shape).
# estimate_session_cost() falls back to this empty default only when called
# without a config; production callers pass load_quota_config().
HARNESS_PRICE_USD_PER_1M: dict[tuple[str, str], tuple[float, float]] = {}


def blended_token_price(
    input_price: float,
    output_price: float,
    *,
    output_share: float = DEFAULT_OUTPUT_TOKEN_SHARE,
) -> float:
    """Blend input/output token prices into one comparable floor.

    This intentionally approximates current agent traffic instead of claiming a
    universal truth. The selector normalizes this value downstream, so the main
    requirement is a stable, real-price ordering across models.
    """
    output_share = max(0.0, min(1.0, output_share))
    input_share = 1.0 - output_share
    return round(input_price * input_share + output_price * output_share, 3)


# Real blended list-price floor used by selector scoring and productivity
# metrics. Subscription-backed backends can exceed this floor when quota
# pressure rises, but they should never appear cheaper than their underlying
# model list price.
HARNESS_COST: dict[tuple[str, str], float] = {
    key: blended_token_price(input_price, output_price)
    for key, (input_price, output_price) in HARNESS_PRICE_USD_PER_1M.items()
}


def quota_pool_label(
    harness: str,
    model: str,
    config: HarnessQuotaConfig | None = None,
) -> str:
    """Return the quota/billing pool label for a harness/model pair.

    Reads ``config.quota_sources`` when provided (per-agent), else falls back to
    the module-level ``GPTME_QUOTA_SOURCE`` (now empty; config must be provided
    for per-agent quota pool labels).

    Note: Once the Agent SDK credit change takes effect (originally June 15, 2026,
    currently paused — see CLAUDE_AGENT_SDK_CREDIT_CHANGE_PAUSED), claude-code
    sessions will draw from a $200/month Agent SDK credit pool instead of the
    subscription usage limits. The label remains "claude-max" for continuity
    but the underlying budget model changes. See is_post_agent_sdk_credit_change().
    """
    if harness == "claude-code":
        return "claude-max"
    if harness == "grok-build":
        return "supergrok-heavy"
    if harness == "copilot-cli":
        return "copilot"
    if harness == "codex":
        return "chatgpt-sub (shared)"
    if harness == "gptme":
        sources = (
            config.quota_sources
            if (config is not None and config.quota_sources)
            else GPTME_QUOTA_SOURCE
        )
        source = sources.get(model)
        if source == "chatgpt":
            return "chatgpt-sub (shared)"
        if source == "openrouter":
            return "openrouter"
        if source == "local":
            return "local"
    return "unknown"


def _cc_family(resolved: str) -> str:
    """Collapse a resolved Claude Code arm (``opus-5-5``) to its family row.

    ``fable`` is its own Claude 5 family, keyed as ``fable-5`` in the price,
    provider and subscription tables; its arms are ``fable-5-1``/``fable-5-2``.
    """
    for family in ("opus", "sonnet", "haiku"):
        if resolved == family or resolved.startswith(f"{family}-"):
            return family
    if resolved == "fable-5" or resolved.startswith("fable-5-"):
        return "fable-5"
    return resolved


def pricing_key_for_model(
    harness: str,
    model: str,
    config: HarnessQuotaConfig | None = None,
) -> tuple[str, str]:
    """Normalize harness/model identifiers to the canonical pricing table key."""
    normalized_model = model
    if harness == "claude-code":
        resolved = resolve_cc_version(model)
        # A versioned row (e.g. ``opus-5-5``) prices its own version; only a
        # version without a row of its own falls back to the family row.
        price_table = (
            config.price_table
            if (config is not None and config.price_table)
            else HARNESS_PRICE_USD_PER_1M
        )
        if (harness, resolved) in price_table:
            return (harness, resolved)
        normalized_model = _cc_family(resolved)
    elif harness == "gptme":
        # Config replaces the module-level routes entirely (consistent with
        # price_table and tps_table: all three use replace-not-merge) so a
        # configured agent never silently inherits stale routes from the defaults.
        routes = (
            config.model_routes
            if (config is not None and config.model_routes)
            else GPTME_MODEL_ROUTES
        )
        for short_name, provider_model in routes.items():
            if model == provider_model:
                normalized_model = short_name
                break
        else:
            # The ``@provider`` suffix is an OpenRouter routing pin, not a
            # different model: when a route is re-pinned (2026-09-10:
            # ``deepseek-v4-flash-0731@deepseek`` -> ``@together,fireworks,
            # inceptron`` after OpenRouter dropped the official endpoint) every
            # session recorded under the old pin must keep pricing to the
            # same short name, or cost analysis silently drops them.
            stripped = _strip_provider_pin(model)
            matches = [
                short_name
                for short_name, provider_model in routes.items()
                if stripped == _strip_provider_pin(provider_model)
            ]
            unique = set(matches)
            # Two short names sharing a stripped base is a config collision.
            # Do not pick by dict order — leave the model unnormalized so
            # cost analysis drops the row instead of assigning the wrong key.
            if len(unique) == 1:
                normalized_model = next(iter(unique))
    return harness, normalized_model


def _strip_provider_pin(model: str) -> str:
    """Drop an OpenRouter ``@provider[,provider...]`` pin from a model id."""
    base, _, _ = model.partition("@")
    return base


class HarnessCostRow(TypedDict):
    """One row of canonical harness pricing for reporting/inspection."""

    backend: str
    model: str
    input_usd_per_1m: float
    output_usd_per_1m: float
    blended_usd_per_1m: float
    quota_pool: str


def harness_cost_rows() -> list[HarnessCostRow]:
    """Return canonical harness pricing rows for reporting/inspection."""
    rows: list[HarnessCostRow] = []
    for (harness, model), (
        input_price,
        output_price,
    ) in HARNESS_PRICE_USD_PER_1M.items():
        rows.append(
            {
                "backend": harness,
                "model": model,
                "input_usd_per_1m": input_price,
                "output_usd_per_1m": output_price,
                "blended_usd_per_1m": HARNESS_COST[(harness, model)],
                "quota_pool": quota_pool_label(harness, model),
            }
        )
    return sorted(
        rows,
        key=lambda row: (
            -row["blended_usd_per_1m"],
            row["backend"],
            row["model"],
        ),
    )


# --- Cache pricing multipliers ---
# Legacy provider defaults. Standard short-context exceptions below.
#   Source: https://docs.anthropic.com/en/docs/about-claude/pricing
# OpenAI Sol 6.1 and 6.2: 5% reads and 1.25x standard writes.
#   https://developers.openai.com/api/docs/models/gpt-6.1-sol
#   https://developers.openai.com/api/docs/models/gpt-6.2-sol
#   Source: https://platform.openai.com/docs/pricing
# OpenRouter/others: configure explicit per-model rates via cache_read_prices.
# Without a verified rate, retain the regular-input estimate (not a free rate).
CACHE_READ_MULTIPLIER: dict[str, float] = {
    "anthropic": 0.1,  # Opus/Sonnet cache reads
    "openai": 0.5,  # GPT cached input
}
# Claude Code versions whose cache reads list at 0.05x input, not 0.1x.
#   Source: https://platform.claude.com/docs/en/about-claude/pricing
_CC_HALF_CACHE_READ_VERSIONS = frozenset(
    {"opus-5-5", "opus-5-6", "sonnet-5-5", "sonnet-5-6"}
)
CACHE_CREATION_MULTIPLIER: dict[str, float] = {
    "anthropic": 1.25,  # Opus/Sonnet cache writes
    "openai": 1.0,
}

# Map harness keys to cache pricing provider.
_CACHE_PRICING_PROVIDER: dict[tuple[str, str], str] = {
    ("claude-code", "opus"): "anthropic",
    ("claude-code", "sonnet"): "anthropic",
    ("claude-code", "fable-5"): "anthropic",
    # copilot-cli: both full model names (for existing session records) and short
    # aliases (for HARNESS_TIERS canonical keys after 2026-08-01 naming alignment).
    ("copilot-cli", "claude-opus-4.6"): "anthropic",
    ("copilot-cli", "opus"): "anthropic",
    ("copilot-cli", "claude-sonnet-4.6"): "anthropic",
    ("copilot-cli", "sonnet"): "anthropic",
    ("codex", "gpt-5.4"): "openai",
    ("codex", "gpt-5.5"): "openai",
    ("codex", "gpt-5.6-sol"): "openai",
    ("codex", "gpt-5.6-terra"): "openai",
    ("codex", "gpt-5.6-luna"): "openai",
    ("codex", "gpt-6-astra"): "openai",
    ("codex", "gpt-6.1-sol"): "openai",
    ("codex", "gpt-6.2-sol"): "openai",
    ("copilot-cli", "gpt-5.4"): "openai",
    ("gptme", "gpt-5.4"): "openai",
    ("gptme", "gpt-5.5"): "openai",
    ("gptme", "gpt-5.6-sol"): "openai",
    ("gptme", "gpt-5.6-terra"): "openai",
    ("gptme", "gpt-5.6-luna"): "openai",
    ("gptme", "gpt-6.1-sol"): "openai",
    ("gptme", "gpt-6.2-sol"): "openai",
    # Other models use explicit config rates or the regular-input fallback.
}

# Harnesses whose recorded ``input_tokens`` already INCLUDE cache reads.
# Codex maps OpenAI usage directly (input_tokens + cached_input_tokens, where
# the cached count is a subset of input), so token_count == input + output.
# gptme records exclude cache reads (token_count == input + output + cache_read).
# Without this, codex cached input was billed twice: once at full price inside
# input_tokens and again at the cache-read rate (2026-09-29: a gpt-5.6-sol run
# recorded $18.02 vs $6.88 actual-rate estimate).
_INPUT_INCLUDES_CACHE_READ: frozenset[str] = frozenset({"codex"})


def estimate_session_cost(
    harness: str,
    model: str,
    *,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_creation_tokens: int | None = None,
    cache_creation_1h_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    token_count: int | None = None,
    config: HarnessQuotaConfig | None = None,
) -> float | None:
    """Estimate standard list cost in USD from observed token breakdown.

    One-hour Anthropic writes are a subset of cache_creation_tokens. Without
    a valid split, use the standard short write rate for the entire count.

    Returns None if pricing is unknown or all token counts are None.
    Uses cache-aware pricing when available; falls back to treating
    cache tokens as regular input for providers without cache pricing.

    When only ``token_count`` is available (no i/o breakdown), applies
    a heuristic for Claude Code subscription-backed sessions: assumes
    all tokens are cache reads (validated at 99.9%+ for 1,104 CC
    sessions with full breakdowns).  See knowledge/research/
    2026-05-01-token-coverage-backfill-analysis.md.

    Args:
        config: Optional per-agent quota config.  When provided and its
            ``price_table`` is non-empty, that table is used for pricing
            instead of the module-level ``HARNESS_PRICE_USD_PER_1M``.
    """
    # A non-empty config.price_table replaces the module-level table outright
    # (not a merge) so a configured agent never inherits Bob's prices underneath
    # its own. Consistent with tps_table and model_routes.
    price_table = (
        config.price_table
        if (config is not None and config.price_table)
        else HARNESS_PRICE_USD_PER_1M
    )
    key = pricing_key_for_model(harness, model, config)
    prices = price_table.get(key)
    if prices is None:
        return None

    input_price, output_price = prices
    provider = _CACHE_PRICING_PROVIDER.get(key)
    if provider is None and harness == "claude-code":
        # Claude Code only serves Anthropic models, so a version missing from
        # the table above still gets Anthropic cache pricing.
        provider = "anthropic"
    # Preserve the requested version even when its base price comes from
    # a family row. Explicit version/family rates (including zero) win.
    version = resolve_cc_version(model) if harness == "claude-code" else key[1]
    sol = provider == "openai" and version in {"gpt-6.1-sol", "gpt-6.2-sol"}
    half_read = provider == "anthropic" and version in _CC_HALF_CACHE_READ_VERSIONS
    configured_cache_read_price = (
        config.cache_read_price_table.get((harness, version))
        if config is not None
        else None
    )
    if configured_cache_read_price is None and config is not None:
        # A versioned row with its own price but no cache rate of its own
        # keeps the family's configured cache rate (e.g. a free 0.0).
        family_key = (key[0], _cc_family(key[1])) if harness == "claude-code" else key
        configured_cache_read_price = config.cache_read_price_table.get(family_key)
    cache_read_price = configured_cache_read_price
    if cache_read_price is None:
        multiplier = (
            0.05 if sol or half_read else CACHE_READ_MULTIPLIER.get(provider or "", 1.0)
        )
        cache_read_price = input_price * multiplier

    inp = input_tokens or 0
    out = output_tokens or 0
    cache_create = cache_creation_tokens or 0
    cache_read = cache_read_tokens or 0

    if inp == 0 and out == 0 and cache_create == 0 and cache_read == 0:
        # Fallback: CC sessions where only token_count is available.
        # Empirical validation: 1,104 CC sessions with full breakdowns
        # show 99.9%+ of billed tokens are cache reads, so token_count
        # ≈ cache_read_tokens for these sessions.
        if token_count and token_count > 0 and _is_subscription_backed(key):
            # A provider heuristic or an explicit configured rate both price the
            # cache-read-dominated token_count. A subscription model with neither
            # stays unknown rather than guessing at the full input price.
            if provider or configured_cache_read_price is not None:
                cost_usd = (token_count * cache_read_price) / 1_000_000
                return round(cost_usd, 6)
        return None

    cache_create_rate = (
        1.25 if sol else CACHE_CREATION_MULTIPLIER.get(provider or "", 1.0)
    )
    hour_writes = cache_creation_1h_tokens or 0
    if provider != "anthropic" or not 0 <= hour_writes <= cache_create:
        hour_writes = 0

    if harness in _INPUT_INCLUDES_CACHE_READ:
        # Codex records map OpenAI usage directly: ``input_tokens`` already
        # include cache reads, so the total is input + output and cache reads
        # must be moved out of ``inp`` before pricing. A record carrying the
        # gptme-style breakdown (input EXCLUDES cache reads, total is
        # input + output + cache_read) must not be adjusted, or it undercounts.
        #
        # The two breakdowns differ by exactly ``cache_read``, so classify by
        # whether the recorded total sits within that distance of the gptme
        # total. A total far from both (e.g. an inconsistent field) falls back
        # to the harness invariant; ``token_count`` is optional and absent in
        # some records, which also falls back to the invariant.
        # Evidence: all 252 codex ledger rows with cache reads have
        # token_count == input + output (checked 2026-09-29).
        gptme_style_breakdown = (
            token_count is not None
            and cache_read > 0
            and abs(token_count - (inp + out + cache_read)) < cache_read
        )
        if not gptme_style_breakdown:
            inp = max(0, inp - cache_read)

    cost_usd = (
        inp * input_price
        + out * output_price
        + (cache_create - hour_writes) * input_price * cache_create_rate
        + hour_writes * input_price * 2
        + cache_read * cache_read_price
    ) / 1_000_000

    return round(cost_usd, 6)


# Backends where quota pressure should be translated into effective cost. API
# models already pay real marginal dollars, but subscription-backed models need
# a synthetic pressure term once quota gets tight.
def _is_subscription_backed(key: tuple[str, str]) -> bool:
    """Whether a pricing key belongs to a subscription pool.

    A configured versioned Claude Code row (``opus-5``) selects that version as
    the pricing key; it is in the same pool as its family, even when the set
    below does not list the version yet.
    """
    if key in SUBSCRIPTION_BACKED_MODELS:
        return True
    harness, model = key
    return (
        harness == "claude-code"
        and (harness, _cc_family(model)) in SUBSCRIPTION_BACKED_MODELS
    )


SUBSCRIPTION_BACKED_MODELS: set[tuple[str, str]] = {
    ("claude-code", "opus"),
    ("claude-code", "opus-5-5"),  # 2026-09-22: same Claude Max pool as opus
    ("claude-code", "sonnet"),
    ("claude-code", "sonnet-5-5"),
    ("claude-code", "haiku"),
    ("claude-code", "fable-5"),
    ("claude-code", "fable-5-1"),
    ("claude-code", "fable-5-2"),
    ("grok-build", "grok-build"),
    # The grok CLI runs on the SuperGrok subscription whichever model it picks.
    ("grok-build", "grok-4.5"),
    ("grok-build", "grok-4.6"),
    ("grok-build", "grok-4.7"),
    ("codex", "gpt-5.4"),
    ("codex", "gpt-5.5"),
    ("codex", "gpt-5.6-sol"),
    ("codex", "gpt-5.6-terra"),
    ("codex", "gpt-5.6-luna"),
    # GPT-6 family: same ChatGPT subscription pool as gpt-5.x.
    ("codex", "gpt-6-astra"),
    ("codex", "gpt-6.1-sol"),
    ("codex", "gpt-6.2-sol"),
    # copilot-cli: both full model name (for pricing-table lookups from existing
    # session records, where model="claude-sonnet-4.6") and short alias (to match
    # HARNESS_TIERS canonical keys after the 2026-08-01 naming alignment). Once
    # harness-quota.toml and dispatch scripts are updated to short aliases, the
    # full-name entries below can be removed.
    ("copilot-cli", "claude-opus-4.6"),
    ("copilot-cli", "opus"),
    ("copilot-cli", "claude-sonnet-4.6"),
    ("copilot-cli", "sonnet"),
    ("copilot-cli", "gpt-5.4"),
    ("gptme", "gpt-5.4"),
    ("gptme", "gpt-5.5"),
    ("gptme", "gpt-5.6-sol"),
    ("gptme", "gpt-5.6-terra"),
    ("gptme", "gpt-5.6-luna"),
    ("gptme", "gpt-6.1-sol"),
    ("gptme", "gpt-6.2-sol"),
}

# Tier ordering for scoring
TIER_RANK = {"high": 3, "medium": 2, "low": 1, "retired": 0}

# --- Duration-based token estimation ---
# Median tokens per second from sessions where both duration and token_count
# are available. Used as a fallback when token data is missing, enabling
# near-100% cost estimation coverage (up from ~35%).
# Source: analysis of 2,253 sessions across all (harness, model) pairs
# with >= 10 data points. See knowledge/research/2026-05-01-token-coverage-backfill-analysis.md
# Per-agent data — supplied via harness-quota.toml ([tps.*]) into
# HarnessQuotaConfig.tps_table. Ships EMPTY (no agent's config in the package).
TOKENS_PER_SECOND: dict[tuple[str, str], float] = {}


def estimate_tokens_from_duration(
    harness: str,
    model: str,
    duration_seconds: int,
    *,
    config: HarnessQuotaConfig | None = None,
) -> int | None:
    """Estimate token count from session duration.

    Returns None when no TPS data is available for this (harness, model) pair
    or when duration is zero/negative.

    Args:
        config: Optional per-agent quota config.  When provided and its
            ``tps_table`` is non-empty, that table is used instead of the
            module-level ``TOKENS_PER_SECOND``.
    """
    if duration_seconds <= 0:
        return None
    # Replace (not merge) the module-level table when config provides one — see
    # estimate_session_cost for the rationale (no Bob-data leak into agents).
    tps_table = (
        config.tps_table
        if (config is not None and config.tps_table)
        else TOKENS_PER_SECOND
    )
    if harness == "claude-code":
        # Throughput rows are independent of prices: prefer the configured
        # explicit version, then fall back to its family.
        resolved = resolve_cc_version(model)
        tps = tps_table.get((harness, resolved))
        if tps is None:
            tps = tps_table.get((harness, _cc_family(resolved)))
    else:
        tps = tps_table.get(pricing_key_for_model(harness, model, config))
    if tps is None:
        tps = tps_table.get((harness, model))
    if tps is None:
        return None
    return int(duration_seconds * tps)


# --- Quota source classification ---
# Which quota pool each gptme model draws from.
# Used by check-quota.py to know how to check availability.
# "openrouter" = OpenRouter API key with daily $ limit
# "chatgpt" = ChatGPT subscription (separate pool)
# Claude Code models don't appear here (they use CC subscription checks).
# Per-agent data — supplied via harness-quota.toml ([quota_sources]) into
# HarnessQuotaConfig.quota_sources. Ships EMPTY. openrouter_models() /
# local_models() read the passed config; this default is the unconfigured case.
GPTME_QUOTA_SOURCE: dict[str, str] = {}


# --- Provider-qualified model strings ---
# Maps short model names to full provider-prefixed strings for gptme.
# Per-agent data — supplied via harness-quota.toml ([model_routes]) into
# HarnessQuotaConfig.model_routes. Ships EMPTY; resolve_gptme_model() and
# pricing_key_for_model() read the passed config.
GPTME_MODEL_ROUTES: dict[str, str] = {}


# --- Claude Code model identity (explicit versions only) ---
# Anthropic's CLI aliases (opus/sonnet/haiku/fable) FLOAT: they silently move to
# the newest model. Probed 2026-09-29 (`claude -p --model X`, modelUsage keys):
# opus -> claude-opus-5-5, sonnet -> claude-sonnet-5-5, fable -> claude-fable-5-1,
# haiku -> claude-haiku-4-5-20251001 — while this table still believed
# opus-4-8 / sonnet-4-6 / fable-5. Sessions dispatched with a bare alias ran
# unvalidated models and were keyed/credited to the wrong arm.
#
# Rules:
#   1. Never pass a floating alias to `claude --model`; dispatch the exact id
#      from ``cc_dispatch_model_id`` instead.
#   2. Never key a bandit arm by a floating alias; ``resolve_cc_version`` maps
#      any name to an explicit versioned suffix.
#   3. ``CC_ALIAS_PINS`` is the ONE human-edited place where an alias concept
#      ("the validated Opus") maps to a version. It says what the alias MEANS
#      for us, not what Anthropic currently resolves it to. Bump a pin only
#      after that model's succession window has validated it. An alias-drift
#      probe (agent-side) alerts when Anthropic moves an alias.
#
# Historical gotcha (2026-04-17, ErikBjare/bob#614): don't couple a pin bump to
# a blanket arm migration — let the new arm accumulate its own evidence.

#: Versioned arm suffix -> exact model id accepted by ``claude --model``.
#: CC rejects most short forms (``opus-5-5``, ``fable-5-1`` -> unrecognized_model),
#: so dispatch always uses the full id.
CC_MODEL_IDS: dict[str, str] = {
    "opus-4-6": "claude-opus-4-6",
    "opus-4-7": "claude-opus-4-7",
    "opus-4-8": "claude-opus-4-8",
    "opus-5": "claude-opus-5",
    "opus-5-5": "claude-opus-5-5",
    "sonnet-4-5": "claude-sonnet-4-5",
    "sonnet-4-6": "claude-sonnet-4-6",
    "sonnet-5": "claude-sonnet-5",
    "sonnet-5-5": "claude-sonnet-5-5",
    "haiku-4-5": "claude-haiku-4-5-20251001",
    "haiku-5-5": "claude-haiku-5-5",
    "fable-5": "claude-fable-5",
    "fable-5-1": "claude-fable-5-1",
}

#: Floating CLI alias -> the VALIDATED versioned suffix it means for us.
#: Human-edited pins; see rule 3 above. (2026-09-29: opus-5-5 and sonnet-5-5 are
#: in succession windows and not yet validated; fable-5 is retired in favour of
#: fable-5-1. 2026-10-10: haiku pin bumped to haiku-5-5 — the 2026-10-08 canary
#: rejection was a reranker max_tokens=200 issue; fixed to 1000 + replay passed.
#: ErikBjare/bob#1378.)
CC_ALIAS_PINS: dict[str, str] = {
    "opus": "opus-5",
    "sonnet": "sonnet-4-6",
    "haiku": "haiku-5-5",
    "fable": "fable-5-1",
}

#: CLI aliases that float with Anthropic's latest release.
FLOATING_CC_ALIASES: frozenset[str] = frozenset(CC_ALIAS_PINS)

#: Back-compat view: every accepted short name -> versioned suffix.
CC_MODEL_VERSIONS: dict[str, str] = {
    **{version: version for version in CC_MODEL_IDS},
    **CC_ALIAS_PINS,
}

_CC_FAMILY_VERSION_RE = re.compile(r"^(opus|sonnet|haiku|fable)-\d[\d.-]*$")


def openrouter_models(config: HarnessQuotaConfig | None = None) -> list[str]:
    """Return list of gptme models that use OpenRouter quota.

    Reads ``config.quota_sources`` when provided (per-agent), else falls back to
    the module-level ``GPTME_QUOTA_SOURCE``.
    """
    sources = (
        config.quota_sources
        if (config is not None and config.quota_sources)
        else GPTME_QUOTA_SOURCE
    )
    return [m for m, src in sources.items() if src == "openrouter"]


def gptme_openrouter_context(
    model: str, config: HarnessQuotaConfig | None = None
) -> str:
    """Return the OpenRouter key context an autonomous gptme call uses for model.

    When ``config.openrouter_key_contexts`` is provided, look up the model there,
    falling back to its ``"default"`` entry (or ``"autonomous"``). Without config,
    use the legacy rule: deepseek models swap to the dedicated
    ``autonomous_deepseek`` key (separate $/day budget) so their quota is isolated
    from the shared ``autonomous`` key.
    """
    if config is not None and config.openrouter_key_contexts:
        ctx = config.openrouter_key_contexts
        return ctx.get(model, ctx.get("default", "autonomous"))
    if "deepseek" in model:
        return "autonomous_deepseek"
    return "autonomous"


def local_models(config: HarnessQuotaConfig | None = None) -> list[str]:
    """Return list of gptme models served by local inference (LM Studio).

    Reads ``config.quota_sources`` when provided, else ``GPTME_QUOTA_SOURCE``.
    """
    sources = (
        config.quota_sources
        if (config is not None and config.quota_sources)
        else GPTME_QUOTA_SOURCE
    )
    return [m for m, src in sources.items() if src == "local"]


def resolve_gptme_model(
    short_name: str, config: HarnessQuotaConfig | None = None
) -> str:
    """Resolve short model name to provider-qualified string for gptme."""
    routes = (
        config.model_routes
        if (config is not None and config.model_routes)
        else GPTME_MODEL_ROUTES
    )
    return routes.get(short_name, short_name)


COPILOT_MODEL_ALIASES: dict[str, str] = {
    "claude-opus-4": "opus",
    "claude-opus-4.6": "opus",
    "claude-sonnet-4": "sonnet",
    "claude-sonnet-4.6": "sonnet",
}


def resolve_copilot_version(model: str) -> str:
    """Normalize copilot-cli model name to its canonical short form.

    Copilot uses Claude model names (claude-opus-4.6) but the bandit state
    tracks them as short aliases (opus) to prevent signal fragmentation.
    Idempotent for already-short inputs and non-Claude models.

    Examples:
        resolve_copilot_version("claude-opus-4.6")    -> "opus"
        resolve_copilot_version("claude-sonnet-4.6")  -> "sonnet"
        resolve_copilot_version("gpt-5.4")            -> "gpt-5.4"
        resolve_copilot_version("opus")               -> "opus"
    """
    return COPILOT_MODEL_ALIASES.get(model.lower().strip(), model.lower().strip())


def resolve_cc_version(model: str) -> str:
    """Resolve a Claude Code model name to its explicit versioned arm suffix.

    Handles floating aliases (via ``CC_ALIAS_PINS``), the ``claude-`` prefix,
    dotted versions (``claude-opus-4.6``) and concrete dated model IDs
    (``claude-opus-4-7-20251014``). Idempotent for already-versioned inputs.
    Unknown inputs pass through unchanged.

    Examples:
        resolve_cc_version("opus")                      -> "opus-5"  (pinned)
        resolve_cc_version("opus-4-7")                  -> "opus-4-7"
        resolve_cc_version("claude-opus-4-7")           -> "opus-4-7"
        resolve_cc_version("claude-opus-4-7-20251014")  -> "opus-4-7"
        resolve_cc_version("claude-opus-4.6")           -> "opus-4-6"
    """

    m = model.lower().strip()
    if m.startswith("claude-"):
        m = m[len("claude-") :]
    # Strip trailing YYYYMMDD date suffix from concrete model IDs
    m = re.sub(r"-\d{8}$", "", m)
    if _CC_FAMILY_VERSION_RE.match(m):
        # Dotted form (copilot-style "opus-4.6") -> dashed arm form.
        return m.replace(".", "-")
    return CC_ALIAS_PINS.get(m, m)


def cc_dispatch_model_id(model: str) -> str:
    """Return the exact, non-floating model id to pass to ``claude --model``.

    Any accepted name (floating alias, short versioned arm suffix, full id,
    dated id) maps to an explicit versioned id, so a dispatch can never run
    whatever Anthropic's alias currently points at. Unregistered but
    explicitly-versioned Claude names (``opus-5-7``) map to ``claude-<version>``;
    non-Claude names pass through unchanged.

    Examples:
        cc_dispatch_model_id("opus")        -> "claude-opus-5"  (pinned)
        cc_dispatch_model_id("opus-5-5")    -> "claude-opus-5-5"
        cc_dispatch_model_id("haiku")       -> "claude-haiku-5-5"
        cc_dispatch_model_id("claude-opus-4-7-20251014") -> "claude-opus-4-7-20251014"
    """
    raw = model.strip()
    version = resolve_cc_version(raw)
    if version in CC_MODEL_IDS:
        # Preserve an explicit dated snapshot the caller asked for.
        if re.search(r"-\d{8}$", raw) and raw.lower().startswith("claude-"):
            return raw.lower()
        return CC_MODEL_IDS[version]
    if _CC_FAMILY_VERSION_RE.match(version):
        return f"claude-{version}"
    return raw


def is_floating_cc_alias(model: str) -> bool:
    """True when ``model`` is a CLI alias that floats with Anthropic's latest."""
    m = model.lower().strip()
    if m.startswith("claude-"):
        m = m[len("claude-") :]
    return m in FLOATING_CC_ALIASES
