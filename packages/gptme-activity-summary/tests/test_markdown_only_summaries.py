"""A summary that is only saved as Markdown keeps its prose when it is read back."""

from __future__ import annotations

import json
from datetime import date

import pytest

from gptme_activity_summary import cc_backend, cli
from gptme_activity_summary.github_data import GitHubActivity
from gptme_activity_summary.schemas import DailySummary, Metrics, ModelUsage, WeeklySummary
from gptme_activity_summary.session_data import SessionStats

PROSE = "A prose-only week.\n\n**Commits**: the second paragraph starts like a metric."
METRICS = {
    "none": Metrics(),
    "line": Metrics(sessions=3, commits=5, total_tokens=1200, total_cost=0.5),
    "table": Metrics(
        sessions=3,
        model_breakdown=[
            ModelUsage(model="a", sessions=1, harness="gptme"),
            ModelUsage(model="b", sessions=2, harness="codex"),
        ],
    ),
}


def weekly(**kwargs) -> WeeklySummary:
    return WeeklySummary("2026-W52", date(2026, 12, 21), date(2026, 12, 27), **kwargs)


@pytest.mark.parametrize("metrics", METRICS.values(), ids=METRICS)
@pytest.mark.parametrize("milestones", [[], ["shipped it"]], ids=["prose-only", "sections"])
def test_prose_survives_the_round_trip(tmp_path, metrics, milestones):
    summary = weekly(metrics=metrics, narrative=PROSE, milestones=milestones)
    (tmp_path / "2026-W52.md").write_text(summary.to_markdown())
    loaded = cli._load_weekly_summary_dict(str(tmp_path / "2026-W52"))
    assert loaded is not None
    assert loaded["narrative"] == PROSE
    assert loaded["milestones"] == milestones


@pytest.mark.parametrize("metrics", METRICS.values(), ids=METRICS)
@pytest.mark.parametrize("milestones", [[], ["shipped it"]], ids=["empty", "sections"])
def test_headers_and_sections_are_not_prose(metrics, milestones):
    summary = weekly(metrics=metrics, milestones=milestones)
    assert cli.extract_narrative_from_md(summary.to_markdown()) == ""


@pytest.mark.parametrize("prose", ["", "What the day was."])
@pytest.mark.parametrize(
    "section", ["**Accomplishments**:\n- a", "**Themes**\n- a", "**Key Insight**: b", "### More\nc"]
)
def test_prose_ends_at_an_older_style_section(prose, section):
    text = f"# Daily Summary: 2026-12-21\n\n{prose}\n\n{section}\n"
    assert cli.extract_narrative_from_md(text) == prose


def test_markdown_week_reaches_the_monthly_prompt(tmp_path, monkeypatch):
    prompts = []

    def fake_claude(prompt, **kwargs):
        prompts.append(prompt)
        return '{"month_narrative": "n"}'

    monkeypatch.setattr(cli, "SUMMARIES_DIR", tmp_path)
    monkeypatch.setattr(cli, "_build_extra_context", lambda *args, **kwargs: "")
    monkeypatch.setattr(
        cli,
        "_fetch_data",
        lambda start, end, **kwargs: (GitHubActivity(start, end), SessionStats(start, end)),
    )
    monkeypatch.setattr(cc_backend, "call_claude_code", fake_claude)
    (tmp_path / "weekly").mkdir()
    text = weekly(metrics=METRICS["table"], narrative=PROSE).to_markdown()
    (tmp_path / "weekly" / "2026-W52.md").write_text(text)
    cli.generate_monthly_summary_cc("2026-12", repos=[])
    assert f"Narrative: {PROSE}" in prompts[0]


@pytest.mark.parametrize("suffix", [".md", ".json"])
def test_day_without_a_key_insight_shows_its_prose(tmp_path, suffix):
    day = DailySummary(date=date(2026, 12, 21), session_count=2, narrative="What the day was.")
    text = day.to_markdown()
    if suffix == ".json":
        text = json.dumps({"date": "2026-12-21", "narrative": day.narrative, "key_insight": ""})
    (tmp_path / f"2026-12-21{suffix}").write_text(text)
    loaded = cli._load_daily_summary_dict(str(tmp_path / "2026-12-21"))
    assert loaded is not None
    assert cc_backend._format_daily_summary(loaded).endswith("\nKey insight: What the day was.")
