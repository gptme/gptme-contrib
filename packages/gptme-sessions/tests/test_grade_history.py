"""Grade history: every computed grade is kept, with the grader version."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.grade_history import (
    GradeEvent,
    GradeHistory,
    current,
    diff_versions,
    mixed_versions_note,
    with_unknown,
)
from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore

FIXTURES = Path(__file__).parent / "fixtures"


def _invoke(args: list[str], tmp_path: Path) -> tuple[int, str]:
    result = CliRunner().invoke(cli, ["--sessions-dir", str(tmp_path)] + args)
    return result.exit_code, result.output


def _extract(productive: bool):
    return lambda _path: {
        "productive": productive,
        "git_commits": [],
        "file_writes": [],
        "deliverables": [],
        "deliverable_details": [],
        "session_duration_s": 10,
        "inferred_category": "code",
        "usage": None,
    }


def _seed(tmp_path: Path, n: int) -> SessionStore:
    store = SessionStore(sessions_dir=tmp_path)
    for i in range(n):
        traj = tmp_path / f"traj-{i}.jsonl"
        traj.write_text("{}\n", encoding="utf-8")
        store.append(
            SessionRecord(
                session_id=f"s{i}", harness="codex", outcome="noop", trajectory_path=str(traj)
            )
        )
    return store


def _regrade_with(monkeypatch, tmp_path: Path, version: str, productive: list[bool]) -> None:
    """Regrade every session with a fake extractor ``version``; ``productive[i]`` is s{i}."""
    monkeypatch.setattr("gptme_sessions.record.extractor_version", lambda: version)
    monkeypatch.setattr("gptme_sessions.cli.extractor_version", lambda: version)
    verdicts = {f"traj-{i}.jsonl": p for i, p in enumerate(productive)}
    monkeypatch.setattr(
        "gptme_sessions.cli.extract_from_path",
        lambda path: _extract(verdicts[Path(path).name])(path),
    )
    rc, out = _invoke(["regrade", "--harness", "codex", "--outcome", "all"], tmp_path)
    assert rc == 0, out


def test_regrade_with_changed_extractor_keeps_old_and_new(tmp_path: Path, monkeypatch) -> None:
    store = _seed(tmp_path, 4)
    _regrade_with(monkeypatch, tmp_path, "ext-v1", [False, False, False, False])
    _regrade_with(monkeypatch, tmp_path, "ext-v2", [True, True, False, False])

    rows = [e for e in store.grade_history().load() if e.dimension == "outcome"]
    s0 = sorted((e for e in rows if e.session_id == "s0"), key=lambda e: e.producer_version)
    # the pre-history outcome, then the v1 and v2 results: nothing was erased
    assert [(e.producer_version, e.value) for e in s0] == [
        ("ext-v1", "noop"),
        ("ext-v2", "productive"),
        ("unknown", "noop"),
    ]
    assert all(e.transcript_revision for e in rows if e.producer_version != "unknown")

    # the record field still holds the current value
    assert {r.session_id: r.outcome for r in store.load_all()}["s0"] == "productive"

    rc, out = _invoke(["grades", "diff", "--from", "ext-v1", "--to", "ext-v2"], tmp_path)
    assert rc == 0, out
    assert "2 of 4 sessions graded by both changed" in out
    assert "noop -> productive: 2" in out


def test_regrade_keeps_both_transcript_grades_and_the_stored_grade(
    tmp_path: Path, monkeypatch
) -> None:
    store = _seed(tmp_path, 1)
    recs = store.load_all()
    # stored with commit evidence that a re-extraction does not have
    recs[0].trajectory_grade = 0.65
    recs[0].grades = {"productivity": 0.65}
    store.rewrite(recs)

    for version, grade in [("ext-v1", 0.8), ("ext-v2", 0.7), ("ext-v2", 0.7)]:
        monkeypatch.setattr("gptme_sessions.record.extractor_version", lambda v=version: v)
        monkeypatch.setattr(
            "gptme_sessions.cli.extract_from_path",
            lambda path, g=grade: {**_extract(False)(path), "grade": g},
        )
        rc, out = _invoke(["regrade", "--outcome", "all"], tmp_path)
        assert rc == 0, out

    rows = [e for e in store.grade_history().load() if e.dimension == "transcript_grade"]
    assert [(e.producer_version, e.value) for e in rows] == [("ext-v1", 0.8), ("ext-v2", 0.7)]
    [rec] = store.load_all()
    assert (rec.trajectory_grade, rec.grades) == (0.65, {"productivity": 0.65})

    rc, out = _invoke(
        ["grades", "diff", "--dimension", "transcript_grade", "--from", "ext-v1", "--to", "ext-v2"],
        tmp_path,
    )
    assert rc == 0, out
    assert "1 of 1 sessions graded by both changed" in out


def test_post_session_keeps_the_transcript_grade_beside_the_adjusted_one(
    tmp_path: Path, monkeypatch
) -> None:
    # importlib: the package exports a function under the module's name
    module = importlib.import_module("gptme_session_records.post_session")

    traj = tmp_path / "codex.jsonl"
    traj.write_text("{}\n", encoding="utf-8")
    sha = "a" * 40
    signals = {
        **_extract(True)(traj),
        "git_commits": [f"docs: journal ({sha})"],
        "deliverables": [f"docs: journal ({sha})"],
        "tool_calls": {},
        "error_count": 0,
        "retry_count": 0,
        "grade": 0.91,
    }
    monkeypatch.setattr(module, "extract_from_path", lambda path: signals)
    store = SessionStore(sessions_dir=tmp_path)
    module.post_session(
        store=store,
        harness="codex",
        model="m",
        trajectory_path=traj,
        commit_files={sha: ["journal/a.md"]},
        bookkeeping_path_prefixes=["journal/"],
    )

    values = {e.dimension: e.value for e in store.grade_history().load()}
    assert values["transcript_grade"] == 0.91
    assert values["productivity"] != 0.91
    assert [r.trajectory_grade for r in store.load_all()] == [values["productivity"]]


def test_regrade_at_same_version_adds_nothing(tmp_path: Path, monkeypatch) -> None:
    store = _seed(tmp_path, 2)
    _regrade_with(monkeypatch, tmp_path, "ext-v1", [True, False])
    before = store.grade_history().path.read_text()
    _regrade_with(monkeypatch, tmp_path, "ext-v1", [True, False])
    assert store.grade_history().path.read_text() == before


@pytest.mark.parametrize("stored", ["noop", "unknown"])
def test_sync_records_the_outcome_it_assigns(tmp_path: Path, monkeypatch, stored: str) -> None:
    """A resumed or never-graded session must not keep an older row as current."""
    store = SessionStore(sessions_dir=tmp_path)
    traj = tmp_path / "pi.jsonl"
    traj.write_bytes((FIXTURES / "pi" / "productive-codex.jsonl").read_bytes())
    store.append(
        SessionRecord(session_id="s0", harness="pi", outcome=stored, trajectory_path=str(traj))
    )
    store.grade_history().append(
        [GradeEvent("s0", "outcome", "noop", "extractor", "ext-v1", at="2026-01-01T00:00:00+00:00")]
    )
    monkeypatch.setattr("gptme_sessions.record.extractor_version", lambda: "ext-v2")
    monkeypatch.setattr("gptme_sessions.discovery.discover_pi_sessions", lambda start, end: [traj])
    monkeypatch.setattr(
        "gptme_sessions.cli.extract_from_path", lambda path, **_: _extract(True)(path)
    )

    for _ in range(2):  # the second sync finds nothing new
        rc, out = _invoke(["sync", "--harness", "pi", "--signals"], tmp_path)
        assert rc == 0, out

    assert [r.outcome for r in store.load_all()] == ["productive"]
    rows = store.grade_history().load()
    assert [(e.producer_version, e.value) for e in rows] == [
        ("ext-v1", "noop"),
        ("ext-v2", "productive"),
    ]
    assert current(rows)[("s0", "outcome")].transcript_revision


def test_dry_run_regrade_writes_no_history(tmp_path: Path, monkeypatch) -> None:
    store = _seed(tmp_path, 1)
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract(True))
    rc, out = _invoke(["regrade", "--outcome", "all", "--dry-run"], tmp_path)
    assert rc == 0, out
    assert store.grade_history().load() == []


def test_alignment_grade_records_judge_version_and_keeps_prior(tmp_path: Path) -> None:
    store = SessionStore(sessions_dir=tmp_path)
    rec = SessionRecord(session_id="j1", harness="gptme", llm_judge_score=0.4)
    store.append(rec)
    rec.set_alignment_grade(0.9, reason="r", model="haiku")
    store.rewrite([rec])

    rows = sorted(store.grade_history().load(), key=lambda e: e.at)
    assert [(e.dimension, e.value, e.producer_kind) for e in rows] == [
        ("alignment", 0.4, "judge"),
        ("alignment", 0.9, "judge"),
    ]
    assert rows[0].producer_version == "unknown"
    assert rows[1].producer_version.startswith("goal-alignment-")
    assert rows[1].model == "haiku"


def test_productivity_grade_is_flushed_on_append(tmp_path: Path) -> None:
    store = SessionStore(sessions_dir=tmp_path)
    rec = SessionRecord(session_id="p1", harness="gptme")
    rec.set_productivity_grade(0.7)
    store.append(rec)
    (row,) = store.grade_history().load()
    assert (row.dimension, row.value, row.producer_kind) == ("productivity", 0.7, "extractor")
    assert row.producer_version.startswith("signals-")
    assert "_grade_events" not in rec.to_dict()


def test_pre_history_values_are_marked_unknown_not_guessed() -> None:
    rec = SessionRecord(session_id="old", harness="gptme", outcome="productive")
    rec.trajectory_grade = 0.6
    events = with_unknown([], [rec])
    assert {(e.dimension, e.value, e.producer_version) for e in events} == {
        ("outcome", "productive", "unknown"),
        ("productivity", 0.6, "unknown"),
    }


@pytest.mark.parametrize("grades", [{}, {"productivity": 0.6}])
def test_pre_history_productivity_does_not_guess_producer(grades: dict[str, float]) -> None:
    rec = SessionRecord(session_id="old", harness="gptme", grades=grades, trajectory_grade=0.6)
    (event,) = [e for e in with_unknown([], [rec]) if e.dimension == "productivity"]
    assert event.value == 0.6
    assert event.producer_version == "unknown"
    assert event.producer_kind == "unknown"


def test_first_productivity_regrade_keeps_prior_producer_unknown(tmp_path: Path) -> None:
    store = SessionStore(sessions_dir=tmp_path)
    rec = SessionRecord(session_id="old", harness="gptme", grades={"productivity": 0.4})
    store.append(rec)
    rec.set_productivity_grade(0.9)
    store.rewrite([rec])

    prior, computed = store.grade_history().load()
    assert (prior.value, prior.producer_kind, prior.producer_version) == (
        0.4,
        "unknown",
        "unknown",
    )
    assert (computed.value, computed.producer_kind) == (0.9, "extractor")
    assert computed.producer_version.startswith("signals-")
    assert with_unknown([prior, computed], store.load_all()) == [prior, computed]


def test_mixed_versions_are_named() -> None:
    events = [
        GradeEvent("a", "alignment", 0.5, "judge", "j1", at="2026-01-01T00:00:00+00:00"),
        GradeEvent("b", "alignment", 0.7, "judge", "j2", at="2026-01-02T00:00:00+00:00"),
    ]
    note = mixed_versions_note(events, "alignment")
    assert note is not None and "j1 (1)" in note and "j2 (1)" in note
    assert mixed_versions_note(events[:1], "alignment") is None


def test_numeric_diff_reports_mean_delta() -> None:
    events = [
        GradeEvent("a", "productivity", 0.2, "extractor", "v1", at="2026-01-01T00:00:00+00:00"),
        GradeEvent("a", "productivity", 0.6, "extractor", "v2", at="2026-01-02T00:00:00+00:00"),
        GradeEvent("b", "productivity", 0.5, "extractor", "v1", at="2026-01-01T00:00:00+00:00"),
        GradeEvent("b", "productivity", 0.5, "extractor", "v2", at="2026-01-02T00:00:00+00:00"),
        GradeEvent("c", "productivity", 0.9, "extractor", "v1", at="2026-01-01T00:00:00+00:00"),
    ]
    d = diff_versions(events, "productivity", "v1", "v2")
    assert (d.compared, d.changed) == (2, 1)
    assert d.mean_delta == pytest.approx(0.2)
    assert d.mean_abs_delta == pytest.approx(0.2)


def test_history_survives_a_torn_line(tmp_path: Path) -> None:
    history = GradeHistory(tmp_path)
    history.append([GradeEvent("a", "outcome", "noop", "extractor", "v1")])
    with open(history.path, "a", encoding="utf-8") as f:
        f.write('{"session_id": "b", "dim')
    assert [e.session_id for e in history.load()] == ["a"]
    # the next append starts on its own line instead of joining the torn one
    history.append([GradeEvent("c", "outcome", "noop", "extractor", "v1")])
    assert [e.session_id for e in history.load()] == ["a", "c"]


def test_regrade_does_not_record_operator_or_process_outcomes(tmp_path: Path, monkeypatch) -> None:
    store = _seed(tmp_path, 3)
    recs = store.load_all()
    by_id = {r.session_id: r for r in recs}
    by_id["s0"].outcome = "failed"  # process outcome: not the extractor's call
    by_id["s1"].outcome = "productive"
    by_id["s1"].annotated_fields = ["outcome"]  # operator decision
    store.rewrite(recs)

    _regrade_with(monkeypatch, tmp_path, "ext-v1", [True, False, False])

    rows = {e.session_id for e in store.grade_history().load() if e.dimension == "outcome"}
    assert rows == {"s2"}
    assert {r.session_id: r.outcome for r in store.load_all()}["s0"] == "failed"
    assert {r.session_id: r.outcome for r in store.load_all()}["s1"] == "productive"


def test_a_value_that_returns_after_another_is_written_again(tmp_path: Path) -> None:
    history = GradeHistory(tmp_path)
    for value, at in [(0.4, "2026-01-01"), (0.9, "2026-01-02"), (0.4, "2026-01-03")]:
        history.append([GradeEvent("j", "alignment", value, "judge", "judge-v1", model="m", at=at)])
    # an unchanged repeat of the newest row is still dropped
    history.append(
        [GradeEvent("j", "alignment", 0.4, "judge", "judge-v1", model="m", at="2026-01-04")]
    )
    rows = history.load()
    assert [e.value for e in rows] == [0.4, 0.9, 0.4]
    assert current(rows)[("j", "alignment")].value == 0.4


def test_regrade_without_transcript_records_nothing(tmp_path: Path, monkeypatch) -> None:
    store = _seed(tmp_path, 1)
    (tmp_path / "traj-0.jsonl").unlink()
    _regrade_with(monkeypatch, tmp_path, "ext-v1", [True])

    assert not [e for e in store.grade_history().load() if e.dimension == "outcome"]
    assert {r.session_id: r.outcome for r in store.load_all()}["s0"] == "noop"


def test_an_unknown_prior_is_not_written_as_a_row(tmp_path: Path) -> None:
    history = GradeHistory(tmp_path)
    history.append([GradeEvent("a", "outcome", "productive", "extractor", "v1", prior="unknown")])
    assert [(e.value, e.producer_version) for e in history.load()] == [("productive", "v1")]


def test_grades_versions_counts_archived_records(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    store = SessionStore(sessions_dir=tmp_path)
    old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    store.append(SessionRecord(session_id="old", harness="codex", outcome="noop", timestamp=old))
    store.append(SessionRecord(session_id="new", harness="codex", outcome="noop"))
    store.rotate(keep_days=30)
    assert {r.session_id for r in store.load_all()} == {"new"}

    code, out = _invoke(["grades", "versions"], tmp_path)
    assert code == 0
    assert any(line.split() == ["outcome", "unknown", "2"] for line in out.splitlines())


def test_regrade_keeps_no_history_for_a_rewrite_that_failed(tmp_path: Path, monkeypatch) -> None:
    store = _seed(tmp_path, 1)

    def _boom(self, records):  # noqa: ARG001
        raise OSError("disk full")

    monkeypatch.setattr(SessionStore, "rewrite", _boom)
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract(True))
    rc, _ = _invoke(["regrade", "--harness", "codex", "--outcome", "all"], tmp_path)
    assert rc != 0
    assert not store.grade_history().load()


def test_regrade_appends_unchanged_grades_under_the_store_lock(tmp_path: Path, monkeypatch) -> None:
    from contextlib import contextmanager

    from gptme_sessions.grade_history import GradeHistory as GH

    store = _seed(tmp_path, 1)
    held: list[int] = []
    depth = {"n": 0}
    orig_lock = SessionStore.lock
    real_append = GH.append

    @contextmanager
    def _lock(self):
        with orig_lock(self):
            depth["n"] += 1
            try:
                yield
            finally:
                depth["n"] -= 1

    def _tracking_append(self, events):
        held.append(depth["n"])
        return real_append(self, events)

    monkeypatch.setattr(SessionStore, "lock", _lock)
    monkeypatch.setattr(GH, "append", _tracking_append)
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract(False))
    rc, out = _invoke(["regrade", "--harness", "codex", "--outcome", "all"], tmp_path)
    assert rc == 0, out
    assert held and all(n > 0 for n in held)
    assert [e.value for e in store.grade_history().load() if e.dimension == "outcome"]


def test_regrade_keeps_no_history_for_a_record_rewrite_dropped(tmp_path: Path, monkeypatch) -> None:
    # rewrite() drops a record that rotate() archived meanwhile and flushes
    # nothing for it; regrade must not append that record's queued grade.
    store = _seed(tmp_path, 1)
    # what rewrite() does for a record that rotate() moved to an archive
    monkeypatch.setattr(SessionStore, "_without_archived", lambda self, records: [])
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract(True))
    rc, out = _invoke(["regrade", "--harness", "codex", "--outcome", "all"], tmp_path)
    assert rc == 0, out
    assert not store.grade_history().load()


def test_regrade_survives_a_history_write_failure(tmp_path: Path, monkeypatch) -> None:
    from gptme_sessions.grade_history import GradeHistory as GH

    _seed(tmp_path, 1)

    def _boom(self, events):  # noqa: ARG001
        raise OSError("disk full")

    monkeypatch.setattr(GH, "append", _boom)
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract(False))
    rc, out = _invoke(["regrade", "--harness", "codex", "--outcome", "all"], tmp_path)
    assert rc == 0, out


def test_append_survives_a_history_write_failure(tmp_path: Path, monkeypatch) -> None:
    from gptme_sessions.grade_history import GradeHistory as GH

    def _boom(self, events):  # noqa: ARG001
        raise OSError("disk full")

    monkeypatch.setattr(GH, "append", _boom)
    store = SessionStore(sessions_dir=tmp_path)
    rec = SessionRecord(session_id="a1", harness="codex")
    rec.set_productivity_grade(0.5)
    store.append(rec)  # the record row is already durable: no exception
    assert [r.session_id for r in store.load_all()] == ["a1"]


def test_unknown_outcome_rows_do_not_claim_the_extractor_for_process_or_annotated(
    tmp_path: Path,
) -> None:
    store = SessionStore(sessions_dir=tmp_path)
    store.append(SessionRecord(session_id="f", harness="codex", outcome="failed"))
    store.append(SessionRecord(session_id="n", harness="codex", outcome="noop"))
    rows = {
        e.session_id: e.producer_kind
        for e in with_unknown([], store.load_all())
        if e.dimension == "outcome"
    }
    assert rows == {"f": "unknown", "n": "extractor"}


def test_diff_ignores_a_session_regraded_by_the_older_version_afterwards() -> None:
    def ev(sid, value, version, at):
        return GradeEvent(sid, "outcome", value, "extractor", version, at=at)

    events = [
        ev("up", "noop", "v1", "2026-01-01T00:00:00+00:00"),
        ev("up", "productive", "v2", "2026-01-02T00:00:00+00:00"),
        # v2 first, then an old v1 run: not an upgrade
        ev("down", "productive", "v2", "2026-01-01T00:00:00+00:00"),
        ev("down", "noop", "v1", "2026-01-02T00:00:00+00:00"),
    ]
    d = diff_versions(events, "outcome", "v1", "v2")
    assert (d.compared, d.changed) == (1, 1)
    assert d.transitions == {"noop -> productive": 1}


def _concurrent_regrade(tmp_path: Path, outcome: str) -> None:
    """Another writer stores ``outcome`` and its history row."""
    store = SessionStore(sessions_dir=tmp_path)
    with store.lock():
        [latest] = store.load_all()
        latest.record_outcome(outcome)
        latest.outcome = outcome
        store.rewrite([latest])


@pytest.mark.parametrize("own_verdict", [True, False])
def test_regrade_that_loses_a_race_does_not_become_the_current_row(
    tmp_path: Path, monkeypatch, own_verdict: bool
) -> None:
    # own_verdict True: this run rewrites the record. False: its verdict equals
    # the value it read, so only the history is appended to.
    store = _seed(tmp_path, 1)
    [seeded] = store.load_all()
    # Nothing left to backfill, or the record is rewritten in both cases.
    seeded.category, seeded.duration_seconds = "code", 10
    store.rewrite([seeded])
    other = "failed" if own_verdict else "productive"

    def _extract_while_another_writes(path):
        _concurrent_regrade(tmp_path, other)
        return _extract(own_verdict)(path)

    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract_while_another_writes)
    rc, out = _invoke(["regrade", "--harness", "codex", "--outcome", "all"], tmp_path)
    assert rc == 0, out

    [record] = store.load_all()
    assert record.outcome == other
    assert current(store.grade_history().load())[("s0", "outcome")].value == other


def test_sync_that_loses_a_race_does_not_become_the_current_row(
    tmp_path: Path, monkeypatch
) -> None:
    store = SessionStore(sessions_dir=tmp_path)
    traj = tmp_path / "pi.jsonl"
    traj.write_bytes((FIXTURES / "pi" / "productive-codex.jsonl").read_bytes())
    store.append(
        SessionRecord(session_id="s0", harness="pi", outcome="noop", trajectory_path=str(traj))
    )

    def _extract_while_another_writes(path, **_):
        _concurrent_regrade(tmp_path, "failed")
        return _extract(True)(path)

    monkeypatch.setattr("gptme_sessions.discovery.discover_pi_sessions", lambda start, end: [traj])
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract_while_another_writes)
    rc, out = _invoke(["sync", "--harness", "pi", "--signals"], tmp_path)
    assert rc == 0, out

    [record] = store.load_all()
    assert record.outcome == "failed"
    assert current(store.grade_history().load())[("s0", "outcome")].value == "failed"


@pytest.mark.parametrize("command", ["regrade", "sync"])
def test_history_names_the_transcript_that_was_graded(
    tmp_path: Path, monkeypatch, command: str
) -> None:
    """Lines the session writes during extraction are not part of what was graded."""
    from gptme_sessions.record import trajectory_revision_for

    store = SessionStore(sessions_dir=tmp_path)
    traj = tmp_path / "pi.jsonl"
    traj.write_bytes((FIXTURES / "pi" / "productive-codex.jsonl").read_bytes())
    store.append(
        SessionRecord(session_id="s0", harness="pi", outcome="noop", trajectory_path=str(traj))
    )
    graded = trajectory_revision_for(traj)

    def _extract_then_session_writes(path, **_):
        result = {**_extract(True)(path), "grade": 0.5}
        with open(path, "a", encoding="utf-8") as f:
            f.write("{}\n")
        return result

    monkeypatch.setattr("gptme_sessions.discovery.discover_pi_sessions", lambda start, end: [traj])
    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract_then_session_writes)
    args = ["--signals"] if command == "sync" else ["--outcome", "all"]
    rc, out = _invoke([command, "--harness", "pi", *args], tmp_path)
    assert rc == 0, out

    rows = [e for e in store.grade_history().load() if e.at > "2000"]
    assert rows and {e.transcript_revision for e in rows} == {graded}


def test_post_session_stamps_the_transcript_it_read(tmp_path: Path, monkeypatch) -> None:
    """A later stamp would make sync skip the lines written during extraction."""
    from gptme_sessions.record import trajectory_revision_for

    module = importlib.import_module("gptme_session_records.post_session")
    traj = tmp_path / "codex.jsonl"
    traj.write_text("{}\n", encoding="utf-8")
    read = trajectory_revision_for(traj)

    def _extract_then_session_writes(path):
        with open(path, "a", encoding="utf-8") as f:
            f.write("{}\n")
        return {
            **_extract(True)(path),
            "tool_calls": {},
            "error_count": 0,
            "retry_count": 0,
            "grade": 0.5,
        }

    monkeypatch.setattr(module, "extract_from_path", _extract_then_session_writes)
    store = SessionStore(sessions_dir=tmp_path)
    module.post_session(store=store, harness="codex", model="m", trajectory_path=traj)

    assert [r.trajectory_revision for r in store.load_all()] == [read]
    rows = {e.dimension: e.transcript_revision for e in store.grade_history().load()}
    assert rows["transcript_grade"] == rows["productivity"] == read


def test_an_annotation_during_regrade_keeps_the_graders_row(tmp_path: Path, monkeypatch) -> None:
    """An operator's outcome wins on the record but is not a grader's verdict."""
    store = _seed(tmp_path, 1)

    def _extract_while_operator_annotates(path):
        rc, out = _invoke(["annotate", "s0", "--outcome", "failed"], tmp_path)
        assert rc == 0, out
        return _extract(True)(path)

    monkeypatch.setattr("gptme_sessions.cli.extract_from_path", _extract_while_operator_annotates)
    rc, out = _invoke(["regrade", "--harness", "codex", "--outcome", "all"], tmp_path)
    assert rc == 0, out

    assert [r.outcome for r in store.load_all()] == ["failed"]
    rows = [e for e in store.grade_history().load() if e.dimension == "outcome"]
    assert [e.value for e in rows] == ["noop", "productive"]  # the prior value, then the verdict
