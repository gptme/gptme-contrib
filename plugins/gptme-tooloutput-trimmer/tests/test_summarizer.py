"""Tests for the tool-output summarization pass."""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gptme.message import Message

# Add plugin source to path once at module load.
_plugin_src = str(Path(__file__).parent.parent / "src")
if _plugin_src not in sys.path:
    sys.path.insert(0, _plugin_src)

import pytest  # noqa: E402
from tooloutput_trimmer.hooks.summarizer import (  # noqa: E402
    SUMMARIZED_STUB,
    _build_summarization_context,
    _call_summarizer,
    _find_evictable_tool_output_indices,
    apply_summarization,
    generation_pre_hook,
    get_summarizer_config,
)
from tooloutput_trimmer.hooks.trimmer import (  # noqa: E402
    SUMMARIZATION_MARKER,
    TrimmerConfig,
)


def _msg(role: str, content: str, **kwargs: object) -> Message:
    return Message(role, content, timestamp=datetime.now(timezone.utc), **kwargs)


def _big_shell_output(name: str = "ls", repeats: int = 200) -> str:
    body = "\n".join(f"line-{i}" for i in range(repeats))
    return f"Ran command: `{name}`\n{body}"


def _make_config(
    *,
    enabled: bool = True,
    summarize_enabled: bool = False,
    plugin_settings: dict[str, object] | None = None,
) -> SimpleNamespace:
    plugin_cfg: dict[str, object] = {
        "tooloutput_trimmer": {
            "max_output_chars": 200,
            "recent_turns": 1,
            "preview_chars": 40,
            "pressure_chars": 1_000,
        }
    }
    if summarize_enabled:
        plugin_cfg["tooloutput_trimmer"]["summarize"] = True  # type: ignore[assignment]
    if plugin_settings:
        plugin_cfg["tooloutput_trimmer"].update(plugin_settings)  # type: ignore[assignment]
    return SimpleNamespace(
        get_env_bool=lambda key: (
            enabled if key == "GPTME_READ_TIME_TRIMMER" else None
        ),
        user=SimpleNamespace(plugin={}),
        project=SimpleNamespace(plugin=plugin_cfg),
    )


def test_find_evictable_finds_old_tool_outputs() -> None:
    """Evictable indices should include tool outputs before recency cutoff."""
    messages = [
        _msg("user", "u0"),
        _msg("assistant", "a0"),
        _msg("system", _big_shell_output("old1")),
        _msg("user", "u1"),
        _msg("assistant", "a1"),
        _msg("system", _big_shell_output("old2")),
        _msg("user", "u2"),
        _msg("assistant", "a2"),
    ]
    config = TrimmerConfig(
        enabled=True,
        max_output_chars=200,
        recent_turns=1,
        preview_chars=40,
        pressure_chars=10_000,
    )
    evictable = _find_evictable_tool_output_indices(messages, config)
    # Only 1 recent turn means cutoff is at the last assistant position.
    # old1 (idx 2) and old2 (idx 5) are before that cutoff.
    assert 2 in evictable
    assert 5 in evictable


def test_find_evictable_empty_when_no_cutoff() -> None:
    """When messages fit within recency window, nothing is evictable."""
    messages = [
        _msg("user", "u0"),
        _msg("assistant", "a0"),
        _msg("system", _big_shell_output("recent")),
        _msg("user", "u1"),
        _msg("assistant", "a1"),
    ]
    config = TrimmerConfig(
        enabled=True,
        max_output_chars=200,
        recent_turns=5,  # larger than assistant count
        preview_chars=40,
        pressure_chars=10_000,
    )
    assert _find_evictable_tool_output_indices(messages, config) == []


def _default_trimmer_config(
    recent_turns: int = 1,
) -> TrimmerConfig:
    return TrimmerConfig(
        enabled=True,
        max_output_chars=200,
        recent_turns=recent_turns,
        preview_chars=40,
        pressure_chars=10_000,
    )


def test_apply_summarization_noop_when_disabled() -> None:
    """When summarization is disabled, no changes are made."""
    messages = [
        _msg("user", "u0"),
        _msg("assistant", "a0"),
        _msg("system", _big_shell_output("old")),
        _msg("user", "u1"),
        _msg("assistant", "a1"),
    ]
    with patch(
        "tooloutput_trimmer.hooks.summarizer.get_config",
        return_value=_make_config(summarize_enabled=False),
    ):
        rewritten, did_summarize = apply_summarization(
            messages,
            trimmer_config=_default_trimmer_config(),
        )
    assert not did_summarize
    assert len(rewritten) == len(messages)


