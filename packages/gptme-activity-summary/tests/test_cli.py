"""Tests for the activity summary CLI."""

from pathlib import Path
from typing import NoReturn

import click
import pytest
from click.testing import CliRunner, Result

import gptme_activity_summary.cli as cli_module


def _invoke_smart(date_str: str) -> Result:
    return CliRunner().invoke(
        cli_module.cli,
        ["--dry-run", "smart", "--date", date_str],
    )


def test_smart_daily_failure_exits_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_module, "get_journal_entries_for_date", lambda _date: ["entry"])

    def fail_daily(*_args: object, **_kwargs: object) -> NoReturn:
        raise RuntimeError("daily boom")

    monkeypatch.setattr(cli_module, "generate_daily_with_cc", fail_daily)

    result = _invoke_smart("2026-08-18")

    assert result.exit_code == 1
    assert "Daily: Failed - daily boom" in result.output
    assert "=== Summary ===" in result.output
    assert "  daily: FAILED" in result.output


@pytest.mark.parametrize("failing_period", ["weekly", "monthly"])
def test_smart_due_period_failure_runs_all_due_periods(
    monkeypatch: pytest.MonkeyPatch,
    failing_period: str,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(cli_module, "get_journal_entries_for_date", lambda _date: [])

    def generate_weekly(*_args: object, **_kwargs: object) -> object:
        calls.append("weekly")
        if failing_period == "weekly":
            raise RuntimeError("weekly boom")
        return object()

    def generate_monthly(*_args: object, **_kwargs: object) -> object:
        calls.append("monthly")
        if failing_period == "monthly":
            raise RuntimeError("monthly boom")
        return object()

    monkeypatch.setattr(cli_module, "generate_weekly_summary_cc", generate_weekly)
    monkeypatch.setattr(cli_module, "generate_monthly_summary_cc", generate_monthly)

    result = _invoke_smart("2026-06-01")

    successful_period = "monthly" if failing_period == "weekly" else "weekly"
    assert result.exit_code == 1
    assert calls == ["weekly", "monthly"]
    assert f"{failing_period.capitalize()}: Failed - {failing_period} boom" in result.output
    assert f"  {failing_period}: FAILED" in result.output
    assert f"  {successful_period}: OK" in result.output


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["daily"], None),
        (["daily", "--repo", "acme/agent-brain"], ["acme/agent-brain"]),
        (["daily", "--repo", "a/one", "--repo", "b/two"], ["a/one", "b/two"]),
    ],
)
def test_daily_forwards_repo_option(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    expected: list[str] | None,
) -> None:
    """`--repo` is accepted, repeatable, and forwarded; absent it stays None."""
    captured: dict[str, object] = {}

    def fake_daily(*_args: object, **kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(cli_module, "get_journal_entries_for_date", lambda _date: ["entry"])
    monkeypatch.setattr(cli_module, "generate_daily_with_cc", fake_daily)
    monkeypatch.setattr(cli_module, "save_summary", lambda _summary: "summary.md")

    result = CliRunner().invoke(cli_module.cli, argv)

    assert result.exit_code == 0
    assert captured["repos"] == expected


def test_smart_skipped_and_not_due_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_module, "get_journal_entries_for_date", lambda _date: [])

    def unexpected_generation(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("no generator should run")

    monkeypatch.setattr(cli_module, "generate_daily_with_cc", unexpected_generation)
    monkeypatch.setattr(cli_module, "generate_weekly_summary_cc", unexpected_generation)
    monkeypatch.setattr(cli_module, "generate_monthly_summary_cc", unexpected_generation)

    result = _invoke_smart("2026-06-02")

    assert result.exit_code == 0
    assert "Daily: No entries for 2026-06-02" in result.output
    assert "Weekly: Not due (not Monday)" in result.output
    assert "Monthly: Not due (not 1st of month)" in result.output
    assert "  daily: skipped" in result.output
    assert "FAILED" not in result.output


@pytest.mark.parametrize(
    ("command", "period", "message"),
    [
        ("weekly", ["--week", "2026-W43"], "No daily summaries found for 2026-W43"),
        ("monthly", ["--month", "2026-10"], "No weekly or daily summaries found for 2026-10"),
    ],
)
def test_missing_inputs_are_a_clean_cli_error(tmp_path, monkeypatch, command, period, message):
    import gptme_activity_summary.cli as cli_module

    monkeypatch.setattr(cli_module, "SUMMARIES_DIR", tmp_path)
    result = CliRunner().invoke(cli_module.cli, [command, *period])

    assert result.exit_code == 1
    assert message in result.output
    assert isinstance(result.exception, SystemExit)


def test_missing_claude_binary_is_a_clean_cli_error():
    import gptme_activity_summary.cli as cli_module

    def missing(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", "claude")

    with pytest.raises(click.ClickException, match="claude not found"):
        cli_module._cli_errors(missing)


@pytest.mark.parametrize("filename", ["gh", "/missing/journal.md", None])
def test_missing_other_file_does_not_recommend_claude(filename):
    def missing():
        raise FileNotFoundError(2, "No such file or directory", filename)

    with pytest.raises(click.ClickException) as caught:
        cli_module._cli_errors(missing)

    assert "Claude Code" not in str(caught.value)
    assert (filename or "No such file or directory") in str(caught.value)


def test_daily_missing_claude_is_a_clean_cli_error(monkeypatch):
    monkeypatch.setattr(cli_module, "get_journal_entries_for_date", lambda _date: ["entry"])

    def missing(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", "claude")

    monkeypatch.setattr(cli_module, "generate_daily_with_cc", missing)
    result = CliRunner().invoke(cli_module.cli, ["daily"])

    assert result.exit_code == 1
    assert "claude not found: install the Claude Code CLI" in result.output
    assert isinstance(result.exception, SystemExit)


def test_stats_counts_per_day_journal_directories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    journal = tmp_path / "journal"
    for name in (
        "2026-12-18-flat.md",
        "2026-12-19/a.md",
        "2026-12-20/b.md",
        "2026-12-20/c.md",
        "drafts/ignored.md",
    ):
        (journal / name).parent.mkdir(parents=True, exist_ok=True)
        (journal / name).write_text("x")
    monkeypatch.setattr(cli_module, "JOURNAL_DIR", journal)
    monkeypatch.setattr(cli_module, "SUMMARIES_DIR", tmp_path / "summaries")

    result = CliRunner().invoke(cli_module.cli, ["stats"])

    assert result.exit_code == 0
    assert "Total entries: 4" in result.output
    assert "Unique dates: 3" in result.output
    assert "Date range: 2026-12-18 to 2026-12-20" in result.output
    assert "  2026-12-20: 2 entries" in result.output
