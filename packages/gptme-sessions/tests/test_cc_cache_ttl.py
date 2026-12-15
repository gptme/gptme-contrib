"""Claude write durations must survive extraction without changing token totals."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from gptme_sessions import cost
from gptme_sessions.cli import _apply_extract_result_to_kwargs
from gptme_sessions.post_session import post_session
from gptme_sessions.record import SessionRecord
from gptme_sessions.signals import _combine_cc_usage, extract_usage_cc
from gptme_sessions.store import SessionStore


def _assistant(hour: int = 80) -> dict:
    return {
        "type": "assistant",
        "message": {
            "id": "msg_1",
            "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "OK"}],
            "usage": {
                "input_tokens": 10,
                "output_tokens": 20,
                "cache_read_input_tokens": 703,
                "cache_creation_input_tokens": 100,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": hour,
                    "ephemeral_5m_input_tokens": 100 - hour,
                },
            },
        },
    }


def test_post_session_prices_and_stores_write_subset(tmp_path: Path, monkeypatch):
    # gptme-usage is an optional dependency. Exercise its call boundary.
    def estimate(harness, model, *, cache_creation_1h_tokens, **kwargs):
        assert cache_creation_1h_tokens == 80
        return 0.004

    monkeypatch.setattr(cost, "_PRICING_CONFIG", None)
    monkeypatch.setitem(
        sys.modules, "gptme_usage.harness_models", SimpleNamespace(estimate_session_cost=estimate)
    )
    trajectory = tmp_path / "trace.jsonl"
    trajectory.write_text((json.dumps(_assistant()) + "\n") * 2)
    store = SessionStore(sessions_dir=tmp_path)
    post_session(store=store, harness="claude-code", model="opus", trajectory_path=trajectory)
    record = store.load_all()[0]
    assert record.token_count == 833
    assert record.cache_creation_tokens == 100
    assert record.cache_creation_1h_tokens == 80
    assert record.cost_usd == 0.004


def test_stream_result_zero_wins_while_missing_fields_fall_back():
    result: dict = {"type": "result", "usage": {"cache_read_input_tokens": 0, "input_tokens": 0}}
    usage = extract_usage_cc([_assistant(), result])
    assert usage["total_tokens"] == 120
    assert usage["cache_creation_1h_tokens"] == 80
    result["usage"].update(cache_creation_input_tokens=0, output_tokens=0)
    usage = extract_usage_cc([_assistant(), result])
    assert usage["total_tokens"] == 0
    assert not usage.get("cache_creation_1h_tokens")


def test_resumed_stream_prefers_final_write_breakdowns():
    results = [{"type": "result", "usage": _assistant(n)["message"]["usage"]} for n in (10, 0)]
    usage = extract_usage_cc([_assistant(), *results])
    assert usage["cache_creation_tokens"] == 200
    assert usage["cache_creation_1h_tokens"] == 10
    del results[1]["usage"]["cache_creation"]
    assert "cache_creation_1h_tokens" not in extract_usage_cc([_assistant(), *results])


@pytest.mark.parametrize("hour", [-1, 101, True, 3.5, None, 81])
def test_bad_cache_breakdown_is_unknown(hour):
    row = _assistant()
    row["message"]["usage"]["cache_creation"]["ephemeral_1h_input_tokens"] = hour
    assert "cache_creation_1h_tokens" not in extract_usage_cc([row])


def test_rollup_preserves_observed_zero_and_omits_incomplete_breakdown():
    short = extract_usage_cc([_assistant(0)])
    mixed = extract_usage_cc([_assistant()])
    assert _combine_cc_usage([short])["cache_creation_1h_tokens"] == 0
    aggregate = _combine_cc_usage([short, mixed])
    assert aggregate["cache_creation_1h_tokens"] == 80
    assert aggregate["total_tokens"] == 1666
    unknown = {"cache_creation_tokens": 20}
    assert "cache_creation_1h_tokens" not in _combine_cc_usage([mixed, unknown])


def test_legacy_estimator_still_handles_old_records(monkeypatch):
    def estimate(harness, model, **kwargs):
        assert "cache_creation_1h_tokens" not in kwargs
        return 0.002

    monkeypatch.setattr(cost, "_PRICING_CONFIG", None)
    monkeypatch.setitem(
        sys.modules, "gptme_usage.harness_models", SimpleNamespace(estimate_session_cost=estimate)
    )
    record = SessionRecord.from_dict({"harness": "claude-code", "cache_creation_tokens": 10})
    assert cost.estimate_record_cost(record) == 0.002
    record.cache_creation_1h_tokens = 0
    assert cost.estimate_record_cost(record) == 0.002
    record.cache_creation_1h_tokens = 10
    assert cost.estimate_record_cost(record) is None


def test_sync_persists_observed_write_duration():
    kwargs: dict = {}
    _apply_extract_result_to_kwargs(kwargs, {"usage": extract_usage_cc([_assistant()])})
    assert kwargs["cache_creation_1h_tokens"] == 80


@pytest.mark.parametrize("error", [{"is_error": True}, {"subtype": "error_during_execution"}])
def test_empty_error_result_preserves_observed_assistant_usage(error):
    counters = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    result = {"type": "result", **error, "usage": counters}
    usage = extract_usage_cc([_assistant(), result])
    assert usage["total_tokens"] == 833
    assert usage["cache_creation_1h_tokens"] == 80
    # A nonempty final breakdown remains authoritative, even on failure.
    counters["output_tokens"] = 17
    assert extract_usage_cc([_assistant(), result])["total_tokens"] == 17