def test_apply_summarization_skips_when_summarizer_fails() -> None:
    """When the summarizer LLM call fails, fall back to no summarization."""
    messages = [
        _msg("user", "u0"),
        _msg("assistant", "a0"),
        _msg("system", _big_shell_output("old")),
        _msg("user", "u1"),
        _msg("assistant", "a1"),
    ]

    with patch(
        "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
        return_value=None,
    ):
        with patch(
            "tooloutput_trimmer.hooks.summarizer.get_config",
            return_value=_make_config(summarize_enabled=True),
        ):
            rewritten, did_summarize = apply_summarization(
                messages,
                trimmer_config=_default_trimmer_config(),
            )

    assert not did_summarize
    assert len(rewritten) == len(messages)


def test_apply_summarization_replaces_evicted_pairs_with_summary() -> None:
    """When summarization succeeds, W evicted pairs are replaced with a summary
    message."""
    messages = [
        _msg("user", "u0"),
        _msg("assistant", "a0"),
        _msg("system", _big_shell_output("old1")),
        _msg("user", "u1"),
        _msg("system", _big_shell_output("old2")),
        _msg("assistant", "a1"),
        _msg("user", "u2"),
        _msg("assistant", "a2"),
    ]

    with patch(
        "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
        return_value=SimpleNamespace(full="openai/gpt-4o"),
    ):
        with patch(
            "tooloutput_trimmer.hooks.summarizer._call_summarizer",
            return_value="- Executed command: found result\n- Task-level progress: done",
        ):
            with patch(
                "tooloutput_trimmer.hooks.summarizer.get_config",
                return_value=_make_config(summarize_enabled=True),
            ):
                rewritten, did_summarize = apply_summarization(
                    messages,
                    trimmer_config=_default_trimmer_config(),
                )

    assert did_summarize
    # Evicted pairs at idx 2 and idx 4 → replaced with 1 summary at idx 2
    # New order: idx 2 = summary, idx 3 = u1, idx 4 = a1 (was idx 5),
    # idx 5 = u2 (was idx 6), idx 6 = a2 (was idx 7) = total 7
    assert len(rewritten) == len(messages) - 1

    # The summary message is at position 2 (the first evicted position)
    assert rewritten[2].content.startswith(SUMMARIZATION_MARKER)
    assert "Executed command" in rewritten[2].content

    # Recent messages should be unaffected
    assert rewritten[4].content == "a1"  # a1, was at idx 5, shifted to idx 4
    assert rewritten[5].content == "u2"  # u2, was at idx 6, shifted to idx 5
    assert rewritten[6].content == "a2"  # a2, was at idx 7, shifted to idx 6


def test_apply_summarization_noop_when_no_evictable_pairs() -> None:
    """When no tool outputs are beyond the recency window, no-op."""
    messages = [
        _msg("user", "u0"),
        _msg("assistant", "a0"),
        _msg("system", _big_shell_output("recent")),
        _msg("user", "u1"),
        _msg("assistant", "a1"),
    ]
    # Use recent_turns=3 to keep the single tool output within the window
    tc = _default_trimmer_config(recent_turns=3)

    with patch(
        "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
        return_value=SimpleNamespace(full="openai/gpt-4o"),
    ):
        with patch(
            "tooloutput_trimmer.hooks.summarizer.get_config",
            return_value=_make_config(summarize_enabled=True),
        ):
            rewritten, did_summarize = apply_summarization(
                messages,
                trimmer_config=tc,
            )

    assert not did_summarize
    assert len(rewritten) == len(messages)


def test_build_summarization_context_includes_tool_call_and_output() -> None:
    """Context should include the preceding assistant message and tool output."""
    messages = [
        _msg("user", "u0"),
        _msg("assistant", "check files"),
        _msg("system", _big_shell_output("ls", repeats=210)),
        _msg("user", "u1"),
        _msg("assistant", "read config"),
        _msg("system", _big_shell_output("cat config.py", repeats=210)),
        _msg("user", "u2"),
        _msg("assistant", "a2"),
    ]
    config = TrimmerConfig(
        enabled=True,
        max_output_chars=200,
        recent_turns=1,
        preview_chars=40,
        pressure_chars=10_000,
    )
    evictable = _find_evictable_tool_output_indices(messages, config)
    context = _build_summarization_context(messages, evictable, window=2)

    assert "Tool call: check files" in context
    assert "Tool call: read config" in context
    assert "Tool output: Ran command: `ls`" in context
    assert "Tool output: Ran command: `cat config.py`" in context


