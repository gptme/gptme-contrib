"""The 30-day quality average says when it takes in more than one grader."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from gptme_dashboard.generate import scan_kpi_data
from gptme_session_records.grade_history import GradeEvent, GradeHistory
from gptme_sessions.record import SessionRecord


def _workspace(tmp_path: Path, records: list[SessionRecord]) -> Path:
    sessions = tmp_path / "state" / "sessions"
    sessions.mkdir(parents=True)
    rows = [json.dumps(r.to_dict()) for r in records]
    (sessions / "session-records.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return tmp_path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def test_judge_and_extractor_grades_in_one_average_are_named(tmp_path: Path) -> None:
    ws = _workspace(
        tmp_path,
        [
            SessionRecord(session_id="a", harness="gptme", timestamp=_now(), llm_judge_score=0.8),
            SessionRecord(session_id="b", harness="codex", timestamp=_now(), trajectory_grade=0.4),
        ],
    )
    note = scan_kpi_data(ws)["quality_note"]
    assert note is not None
    assert "alignment unknown (1)" in note and "productivity unknown (1)" in note


def test_two_versions_of_one_grader_are_named(tmp_path: Path) -> None:
    ws = _workspace(
        tmp_path,
        [
            SessionRecord(session_id=s, harness="codex", timestamp=_now(), trajectory_grade=0.5)
            for s in ("a", "b")
        ],
    )
    history = GradeHistory(ws / "state" / "sessions")
    for sid, version in (("a", "signals-old"), ("b", "signals-new")):
        event = GradeEvent(
            session_id=sid,
            dimension="productivity",
            value=0.5,
            producer_kind="extractor",
            producer_version=version,
        )
        history.append([event])
    note = scan_kpi_data(ws)["quality_note"]
    assert note is not None and "signals-old (1)" in note and "signals-new (1)" in note


def test_one_grader_gets_no_note(tmp_path: Path) -> None:
    ws = _workspace(
        tmp_path,
        [
            SessionRecord(session_id=s, harness="gptme", timestamp=_now(), llm_judge_score=0.7)
            for s in ("a", "b")
        ],
    )
    kpi = scan_kpi_data(ws)
    assert kpi["quality_score_30d"] == 0.7
    assert kpi["quality_note"] is None


def test_a_failing_note_does_not_cost_the_other_kpis(tmp_path: Path, monkeypatch) -> None:
    def broken(self):
        raise OSError("grade-history.jsonl unreadable")

    monkeypatch.setattr(GradeHistory, "load", broken)
    ws = _workspace(
        tmp_path,
        [SessionRecord(session_id="a", harness="gptme", timestamp=_now(), llm_judge_score=0.7)],
    )
    kpi = scan_kpi_data(ws)
    assert kpi["quality_note"] is None
    assert kpi["strategic_fraction_30d"] == 0.0
    assert kpi["quality_trend"]
