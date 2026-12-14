"""The CLI reads a ledger and real aggregation seams, never a model."""

from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock

from click.testing import CliRunner
import pytest

from gptme_activity_summary import drift_cli
from gptme_activity_summary.aw_data import AWActivity, CategoryUsage
from gptme_activity_summary.cli import cli


NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(drift_cli, "datetime", Clock)


def write_ledger(tmp_path):
    today = NOW.date()
    path = tmp_path / "intent.yaml"
    path.write_text(f"""version: 1
intents:
  - id: ship
    statement: Ship the release
    category: [Release]
    declared_on: {today - timedelta(days=7)}
    through: {today}
    min_share: 0.5
""")
    return path


def observation(day, *, basis="window"):
    return AWActivity(
        start_date=day,
        end_date=day,
        available=True,
        hostname="synthetic",
        afk_filtered=basis == "window",
        time_basis=basis,
        category_source="fixture",
        known_categories=[("Release",), ("Maintenance",)],
        total_active_seconds=7200,
        categories=[CategoryUsage(["Maintenance"], 7200)],
    )


@pytest.mark.parametrize("source", ["window", "agent-session"])
@pytest.mark.parametrize("output_format", ["json", "text"])
def test_command_produces_bounded_evidence(tmp_path, monkeypatch, source, output_format):
    path = write_ledger(tmp_path)
    window = Mock(side_effect=lambda start, end, **kw: observation(start))
    agent = Mock(side_effect=lambda day, **kw: observation(day, basis="agent-session"))
    monkeypatch.setattr(drift_cli, "fetch_aw_activity", window)
    monkeypatch.setattr(drift_cli, "fetch_agent_activity", agent)
    args = [
        "drift",
        "--intents",
        str(path),
        "--format",
        output_format,
        "--source",
        source,
        "--aw-host",
        "synthetic",
    ]
    if source == "agent-session":
        args += ["--workspace", "fixture"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    if output_format == "json":
        report = json.loads(result.output)
        assert report["status"] == "findings"
        assert len(report["findings"]) == 1
        assert len(report["findings"][0]["evidence"]) == 3
        assert report["findings"][0]["time_basis"] == source
    else:
        assert "re-plan?" in result.output
        assert "0/7200s" in result.output
    selected, other = (agent, window) if source == "agent-session" else (window, agent)
    assert selected.call_count == 3
    other.assert_not_called()
    if source == "agent-session":
        assert selected.call_args.kwargs == {
            "hostname": "synthetic",
            "workspace": "fixture",
            "vocabulary_days": 30,
        }


@pytest.mark.parametrize(
    "args",
    [
        ["--source", "agent-session"],
        ["--workspace", "fixture"],
        ["--days", "2"],
        ["--limit", "4"],
        ["--end", NOW.date().isoformat()],
    ],
)
def test_bad_options_fail_before_querying(tmp_path, monkeypatch, args):
    path = write_ledger(tmp_path)
    fetch = Mock()
    monkeypatch.setattr(drift_cli, "fetch_aw_activity", fetch)
    monkeypatch.setattr(drift_cli, "fetch_agent_activity", fetch)
    result = CliRunner().invoke(cli, ["drift", "--intents", str(path), *args])
    assert result.exit_code == 2, result.output
    fetch.assert_not_called()


def test_unavailable_source_yields_explicit_abstention(tmp_path, monkeypatch):
    path = write_ledger(tmp_path)
    monkeypatch.setattr(
        drift_cli, "fetch_aw_activity", lambda start, end, **kw: AWActivity(start, end)
    )
    result = CliRunner().invoke(cli, ["drift", "--intents", str(path)])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["status"] == "abstained"
    assert report["findings"] == []
    assert report["abstentions"]


def test_invalid_yaml_is_a_cli_error_without_traceback(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("version: [")
    result = CliRunner().invoke(cli, ["drift", "--intents", str(path)])
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert "Traceback" not in result.output


def test_old_end_is_explicit_stale_abstention_not_a_historical_replay(tmp_path, monkeypatch):
    path = write_ledger(tmp_path)
    monkeypatch.setattr(drift_cli, "fetch_aw_activity", lambda start, end, **kw: observation(start))
    result = CliRunner().invoke(cli, ["drift", "--intents", str(path), "--end", "2026-12-03"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["status"] == "abstained"
    assert report["findings"] == []
    assert "stale" in report["abstentions"][0]


def test_unknown_vocabulary_abstains_in_cli(tmp_path, monkeypatch):
    path = write_ledger(tmp_path)

    def unknown(start, end, **kwargs):
        activity = observation(start)
        activity.known_categories = [("Maintenance",)]
        return activity

    monkeypatch.setattr(drift_cli, "fetch_aw_activity", unknown)
    result = CliRunner().invoke(cli, ["drift", "--intents", str(path)])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["status"] == "abstained"
    assert report["findings"] == []
    assert "unknown category" in report["abstentions"][0]