def test_call_summarizer_returns_none_on_failure() -> None:
    """When the summarizer LLM call fails, return None."""
    with patch(
        "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
        return_value=SimpleNamespace(full="openai/gpt-4o"),
    ):
        with patch(
            "tooloutput_trimmer.hooks.summarizer._chat_complete",
            side_effect=RuntimeError("API error"),
        ):
            result = _call_summarizer("some context")
    assert result is None


def test_get_summarizer_config_defaults() -> None:
    """Defaults should be disabled with window=3."""
    with patch(
        "tooloutput_trimmer.hooks.summarizer.get_config",
        return_value=SimpleNamespace(
            get_env_bool=lambda key: None,
            user=SimpleNamespace(plugin={}),
            project=SimpleNamespace(plugin={}),
        ),
    ):
        config = get_summarizer_config()

    assert config.enabled is False
    assert config.window == 3


def test_get_summarizer_config_from_env() -> None:
    """GPTME_SUMMARIZE_TOOL_OUTPUTS env var should enable summarization."""
    with patch(
        "tooloutput_trimmer.hooks.summarizer.get_config",
        return_value=SimpleNamespace(
            get_env_bool=lambda key: (
                True if key == "GPTME_SUMMARIZE_TOOL_OUTPUTS" else None
            ),
            user=SimpleNamespace(plugin={}),
            project=SimpleNamespace(plugin={}),
        ),
    ):
        config = get_summarizer_config()

    assert config.enabled is True


def test_apply_summarization_respects_window_limit() -> None:
    """Only W most recent evicted pairs should be summarized, not all."""
    # Create messages with 4 evictable tool outputs
    messages = [
        _msg("user", "u0"),
        _msg("assistant", "a0"),
        _msg("system", _big_shell_output("old1")),
        _msg("user", "u1"),
        _msg("system", _big_shell_output("old2")),
        _msg("user", "u2"),
        _msg("system", _big_shell_output("old3")),
        _msg("user", "u3"),
        _msg("system", _big_shell_output("old4")),
        _msg("assistant", "a1"),
        _msg("user", "u4"),
        _msg("assistant", "a2"),
    ]

    with patch(
        "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
        return_value=SimpleNamespace(full="openai/gpt-4o"),
    ):
        with patch(
            "tooloutput_trimmer.hooks.summarizer._call_summarizer",
            return_value="- Summary of latest evicted",
        ):
            with patch(
                "tooloutput_trimmer.hooks.summarizer.get_config",
                return_value=_make_config(summarize_enabled=True),
            ):
                rewritten, did_summarize = apply_summarization(
                    messages,
                    trimmer_config=_default_trimmer_config(),
                )

    assert did_summarize
    # W=3, evicted=[2,4,6,8], recent_evicted=[4,6,8] (3 most recent)
    # Indices 4,6,8 → replaced with 1 summary at idx 4
    # Net: -2 messages (12 → 10)
    # Oldest evicted pair (idx 2) stays as-is
    assert len(rewritten) == len(messages) - 2

    # Summary should be at position 4 (the first of the 3 evicted recent pairs)
    assert rewritten[4].content.startswith(SUMMARIZATION_MARKER)

    # The oldest evicted pair (idx 2) should still be there as-is
    assert rewritten[2].content == messages[2].content


