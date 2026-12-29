"""Tests for gptme-sessions CLI commands: query, show, stats, runs, annotate, append."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

from click.testing import CliRunner

from gptme_sessions.cli import _regrade_outcome, cli
from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore

# Patch _discover_all to avoid scanning the real filesystem during tests.
# The discovery code walks CC/gptme/codex session directories; on a loaded
# system with hundreds of sessions this takes 20-30s and makes tests flaky
# under the default pytest-timeout. Tests that specifically need discovery
# behaviour (test_stats_empty_store_no_duplicate_hint, test_discovery.py)
# supply their own patches or run in test_discovery.py.
_NO_DISCOVER = patch("gptme_sessions.cli._discover_all", return_value=[])


# -- Helpers -----------------------------------------------------------------


def _seed_store(tmp_path: Path, n: int = 5) -> SessionStore:
    """Create a store with N records of varying attributes."""
    store = SessionStore(sessions_dir=tmp_path)
    models = ["opus", "sonnet", "haiku", "opus", "sonnet"]
    categories = ["code", "infrastructure", "triage", "code", "hygiene"]
    outcomes = ["productive", "productive", "noop", "failed", "productive"]
    run_types = ["autonomous", "autonomous", "monitoring", "autonomous", "dispatch"]
    for i in range(n):
        r = SessionRecord(
            harness="claude-code",
            model=models[i % len(models)],
            run_type=run_types[i % len(run_types)],
            category=categories[i % len(categories)],
            outcome=outcomes[i % len(outcomes)],
            duration_seconds=600 + i * 120,
            deliverables=[f"abc{i:04d}"] if outcomes[i % len(outcomes)] == "productive" else [],
        )
        store.append(r)
    return store


def _invoke(args: list[str], tmp_path: Path) -> tuple[int, str]:
    """Run CLI via CliRunner, return (exit_code, output)."""
    runner = CliRunner()
    result = runner.invoke(cli, ["--sessions-dir", str(tmp_path)] + args)
    return result.exit_code, result.output


# -- query -------------------------------------------------------------------


class TestQueryCommand:
    def test_query_lists_records(self, tmp_path: Path):
        """query lists all records with human-readable output."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        rc, out = _invoke(["query"], tmp_path)
        assert rc == 0
        assert f"{len(records)} records" in out

    def test_query_min_subagents_and_sort(self, tmp_path: Path):
        """--min-subagents filters and --sort subagents orders by fan-out (gptme-contrib#3394)."""
        store = SessionStore(sessions_dir=tmp_path)
        for name, n in (("solo", 0), ("wide", 5), ("pair", 2)):
            store.append(
                SessionRecord(
                    harness="claude-code",
                    model="opus",
                    session_name=name,
                    subagent_summary={"subagents_total": n} if n else None,
                )
            )
        rc, out = _invoke(
            ["query", "--json", "--min-subagents", "1", "--sort", "subagents"], tmp_path
        )
        assert rc == 0
        assert [r["session_name"] for r in json.loads(out)] == ["wide", "pair"]
        rc, out = _invoke(["query", "--json", "--sort", "subagent_cost"], tmp_path)
        assert rc == 0 and len(json.loads(out)) == 3

    def test_query_json_output(self, tmp_path: Path):
        """query --json produces valid JSON array."""
        _seed_store(tmp_path)
        rc, out = _invoke(["query", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert isinstance(data, list)
        assert len(data) == 5

    def test_query_filter_by_model(self, tmp_path: Path):
        """query --model filters records."""
        _seed_store(tmp_path)
        rc, out = _invoke(["query", "--model", "opus", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert all(r.get("model_normalized") == "opus" or r.get("model") == "opus" for r in data)
        assert len(data) == 2

    def test_query_filter_by_outcome(self, tmp_path: Path):
        """query --outcome filters records."""
        _seed_store(tmp_path)
        rc, out = _invoke(["query", "--outcome", "noop", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert all(r["outcome"] == "noop" for r in data)
        assert len(data) == 1

    def test_query_filter_by_category(self, tmp_path: Path):
        """query --category filters records."""
        _seed_store(tmp_path)
        rc, out = _invoke(["query", "--category", "code", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert all(r.get("category") == "code" for r in data)
        assert len(data) == 2

    def test_query_filter_by_harness(self, tmp_path: Path):
        """query --harness filters records."""
        _seed_store(tmp_path)
        rc, out = _invoke(["query", "--harness", "gptme", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        # All seeded records are claude-code, so gptme filter returns empty
        assert len(data) == 0

    def test_query_filter_by_run_type(self, tmp_path: Path):
        """query --run-type filters records."""
        _seed_store(tmp_path)
        rc, out = _invoke(["query", "--run-type", "monitoring", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert len(data) == 1
        assert data[0]["run_type"] == "monitoring"

    def test_query_stats_flag(self, tmp_path: Path):
        """query --stats shows statistics (format_stats writes to sys.stdout)."""
        _seed_store(tmp_path)
        with _NO_DISCOVER:
            rc, out = _invoke(["query", "--stats"], tmp_path)
        assert rc == 0
        # format_stats writes to sys.stdout, not click.echo — verify via --json
        rc2, out2 = _invoke(["query", "--stats", "--json"], tmp_path)
        assert rc2 == 0
        data = json.loads(out2)
        assert data["total"] == 5

    def test_query_stats_json(self, tmp_path: Path):
        """query --stats --json outputs stats as JSON."""
        _seed_store(tmp_path)
        rc, out = _invoke(["query", "--stats", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert "total" in data
        assert data["total"] == 5

    def test_query_empty_store(self, tmp_path: Path):
        """query on empty store reports 0 records."""
        SessionStore(sessions_dir=tmp_path)
        rc, out = _invoke(["query"], tmp_path)
        assert rc == 0
        assert "0 records" in out

    def test_query_combined_filters(self, tmp_path: Path):
        """query with multiple filters intersects them."""
        _seed_store(tmp_path)
        rc, out = _invoke(
            ["query", "--model", "opus", "--outcome", "productive", "--json"],
            tmp_path,
        )
        assert rc == 0
        data = json.loads(out)
        assert len(data) == 1
        assert data[0]["outcome"] == "productive"

    def test_query_includes_rotated_records(self, tmp_path: Path):
        """Read-only queries retain all-time visibility after rotation."""
        store = SessionStore(sessions_dir=tmp_path)
        archived = SessionRecord(
            session_id="archived-session",
            timestamp="2026-01-01T00:00:00+00:00",
        )
        store.append(archived)
        store.rotate(keep_days=30, now=datetime(2026, 9, 3, tzinfo=timezone.utc))

        rc, out = _invoke(["query", "--json"], tmp_path)

        assert rc == 0
        assert [row["session_id"] for row in json.loads(out)] == [archived.session_id]


# -- export ------------------------------------------------------------------


class TestExportCommand:
    def test_export_json_is_valid_array(self, tmp_path: Path):
        """export --format json emits a JSON array of records."""
        _seed_store(tmp_path)
        rc, out = _invoke(["export", "--format", "json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert isinstance(data, list)
        assert len(data) == 5
        assert {row["session_id"] for row in data}

    def test_export_preserves_pi_route_metadata(self, tmp_path: Path):
        """Both structured export formats retain exact Pi route metadata."""
        SessionStore(sessions_dir=tmp_path).append(
            SessionRecord(
                harness="pi",
                provider="xai",
                model="grok-4.6",
                stop_reason="stop",
                cost_usd=0.000824,
            )
        )

        json_rc, json_out = _invoke(["export", "--format", "json"], tmp_path)
        assert json_rc == 0
        json_row = json.loads(json_out)[0]
        assert json_row["provider"] == "xai"
        assert json_row["model"] == "grok-4.6"
        assert json_row["stop_reason"] == "stop"
        assert json_row["cost_usd"] == pytest.approx(0.000824)

        csv_rc, csv_out = _invoke(["export", "--format", "csv"], tmp_path)
        assert csv_rc == 0
        csv_row = next(csv.DictReader(StringIO(csv_out)))
        assert csv_row["provider"] == "xai"
        assert csv_row["model"] == "grok-4.6"
        assert csv_row["stop_reason"] == "stop"
        assert float(csv_row["cost_usd"]) == pytest.approx(0.000824)

    def test_export_json_since_7d(self, tmp_path: Path):
        """export --format json --since 7d drops records older than the window."""
        store = _seed_store(tmp_path)
        old = SessionRecord(
            harness="claude-code",
            model="opus",
            category="code",
            outcome="productive",
            timestamp=(datetime.now(timezone.utc) - timedelta(days=30)).isoformat(),
        )
        store.append(old)
        rc, out = _invoke(["export", "--format", "json", "--since", "7d"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        ids = {row["session_id"] for row in data}
        assert old.session_id not in ids
        assert len(data) == 5

    def test_export_csv_has_record_columns(self, tmp_path: Path):
        """export --format csv emits a header with the record columns."""
        _seed_store(tmp_path)
        rc, out = _invoke(["export", "--format", "csv"], tmp_path)
        assert rc == 0
        rows = list(csv.DictReader(StringIO(out)))
        assert len(rows) == 5
        header = rows[0].keys()
        for column in (
            "session_id",
            "timestamp",
            "harness",
            "model",
            "model_normalized",
            "category",
            "outcome",
            "duration_seconds",
            "deliverables",
        ):
            assert column in header
        assert all(row["harness"] == "claude-code" for row in rows)

    def test_export_csv_serializes_nested_fields(self, tmp_path: Path):
        """CSV cells for list fields stay JSON so structure survives a spreadsheet."""
        _seed_store(tmp_path, n=1)
        rc, out = _invoke(["export", "--format", "csv"], tmp_path)
        assert rc == 0
        row = next(csv.DictReader(StringIO(out)))
        deliverables = json.loads(row["deliverables"])
        assert deliverables == ["abc0000"]

    @pytest.mark.parametrize(
        "prefix",
        ["=", "+", "-", "@", "\t", "\r", "\n", "＝", "＋", "－", "＠"],
    )
    def test_export_csv_neutralizes_spreadsheet_formulas(self, tmp_path: Path, prefix: str) -> None:
        """String cells cannot become formulas when opened in a spreadsheet."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                harness="claude-code",
                outcome="productive",
                project=f"{prefix}1+1",
            )
        )

        rc, out = _invoke(["export", "--format", "csv"], tmp_path)

        assert rc == 0
        row = next(csv.DictReader(StringIO(out, newline="")))
        assert row["project"] == f"'{prefix}1+1"

    def test_export_csv_preserves_leading_space(self, tmp_path: Path) -> None:
        """A normal leading space is data, not a spreadsheet formula trigger."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                harness="claude-code",
                outcome="productive",
                project=" myproject",
            )
        )

        rc, out = _invoke(["export", "--format", "csv"], tmp_path)

        assert rc == 0
        row = next(csv.DictReader(StringIO(out, newline="")))
        assert row["project"] == " myproject"

    def test_export_honors_category_and_model_filters(self, tmp_path: Path):
        """Shared --category/--model filters apply to export."""
        _seed_store(tmp_path)
        rc, out = _invoke(
            ["export", "--format", "json", "--category", "code", "--model", "opus"],
            tmp_path,
        )
        assert rc == 0
        data = json.loads(out)
        assert data
        assert all(row.get("category") == "code" for row in data)
        assert all(
            row.get("model_normalized") == "opus" or row.get("model") == "opus" for row in data
        )

    def test_export_writes_output_file(self, tmp_path: Path):
        """export -o writes JSON to the given path."""
        _seed_store(tmp_path)
        dest = tmp_path / "sessions.json"
        rc, out = _invoke(["export", "--format", "json", "-o", str(dest)], tmp_path)
        assert rc == 0
        assert out == ""
        data = json.loads(dest.read_text(encoding="utf-8"))
        assert isinstance(data, list)
        assert len(data) == 5

    def test_export_empty_store_json(self, tmp_path: Path):
        """export on an empty store emits an empty JSON array."""
        SessionStore(sessions_dir=tmp_path)
        rc, out = _invoke(["export", "--format", "json"], tmp_path)
        assert rc == 0
        assert json.loads(out) == []

    def test_export_empty_store_csv_header_only(self, tmp_path: Path):
        """export --format csv on an empty store still emits the record header."""
        SessionStore(sessions_dir=tmp_path)
        rc, out = _invoke(["export", "--format", "csv"], tmp_path)
        assert rc == 0
        reader = csv.DictReader(StringIO(out))
        assert reader.fieldnames is not None
        assert "session_id" in reader.fieldnames
        assert "category" in reader.fieldnames
        assert list(reader) == []

    def test_export_rejects_unknown_format(self, tmp_path: Path):
        """export --format xml is rejected by Click."""
        _seed_store(tmp_path)
        rc, out = _invoke(["export", "--format", "xml"], tmp_path)
        assert rc != 0
        assert "invalid choice" in out.lower() or "xml" in out.lower()

    def test_export_includes_rotated_records(self, tmp_path: Path):
        """Backups and audits include archived records by default."""
        store = SessionStore(sessions_dir=tmp_path)
        archived = SessionRecord(
            session_id="archived-session",
            timestamp="2026-01-01T00:00:00+00:00",
        )
        store.append(archived)
        store.rotate(keep_days=30, now=datetime(2026, 9, 3, tzinfo=timezone.utc))

        rc, out = _invoke(["export", "--format", "json"], tmp_path)

        assert rc == 0
        assert [row["session_id"] for row in json.loads(out)] == [archived.session_id]


# -- cost --------------------------------------------------------------------


class TestCostCommand:
    def test_reported_costs_work_without_optional_estimator(self, tmp_path: Path):
        """Reported costs, including zero, do not require gptme-usage."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(SessionRecord(model="gpt-5.6-luna", cost_usd=0.0123))
        store.append(SessionRecord(model="local/model", cost_usd=0.0))

        with patch.dict(
            "sys.modules",
            {"gptme_usage": None, "gptme_usage.harness_models": None},
        ):
            rc, out = _invoke(["cost", "--json"], tmp_path)

        assert rc == 0, out
        result = json.loads(out)
        assert result["session_count"] == 2
        assert result["priced_count"] == 2
        assert result["total_cost"] == pytest.approx(0.0123)

    def test_counts_each_session_once(self, tmp_path: Path):
        """``dedup`` duplicates and resumed snapshots are not summed (#2331)."""
        resumed = "11111111-2222-3333-4444-555555555555"
        rows = [
            {"session_id": "aaaaaaaa", "cost_usd": 1.0},
            {"session_id": "bbbbbbbb", "cost_usd": 1.0, "duplicate_of": "aaaaaaaa"},
            # A resumed session records cumulative usage: the last snapshot wins.
            {"session_id": resumed, "cost_usd": 1.0},
            {"session_id": resumed.upper(), "cost_usd": 1.5},
            # Recurring 4-hex labels are not unique, so both are kept.
            {"session_id": "abcd", "cost_usd": 0.25},
            {"session_id": "abcd", "cost_usd": 0.25},
        ]
        # ``cost`` only reads the last few days, so the rows must be recent.
        recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        (tmp_path / "session-records.jsonl").write_text(
            "".join(json.dumps({"timestamp": recent, **row}) + "\n" for row in rows)
        )

        rc, out = _invoke(["cost", "--json"], tmp_path)

        assert rc == 0, out
        result = json.loads(out)
        assert result["session_count"] == 4
        assert result["total_cost"] == pytest.approx(3.0)


# -- show --------------------------------------------------------------------


class TestShowCommand:
    def test_show_by_full_id(self, tmp_path: Path):
        """show displays details for a session by full ID."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        rc, out = _invoke(["show", session_id], tmp_path)
        assert rc == 0
        assert session_id in out
        assert "Harness:" in out
        assert "Model:" in out

    def test_show_by_prefix(self, tmp_path: Path):
        """show matches by ID prefix."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        # Use first 8 chars as prefix (should be unique with 5 records)
        prefix = session_id[:8]
        rc, out = _invoke(["show", prefix], tmp_path)
        assert rc == 0
        assert session_id in out

    def test_show_json(self, tmp_path: Path):
        """show --json outputs record as JSON."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        rc, out = _invoke(["show", session_id, "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert data["session_id"] == session_id

    def test_show_not_found(self, tmp_path: Path):
        """show with unknown ID exits with error."""
        _seed_store(tmp_path)
        rc, _out = _invoke(["show", "nonexistent000"], tmp_path)
        assert rc != 0

    def test_show_finds_a_rotated_record(self, tmp_path: Path):
        """A session ID remains addressable after its record is archived."""
        store = SessionStore(sessions_dir=tmp_path)
        archived = SessionRecord(
            session_id="archived-session",
            timestamp="2026-01-01T00:00:00+00:00",
        )
        store.append(archived)
        store.rotate(keep_days=30, now=datetime(2026, 9, 3, tzinfo=timezone.utc))

        rc, out = _invoke(["show", archived.session_id], tmp_path)

        assert rc == 0
        assert archived.session_id in out

    def test_show_displays_deliverables(self, tmp_path: Path):
        """show includes deliverables in output."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        productive = [r for r in records if r.outcome == "productive"][0]
        rc, out = _invoke(["show", productive.session_id], tmp_path)
        assert rc == 0
        assert "Deliverables:" in out

    def test_show_displays_duration(self, tmp_path: Path):
        """show formats duration as human-readable."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        rc, out = _invoke(["show", session_id], tmp_path)
        assert rc == 0
        assert "Duration:" in out
        assert "m" in out  # minutes indicator

    def test_show_displays_category(self, tmp_path: Path):
        """show displays category field."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        rc, out = _invoke(["show", session_id], tmp_path)
        assert rc == 0
        assert "Category:" in out


# -- stats -------------------------------------------------------------------


class TestStatsCommand:
    def test_stats_basic(self, tmp_path: Path):
        """stats shows summary for all records."""
        _seed_store(tmp_path)
        with _NO_DISCOVER:
            rc, out = _invoke(["stats"], tmp_path)
        assert rc == 0
        # format_stats writes to sys.stdout directly, not click.echo
        # Validate content via --json variant instead
        rc2, out2 = _invoke(["stats", "--json"], tmp_path)
        data = json.loads(out2)
        assert data["total"] == 5

    def test_stats_json(self, tmp_path: Path):
        """stats --json outputs structured data."""
        _seed_store(tmp_path)
        rc, out = _invoke(["stats", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert data["total"] == 5

    def test_stats_with_model_filter(self, tmp_path: Path):
        """stats --model filters before computing."""
        _seed_store(tmp_path)
        rc, out = _invoke(["stats", "--model", "opus", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert data["total"] == 2

    def test_stats_empty_store(self, tmp_path: Path):
        """stats on empty store shows discovery fallback (no real sessions found)."""
        SessionStore(sessions_dir=tmp_path)
        with _NO_DISCOVER:
            rc, out = _invoke(["stats"], tmp_path)
        assert rc == 0
        assert "discover" in out.lower() or "sync" in out.lower() or "session" in out.lower()

    def test_stats_empty_store_no_duplicate_hint(self, tmp_path: Path):
        """stats on empty store with discovered sessions shows sync hint exactly once.

        _show_discovery_fallback already prints a sync recommendation; the new
        _count_unsynced hint must be suppressed in this code path to avoid
        printing two nearly identical sync suggestions.
        """
        from unittest.mock import patch

        SessionStore(sessions_dir=tmp_path)
        fake_discovered = [
            {"harness": "claude-code", "path": Path("/fake/session1.jsonl")},
        ]
        with patch("gptme_sessions.cli._discover_all", return_value=fake_discovered):
            rc, out = _invoke(["stats"], tmp_path)
        assert rc == 0
        # Exactly one sync recommendation — not two
        assert (
            out.count("gptme-sessions sync") == 1
        ), f"Expected exactly one sync recommendation, got:\n{out}"

    def test_stats_no_matches_with_filter(self, tmp_path: Path):
        """stats with filter that matches nothing shows appropriate message."""
        _seed_store(tmp_path)
        with _NO_DISCOVER:
            rc, out = _invoke(["stats", "--model", "nonexistent"], tmp_path)
        assert rc == 0
        assert "no records" in out.lower()

    def test_stats_no_matches_shows_unsynced_hint(self, tmp_path: Path):
        """stats with filter that matches nothing shows hint when unsynced sessions exist."""
        from unittest.mock import patch

        _seed_store(tmp_path)
        # Mock _discover_all to return fake unsynced sessions
        fake_discovered = [
            {"harness": "claude-code", "path": Path("/fake/session1.jsonl")},
            {"harness": "gptme", "path": Path("/fake/session2.jsonl")},
        ]
        with patch("gptme_sessions.cli._discover_all", return_value=fake_discovered):
            rc, out = _invoke(["stats", "--model", "nonexistent"], tmp_path)
        assert rc == 0
        assert "no records" in out.lower()
        assert "hint" in out.lower()
        assert "2 session(s) discovered but not synced" in out
        assert "sync" in out

    def test_stats_no_matches_no_hint_when_all_synced(self, tmp_path: Path):
        """stats with filter that matches nothing shows no hint when all sessions are synced."""
        from unittest.mock import patch

        _seed_store(tmp_path)
        # Mock _discover_all to return empty (nothing to sync)
        with patch("gptme_sessions.cli._discover_all", return_value=[]):
            rc, out = _invoke(["stats", "--model", "nonexistent"], tmp_path)
        assert rc == 0
        assert "no records" in out.lower()
        assert "hint" not in out.lower()

    def test_stats_no_matches_no_hint_when_synced_via_trajectory_path(self, tmp_path: Path):
        """stats shows no hint when discovered sessions are already synced via trajectory_path.

        This is the primary sync workflow: sync writes trajectory_path (not journal_path)
        on imported records, so _count_unsynced must check both fields.
        """
        from unittest.mock import patch

        store = SessionStore(sessions_dir=tmp_path)
        fake_paths = ["/fake/logs/session1.jsonl", "/fake/logs/session2.jsonl"]
        for path in fake_paths:
            r = SessionRecord(
                harness="claude-code",
                model="sonnet",
                run_type="autonomous",
                category="code",
                outcome="productive",
                duration_seconds=600,
                trajectory_path=path,
            )
            store.append(r)

        fake_discovered = [{"harness": "claude-code", "path": Path(p)} for p in fake_paths]
        with patch("gptme_sessions.cli._discover_all", return_value=fake_discovered):
            rc, out = _invoke(["stats", "--model", "nonexistent"], tmp_path)
        assert rc == 0
        assert "no records" in out.lower()
        assert "hint" not in out.lower(), f"False-positive hint shown:\n{out}"

    def test_stats_with_results_shows_unsynced_hint(self, tmp_path: Path):
        """stats with matching results still shows hint when unsynced sessions exist."""
        from unittest.mock import patch

        _seed_store(tmp_path)
        fake_discovered = [
            {"harness": "claude-code", "path": Path("/fake/new-session.jsonl")},
        ]
        with patch("gptme_sessions.cli._discover_all", return_value=fake_discovered):
            rc, out = _invoke(["stats"], tmp_path)
        assert rc == 0
        assert "hint" in out.lower()
        assert "1 session(s) discovered but not synced" in out

    def test_stats_shows_model_breakdown(self, tmp_path: Path):
        """stats --json includes per-model breakdown."""
        _seed_store(tmp_path)
        rc, out = _invoke(["stats", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert "by_model" in data
        assert "opus" in data["by_model"]
        assert "sonnet" in data["by_model"]

    def test_stats_shows_run_type_breakdown(self, tmp_path: Path):
        """stats --json includes per-run-type breakdown."""
        _seed_store(tmp_path)
        rc, out = _invoke(["stats", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert "by_run_type" in data
        assert "autonomous" in data["by_run_type"]


# -- runs --------------------------------------------------------------------


class TestRunsCommand:
    def test_runs_basic(self, tmp_path: Path):
        """runs shows analytics for recent sessions."""
        _seed_store(tmp_path)
        rc, out = _invoke(["runs"], tmp_path)
        assert rc == 0

    def test_runs_json(self, tmp_path: Path):
        """runs --json outputs analytics as JSON."""
        _seed_store(tmp_path)
        rc, out = _invoke(["runs", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert "total" in data

    def test_runs_since_filter(self, tmp_path: Path):
        """runs --since filters by time window."""
        _seed_store(tmp_path)
        rc, out = _invoke(["runs", "--since", "7d", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert isinstance(data, dict)

    def test_runs_empty_store(self, tmp_path: Path):
        """runs on empty store triggers discovery fallback path; exits 0."""
        SessionStore(sessions_dir=tmp_path)
        # Apply _NO_DISCOVER so we don't scan the real filesystem (20-30s on
        # a loaded system causes timeouts in the full test suite).
        with _NO_DISCOVER:
            rc, out = _invoke(["runs"], tmp_path)
        assert rc == 0

    def test_runs_json_has_outcome_counts(self, tmp_path: Path):
        """runs --json includes outcome counts."""
        _seed_store(tmp_path)
        rc, out = _invoke(["runs", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        if data.get("total", 0) > 0:
            assert "outcomes" in data or "noop_by_run_type" in data


# -- annotate ----------------------------------------------------------------


class TestAnnotateCommand:
    def test_annotate_updates_category(self, tmp_path: Path):
        """annotate updates a record's category."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        rc, out = _invoke(
            ["annotate", session_id, "--category", "strategic"],
            tmp_path,
        )
        assert rc == 0
        # Reload and verify
        updated = store.load_all()
        record = [r for r in updated if r.session_id == session_id][0]
        assert record.category == "strategic"

    def test_annotate_updates_outcome(self, tmp_path: Path):
        """annotate can change outcome."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        rc, out = _invoke(
            ["annotate", session_id, "--outcome", "noop"],
            tmp_path,
        )
        assert rc == 0
        updated = store.load_all()
        record = [r for r in updated if r.session_id == session_id][0]
        assert record.outcome == "noop"

    def test_annotate_updates_model(self, tmp_path: Path):
        """annotate can change model."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        rc, out = _invoke(
            ["annotate", session_id, "--model", "haiku"],
            tmp_path,
        )
        assert rc == 0
        updated = store.load_all()
        record = [r for r in updated if r.session_id == session_id][0]
        assert record.model == "haiku"

    def test_annotate_updates_subagent_summary(self, tmp_path: Path):
        """annotate --subagent-summary sets the field and the operator marker."""
        import json

        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        override = '{"subagents_total": 5, "corrected": true}'
        rc, out = _invoke(
            ["annotate", session_id, "--subagent-summary", override],
            tmp_path,
        )
        assert rc == 0
        updated = store.load_all()
        record = [r for r in updated if r.session_id == session_id][0]
        assert record.subagent_summary == json.loads(override)
        assert "subagent_summary" in record.annotated_fields

    def test_annotate_subagent_summary_merges_into_extracted(self, tmp_path: Path):
        """annotate --subagent-summary merges into the existing summary."""
        store = _seed_store(tmp_path)
        records = store.load_all()
        session_id = records[0].session_id
        # Seed an extracted summary directly, then partially correct it.
        store_records = store.load_all()
        rec = [r for r in store_records if r.session_id == session_id][0]
        rec.subagent_summary = {"subagents_total": 2, "subagents_depth_max": 1}
        store.rewrite(store_records)

        rc, out = _invoke(
            ["annotate", session_id, "--subagent-summary", '{"subagents_total": 5}'],
            tmp_path,
        )
        assert rc == 0
        updated = store.load_all()
        record = [r for r in updated if r.session_id == session_id][0]
        assert record.subagent_summary == {"subagents_total": 5, "subagents_depth_max": 1}
        assert "subagent_summary" in record.annotated_fields

    def test_annotate_subagent_summary_rejects_nonfinite(self, tmp_path: Path):
        """annotate --subagent-summary rejects NaN/Infinity JSON constants."""
        _seed_store(tmp_path)
        records = SessionStore(sessions_dir=tmp_path).load_all()
        session_id = records[0].session_id
        rc, out = _invoke(
            ["annotate", session_id, "--subagent-summary", '{"subagents_total": NaN}'],
            tmp_path,
        )
        assert rc != 0

    def test_annotate_subagent_summary_rejects_non_object(self, tmp_path: Path):
        """annotate --subagent-summary rejects JSON that is not an object."""
        _seed_store(tmp_path)
        records = SessionStore(sessions_dir=tmp_path).load_all()
        session_id = records[0].session_id
        rc, out = _invoke(
            ["annotate", session_id, "--subagent-summary", "[1, 2]"],
            tmp_path,
        )
        assert rc != 0
        assert "JSON object" in out

    def test_annotate_subagent_summary_rejects_invalid_json(self, tmp_path: Path):
        """annotate --subagent-summary rejects malformed JSON."""
        _seed_store(tmp_path)
        records = SessionStore(sessions_dir=tmp_path).load_all()
        session_id = records[0].session_id
        rc, out = _invoke(
            ["annotate", session_id, "--subagent-summary", "not json"],
            tmp_path,
        )
        assert rc != 0
        assert "valid JSON" in out

    def test_annotate_extra_cost_merges_by_key(self, tmp_path: Path):
        """annotate --extra-cost records external spend and merges later keys."""
        store = _seed_store(tmp_path)
        session_id = store.load_all()[0].session_id
        rc, _ = _invoke(
            ["annotate", session_id, "--extra-cost", "media=2.5", "--extra-cost", "tts=0.1"],
            tmp_path,
        )
        assert rc == 0
        rc, _ = _invoke(["annotate", session_id, "--extra-cost", "media=4.1"], tmp_path)
        assert rc == 0
        record = [r for r in store.load_all() if r.session_id == session_id][0]
        assert record.extra_costs == {"media": 4.1, "tts": 0.1}
        assert "extra_costs" in record.annotated_fields

    def test_annotate_extra_cost_rejects_bad_values(self, tmp_path: Path):
        """--extra-cost needs KEY=USD with a finite, non-negative amount."""
        store = _seed_store(tmp_path)
        session_id = store.load_all()[0].session_id
        for bad in ("media", "=1.0", "media=abc", "media=nan", "media=-1"):
            rc, out = _invoke(["annotate", session_id, "--extra-cost", bad], tmp_path)
            assert rc != 0, bad
            assert "KEY=USD" in out, bad
        record = [r for r in store.load_all() if r.session_id == session_id][0]
        assert record.extra_costs is None

    def test_annotate_not_found(self, tmp_path: Path):
        """annotate with unknown session ID fails."""
        _seed_store(tmp_path)
        rc, out = _invoke(
            ["annotate", "nonexistent000", "--category", "code"],
            tmp_path,
        )
        assert rc != 0


# -- append (deprecated) -----------------------------------------------------


class TestAppendCommand:
    def test_append_creates_record(self, tmp_path: Path):
        """append still creates records (with deprecation warning)."""
        rc, out = _invoke(
            [
                "append",
                "--harness",
                "gptme",
                "--model",
                "opus",
                "--outcome",
                "productive",
                "--duration",
                "900",
            ],
            tmp_path,
        )
        assert rc == 0
        # Verify record was created
        store = SessionStore(sessions_dir=tmp_path)
        records = store.load_all()
        assert len(records) == 1
        assert records[0].harness == "gptme"

    def test_append_with_deliverables(self, tmp_path: Path):
        """append accepts multiple --deliverables flags."""
        rc, out = _invoke(
            [
                "append",
                "--harness",
                "claude-code",
                "--outcome",
                "productive",
                "--deliverables",
                "abc1234",
                "--deliverables",
                "def5678",
            ],
            tmp_path,
        )
        assert rc == 0
        store = SessionStore(sessions_dir=tmp_path)
        records = store.load_all()
        assert len(records[0].deliverables) == 2


# -- _parse_since helper ----------------------------------------------------


class TestParseSince:
    def test_parse_since_with_d_suffix(self, tmp_path: Path):
        """--since 7d parses correctly."""
        _seed_store(tmp_path)
        rc, out = _invoke(["runs", "--since", "7d"], tmp_path)
        assert rc == 0

    def test_parse_since_bare_number(self, tmp_path: Path):
        """--since 30 (no suffix) parses as days."""
        _seed_store(tmp_path)
        rc, out = _invoke(["runs", "--since", "30"], tmp_path)
        assert rc == 0

    def test_parse_since_invalid(self, tmp_path: Path):
        """--since with invalid value fails."""
        _seed_store(tmp_path)
        rc, out = _invoke(["runs", "--since", "abc"], tmp_path)
        assert rc != 0


class TestParseSinceUnits:
    """Direct unit tests for _parse_since: units, granularity, and phrasing."""

    @pytest.mark.parametrize(
        "value,expected_days",
        [
            ("all", None),
            (None, None),
            ("7d", 7.0),
            ("30", 30.0),  # bare number == days (back-compat)
            ("2w", 14.0),
            ("1 week ago", 7.0),
            ("2h", 2 / 24),
            ("2 hours ago", 2 / 24),
            ("2 hours", 2 / 24),
            ("30m", 30 / 1440),
            ("30 minutes", 30 / 1440),
            ("90s", 90 / 86400),
            ("2.5h", 2.5 / 24),
            ("0.5d", 0.5),
        ],
    )
    def test_units_and_phrases(self, value: str | None, expected_days: float | None):
        from gptme_sessions.cli import _parse_since

        result = _parse_since(value)
        if expected_days is None:
            assert result is None
        else:
            assert result == pytest.approx(expected_days)

    def test_sub_day_window_is_fractional_not_rounded(self):
        """A 2h window must stay sub-day (the old code rounded up to >=1 day)."""
        from gptme_sessions.cli import _parse_since

        result = _parse_since("2h")
        assert result is not None and result < 1.0

    def test_case_and_whitespace_insensitive(self):
        from gptme_sessions.cli import _parse_since

        assert _parse_since("  2H  ") == pytest.approx(2 / 24)
        assert _parse_since("ALL") is None

    @pytest.mark.parametrize("bad", ["abc", "2x", "hours", "2 fortnights", ".5h"])
    def test_invalid_raises(self, bad: str):
        import click

        from gptme_sessions.cli import _parse_since

        with pytest.raises(click.BadParameter):
            _parse_since(bad)

    def test_query_since_hours_filters_precisely(self, tmp_path: Path):
        """End-to-end: --since 2h excludes a record 5h old but keeps a 1h-old one."""
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        store = SessionStore(sessions_dir=tmp_path)
        recent = SessionRecord(
            session_id="recent",
            timestamp=(now - timedelta(hours=1)).isoformat(),
            model="sonnet",
        )
        old = SessionRecord(
            session_id="old",
            timestamp=(now - timedelta(hours=5)).isoformat(),
            model="sonnet",
        )
        store.append(recent)
        store.append(old)

        rc, out = _invoke(["query", "--since", "2h", "--json"], tmp_path)
        assert rc == 0
        ids = {r["session_id"] for r in json.loads(out)}
        assert "recent" in ids
        assert "old" not in ids


# -- top-level invocation (no subcommand) ------------------------------------


class TestTopLevelCli:
    def test_no_subcommand_shows_stats(self, tmp_path: Path):
        """Invoking without subcommand shows stats (format_stats → sys.stdout)."""
        _seed_store(tmp_path)
        with _NO_DISCOVER:
            rc, out = _invoke([], tmp_path)
        assert rc == 0
        # format_stats writes to sys.stdout (not captured by CliRunner)
        # but the tip line IS captured via click.echo
        # Just verify it doesn't error

    def test_no_subcommand_empty_store(self, tmp_path: Path):
        """Empty store without subcommand shows discovery message."""
        SessionStore(sessions_dir=tmp_path)
        with _NO_DISCOVER:
            rc, out = _invoke([], tmp_path)
        assert rc == 0
        assert "discover" in out.lower() or "sync" in out.lower() or "session" in out.lower()


# -- classify-stats ----------------------------------------------------------


def _seed_journal(journal_dir: Path, sessions: list[tuple[str, str]]) -> None:
    """Create journal entries with (date, content) pairs for classify-stats tests."""
    for i, (date, content) in enumerate(sessions):
        day_dir = journal_dir / date
        day_dir.mkdir(parents=True, exist_ok=True)
        (day_dir / f"autonomous-session-{i:04x}.md").write_text(content)


class TestClassifyStatsCommand:
    def test_diversity_alert_triggers_on_last_three(self, tmp_path: Path) -> None:
        """Bug 3 regression: alert fires on LAST 3 sessions, not oldest 3 ([:3] → [-3:] fix).

        Setup: 5 sessions — first 2 monitoring, last 3 code.
        Old bug ([:3]) checks [monitoring, monitoring, code] → no alert.
        Fix ([-3:]) checks [code, code, code] → alert fires.
        """
        journal_dir = tmp_path / "journal"
        sessions = [
            ("2026-01-01", "# Monitoring: project checks\nChecked repos, all green."),
            ("2026-01-02", "# Monitoring: project checks\nChecked repos, all green."),
            ("2026-01-03", "# Code: implement feature\nOpened PR, tests passing."),
            ("2026-01-04", "# Code: implement feature\nOpened PR, tests passing."),
            ("2026-01-05", "# Code: implement feature\nOpened PR, tests passing."),
        ]
        _seed_journal(journal_dir, sessions)
        rc, out = _invoke(
            ["classify-stats", "--journal-dir", str(journal_dir), "--diversity-window", "5"],
            tmp_path,
        )
        assert rc == 0
        assert "consecutive" in out.lower() or "diversifying" in out.lower()

    def test_diversity_alert_not_triggered_below_threshold(self, tmp_path: Path) -> None:
        """Diversity alert guard: fewer than 3 sessions in window does not fire alert."""
        journal_dir = tmp_path / "journal"
        sessions = [
            ("2026-01-01", "# Code: implement feature\nOpened PR, tests passing."),
            ("2026-01-02", "# Code: implement feature\nOpened PR, tests passing."),
        ]
        _seed_journal(journal_dir, sessions)
        rc, out = _invoke(
            ["classify-stats", "--journal-dir", str(journal_dir), "--diversity-window", "5"],
            tmp_path,
        )
        assert rc == 0
        assert "consecutive" not in out.lower()


# -- sync timestamp fix ------------------------------------------------------


class TestSyncTimestamp:
    def test_sync_uses_session_date_not_now(self, tmp_path: Path):
        """sync should use session date from discovery, not datetime.now()."""
        from datetime import date

        # Create a gptme session directory with a known date
        logs_dir = tmp_path / "logs"
        session_dir = logs_dir / "2026-03-10-test-session"
        session_dir.mkdir(parents=True)
        # No conversation.jsonl — path will be the directory itself

        store_dir = tmp_path / "store"
        runner = CliRunner()

        # Mock _discover_all to return this test session instead of scanning filesystem
        mock_discovered = [
            {
                "harness": "gptme",
                "path": session_dir,
                "model": None,
                "session_date": date(2026, 3, 10),
                "session_name": "test-session",
                "project": None,
            }
        ]
        with patch("gptme_sessions.cli._discover_all", return_value=mock_discovered):
            result = runner.invoke(
                cli,
                [
                    "--sessions-dir",
                    str(store_dir),
                    "sync",
                    "--since",
                    "30d",
                ],
                env={"GPTME_LOGS_DIR": str(logs_dir)},
            )
        assert result.exit_code == 0

        # Load the store and check the timestamp
        store = SessionStore(sessions_dir=store_dir)
        records = store.load_all()
        # Should have imported one record
        gptme_records = [r for r in records if r.harness == "gptme"]
        assert len(gptme_records) == 1
        # The timestamp should start with the session date, not today
        assert gptme_records[0].timestamp.startswith("2026-03-10")

    def test_sync_project_filter_keeps_only_matching_projects(self, tmp_path: Path):
        """--project drops sessions from other project dirs (e.g. headless calls in /tmp).

        The workspace path contains a hyphen, so it also checks matching against
        Claude Code's lossy decode (``-home-u-my-ws`` -> ``/home/u/my/ws``).
        """
        from datetime import date

        def entry(name: str, project: str | None, harness: str = "gptme") -> dict:
            d = tmp_path / "logs" / f"2026-03-10-{name}"
            d.mkdir(parents=True)
            return {
                "harness": harness,
                "path": d,
                "model": None,
                "session_date": date(2026, 3, 10),
                "session_name": name,
                "project": project,
            }

        discovered = [
            entry("ws", "/home/u/my/ws", harness="claude-code"),
            entry("exact", "/home/u/my-ws"),
            # different workspace that only collides under CC's lossy encoding
            entry("other", "/home/u/my/ws"),
            entry("tmp", "/tmp"),
            entry("none", None),
        ]
        store_dir = tmp_path / "store"
        with patch("gptme_sessions.cli._discover_all", return_value=discovered):
            result = CliRunner().invoke(
                cli,
                [
                    "--sessions-dir",
                    str(store_dir),
                    "sync",
                    "--since",
                    "30d",
                    "--project",
                    "/home/u/my-ws/",
                ],
            )
        assert result.exit_code == 0, result.output
        names = [r.trajectory_path for r in SessionStore(sessions_dir=store_dir).load_all()]
        assert sorted(n.rsplit("-", 1)[-1] for n in names) == ["exact", "ws"]

    def test_project_filter_normalizes_requested_path(self, tmp_path: Path, monkeypatch):
        """Relative and ~-prefixed --project values match their absolute form."""
        from gptme_sessions.cli import _normalize_project, _project_matches

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        wanted = {_normalize_project("."), _normalize_project("~/x")}
        assert _project_matches({"harness": "gptme", "project": str(tmp_path)}, wanted)
        assert _project_matches({"harness": "claude-code", "project": str(tmp_path / "x")}, wanted)
        assert not _project_matches({"harness": "gptme", "project": "/tmp/other"}, wanted)

    def test_project_filter_dotted_workspace_claude_code(self):
        """A dotted workspace matches its lossily decoded CC path (``/.repo`` -> ``//repo``)."""
        from gptme_sessions.cli import _normalize_project, _project_matches

        wanted = {_normalize_project("/home/u/.repo")}
        assert _project_matches({"harness": "claude-code", "project": "/home/u//repo"}, wanted)
        assert _project_matches({"harness": "claude-code", "project": "/home/u/.repo"}, wanted)
        assert not _project_matches({"harness": "claude-code", "project": "/home/u/repo"}, wanted)

    def test_project_filter_trailing_punctuation_claude_code(self):
        """A workspace ending in punctuation matches its decoded CC path (``repo-`` -> ``repo/``)."""
        from gptme_sessions.cli import _normalize_project, _project_matches

        wanted = {_normalize_project("/home/u/repo-")}
        assert _project_matches({"harness": "claude-code", "project": "/home/u/repo/"}, wanted)
        assert not _project_matches({"harness": "claude-code", "project": "/home/u/repo"}, wanted)
        plain = {_normalize_project("/home/u/repo")}
        assert not _project_matches({"harness": "claude-code", "project": "/home/u/repo/"}, plain)

    def test_project_filter_claude_code_disambiguates_by_recorded_cwd(self, tmp_path: Path):
        """Sibling workspaces sharing a CC dir key are told apart by the JSONL ``cwd``.

        ``/home/u/my-ws``, ``/home/u/my/ws`` and ``/home/u/my.ws`` all encode to
        ``-home-u-my-ws``; only the session whose recorded cwd is the requested
        workspace may match.
        """
        from gptme_sessions.cli import _normalize_project, _project_matches

        project_dir = tmp_path / "-home-u-my-ws"
        project_dir.mkdir()

        def cc_entry(name: str, cwd: str | None) -> dict:
            path = project_dir / f"{name}.jsonl"
            lines = [{"type": "summary", "summary": "x"}]
            if cwd is not None:
                lines.append({"type": "user", "cwd": cwd, "message": {"role": "user"}})
            path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
            return {"harness": "claude-code", "project": "/home/u/my/ws", "path": path}

        mine = cc_entry("mine", "/home/u/my-ws")
        nested = cc_entry("nested", "/home/u/my/ws")
        dotted = cc_entry("dotted", "/home/u/my.ws")
        stub = cc_entry("stub", None)
        # cwd that doesn't encode to the dir name can't attribute the dir
        moved = cc_entry("moved", "/elsewhere")

        wanted = {_normalize_project("/home/u/my-ws")}
        assert _project_matches(mine, wanted)
        assert not _project_matches(nested, wanted)
        assert not _project_matches(dotted, wanted)
        assert _project_matches(stub, wanted)  # no cwd: lossy key fallback
        assert _project_matches(moved, wanted)

        assert _project_matches(nested, {_normalize_project("/home/u/my/ws")})
        assert not _project_matches(mine, {_normalize_project("/home/u/my/ws")})

    def test_sync_imports_real_start_time_from_trajectory(self, tmp_path: Path):
        """sync should record the real start time, not a noon-UTC placeholder.

        Regression test: previously, every synced Claude Code session landed at
        YYYY-MM-DDT12:00:00 because sync only had a date, not a datetime.  This
        collapsed 100+ sessions into a single hour and produced bogus noop
        spikes in downstream analytics (bandit, inference-review).
        """
        # CLAUDE_HOME points at a directory containing a `projects/` subdir
        claude_home = tmp_path / "cc"
        proj = claude_home / "projects" / "-home-user-proj"
        proj.mkdir(parents=True)
        traj = proj / "abc12345-aaaa-bbbb-cccc-ddddeeeeffff.jsonl"
        # File must exceed CC_MIN_SESSION_SIZE (4096 bytes) so it isn't filtered
        # out as a stub session by discover_cc_sessions.
        lines = [
            json.dumps({"type": "system", "timestamp": "2026-04-15T22:42:48Z"}),
            json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-04-15T22:43:00Z",
                    "message": {"role": "assistant", "content": "x" * 5000},
                }
            ),
        ]
        traj.write_text("\n".join(lines) + "\n")

        store_dir = tmp_path / "store"
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "--sessions-dir",
                str(store_dir),
                "sync",
                "--harness",
                "claude-code",
                "--since",
                "all",
            ],
            env={"CLAUDE_HOME": str(claude_home)},
        )
        assert result.exit_code == 0

        store = SessionStore(sessions_dir=store_dir)
        cc_records = [r for r in store.load_all() if r.harness == "claude-code"]
        assert len(cc_records) == 1
        # Must preserve the real hour/minute/second — not the noon placeholder
        assert cc_records[0].timestamp.startswith("2026-04-15T22:42:48")


class TestSyncFixTimestamps:
    def test_fix_timestamps_corrects_records(self, tmp_path: Path):
        """sync --fix-timestamps corrects timestamps from trajectory paths."""
        store = SessionStore(sessions_dir=tmp_path)
        # Create a record with wrong timestamp but correct trajectory_path
        rec = SessionRecord(
            harness="gptme",
            timestamp="2026-03-20T12:00:00+00:00",  # wrong: sync date
            trajectory_path="/fake/logs/2026-03-10-my-session/conversation.jsonl",
        )
        store.append(rec)

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--sessions-dir", str(tmp_path), "sync", "--fix-timestamps"],
        )
        assert result.exit_code == 0
        assert "Fixed 1 timestamp" in result.output

        # Verify the timestamp was corrected
        records = store.load_all()
        assert records[0].timestamp.startswith("2026-03-10")

    def test_fix_timestamps_respects_project(self, tmp_path: Path):
        """--project limits --fix-timestamps to records whose stored project matches."""
        store = SessionStore(sessions_dir=tmp_path)
        for name, project in [("mine", "/home/u/ws"), ("other", "/tmp"), ("none", None)]:
            store.append(
                SessionRecord(
                    harness="gptme",
                    timestamp="2026-03-20T12:00:00+00:00",  # wrong: sync date
                    trajectory_path=f"/fake/logs/2026-03-10-{name}/conversation.jsonl",
                    project=project,
                )
            )

        result = CliRunner().invoke(
            cli,
            [
                "--sessions-dir",
                str(tmp_path),
                "sync",
                "--fix-timestamps",
                "--project",
                "/home/u/ws/",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Fixed 1 timestamp(s) out of 1 record(s) matching --project" in result.output

        by_name = {r.trajectory_path.split("-")[-1].split("/")[0]: r for r in store.load_all()}
        assert len(by_name) == 3  # untouched records survive the rewrite
        assert by_name["mine"].timestamp.startswith("2026-03-10")
        assert by_name["other"].timestamp.startswith("2026-03-20")
        assert by_name["none"].timestamp.startswith("2026-03-20")

    def test_fix_timestamps_restores_real_time_from_trajectory(self, tmp_path: Path):
        """--fix-timestamps restores the real start time (not noon placeholder).

        Regression test for the noon-UTC placeholder bug: when sync imports a
        trajectory without extracting its first-event timestamp, every record
        lands at YYYY-MM-DDT12:00:00 with duration_seconds=0, collapsing the
        hourly distribution.  --fix-timestamps must detect these placeholders
        and recover the real start time from the trajectory file.
        """
        # Create a real Claude Code trajectory with a non-noon start time
        traj_dir = tmp_path / "projects" / "-home-user-proj"
        traj_dir.mkdir(parents=True)
        traj = traj_dir / "abc12345-0000-0000-0000-000000000000.jsonl"
        traj.write_text(json.dumps({"type": "system", "timestamp": "2026-04-15T22:42:48Z"}) + "\n")

        # Seed a placeholder record pointing at that trajectory
        store = SessionStore(sessions_dir=tmp_path / "store")
        store.append(
            SessionRecord(
                harness="claude-code",
                timestamp="2026-04-15T12:00:00+00:00",  # noon placeholder
                duration_seconds=0,
                trajectory_path=str(traj),
            )
        )

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--sessions-dir", str(tmp_path / "store"), "sync", "--fix-timestamps"],
        )
        assert result.exit_code == 0
        assert "Fixed 1 timestamp" in result.output

        rec = store.load_all()[0]
        assert rec.timestamp.startswith("2026-04-15T22:42:48")

    def test_fix_timestamps_restores_noon_placeholder_with_backfilled_duration(
        self, tmp_path: Path
    ):
        """--fix-timestamps also repairs noon-placeholders whose duration was backfilled.

        Regression for Greptile P1 on PR #668: records synced before the fix had
        duration_seconds=0 and noon timestamps. Later sync --with-signals runs
        populated duration_seconds to a non-zero value. The original detector
        required duration_seconds == 0, so these already-backfilled records were
        silently skipped. Detection should key on the synthetic noon timestamp
        itself, not on duration_seconds.
        """
        traj_dir = tmp_path / "projects" / "-home-user-proj"
        traj_dir.mkdir(parents=True)
        traj = traj_dir / "def67890-0000-0000-0000-000000000000.jsonl"
        traj.write_text(json.dumps({"type": "system", "timestamp": "2026-04-15T09:15:22Z"}) + "\n")

        store = SessionStore(sessions_dir=tmp_path / "store")
        store.append(
            SessionRecord(
                harness="claude-code",
                timestamp="2026-04-15T12:00:00+00:00",  # noon placeholder
                duration_seconds=1847,  # backfilled by --with-signals
                trajectory_path=str(traj),
            )
        )

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["--sessions-dir", str(tmp_path / "store"), "sync", "--fix-timestamps"],
        )
        assert result.exit_code == 0
        assert "Fixed 1 timestamp" in result.output

        rec = store.load_all()[0]
        assert rec.timestamp.startswith("2026-04-15T09:15:22")
        # Duration preserved — we only fix the timestamp, not the duration.
        assert rec.duration_seconds == 1847


# -- stats defaults ----------------------------------------------------------


class TestStatsDefaults:
    def test_stats_defaults_to_30d(self, tmp_path: Path):
        """stats without --since defaults to 30d window."""
        _seed_store(tmp_path)
        with _NO_DISCOVER:
            rc, out = _invoke(["stats"], tmp_path)
        assert rc == 0
        # Should show the 30-day header
        assert "30 days" in out.lower() or "all-time" in out.lower()

    def test_stats_since_all(self, tmp_path: Path):
        """stats --since all shows all-time stats."""
        _seed_store(tmp_path)
        rc, out = _invoke(["stats", "--since", "all", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert data["total"] == 5

    def test_stats_old_records_no_misleading_fallback(self, tmp_path: Path):
        """stats on store with only old records shows a helpful message, not 'run sync'."""
        from unittest.mock import patch

        store = SessionStore(sessions_dir=tmp_path)
        # Insert a record with a timestamp far in the past (outside the implicit 30d window)
        old_record = SessionRecord(
            harness="claude-code",
            model="opus",
            timestamp="2020-01-01T00:00:00+00:00",
        )
        store.append(old_record)
        with patch("gptme_sessions.cli._discover_all", return_value=[]):
            rc, out = _invoke(["stats"], tmp_path)
        assert rc == 0
        # Should NOT tell the user to run sync (misleading — data is already synced)
        assert "sync" not in out.lower()
        # Should point to --since all for all-time data
        assert "--since all" in out.lower() or "since all" in out.lower()

    def test_toplevel_old_records_no_misleading_fallback(self, tmp_path: Path):
        """Top-level cli() with only old records shows helpful message, not 'run sync'."""
        store = SessionStore(sessions_dir=tmp_path)
        old_record = SessionRecord(
            harness="claude-code",
            model="opus",
            timestamp="2020-01-01T00:00:00+00:00",
        )
        store.append(old_record)
        # Invoke without subcommand (top-level cli())
        rc, out = _invoke([], tmp_path)
        assert rc == 0
        # Should NOT tell the user to run sync
        assert "sync" not in out.lower()
        # Should point to --since all
        assert "--since all" in out.lower() or "since all" in out.lower()


# -- project filter ----------------------------------------------------------


class TestProjectFilter:
    def test_query_filter_by_project(self, tmp_path: Path):
        """query --project filters records by project name."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                harness="claude-code",
                model="opus",
                outcome="productive",
                project="/Users/erb/myproject",
            )
        )
        store.append(
            SessionRecord(
                harness="claude-code",
                model="sonnet",
                outcome="noop",
                project="/Users/erb/other",
            )
        )

        rc, out = _invoke(["query", "--project", "myproject", "--json"], tmp_path)
        assert rc == 0
        data = json.loads(out)
        assert len(data) == 1
        assert data[0]["project"] == "/Users/erb/myproject"


class TestRepairGradesCommand:
    def test_repair_grades_backfills_legacy_fields(self, tmp_path: Path):
        """repair-grades persists multivariate grade fields for legacy records."""
        store = SessionStore(sessions_dir=tmp_path)
        legacy = SessionRecord(
            session_id="legacy-sync",
            harness="claude-code",
            model="opus",
            trajectory_grade=0.64,
            llm_judge_score=0.82,
            llm_judge_reason="Strong execution on the active task.",
        )
        store.append(legacy)

        rc, out = _invoke(["repair-grades"], tmp_path)

        assert rc == 0
        assert "Repaired 1 record(s)" in out

        repaired = SessionStore(sessions_dir=tmp_path).load_all()[0]
        assert repaired.grades == {"productivity": 0.64, "alignment": 0.82}
        assert repaired.grade_reasons == {"alignment": "Strong execution on the active task."}

    def test_repair_grades_dry_run_does_not_rewrite_store(self, tmp_path: Path):
        """repair-grades --dry-run reports changes without persisting them."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                session_id="legacy-dry-run",
                harness="claude-code",
                model="opus",
                trajectory_grade=0.58,
            )
        )

        rc, out = _invoke(["repair-grades", "--dry-run"], tmp_path)

        assert rc == 0
        assert "Would repair 1 record(s)" in out

        persisted = SessionStore(sessions_dir=tmp_path).load_all()[0]
        assert persisted.grades == {}


class TestAutoTagCommand:
    def test_auto_tag_dry_run_does_not_rewrite_store(self, tmp_path: Path, monkeypatch) -> None:
        """auto-tag --dry-run previews inferred categories without persisting them."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = tmp_path / "session-a.jsonl"
        traj.write_text("{}\n", encoding="utf-8")
        store.append(
            SessionRecord(
                session_id="session-a",
                harness="codex",
                trajectory_path=str(traj),
            )
        )

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _path: {
                "inferred_category": "code",
                "file_writes": ["scripts/tool.py"],
                "journal_paths": [],
            },
        )

        rc, out = _invoke(["auto-tag", "--dry-run", "--json"], tmp_path)

        assert rc == 0
        data = json.loads(out)
        assert len(data) == 1
        assert data[0]["status"] == "would-update"
        assert data[0]["category"] == "code"

        persisted = SessionStore(sessions_dir=tmp_path).load_all()[0]
        assert persisted.category is None

    def test_auto_tag_updates_only_untagged_records(self, tmp_path: Path, monkeypatch) -> None:
        """auto-tag retags untagged records by default and leaves tagged ones alone."""
        store = SessionStore(sessions_dir=tmp_path)
        traj_a = tmp_path / "session-a.jsonl"
        traj_b = tmp_path / "session-b.jsonl"
        traj_a.write_text("{}\n", encoding="utf-8")
        traj_b.write_text("{}\n", encoding="utf-8")
        store.append(
            SessionRecord(
                session_id="session-a",
                harness="codex",
                trajectory_path=str(traj_a),
            )
        )
        store.append(
            SessionRecord(
                session_id="session-b",
                harness="codex",
                trajectory_path=str(traj_b),
                category="triage",
            )
        )

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _path: {
                "inferred_category": "code",
                "file_writes": ["scripts/tool.py"],
                "journal_paths": [],
            },
        )

        rc, out = _invoke(["auto-tag"], tmp_path)

        assert rc == 0
        assert "Tagged 1 record(s)" in out

        records = SessionStore(sessions_dir=tmp_path).load_all()
        assert records[0].category == "code"
        assert records[1].category == "triage"

    def test_auto_tag_mapping_file_overrides_signal_category(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Path override mappings take precedence over inferred trajectory category."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = tmp_path / "session-a.jsonl"
        traj.write_text("{}\n", encoding="utf-8")
        store.append(
            SessionRecord(
                session_id="session-a",
                harness="codex",
                trajectory_path=str(traj),
            )
        )
        mapping = tmp_path / "auto-tag.yml"
        mapping.write_text("scripts/twitter/: social\n", encoding="utf-8")

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _path: {
                "inferred_category": "code",
                "file_writes": ["scripts/twitter/post.py"],
                "journal_paths": [],
            },
        )

        rc, out = _invoke(["auto-tag", "--mapping-file", str(mapping), "--json"], tmp_path)

        assert rc == 0
        data = json.loads(out)
        assert data[0]["status"] == "updated"
        assert data[0]["category"] == "social"
        assert data[0]["source"] == "mapping:scripts/twitter/"

        persisted = SessionStore(sessions_dir=tmp_path).load_all()[0]
        assert persisted.category == "social"


class TestDedupCommand:
    @staticmethod
    def _overlapping_pair(store: SessionStore) -> None:
        """Two same-harness records overlapping ~80%, one richer than the other."""
        # rich: 10:00-10:10, has category + journal_path + deliverable
        store.append(
            SessionRecord(
                session_id="rich",
                harness="claude-code",
                start_time="2026-05-31T10:00:00+00:00",
                end_time="2026-05-31T10:10:00+00:00",
                category="code",
                journal_path="/journal/rich.md",
                deliverables=["sha-rich"],
            )
        )
        # poor: 10:02-10:12 (8/10 min overlap of the 10-min interval = 0.8),
        # carries a project the rich record lacks + a unique deliverable
        store.append(
            SessionRecord(
                session_id="poor",
                harness="claude-code",
                start_time="2026-05-31T10:02:00+00:00",
                end_time="2026-05-31T10:12:00+00:00",
                project="/home/bob/bob",
                deliverables=["sha-poor"],
            )
        )

    def test_dedup_dry_run_does_not_rewrite(self, tmp_path: Path) -> None:
        """dedup --dry-run reports the merge plan without mutating the store."""
        store = SessionStore(sessions_dir=tmp_path)
        self._overlapping_pair(store)

        rc, out = _invoke(["dedup", "--dry-run", "--json"], tmp_path)

        assert rc == 0
        data = json.loads(out)
        assert len(data) == 1
        assert data[0]["keeper"] == "rich"
        assert data[0]["duplicates"][0]["session_id"] == "poor"
        assert data[0]["duplicates"][0]["status"] == "would-merge"

        # Nothing persisted: poor keeps no duplicate_of marker, rich unchanged.
        reloaded = {r.session_id: r for r in SessionStore(sessions_dir=tmp_path).load_all()}
        assert reloaded["rich"].project is None
        assert reloaded["poor"]._legacy_fields.get("duplicate_of") is None

    def test_dedup_merges_into_richer_record(self, tmp_path: Path) -> None:
        """dedup enriches the keeper and tags the duplicate without deleting it."""
        store = SessionStore(sessions_dir=tmp_path)
        self._overlapping_pair(store)

        rc, out = _invoke(["dedup"], tmp_path)

        assert rc == 0
        assert "Merged 1 duplicate record(s)" in out

        reloaded = {r.session_id: r for r in SessionStore(sessions_dir=tmp_path).load_all()}
        # Both records are preserved (no deletion).
        assert set(reloaded) == {"rich", "poor"}
        # Keeper gained the project it was missing and the duplicate's deliverable.
        assert reloaded["rich"].project == "/home/bob/bob"
        assert set(reloaded["rich"].deliverables) == {"sha-rich", "sha-poor"}
        # Duplicate is tagged so analytics can filter it.
        assert reloaded["poor"]._legacy_fields.get("duplicate_of") == "rich"

    def test_dedup_is_idempotent(self, tmp_path: Path) -> None:
        """A second dedup run finds nothing new to merge."""
        store = SessionStore(sessions_dir=tmp_path)
        self._overlapping_pair(store)
        _invoke(["dedup"], tmp_path)

        rc, out = _invoke(["dedup"], tmp_path)

        assert rc == 0
        assert "all already deduped" in out

    def test_dedup_ignores_different_harness(self, tmp_path: Path) -> None:
        """Overlapping records from different harnesses are not merged."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                session_id="cc",
                harness="claude-code",
                start_time="2026-05-31T10:00:00+00:00",
                end_time="2026-05-31T10:10:00+00:00",
            )
        )
        store.append(
            SessionRecord(
                session_id="gptme",
                harness="gptme",
                start_time="2026-05-31T10:00:00+00:00",
                end_time="2026-05-31T10:10:00+00:00",
            )
        )

        rc, out = _invoke(["dedup"], tmp_path)

        assert rc == 0
        assert "No duplicate session records found" in out

    def test_dedup_respects_min_overlap_threshold(self, tmp_path: Path) -> None:
        """Records overlapping below --min-overlap are left untouched."""
        store = SessionStore(sessions_dir=tmp_path)
        # Jaccard = intersection/union = 2 min / 18 min ≈ 0.11, below the 0.6 default.
        store.append(
            SessionRecord(
                session_id="a",
                harness="claude-code",
                start_time="2026-05-31T10:00:00+00:00",
                end_time="2026-05-31T10:10:00+00:00",
            )
        )
        store.append(
            SessionRecord(
                session_id="b",
                harness="claude-code",
                start_time="2026-05-31T10:08:00+00:00",
                end_time="2026-05-31T10:18:00+00:00",
            )
        )

        rc, out = _invoke(["dedup"], tmp_path)

        assert rc == 0
        assert "No duplicate session records found" in out

    def test_dedup_preserves_zero_score(self, tmp_path: Path) -> None:
        """A keeper with llm_judge_score=0.0 must not have it overwritten."""
        store = SessionStore(sessions_dir=tmp_path)
        # rich: overlapping interval, has a valid worst-case score of 0.0
        store.append(
            SessionRecord(
                session_id="scored",
                harness="claude-code",
                start_time="2026-05-31T10:00:00+00:00",
                end_time="2026-05-31T10:10:00+00:00",
                category="code",
                llm_judge_score=0.0,
                journal_path="/journal/scored.md",
            )
        )
        # poor duplicate carries a better score the keeper must NOT adopt
        store.append(
            SessionRecord(
                session_id="scored-dup",
                harness="claude-code",
                start_time="2026-05-31T10:01:00+00:00",
                end_time="2026-05-31T10:11:00+00:00",
                llm_judge_score=0.9,
            )
        )

        _invoke(["dedup"], tmp_path)

        reloaded = {r.session_id: r for r in SessionStore(sessions_dir=tmp_path).load_all()}
        assert reloaded["scored"].llm_judge_score == 0.0

    def test_dedup_identical_zero_duration(self, tmp_path: Path) -> None:
        """Two zero-duration records at the same instant count as duplicates."""
        store = SessionStore(sessions_dir=tmp_path)
        ts = "2026-05-31T10:00:00+00:00"
        store.append(
            SessionRecord(
                session_id="instant-rich",
                harness="gptme",
                start_time=ts,
                end_time=ts,
                category="code",
                journal_path="/journal/instant-rich.md",
            )
        )
        store.append(
            SessionRecord(
                session_id="instant-dup",
                harness="gptme",
                start_time=ts,
                end_time=ts,
            )
        )

        rc, out = _invoke(["dedup"], tmp_path)

        assert rc == 0
        assert "Merged 1 duplicate record(s)" in out
        reloaded = {r.session_id: r for r in SessionStore(sessions_dir=tmp_path).load_all()}
        assert reloaded["instant-dup"]._legacy_fields.get("duplicate_of") == "instant-rich"

    def test_dedup_keeper_no_deliverables_merges_from_dup(self, tmp_path: Path) -> None:
        """Crash guard: keeper.deliverables=None must not raise AttributeError."""
        store = SessionStore(sessions_dir=tmp_path)
        # keeper has no deliverables — exercises the None-guard in _merge_into_keeper
        store.append(
            SessionRecord(
                session_id="keeper",
                harness="claude-code",
                start_time="2026-05-31T10:00:00+00:00",
                end_time="2026-05-31T10:10:00+00:00",
                category="code",
                deliverables=None,  # type: ignore[arg-type]
            )
        )
        store.append(
            SessionRecord(
                session_id="dup",
                harness="claude-code",
                start_time="2026-05-31T10:02:00+00:00",
                end_time="2026-05-31T10:12:00+00:00",
                deliverables=["sha-from-dup"],
            )
        )

        rc, out = _invoke(["dedup"], tmp_path)

        assert rc == 0, out
        reloaded = {r.session_id: r for r in SessionStore(sessions_dir=tmp_path).load_all()}
        assert "sha-from-dup" in (reloaded["keeper"].deliverables or [])

    def test_dedup_merges_grades_and_deliverable_details(self, tmp_path: Path) -> None:
        """grades and deliverable_details from the duplicate are merged into the keeper."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                session_id="keeper",
                harness="claude-code",
                start_time="2026-05-31T10:00:00+00:00",
                end_time="2026-05-31T10:10:00+00:00",
                category="code",
                grades={"alignment": 0.8},
                deliverable_details=[{"url": "https://github.com/org/repo/pull/1"}],
            )
        )
        store.append(
            SessionRecord(
                session_id="dup",
                harness="claude-code",
                start_time="2026-05-31T10:02:00+00:00",
                end_time="2026-05-31T10:12:00+00:00",
                grades={"productivity": 0.9},
                deliverable_details=[{"url": "https://github.com/org/repo/pull/2"}],
            )
        )

        rc, out = _invoke(["dedup"], tmp_path)

        assert rc == 0, out
        reloaded = {r.session_id: r for r in SessionStore(sessions_dir=tmp_path).load_all()}
        keeper = reloaded["keeper"]
        # Existing grades key preserved; dup's new key added.
        assert keeper.grades.get("alignment") == pytest.approx(0.8)
        assert keeper.grades.get("productivity") == pytest.approx(0.9)
        # Existing detail preserved; dup's new detail added.
        urls = [d["url"] for d in (keeper.deliverable_details or [])]
        assert "https://github.com/org/repo/pull/1" in urls
        assert "https://github.com/org/repo/pull/2" in urls


class TestFmtSince:
    """Tests for _fmt_since: user-facing since-description formatting."""

    @pytest.mark.parametrize(
        "since_days,expected",
        [
            (None, "all time"),
            (30.0, "30 days"),
            (7.0, "7 days"),
            (2 / 24, "2 hours"),  # 2 hours
            (30 / 1440, "30 minutes"),  # 30 minutes
            (90 / 86400, "90 seconds"),
            (12 / 24, "12 hours"),  # 0.5 days
            (1.5, "1.5 days"),
            (0 / 86400, "0 seconds"),
            (60 / 86400, "60 seconds"),  # 1 minute → seconds
        ],
    )
    def test_fmt_since(self, since_days: float | None, expected: str):
        from gptme_sessions.cli import _fmt_since

        assert _fmt_since(since_days) == expected


class TestSyncRouteBackfill:
    """sync --signals must backfill Pi route metadata on complete legacy records."""

    def test_pi_uses_source_revision_instead_of_missing_field_backfill(self) -> None:
        from gptme_sessions.cli import _usage_backfill_fields

        pi_fields = _usage_backfill_fields("pi")
        # Pi fields such as cost/provider/stop reason can legitimately be
        # absent. A durable trajectory revision drives the one-time legacy
        # enrichment and later resumed-session refresh instead.
        assert pi_fields == ()

        copilot_fields = _usage_backfill_fields("copilot-cli")
        assert "provider" not in copilot_fields
        assert "stop_reason" not in copilot_fields
        assert "cost_usd" not in copilot_fields
        assert "token_count" not in copilot_fields

        gptme_fields = _usage_backfill_fields("gptme")
        assert "provider" not in gptme_fields
        assert "cost_usd" not in gptme_fields
        assert "token_count" in gptme_fields
        assert "stop_reason" not in gptme_fields

        grok_fields = _usage_backfill_fields("grok-build")
        assert "stop_reason" in grok_fields
        assert "token_count" in grok_fields

    def test_sync_signals_backfills_pi_route_metadata_for_existing_known_record(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sys

        from gptme_sessions.cli import main

        fake_file = tmp_path / "session.jsonl"
        fake_file.touch()

        monkeypatch.setattr("gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [])
        monkeypatch.setattr(
            "gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [fake_file]
        )
        monkeypatch.setattr("gptme_sessions.discovery.discover_codex_sessions", lambda *a, **kw: [])
        monkeypatch.setattr(
            "gptme_sessions.discovery.discover_copilot_sessions", lambda *a, **kw: []
        )
        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda p: {
                "productive": True,
                "session_duration_s": 90,
                "deliverables": [],
                "inferred_category": "code",
                "usage": {
                    "provider": "xai",
                    "model": "grok-4.6",
                    "cost": 0.0,
                    "stop_reason": "stop",
                },
            },
        )

        sessions_dir = tmp_path / "sessions"
        store = SessionStore(sessions_dir=sessions_dir)
        store.append(
            SessionRecord(
                harness="pi",
                trajectory_path=str(fake_file),
                outcome="productive",
                duration_seconds=90,
                token_count=1200,
                input_tokens=800,
                output_tokens=400,
                cache_creation_tokens=10,
                cache_read_tokens=20,
                sys_prompt_tokens=100,
                context_peak_tokens=900,
                context_window=128000,
                sys_prompt_bytes=400,
                first_turn_bytes=800,
                context_peak_bytes=800,
                session_total_bytes=1600,
            )
        )

        monkeypatch.setattr(
            sys,
            "argv",
            ["gptme-sessions", "--sessions-dir", str(sessions_dir), "sync", "--signals"],
        )
        rc = main()
        assert rc == 0
        captured = capsys.readouterr()
        assert "updated 1" in captured.out

        records = store.load_all()
        assert len(records) == 1
        assert records[0].outcome == "productive"
        assert records[0].provider == "xai"
        assert records[0].model == "grok-4.6"
        assert records[0].cost_usd == 0.0
        assert records[0].stop_reason == "stop"

    def test_sync_backfills_missing_trajectory_revision_without_reextract(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Existing non-Pi records missing revision get a cheap stat stamp."""
        import sys

        from gptme_sessions.cli import main
        from gptme_sessions.record import trajectory_revision_for

        fake_file = tmp_path / "session.jsonl"
        fake_file.write_text("{}\n")

        monkeypatch.setattr("gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [])
        monkeypatch.setattr("gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [])
        monkeypatch.setattr(
            "gptme_sessions.discovery.discover_codex_sessions", lambda *a, **kw: [fake_file]
        )
        monkeypatch.setattr(
            "gptme_sessions.discovery.discover_copilot_sessions", lambda *a, **kw: []
        )
        monkeypatch.setattr("gptme_sessions.discovery.discover_pi_sessions", lambda *a, **kw: [])

        def _fail_extract(path: Path) -> dict:
            raise AssertionError(f"revision backfill must not re-extract {path}")

        monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _fail_extract)

        sessions_dir = tmp_path / "sessions"
        store = SessionStore(sessions_dir=sessions_dir)
        store.append(
            SessionRecord(
                harness="codex",
                trajectory_path=str(fake_file),
                outcome="productive",
                duration_seconds=90,
                token_count=1200,
                input_tokens=800,
                output_tokens=400,
                cache_creation_tokens=10,
                cache_read_tokens=20,
                sys_prompt_tokens=100,
                context_peak_tokens=900,
                context_window=128000,
                sys_prompt_bytes=400,
                first_turn_bytes=800,
                context_peak_bytes=800,
                session_total_bytes=1600,
            )
        )

        monkeypatch.setattr(
            sys,
            "argv",
            ["gptme-sessions", "--sessions-dir", str(sessions_dir), "sync", "--signals"],
        )
        rc = main()
        assert rc == 0
        captured = capsys.readouterr()
        assert "updated 1" in captured.out

        records = store.load_all()
        assert len(records) == 1
        assert records[0].trajectory_revision == trajectory_revision_for(fake_file)


class TestRegradeOutcomeHelper:
    """Unit tests for ``_regrade_outcome`` — the mapping must freeze
    process-derived and operator-annotated outcomes itself, not rely on
    a caller-side guard.
    """

    def test_maps_productive_and_noop(self) -> None:
        assert _regrade_outcome("noop", True) == "productive"
        assert _regrade_outcome("unknown", False) == "noop"
        assert _regrade_outcome("productive", False) == "noop"

    def test_preserves_process_outcomes(self) -> None:
        assert _regrade_outcome("failed", False) == "failed"
        assert _regrade_outcome("failed", True) == "failed"
        assert _regrade_outcome("violated_policy", True) == "violated_policy"

    def test_preserves_annotated_outcomes(self) -> None:
        assert _regrade_outcome("noop", True, annotated=True) == "noop"
        assert _regrade_outcome("productive", False, annotated=True) == "productive"
        assert _regrade_outcome("failed", False, annotated=True) == "failed"


class TestRegradeCommand:
    """Tests for the ``regrade`` command."""

    def _make_codex_traj(self, tmp_path: Path, name: str = "traj.jsonl") -> Path:
        """Write a minimal Codex JSONL trajectory to tmp_path."""
        traj = tmp_path / name
        traj.write_text("{}\n", encoding="utf-8")
        return traj

    def test_regrade_flips_false_noop_to_productive(self, tmp_path: Path, monkeypatch) -> None:
        """A noop record re-extracts as productive when the trajectory has commits."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        store.append(
            SessionRecord(
                session_id="false-noop-1",
                harness="codex",
                outcome="noop",
                trajectory_path=str(traj),
                deliverables=[],
            )
        )

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _: {
                "productive": True,
                "git_commits": ["fix: something (abc1234)"],
                "file_writes": ["src/foo.py"],
                "deliverables": ["fix: something (abc1234)"],
                "deliverable_details": [],
                "session_duration_s": 300,
                "inferred_category": "code",
                "usage": None,
            },
        )

        rc, out = _invoke(["regrade", "--harness", "codex"], tmp_path)

        assert rc == 0, out
        assert "Regraded 1 record(s)" in out

        records = store.load_all()
        assert len(records) == 1
        assert records[0].outcome == "productive"
        assert records[0].deliverables == ["fix: something (abc1234)"]

    def test_regrade_dry_run_does_not_persist(self, tmp_path: Path, monkeypatch) -> None:
        """--dry-run reports what would change without touching the store."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        store.append(
            SessionRecord(
                session_id="dry-run-noop",
                harness="codex",
                outcome="noop",
                trajectory_path=str(traj),
            )
        )

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _: {
                "productive": True,
                "git_commits": ["feat: x (bbb2222)"],
                "file_writes": [],
                "deliverables": ["feat: x (bbb2222)"],
                "deliverable_details": [],
                "session_duration_s": 120,
                "inferred_category": None,
                "usage": None,
            },
        )

        rc, out = _invoke(["regrade", "--dry-run"], tmp_path)

        assert rc == 0, out
        assert "would regrade" in out.lower()
        assert "Would regrade 1 record(s)" in out

        # Store must be unchanged.
        persisted = store.load_all()[0]
        assert persisted.outcome == "noop"

    def test_regrade_leaves_genuine_noops_unchanged(self, tmp_path: Path, monkeypatch) -> None:
        """A noop that truly has no commits stays noop."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        store.append(
            SessionRecord(
                session_id="genuine-noop",
                harness="codex",
                outcome="noop",
                trajectory_path=str(traj),
            )
        )

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _: {
                "productive": False,
                "git_commits": [],
                "file_writes": [],
                "deliverables": [],
                "deliverable_details": [],
                "session_duration_s": 60,
                "inferred_category": None,
                "usage": None,
            },
        )

        rc, out = _invoke(["regrade", "--harness", "codex"], tmp_path)

        assert rc == 0, out
        assert "Regraded 0 record(s)" in out

        persisted = store.load_all()[0]
        assert persisted.outcome == "noop"

    def test_regrade_respects_annotated_outcome(self, tmp_path: Path, monkeypatch) -> None:
        """Manually annotated outcomes are not overridden."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        rec = SessionRecord(
            session_id="annotated-noop",
            harness="codex",
            outcome="noop",
            trajectory_path=str(traj),
            annotated_fields=["outcome"],
        )
        store.append(rec)

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _: {
                "productive": True,
                "git_commits": ["fix: something (ccc3333)"],
                "file_writes": [],
                "deliverables": ["fix: something (ccc3333)"],
                "deliverable_details": [],
                "session_duration_s": 200,
                "inferred_category": None,
                "usage": None,
            },
        )

        rc, out = _invoke(["regrade", "--harness", "codex"], tmp_path)

        assert rc == 0, out
        persisted = store.load_all()[0]
        # Annotated outcome must not change.
        assert persisted.outcome == "noop"
        assert "→ productive" not in out
        assert "Regraded 0 record(s)" in out

    def test_regrade_dry_run_preserves_annotated_outcome(self, tmp_path: Path, monkeypatch) -> None:
        """Dry-run must not report an annotated outcome as a would-regrade."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        store.append(
            SessionRecord(
                session_id="annotated-dry-run",
                harness="codex",
                outcome="noop",
                trajectory_path=str(traj),
                annotated_fields=["outcome"],
            )
        )

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _: {
                "productive": True,
                "git_commits": ["fix: something (ccc3333)"],
                "file_writes": [],
                "deliverables": ["fix: something (ccc3333)"],
                "deliverable_details": [],
                "session_duration_s": 200,
                "inferred_category": None,
                "usage": None,
            },
        )

        rc, out = _invoke(["regrade", "--dry-run"], tmp_path)

        assert rc == 0, out
        assert "would regrade:" not in out.lower()
        assert "Would regrade 0 record(s)" in out
        assert store.load_all()[0].outcome == "noop"

    def test_regrade_all_preserves_annotated_outcome(self, tmp_path: Path, monkeypatch) -> None:
        """--outcome all still freezes operator-annotated outcomes."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        store.append(
            SessionRecord(
                session_id="annotated-all",
                harness="codex",
                outcome="noop",
                trajectory_path=str(traj),
                annotated_fields=["outcome"],
            )
        )
        store.append(
            SessionRecord(
                session_id="false-noop",
                harness="codex",
                outcome="noop",
                trajectory_path=str(traj),
            )
        )

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _: {
                "productive": True,
                "git_commits": ["fix: x (eee5555)"],
                "file_writes": [],
                "deliverables": ["fix: x (eee5555)"],
                "deliverable_details": [],
                "session_duration_s": 90,
                "inferred_category": None,
                "usage": None,
            },
        )

        rc, out = _invoke(["regrade", "--outcome", "all"], tmp_path)

        assert rc == 0, out
        records = {r.session_id: r for r in store.load_all()}
        assert records["annotated-all"].outcome == "noop"
        assert records["false-noop"].outcome == "productive"

    def test_regrade_missing_trajectory_preserves_annotated(self, tmp_path: Path) -> None:
        """A missing trajectory must not reset an annotated outcome to unknown."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                session_id="annotated-missing-traj",
                harness="codex",
                outcome="noop",
                trajectory_path=str(tmp_path / "nonexistent.jsonl"),
                annotated_fields=["outcome"],
            )
        )

        rc, out = _invoke(["regrade", "--outcome", "noop"], tmp_path)

        assert rc == 0, out
        persisted = store.load_all()[0]
        assert persisted.outcome == "noop"
        assert "reset to unknown" not in out

    @pytest.mark.parametrize(
        "outcome", ["productive", "noop", "unknown", "failed", "violated_policy"]
    )
    @pytest.mark.parametrize("trajectory_path", [None, "nonexistent.jsonl"])
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_regrade_missing_transcript_preserves_record(
        self, tmp_path: Path, outcome: str, trajectory_path: str | None, dry_run: bool
    ) -> None:
        """A pruned or unavailable transcript is no evidence for a new outcome."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                session_id="missing-traj",
                harness="codex",
                outcome=outcome,
                trajectory_path=str(tmp_path / trajectory_path) if trajectory_path else None,
            )
        )

        before = store.path.read_bytes()
        args = ["regrade", "--outcome", "all"] + (["--dry-run"] if dry_run else [])
        rc, out = _invoke(args, tmp_path)

        assert rc == 0, out
        persisted = store.load_all()[0]
        assert persisted.outcome == outcome
        assert store.path.read_bytes() == before
        assert "not regraded: transcript missing" in out
        assert ("missing-traj" in out) == dry_run
        assert f"{'Would regrade' if dry_run else 'Regraded'} 0 record(s)" in out
        assert "reset to unknown" not in out

    def test_regrade_harness_filter_skips_other_harnesses(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """--harness restricts regrading to matching records only."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        store.append(
            SessionRecord(
                session_id="codex-noop",
                harness="codex",
                outcome="noop",
                trajectory_path=str(traj),
            )
        )
        store.append(
            SessionRecord(
                session_id="cc-noop",
                harness="claude-code",
                outcome="noop",
                trajectory_path=str(traj),
            )
        )

        calls = []

        def _mock_extract(path):
            calls.append(path)
            return {
                "productive": True,
                "git_commits": ["fix: x (ddd4444)"],
                "file_writes": [],
                "deliverables": ["fix: x (ddd4444)"],
                "deliverable_details": [],
                "session_duration_s": 100,
                "inferred_category": None,
                "usage": None,
            }

        monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _mock_extract)

        rc, out = _invoke(["regrade", "--harness", "codex"], tmp_path)

        assert rc == 0, out
        # Only one extraction call (for the codex record).
        assert len(calls) == 1

        records = {r.session_id: r for r in store.load_all()}
        assert records["codex-noop"].outcome == "productive"
        assert records["cc-noop"].outcome == "noop"

    def test_regrade_preserves_failed_on_nonproductive_extract(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Failed is process-derived; a nonproductive trajectory must not collapse it to noop."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        store.append(
            SessionRecord(
                session_id="failed-crash",
                harness="codex",
                outcome="failed",
                exit_code=1,
                trajectory_path=str(traj),
            )
        )

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _: {
                "productive": False,
                "git_commits": [],
                "file_writes": [],
                "deliverables": [],
                "deliverable_details": [],
                "session_duration_s": 12,
                "inferred_category": None,
                "usage": None,
            },
        )

        rc, out = _invoke(["regrade", "--outcome", "failed"], tmp_path)

        assert rc == 0, out
        persisted = store.load_all()[0]
        assert persisted.outcome == "failed"
        assert "→ noop" not in out

    def test_regrade_all_does_not_erase_failed(self, tmp_path: Path, monkeypatch) -> None:
        """--outcome all keeps failed and missing-transcript records while updating others."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        store.append(
            SessionRecord(
                session_id="false-noop",
                harness="codex",
                outcome="noop",
                trajectory_path=str(traj),
            )
        )
        store.append(
            SessionRecord(
                session_id="still-failed",
                harness="codex",
                outcome="failed",
                exit_code=1,
                trajectory_path=str(traj),
            )
        )
        store.append(
            SessionRecord(
                session_id="policy-hit",
                harness="codex",
                outcome="violated_policy",
                trajectory_path=str(traj),
            )
        )
        missing = SessionRecord(
            session_id="pruned-productive",
            harness="codex",
            outcome="productive",
            trajectory_path=str(tmp_path / "pruned.jsonl"),
            deliverables=["fix: kept (abc1234)"],
            trajectory_grade=0.8,
        )
        store.append(missing)

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _: {
                "productive": True,
                "git_commits": ["fix: x (eee5555)"],
                "file_writes": [],
                "deliverables": ["fix: x (eee5555)"],
                "deliverable_details": [],
                "session_duration_s": 90,
                "inferred_category": None,
                "usage": None,
            },
        )

        rc, out = _invoke(["regrade", "--outcome", "all"], tmp_path)

        assert rc == 0, out
        records = {r.session_id: r for r in store.load_all()}
        assert records["false-noop"].outcome == "productive"
        assert records["still-failed"].outcome == "failed"
        assert records["policy-hit"].outcome == "violated_policy"
        assert records["pruned-productive"].to_dict() == missing.to_dict()

    def test_regrade_missing_trajectory_preserves_failed(self, tmp_path: Path) -> None:
        """A missing trajectory must not reset process-derived failed to unknown."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                session_id="failed-missing-traj",
                harness="codex",
                outcome="failed",
                exit_code=1,
                trajectory_path=str(tmp_path / "nonexistent.jsonl"),
            )
        )

        rc, out = _invoke(["regrade", "--outcome", "failed"], tmp_path)

        assert rc == 0, out
        persisted = store.load_all()[0]
        assert persisted.outcome == "failed"
        assert "reset to unknown" not in out

    def test_regrade_preserves_concurrent_record_updates(self, tmp_path: Path, monkeypatch) -> None:
        """A concurrent annotation during extraction must survive rewrite."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = self._make_codex_traj(tmp_path)
        store.append(
            SessionRecord(
                session_id="race-1",
                harness="codex",
                model="old-model",
                outcome="noop",
                trajectory_path=str(traj),
            )
        )

        def _extract(_path: Path) -> dict:
            with store.lock():
                records = store.load_all()
                records[0].model = "concurrent-model"
                if "model" not in records[0].annotated_fields:
                    records[0].annotated_fields.append("model")
                store.rewrite(records)
            return {
                "productive": True,
                "git_commits": ["fix: race (fff6666)"],
                "file_writes": [],
                "deliverables": ["fix: race (fff6666)"],
                "deliverable_details": [],
                "session_duration_s": 80,
                "inferred_category": None,
                "usage": None,
            }

        monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract)

        rc, out = _invoke(["regrade", "--harness", "codex"], tmp_path)

        assert rc == 0, out
        persisted = store.load_all()[0]
        assert persisted.outcome == "productive"
        assert persisted.model == "concurrent-model"
        assert "model" in persisted.annotated_fields


# -- subagent_summary propagation through sync/regrade/dedup helpers ---------


class TestSubagentSummaryPropagation:
    """extract_from_path's subagent_summary must reach persisted records on
    every lifecycle path, not just post_session (gptme-contrib#1672 review)."""

    @staticmethod
    def _extract_result() -> dict:
        return {
            "productive": True,
            "session_duration_s": 120,
            "deliverables": [],
            "deliverable_details": [],
            "inferred_category": "code",
            "subagent_summary": {
                "subagents_total": 2,
                "subagents_depth_max": 1,
            },
            "usage": None,
        }

    def test_backfill_record_gains_subagent_summary(self) -> None:
        from gptme_sessions.cli import _apply_extract_result_to_record

        record = SessionRecord(session_id="s1", harness="gptme")
        changed = _apply_extract_result_to_record(record, self._extract_result())

        assert changed is True
        assert record.subagent_summary == {
            "subagents_total": 2,
            "subagents_depth_max": 1,
        }

    def test_refresh_replaces_stale_subagent_summary(self) -> None:
        from gptme_sessions.cli import _apply_extract_result_to_record

        stale = {"subagents_total": 9, "subagents_depth_max": 3}
        record = SessionRecord(session_id="s1", harness="gptme", subagent_summary=stale)
        changed = _apply_extract_result_to_record(record, self._extract_result())

        assert changed is True
        assert record.subagent_summary == {
            "subagents_total": 2,
            "subagents_depth_max": 1,
        }

    def test_refresh_preserves_annotated_subagent_summary(self) -> None:
        from gptme_sessions.cli import _apply_extract_result_to_record

        annotated = {"subagents_total": 9, "subagents_depth_max": 3}
        record = SessionRecord(session_id="s1", harness="gptme", subagent_summary=annotated)
        record.annotated_fields.append("subagent_summary")
        _apply_extract_result_to_record(record, self._extract_result())

        assert record.subagent_summary == annotated

    def test_kwargs_populates_subagent_summary(self) -> None:
        from gptme_sessions.cli import _apply_extract_result_to_kwargs

        kwargs: dict = {}
        _apply_extract_result_to_kwargs(kwargs, self._extract_result())

        assert kwargs["subagent_summary"] == {
            "subagents_total": 2,
            "subagents_depth_max": 1,
        }

    def test_kwargs_omits_non_dict_subagent_summary(self) -> None:
        from gptme_sessions.cli import _apply_extract_result_to_kwargs

        kwargs: dict = {}
        result = self._extract_result()
        result["subagent_summary"] = None
        _apply_extract_result_to_kwargs(kwargs, result)

        assert "subagent_summary" not in kwargs

    def test_regrade_backfills_subagent_summary(self, tmp_path: Path, monkeypatch) -> None:
        """Regrade's re-extraction must not persist None after a successful extract."""
        store = SessionStore(sessions_dir=tmp_path)
        traj = tmp_path / "traj.jsonl"
        traj.write_text("{}\n", encoding="utf-8")
        record = SessionRecord(
            session_id="regrade-sum",
            harness="codex",
            outcome="noop",
            trajectory_path=str(traj),
            deliverables=[],
        )
        store.append(record)

        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda _: self._extract_result(),
        )

        from click.testing import CliRunner

        from gptme_sessions.cli import cli

        runner = CliRunner()
        result = runner.invoke(
            cli, ["--sessions-dir", str(tmp_path), "regrade", "--harness", "codex"]
        )
        assert result.exit_code == 0, result.output

        persisted = store.load_all()[0]
        assert persisted.subagent_summary == {
            "subagents_total": 2,
            "subagents_depth_max": 1,
        }

    def test_dedup_keeper_gains_subagent_summary_from_duplicate(self, tmp_path: Path) -> None:
        """Dedup must copy an available summary into a keeper that lacks it."""
        store = SessionStore(sessions_dir=tmp_path)
        store.append(
            SessionRecord(
                session_id="keeper",
                harness="claude-code",
                start_time="2026-05-31T10:00:00+00:00",
                end_time="2026-05-31T10:10:00+00:00",
                category="code",
            )
        )
        store.append(
            SessionRecord(
                session_id="dup",
                harness="claude-code",
                start_time="2026-05-31T10:02:00+00:00",
                end_time="2026-05-31T10:12:00+00:00",
                subagent_summary={"subagents_total": 4, "subagents_depth_max": 2},
            )
        )

        from click.testing import CliRunner

        from gptme_sessions.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["--sessions-dir", str(tmp_path), "dedup"])
        assert result.exit_code == 0, result.output

        reloaded = {r.session_id: r for r in store.load_all()}
        assert reloaded["keeper"].subagent_summary == {
            "subagents_total": 4,
            "subagents_depth_max": 2,
        }
