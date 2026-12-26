import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.workflow_cli import cadence_report, label_cadence, session_asks


def write(path: Path, *rows: dict) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def user(text, ts="2026-12-01T09:00:00Z", **extra):
    return {
        "type": "user",
        "timestamp": ts,
        "cwd": "/w/repo",
        "message": {"content": text},
        **extra,
    }


def test_asks_takes_first_human_input_and_invocations(tmp_path: Path):
    f = write(
        tmp_path / "cc.jsonl",
        user("<system-reminder>ctx</system-reminder>", isMeta=True),
        user("Triage the ready PRs and merge the green ones", turnOrigin="human"),
        {
            "type": "assistant",
            "timestamp": "2026-12-01T09:00:05Z",
            "message": {
                "content": [{"type": "tool_use", "name": "Skill", "input": {"skill": "pr-triage"}}]
            },
        },
        user(
            "<command-name>/journal</command-name> wrap up",
            "2026-12-01T10:00:00Z",
            turnOrigin="human",
        ),
    )
    excluded: Counter[str] = Counter()
    [row] = session_asks([f], None, excluded=excluded)
    assert row["first_ask"] == "Triage the ready PRs and merge the green ones"
    assert row["attribution"] == "human" and row["cwd"] == "/w/repo"
    # The reader treats command messages as harness text; invocations still record them.
    assert row["asks"] == 1 and row["later_asks"] == []
    assert row["invocations"] == ["skill:pr-triage", "/journal"]


def test_asks_skips_automation_and_gates_unattributed(tmp_path: Path):
    sdk = write(tmp_path / "sdk.jsonl", user("Summarize this", promptSource="sdk"))
    old = write(tmp_path / "old.jsonl", user("Unmarked request from an older client"))
    excluded: Counter[str] = Counter()
    assert list(session_asks([sdk, old], None, excluded=excluded)) == []
    assert excluded["no_human_input"] == 1 and excluded["unattributed"] == 1
    rows = list(session_asks([old], None, include_unattributed=True))
    assert [r["attribution"] for r in rows] == ["unattributed"]


def test_label_cadence_regular_overdue_and_bursty():
    today = date(2026, 12, 17)
    weekly = [date(2026, 10, 1) + timedelta(weeks=i) for i in range(6)]
    stats = label_cadence(weekly, today)
    assert stats["cadence"] == "weekly" and stats["median_gap_days"] == 7
    assert stats["gap_cv"] == 0 and stats["overdue"] is True  # last 2026-11-05, 42 days ago

    fresh = label_cadence([today - timedelta(days=7 * i) for i in range(4)], today)
    assert fresh["overdue"] is False

    burst = [date(2026, 3, 1), date(2026, 3, 2), date(2026, 3, 3), date(2026, 9, 1)]
    assert label_cadence(burst, today)["cadence"] == "bursty"
    assert label_cadence(burst, today)["overdue"] is False

    assert label_cadence([today, today], today)["cadence"] == "sporadic"


def test_cadence_cli_counts_multi_labels_and_skips_undated():
    rows = [
        {"start": "2026-12-01T09:00:00Z", "workflow": ["review", "merge"]},
        {"date": "2026-12-02", "workflow": "review"},
        {"start": None, "workflow": "review"},
        {"start": "2026-12-03T23:30:00+00:00", "workflow": "review"},
    ]
    report = cadence_report(rows, "workflow", date(2026, 12, 4))
    assert [(r["label"], r["active_days"]) for r in report] == [("review", 3), ("merge", 1)]
    res = CliRunner().invoke(
        cli, ["cadence", "-", "--today", "2026-12-04"], input="\n".join(map(json.dumps, rows))
    )
    assert res.exit_code == 0, res.output
    assert "review" in res.output and "daily" in res.output


def test_cadence_skips_malformed_rows_without_aborting():
    rows = [
        {"date": "2026-12-01", "workflow": "review"},
        {"date": "2026-12-02", "workflow": 3},
        {"date": "2026-12-02", "workflow": {"name": "x"}},
        {"date": "2026-12-03", "workflow": ["review", True, ""]},
        ["not", "an", "object"],
        "string row",
    ]
    skipped: Counter[str] = Counter()
    report = cadence_report(rows, "workflow", date(2026, 12, 4), skipped=skipped)
    assert [(r["label"], r["active_days"]) for r in report] == [("review", 2)]
    assert skipped == {"not_an_object": 2, "unlabeled": 2}
    res = CliRunner().invoke(
        cli, ["cadence", "-"], input='{"date": "2026-12-01", "workflow": "a"}\n{oops\n'
    )
    assert res.exit_code == 0 and "invalid_json" in res.output


def test_cadence_rejects_bad_today_as_usage_error():
    res = CliRunner().invoke(cli, ["cadence", "-", "--today", "12/04/2026"], input="")
    assert res.exit_code == 2 and "Invalid value for '--today'" in res.output
