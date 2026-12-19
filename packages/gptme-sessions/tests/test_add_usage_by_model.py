"""Per-model child usage folding (gptme-contrib#3396 P1)."""

from __future__ import annotations

from gptme_sessions.subagent_summary import _add_usage_by_model


def test_cache_only_does_not_blend_token_count() -> None:
    """Cache-only children already have typed keys; token_count would double-price."""
    by_model: dict[str, dict[str, int]] = {}
    _add_usage_by_model(
        by_model,
        {"model": "claude-haiku-4-5", "cache_read_tokens": 1000, "total_tokens": 1000},
        1000,
    )
    assert by_model == {"claude-haiku-4-5": {"cache_read_tokens": 1000}}


def test_blended_total_without_split() -> None:
    by_model: dict[str, dict[str, int]] = {}
    _add_usage_by_model(by_model, {"model": "unknown", "total_tokens": 500}, 500)
    assert by_model == {"unknown": {"token_count": 500}}