def test_generation_pre_hook_noop_when_bypass_env_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When GPTME_TRIM_BYPASS is set the summarizer hook must not fire."""
    monkeypatch.setenv("GPTME_TRIM_BYPASS", "1")

    messages = [
        _msg("user", "u0"),
        _msg("assistant", "a0"),
        _msg("system", _big_shell_output("bypass-test")),
        _msg("user", "u1"),
        _msg("assistant", "a1"),
    ]
    original = list(messages)

    # generation_pre_hook is a generator; exhaust it
    list(generation_pre_hook(messages, model="test-model"))

    # messages must be unchanged — no LLM call, no summarization
    assert messages == original


def test_call_summarizer_memoizes_unchanged_source() -> None:
    """An unchanged (context, model) source must invoke the LLM only once.

    Phase 1.2 regression: preparation runs twice over the same stored log must
    reuse the cached summary instead of re-calling the summarizer LLM. Without
    memoization the two calls below would invoke `_chat_complete` twice.
    """
    calls: list[str] = []

    def fake_chat_complete(
        messages: list[object], model: str, tools: object = None, **kwargs: object
    ) -> tuple[str, object]:
        calls.append(model)
        return "- Executed command: found result\n- Task-level progress: done", None

    with patch("tooloutput_trimmer.hooks.summarizer._SUMMARY_CACHE", {}):
        with patch(
            "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
            return_value=SimpleNamespace(full="openai/gpt-4o"),
        ):
            with patch(
                "tooloutput_trimmer.hooks.summarizer._chat_complete",
                side_effect=fake_chat_complete,
            ):
                first = _call_summarizer("unchanged-context-source")
                second = _call_summarizer("unchanged-context-source")

    assert first == second
    assert first == "- Executed command: found result\n- Task-level progress: done"
    # The summarizer LLM must run exactly once for an unchanged source.
    assert calls == ["openai/gpt-4o"]


def test_call_summarizer_memoize_is_model_scoped() -> None:
    """The memo key must include model identity: a different model re-calls."""
    calls: list[str] = []

    def fake_chat_complete(
        messages: list[object], model: str, tools: object = None, **kwargs: object
    ) -> tuple[str, object]:
        calls.append(model)
        return f"summary from {model}", None

    def run_with_model(model: str) -> str | None:
        with patch(
            "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
            return_value=SimpleNamespace(full=model),
        ):
            with patch(
                "tooloutput_trimmer.hooks.summarizer._chat_complete",
                side_effect=fake_chat_complete,
            ):
                return _call_summarizer("same-source")

    with patch(
        "tooloutput_trimmer.hooks.summarizer._SUMMARY_CACHE",
        {},
    ):
        a = run_with_model("openai/gpt-4o")
        b = run_with_model("openai/gpt-4o")
        c = run_with_model("anthropic/claude-4")

    assert a == "summary from openai/gpt-4o"
    assert b == "summary from openai/gpt-4o"
    assert c == "summary from anthropic/claude-4"
    # Same model twice (1 call), different model once (1 call) = 2 total.
    assert calls == ["openai/gpt-4o", "anthropic/claude-4"]


def test_call_summarizer_memoize_is_source_scoped() -> None:
    """The memo key must include source content: a changed source re-calls."""
    calls: list[str] = []

    def fake_chat_complete(
        messages: list[object], model: str, tools: object = None, **kwargs: object
    ) -> tuple[str, object]:
        calls.append("call")
        return "- summary", None

    with patch(
        "tooloutput_trimmer.hooks.summarizer._SUMMARY_CACHE",
        {},
    ):
        with patch(
            "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
            return_value=SimpleNamespace(full="openai/gpt-4o"),
        ):
            with patch(
                "tooloutput_trimmer.hooks.summarizer._chat_complete",
                side_effect=fake_chat_complete,
            ):
                _call_summarizer("source-one")
                _call_summarizer("source-one")  # cached
                _call_summarizer("source-two")  # different source -> re-call

    assert calls == ["call", "call"]


def test_call_summarizer_whitespace_response_not_cached() -> None:
    """A whitespace-only LLM response must not be cached.

    A transient whitespace response (e.g. '\\n') must not permanently poison the
    cache: the next call for the same source must still invoke the LLM and can
    recover with a real summary.
    """
    calls: list[str] = []
    responses = ["\n", "- Real summary: result found"]

    def fake_chat_complete(
        messages: list[object], model: str, tools: object = None, **kwargs: object
    ) -> tuple[str, object]:
        calls.append("call")
        return responses.pop(0), None

    with patch(
        "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
        return_value=SimpleNamespace(full="openai/gpt-4o"),
    ):
        with patch(
            "tooloutput_trimmer.hooks.summarizer._chat_complete",
            side_effect=fake_chat_complete,
        ):
            with patch(
                "tooloutput_trimmer.hooks.summarizer._SUMMARY_CACHE",
                {},
            ):
                first = _call_summarizer("source")  # whitespace → None, not cached
                second = _call_summarizer("source")  # re-calls LLM → real summary

    assert first is None  # whitespace response must not be returned
    assert second == "- Real summary: result found"
    assert len(calls) == 2  # LLM invoked twice — cache was not poisoned


def test_cache_summary_evicts_when_full() -> None:
    """When the cache is at capacity, inserting a new key evicts one entry.

    Exercises the eviction branch in _cache_summary (line 105) which is
    unreachable under normal test conditions because _SUMMARY_CACHE_MAX is 64.
    """
    from tooloutput_trimmer.hooks.summarizer import _cache_summary, _cached_summary

    with patch("tooloutput_trimmer.hooks.summarizer._SUMMARY_CACHE", {}):
        with patch("tooloutput_trimmer.hooks.summarizer._SUMMARY_CACHE_MAX", 2):
            _cache_summary("ctx-a", "model", "summary-a")
            _cache_summary("ctx-b", "model", "summary-b")
            # Cache is now full; inserting a third key must evict one entry.
            _cache_summary("ctx-c", "model", "summary-c")

            # The new entry must be present.
            assert _cached_summary("ctx-c", "model") == "summary-c"
            # Total entries must not exceed the (patched) max.
            from tooloutput_trimmer.hooks.summarizer import _SUMMARY_CACHE

            assert len(_SUMMARY_CACHE) <= 2


def test_apply_summarization_cache_misses_when_tail_changes() -> None:
    """Cache must miss when full content changes beyond the truncated preview.

    P1 regression: if a tool output grows past the 1000-char preview boundary,
    the truncated context string is identical, so a naive hash of context alone
    returns a stale cached summary. The cache key must be derived from the full
    message content so any change in the tail triggers a re-call.
    """
    calls: list[str] = []

    def fake_chat_complete(
        messages: list[object], model: str, tools: object = None, **kwargs: object
    ) -> tuple[str, object]:
        calls.append("call")
        return f"- summary #{len(calls)}", None

    # Build tool outputs that share the first 1000 chars but differ in the tail.
    # _build_summarization_context only uses output_preview[:1000], so the naive
    # cache key would treat them as identical. We want to prove the full-content
    # key distinguishes them correctly.
    # Requires content > max_output_chars (200) so the message is evictable, AND
    # > 1000 chars so the tail-difference falls outside the truncation boundary.
    shared_body = "\n".join(f"line-{i:04d}" for i in range(150))  # ~1500 chars
    content_a = f"Ran command: `ls`\n{shared_body}\nTAIL=AAA"
    content_b = f"Ran command: `ls`\n{shared_body}\nTAIL=BBB"

    # _default_trimmer_config uses max_output_chars=200 — content exceeds this
    tc = _default_trimmer_config()

    def _run(tool_content: str) -> None:
        messages = [
            _msg("user", "u"),
            _msg("assistant", "a0"),
            _msg("system", tool_content),
            _msg("user", "u1"),
            _msg("assistant", "a1"),
        ]
        apply_summarization(messages, trimmer_config=tc)

    with patch("tooloutput_trimmer.hooks.summarizer._SUMMARY_CACHE", {}):
        with patch(
            "tooloutput_trimmer.hooks.summarizer.get_default_model_summary",
            return_value=SimpleNamespace(full="openai/gpt-4o"),
        ):
            with patch(
                "tooloutput_trimmer.hooks.summarizer._chat_complete",
                side_effect=fake_chat_complete,
            ):
                with patch(
                    "tooloutput_trimmer.hooks.summarizer.get_config",
                    return_value=_make_config(summarize_enabled=True),
                ):
                    _run(content_a)  # first call — populates cache
                    _run(content_a)  # same full content — cache hit, no LLM call
                    _run(
                        content_b
                    )  # tail differs — full-content key differs → cache miss

    # LLM should have been called twice: once for content_a, once for content_b
    assert len(calls) == 2, f"expected 2 LLM calls, got {len(calls)}"


def test_apply_summarization_keeps_a_result_for_every_tool_call() -> None:
    """A dropped result would leave its call unanswered, and gptme would tell the
    model that a command which ran "may have been skipped or interrupted"."""
    messages = [
        _msg("user", "u0"),
        _msg("assistant", "a0"),
        _msg("system", _big_shell_output("old1"), call_id="call_1"),
        _msg("system", _big_shell_output("old2"), call_id="call_2"),
        _msg("system", _big_shell_output("old3"), call_id="call_3"),
        _msg("assistant", "a1"),
        _msg("user", "u1"),
        _msg("assistant", "a2"),
    ]

    with (
        patch(
            "tooloutput_trimmer.hooks.summarizer._call_summarizer",
            return_value="- Three commands ran",
        ),
        patch(
            "tooloutput_trimmer.hooks.summarizer.get_config",
            return_value=_make_config(summarize_enabled=True),
        ),
    ):
        rewritten, did_summarize = apply_summarization(
            messages, trimmer_config=_default_trimmer_config()
        )

    assert did_summarize
    results = [m for m in rewritten if m.call_id]
    assert [m.call_id for m in results] == ["call_1", "call_2", "call_3"]
    assert results[0].content.startswith(SUMMARIZATION_MARKER)
    assert [m.content for m in results[1:]] == [SUMMARIZED_STUB] * 2
    # The stubs don't read as tool output, so a second pass leaves them alone even
    # when the size limit is below their length.
    tiny_limit = replace(_default_trimmer_config(), max_output_chars=1)
    assert _find_evictable_tool_output_indices(messages, tiny_limit) == [2, 3, 4]
    assert not _find_evictable_tool_output_indices(rewritten, tiny_limit)
