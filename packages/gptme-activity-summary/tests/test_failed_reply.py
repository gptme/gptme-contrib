"""A failed model reply must not be saved over a good summary."""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_activity_summary import cc_backend, cli, generator

DAY = date(2026, 12, 22)
BAD_REPLIES = [
    "",
    "Sorry, I can't do that.",
    '{"narrative": "cut o',
    # The parser finds the complete object inside the cut-off one.
    '{"decisions": [{"topic": "t", "decision": "d"}], "narrative": "cut o',
    '```json\n["a"]\n```',
    '{"narrative": " ", "month_narrative": null, "accomplishments": null}',
    # Fields that a weekly or monthly file does not keep, or that are no summary.
    '{"weekly_insight": "i", "monthly_themes": ["t"], "themes": ["t"], "accomplishments": [""]}',
]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A day, a week and a month that each have source text and a saved summary."""
    entry = tmp_path / "entry.md"
    entry.write_text("# did things")
    summaries = tmp_path / "summaries"
    for name in ("daily/2026-12-22", "weekly/2026-W52", "monthly/2026-12"):
        path = summaries / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("GOOD")
        path.with_suffix(".json").write_text(json.dumps({"narrative": "GOOD"}))
    for module in (cli, generator):
        monkeypatch.setattr(module, "SUMMARIES_DIR", summaries)
    monkeypatch.setattr(cli, "get_journal_entries_for_date", lambda day: [entry])
    monkeypatch.setattr(cli, "_build_extra_context", lambda *args, **kwargs: "")
    monkeypatch.setattr(cli, "_fetch_data", fake_fetch)
    return summaries


def fake_fetch(*args, **kwargs):
    from gptme_activity_summary.github_data import GitHubActivity
    from gptme_activity_summary.session_data import SessionStats

    return GitHubActivity(start_date=DAY, end_date=DAY), SessionStats(start_date=DAY, end_date=DAY)


def saved(summaries):
    return {p.relative_to(summaries): p.read_text() for p in summaries.rglob("*.*")}


@pytest.mark.parametrize("reply", BAD_REPLIES)
@pytest.mark.parametrize(
    "args",
    [
        ["daily", "--date", "2026-12-22"],
        ["weekly", "--week", "2026-W52"],
        ["monthly", "--month", "2026-12"],
        ["smart", "--date", "2026-12-22"],
        ["backfill", "--from", "2026-12-22", "--to", "2026-12-22", "--force"],
    ],
    ids=lambda args: args[0],
)
def test_failed_reply_keeps_the_saved_summary(workspace, monkeypatch, args, reply):
    monkeypatch.setattr(cc_backend, "call_claude_code", lambda *a, **k: reply)
    before = saved(workspace)
    result = CliRunner().invoke(cli.cli, args)
    assert saved(workspace) == before
    assert result.exit_code != 0
    assert "no usable summary" in result.output


@pytest.mark.parametrize(
    ("args", "field", "name"),
    [
        (["daily", "--date", "2026-12-22"], "accomplishments", "daily/2026-12-22"),
        (["weekly", "--week", "2026-W52"], "top_accomplishments", "weekly/2026-W52"),
        (["monthly", "--month", "2026-12"], "major_achievements", "monthly/2026-12"),
    ],
)
def test_reply_without_a_narrative_is_still_saved(workspace, monkeypatch, args, field, name):
    reply = json.dumps({field: ["shipped it"]})
    monkeypatch.setattr(cc_backend, "call_claude_code", lambda *a, **k: reply)
    result = CliRunner().invoke(cli.cli, args)
    assert result.exit_code == 0, result.output
    assert "shipped it" in (workspace / f"{name}.md").read_text()


def test_github_reply_with_projects_but_no_narrative_is_not_a_failure(monkeypatch):
    reply = json.dumps(
        {
            "projects_active": [{"repo": "o/r", "description": "shipped it", "prs": 2}],
            "stats": {"total_prs": 2},
        }
    )
    monkeypatch.setattr(cc_backend, "call_claude_code", lambda *a, **k: reply)
    result = cc_backend.summarize_github_activity_with_cc("ctx", "someone", "a week")
    assert not result.get("_cc_failed")


SUMMARY_CALLERS = [
    (cc_backend.summarize_journal_with_cc, ("entry", "2026-12-22"), {"accomplishments"}),
    (
        cc_backend.summarize_daily_with_cc,
        ([(Path("entry.md"), "entry")], "2026-12-22"),
        {"accomplishments"},
    ),
    (
        cc_backend.summarize_weekly_with_cc,
        ([{"date": "2026-12-22"}], "2026-W52"),
        {"top_accomplishments"},
    ),
    (
        cc_backend.summarize_monthly_with_cc,
        ([{"week": "2026-W52"}], "2026-12"),
        {"major_achievements"},
    ),
    (
        cc_backend.summarize_github_activity_with_cc,
        ("ctx", "someone", "a week"),
        {"highlights", "projects_active"},
    ),
    (
        cc_backend.summarize_human_day_with_cc,
        ("ctx", "someone", "2026-12-22"),
        {"highlights", "time_breakdown"},
    ),
]
STRUCTURED_REPLIES = [
    {"accomplishments": ["shipped it"]},
    {"top_accomplishments": ["shipped it"]},
    {"milestones": ["shipped it"]},
    {"major_achievements": ["shipped it"]},
    {"highlights": ["shipped it"]},
    {"projects_active": [{"repo": "o/r", "description": "shipped it"}]},
    {"time_breakdown": ["Coding: 3h (gptme)"]},
    {"themes": ["coding"]},
    {},
]


@pytest.mark.parametrize("summarizer,args,accepted", SUMMARY_CALLERS)
@pytest.mark.parametrize("reply", STRUCTURED_REPLIES)
@pytest.mark.parametrize(
    "failure,error",
    [
        ("You've hit your weekly limit", cc_backend.ClaudeQuotaExhaustedError),
        ("Failed to authenticate: OAuth session expired", cc_backend.ClaudeAuthExpiredError),
    ],
)
def test_fallback_uses_the_requesting_summarizers_fields(
    monkeypatch, summarizer, args, accepted, reply, failure, error
):
    # Exercise the real caller -> Claude failure -> gptme acceptance -> caller
    # validation path, not just the acceptance helper in isolation.
    monkeypatch.delenv("GPTME_CC_FALLBACK_CREDS", raising=False)
    monkeypatch.delenv("GPTME_CC_CMD_PREFIX", raising=False)
    monkeypatch.setattr(
        cc_backend.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess("claude", 1, failure, ""),
    )
    monkeypatch.setattr(cc_backend, "call_gptme", lambda *a, **k: json.dumps(reply))
    if accepted.intersection(reply):
        result = summarizer(*args)
        assert not result.get("_cc_failed")
        for field in reply:
            assert result[field] == reply[field]
    else:
        with pytest.raises(error):
            summarizer(*args)


@pytest.mark.parametrize("summarizer,args,accepted", SUMMARY_CALLERS[-2:])
def test_human_themes_alone_are_not_a_summary(monkeypatch, summarizer, args, accepted):
    monkeypatch.setattr(cc_backend, "call_claude_code", lambda *a, **k: '{"themes": ["coding"]}')
    assert summarizer(*args).get("_cc_failed")


@pytest.mark.parametrize("summarizer,args,accepted", SUMMARY_CALLERS)
@pytest.mark.parametrize("with_narrative", [False, True])
def test_malformed_content_does_not_swallow_quota(
    monkeypatch, summarizer, args, accepted, with_narrative
):
    field = sorted(accepted)[-1]
    reply = {field: {"error": "Claude subscription unavailable"}}
    if with_narrative:
        reply[
            "month_narrative" if summarizer is cc_backend.summarize_monthly_with_cc else "narrative"
        ] = "A report."
    monkeypatch.delenv("GPTME_CC_FALLBACK_CREDS", raising=False)
    monkeypatch.delenv("GPTME_CC_CMD_PREFIX", raising=False)
    monkeypatch.setattr(
        cc_backend.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            "claude", 1, "You've hit your weekly limit", ""
        ),
    )
    monkeypatch.setattr(cc_backend, "call_gptme", lambda *a, **k: json.dumps(reply))
    with pytest.raises(cc_backend.ClaudeQuotaExhaustedError):
        summarizer(*args)


def test_human_day_reply_with_only_a_time_breakdown_is_not_a_failure(monkeypatch):
    reply = json.dumps({"time_breakdown": ["Coding: 3h (gptme)"], "themes": ["coding"]})
    monkeypatch.setattr(cc_backend, "call_claude_code", lambda *a, **k: reply)
    result = cc_backend.summarize_human_day_with_cc("ctx", "someone", "2026-12-22")
    assert not result.get("_cc_failed")
