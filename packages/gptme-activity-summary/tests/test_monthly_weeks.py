"""Which weeks and days the monthly summary is written from."""

from __future__ import annotations

import json
from datetime import date

import pytest

from gptme_activity_summary import cc_backend, cli
from gptme_activity_summary.github_data import GitHubActivity
from gptme_activity_summary.session_data import SessionStats


def fake_fetch(start: date, end: date, **kwargs):
    return GitHubActivity(start, end), SessionStats(start, end)


@pytest.fixture
def monthly_prompt(tmp_path, monkeypatch):
    """Save weekly and daily summaries, and return the prompt for a month."""
    monkeypatch.setattr(cli, "SUMMARIES_DIR", tmp_path)
    monkeypatch.setattr(cli, "_build_extra_context", lambda *args, **kwargs: "")
    monkeypatch.setattr(cli, "_fetch_data", fake_fetch)
    prompts = []

    def fake_claude(prompt, **kwargs):
        prompts.append(prompt)
        return '{"month_narrative": "n"}'

    monkeypatch.setattr(cc_backend, "call_claude_code", fake_claude)

    def run(month, weeks, days, empty_weeks=()):
        for level, key, names in (("weekly", "week", weeks), ("daily", "date", days)):
            (tmp_path / level).mkdir()
            for name in names:
                if level == "weekly" and name in empty_weeks:
                    # What the pre-fix path wrote when the model failed.
                    data = {"week": name, "narrative": "", "top_accomplishments": []}
                else:
                    data = {key: name, "narrative": f"work of {name}."}
                (tmp_path / level / f"{name}.json").write_text(json.dumps(data))
        cli.generate_monthly_summary_cc(month, repos=[])
        return prompts[0]

    return run


def test_last_week_is_read_from_its_days_until_it_is_summarised(monthly_prompt):
    # As on 1 January: W53 is due on Monday the 4th.
    weeks = [f"2026-W{week}" for week in range(49, 53)]
    days = [f"2026-12-{day}" for day in range(21, 32)] + ["2027-01-01"]
    prompt = monthly_prompt("2026-12", weeks, days)
    for name in [*weeks, *days[7:11]]:
        assert prompt.count(f"work of {name}.") == 1
    # 27 December is in W52, and 1 January is in the next month
    assert "work of 2026-12-27." not in prompt
    assert "work of 2027-01-01." not in prompt
    assert prompt.index("### Week 2026-W53") < prompt.index("#### 2026-12-28")


def test_summarised_weeks_are_not_read_from_their_days(monthly_prompt):
    weeks = [f"2026-W{week}" for week in range(49, 54)]
    prompt = monthly_prompt("2026-12", weeks, ["2026-12-01", "2026-12-31"])
    assert all(f"work of {week}." in prompt for week in weeks)
    assert "work of 2026-12-" not in prompt


def test_month_that_starts_midweek_leaves_out_the_month_before(monthly_prompt):
    # 1 October 2026 is a Thursday.
    prompt = monthly_prompt("2026-10", [], ["2026-09-30", "2026-10-01", "2026-10-04"])
    assert "work of 2026-09-30." not in prompt
    assert "work of 2026-10-01." in prompt
    assert "work of 2026-10-04." in prompt


def test_week_with_an_empty_saved_summary_still_reads_its_days(monthly_prompt):
    # W53 has a file from the old failed-reply path: it exists but says nothing.
    weeks = [f"2026-W{week}" for week in range(49, 54)]
    days = ["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31"]
    prompt = monthly_prompt("2026-12", weeks, days, empty_weeks=["2026-W53"])
    for name in days:
        assert f"work of {name}." in prompt


def test_month_without_any_summary_is_an_error(monthly_prompt):
    with pytest.raises(ValueError, match="No weekly or daily summaries found for 2026-12"):
        monthly_prompt("2026-12", [], [])
