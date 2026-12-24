"""A judge write-back must not undo a rotation that ran while it was working."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from gptme_sessions.judge import write_alignment_grade
from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore

OLD = "2020-01-01T00:00:00+00:00"
RECENT = "2026-12-08T08:00:00+00:00"


def _store(path: Path, *rows: tuple[str, str]) -> SessionStore:
    store = SessionStore(path)
    for session_id, timestamp in rows:
        store.append(SessionRecord(session_id=session_id, timestamp=timestamp))
    return store


def _judge(store: SessionStore, session_id: str) -> bool:
    return write_alignment_grade(
        session_id=session_id,
        verdict={"score": 0.8, "reason": "synthetic"},
        sessions_dir=store.sessions_dir,
    )


@pytest.fixture
def rotate_mid_write():
    def patched(store: SessionStore):
        def rotate(_record: SessionRecord) -> None:
            now = datetime(2026, 12, 8, tzinfo=timezone.utc)
            store.rotate(keep_days=30, now=now)

        return patch.object(SessionRecord, "populate_span_aggregates", rotate)

    return patched


def test_unrelated_archived_row_is_not_restored(tmp_path: Path, rotate_mid_write) -> None:
    store = _store(tmp_path, ("old", OLD), ("target", RECENT))
    with rotate_mid_write(store):
        assert _judge(store, "target")
    rows = store.load_all()
    assert [r.session_id for r in rows] == ["target"]
    assert rows[0].llm_judge_score == 0.8
    assert len(store.load_all(include_archives=True)) == 2


def test_judged_row_archived_mid_write_is_not_restored(
    tmp_path: Path, rotate_mid_write, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(tmp_path, ("target", OLD), ("recent", RECENT))
    with rotate_mid_write(store), caplog.at_level("WARNING", logger="gptme_sessions.judge"):
        assert not _judge(store, "target")
    # The only row for this id was archived; the discarded grade is still logged.
    assert "Row for target was archived while judging; grade not saved" in caplog.text
    assert [r.session_id for r in store.load_all()] == ["recent"]
    assert len(store.load_all(include_archives=True)) == 2


def test_unrelated_active_session_survives_write_back(tmp_path: Path, rotate_mid_write) -> None:
    """Rows for other session ids stay in the active file through a write-back."""
    store = _store(tmp_path, ("old", OLD), ("target", RECENT), ("bystander", RECENT))
    with rotate_mid_write(store):
        assert _judge(store, "target")
    rows = store.load_all()
    assert [(r.session_id, r.llm_judge_score) for r in rows] == [
        ("target", 0.8),
        ("bystander", None),
    ]
    assert len(store.load_all(include_archives=True)) == 3


def test_no_same_key_sibling_is_graded_when_the_key_was_archived(
    tmp_path: Path, rotate_mid_write
) -> None:
    """Two rows that share a key are archived together; neither is graded."""
    store = _store(tmp_path, ("target", OLD), ("target", OLD), ("recent", RECENT))
    with rotate_mid_write(store):
        assert not _judge(store, "target")
    rows = store.load_all()
    assert [(r.session_id, r.llm_judge_score) for r in rows] == [("recent", None)]
    assert len(store.load_all(include_archives=True)) == 3


def test_other_rows_with_the_same_id_are_kept(tmp_path: Path) -> None:
    """A same-key row keeps its own content and stays ungraded."""
    store = SessionStore(tmp_path)
    store.append(SessionRecord(session_id="target", timestamp=RECENT))
    store.append(SessionRecord(session_id="other", timestamp=RECENT))
    store.append(SessionRecord(session_id="target", timestamp=RECENT, harness="codex"))
    assert _judge(store, "target")
    rows = store.load_all()
    assert [r.session_id for r in rows] == ["target", "other", "target"]
    assert [r.llm_judge_score for r in rows] == [0.8, None, None]
    assert rows[2].harness == "codex"


def test_archived_row_sharing_the_judged_id_is_not_restored(
    tmp_path: Path, rotate_mid_write
) -> None:
    store = _store(tmp_path, ("target", RECENT), ("target", OLD))
    with rotate_mid_write(store):
        assert _judge(store, "target")
    rows = store.load_all()
    assert [(r.timestamp, r.llm_judge_score) for r in rows] == [(RECENT, 0.8)]
    assert len(store.load_all(include_archives=True)) == 2


def test_newer_row_is_not_graded_when_the_judged_row_is_archived(
    tmp_path: Path, rotate_mid_write
) -> None:
    """The verdict belongs to the archived row, not to its same-id sibling."""
    store = _store(tmp_path, ("target", OLD), ("target", RECENT))
    with rotate_mid_write(store):
        assert not _judge(store, "target")
    rows = store.load_all()
    assert [(r.timestamp, r.llm_judge_score) for r in rows] == [(RECENT, None)]
    assert len(store.load_all(include_archives=True)) == 2


def test_row_without_a_timestamp_is_still_graded(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    store.path.write_text('{"session_id": "target"}\n')
    assert _judge(store, "target")
    assert [r.llm_judge_score for r in store.load_all()] == [0.8]


def test_rows_sharing_a_key_do_not_overwrite_each_other(tmp_path: Path) -> None:
    """Timestamp-less rows share ``(id, None)``; only the graded one changes."""
    store = SessionStore(tmp_path)
    store.path.write_text(
        '{"session_id": "target", "session_label": "graded"}\n'
        '{"session_id": "target", "session_label": "untouched"}\n'
    )
    assert _judge(store, "target")
    rows = store.load_all()
    assert [(r.session_label, r.llm_judge_score) for r in rows] == [
        ("graded", 0.8),
        ("untouched", None),
    ]


def test_row_appended_during_the_write_is_not_dropped(tmp_path: Path) -> None:
    """A same-id row appended after load_all() must survive the write-back."""
    later = "2026-12-09T00:00:00+00:00"
    store = _store(tmp_path, ("target", RECENT))

    def append_late(_record: SessionRecord) -> None:
        store.append(SessionRecord(session_id="target", timestamp=later))

    with patch.object(SessionRecord, "populate_span_aggregates", append_late):
        assert _judge(store, "target")

    rows = store.load_all()
    assert [(r.timestamp, r.llm_judge_score) for r in rows] == [
        (RECENT, 0.8),
        (later, None),
    ]


def test_concurrent_field_edit_on_the_graded_row_survives(tmp_path: Path) -> None:
    """A field another writer set after load_all() is not rolled back."""
    store = _store(tmp_path, ("target", RECENT))

    def concurrent_edit(_record: SessionRecord) -> None:
        rows = store.load_all()
        rows[0].session_name = "written-concurrently"
        store.rewrite(rows)

    with patch.object(SessionRecord, "populate_span_aggregates", concurrent_edit):
        assert _judge(store, "target")

    (row,) = store.load_all()
    assert row.session_name == "written-concurrently"
    assert row.llm_judge_score == 0.8
