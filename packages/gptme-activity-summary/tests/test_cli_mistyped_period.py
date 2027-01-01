"""A mistyped date, week or month is a usage error, not a traceback."""

import pytest
from click.testing import CliRunner
from gptme_activity_summary.cli import cli


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["daily", "--date", "nonsense"], "use YYYY-MM-DD"),
        (["smart", "--date", "2026-02-30"], "use YYYY-MM-DD"),
        (["backfill", "--from", "x"], "use YYYY-MM-DD"),
        (["backfill", "--from", "2026-12-01", "--to", "y"], "use YYYY-MM-DD"),
        (["backfill", "--from", "2026-12-31", "--to", "2026-12-01"], "is after --to 2026-12-01"),
        (["backfill", "--from", "9999-12-31"], "is after today"),
        (["weekly", "--week", "nonsense"], "use YYYY-Www"),
        (["weekly", "--week", "2026-W60"], "use YYYY-Www"),
        (["weekly", "--week", "2025-W53"], "use YYYY-Www"),
        (["weekly", "--week", "2026-W60", "--mode", "human"], "use YYYY-Www"),
        (["monthly", "--month", "nonsense"], "use YYYY-MM"),
        (["monthly", "--month", "2026-13"], "use YYYY-MM"),
    ],
)
def test_a_mistyped_period_is_a_usage_error(argv, expected):
    result = CliRunner().invoke(cli, argv)

    assert result.exit_code == 2, result.output
    assert expected in result.output


def test_week_53_is_accepted_in_a_year_that_has_it(tmp_path, monkeypatch):
    monkeypatch.setattr("gptme_activity_summary.cli.SUMMARIES_DIR", tmp_path)

    result = CliRunner().invoke(cli, ["weekly", "--week", "2026-W53"])

    assert "No daily summaries found for 2026-W53" in result.output


def test_backfill_accepts_a_single_day(monkeypatch):
    monkeypatch.setattr("gptme_activity_summary.cli.get_journal_entries_for_date", lambda _date: [])

    result = CliRunner().invoke(cli, ["backfill", "--from", "2026-12-01", "--to", "2026-12-01"])

    assert result.exit_code == 0, result.output
