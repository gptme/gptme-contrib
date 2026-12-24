"""CLI ranking for query --sort subagent_cost (gptme-contrib#3394)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore


def test_query_sort_subagent_cost_ignores_reported_total(tmp_path: Path) -> None:
    """Claude Code records carry cost_usd; sort must still rank by child usage."""
    store = SessionStore(sessions_dir=tmp_path)
    store.append(
        SessionRecord(
            harness="claude-code",
            model="opus",
            session_name="cheap-fanout",
            cost_usd=9.0,
            subagent_summary={
                "subagents_total": 2,
                "subagent_usage_by_model": {
                    "claude-haiku-4-5": {"input_tokens": 100, "output_tokens": 10},
                },
            },
        )
    )
    store.append(
        SessionRecord(
            harness="claude-code",
            model="opus",
            session_name="expensive-fanout",
            cost_usd=0.01,
            subagent_summary={
                "subagents_total": 2,
                "subagent_usage_by_model": {
                    "claude-haiku-4-5": {"input_tokens": 1_000_000, "output_tokens": 100_000},
                },
            },
        )
    )

    def _price(harness, model, **usage):
        return (usage.get("input_tokens") or 0) * 1e-6 + (usage.get("output_tokens") or 0) * 5e-6

    runner = CliRunner()
    with patch("gptme_sessions.cost._price_usage", side_effect=_price):
        result = runner.invoke(
            cli, ["--sessions-dir", str(tmp_path), "query", "--json", "--sort", "subagent_cost"]
        )
    assert result.exit_code == 0
    names = [row["session_name"] for row in json.loads(result.output)]
    assert names == ["expensive-fanout", "cheap-fanout"]


def test_query_sort_subagent_cost_puts_unpriceable_first(tmp_path: Path) -> None:
    """Unpriceable fan-out sorts first; sessions with no children sort last."""
    store = SessionStore(sessions_dir=tmp_path)
    store.append(SessionRecord(harness="claude-code", model="opus", session_name="solo"))
    store.append(
        SessionRecord(
            harness="claude-code",
            model="opus",
            session_name="priced-cheap",
            subagent_summary={
                "subagents_total": 1,
                "subagent_usage_by_model": {
                    "claude-haiku-4-5": {"input_tokens": 100, "output_tokens": 10},
                },
            },
        )
    )
    store.append(
        SessionRecord(
            harness="claude-code",
            model="opus",
            session_name="unpriceable-fanout",
            subagent_summary={
                "subagents_total": 2,
                "subagent_usage_by_model": {
                    "mystery-model": {"input_tokens": 9_000_000, "output_tokens": 1_000_000},
                },
            },
        )
    )

    def _price(harness, model, **usage):
        if model == "mystery-model":
            return None
        return (usage.get("input_tokens") or 0) * 1e-6 + (usage.get("output_tokens") or 0) * 5e-6

    with patch("gptme_sessions.cost._price_usage", side_effect=_price):
        result = CliRunner().invoke(
            cli, ["--sessions-dir", str(tmp_path), "query", "--json", "--sort", "subagent_cost"]
        )
    assert result.exit_code == 0
    names = [row["session_name"] for row in json.loads(result.output)]
    assert names == ["unpriceable-fanout", "priced-cheap", "solo"]


def test_query_stats_honors_min_subagents(tmp_path: Path) -> None:
    """query --stats must apply --min-subagents before aggregating."""
    store = SessionStore(sessions_dir=tmp_path)
    store.append(SessionRecord(harness="claude-code", model="opus", session_name="solo"))
    store.append(
        SessionRecord(
            harness="claude-code",
            model="opus",
            session_name="one-child",
            subagent_summary={"subagents_total": 1},
        )
    )
    store.append(
        SessionRecord(
            harness="claude-code",
            model="opus",
            session_name="fanout",
            subagent_summary={"subagents_total": 3},
        )
    )
    result = CliRunner().invoke(
        cli,
        ["--sessions-dir", str(tmp_path), "query", "--stats", "--json", "--min-subagents", "2"],
    )
    assert result.exit_code == 0
    stats = json.loads(result.output)
    assert stats["total"] == 1
