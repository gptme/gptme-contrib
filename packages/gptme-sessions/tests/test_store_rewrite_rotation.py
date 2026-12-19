"""``rewrite()`` must not undo a rotation that ran since its records were loaded."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore

OLD = "2020-01-01T00:00:00+00:00"
RECENT = "2999-01-01T00:00:00+00:00"


def _store(path: Path, *rows: tuple[str, str]) -> SessionStore:
    store = SessionStore(sessions_dir=path)
    for session_id, timestamp in rows:
        store.append(SessionRecord(session_id=session_id, timestamp=timestamp))
    return store


def _ids(store: SessionStore, include_archives: bool = False) -> list[str]:
    return [r.session_id for r in store.load_all(include_archives=include_archives)]


def test_archived_rows_are_not_restored(tmp_path: Path, caplog) -> None:
    store = _store(tmp_path, ("old", OLD), ("recent", RECENT))
    records = store.load_all()
    records[1].category = "code"
    assert store.rotate()["archived"] == 1

    with caplog.at_level(logging.WARNING):
        store.rewrite(records)

    assert _ids(store) == ["recent"]
    assert store.load_all()[0].category == "code"
    assert _ids(store, include_archives=True) == ["old", "recent"]
    assert not caplog.records  # nothing the caller changed was lost


def test_change_to_archived_row_is_reported(tmp_path: Path, caplog) -> None:
    store = _store(tmp_path, ("old", OLD), ("recent", RECENT))
    records = store.load_all()
    # Also changes the timestamp: the row is found by what was loaded.
    records[0].timestamp = "2021-06-01T00:00:00+00:00"
    store.rotate()

    with caplog.at_level(logging.WARNING):
        store.rewrite(records)

    assert _ids(store) == ["recent"]
    assert "1 changed record(s) were archived" in caplog.text


def test_row_updated_by_another_writer_before_rotation(tmp_path: Path) -> None:
    """The archived line differs from the loaded one, but it is the same row."""
    store = _store(tmp_path, ("old", OLD), ("recent", RECENT))
    records = store.load_all()
    other = store.load_all()
    other[0].category = "research"
    store.rewrite(other)
    store.rotate()

    store.rewrite(records)

    assert _ids(store) == ["recent"]


def test_archived_row_does_not_displace_active_row_with_same_id(tmp_path: Path) -> None:
    store = _store(tmp_path, ("same", OLD), ("same", RECENT))
    records = store.load_all()
    records[0].category = "archived-change"
    store.rotate()

    store.rewrite(records)

    rows = store.load_all()
    assert [(r.timestamp, r.category) for r in rows] == [(RECENT, None)]


def test_id_less_row_is_not_restored(tmp_path: Path) -> None:
    store = SessionStore(sessions_dir=tmp_path)
    lines = [{"model": "opus", "timestamp": OLD}, {"model": "opus", "timestamp": RECENT}]
    store.path.write_text("".join(json.dumps(d) + "\n" for d in lines), encoding="utf-8")
    records = store.load_all()
    store.rotate()

    store.rewrite(records)

    assert [r.timestamp for r in store.load_all()] == [RECENT]


def test_id_less_row_saved_by_another_writer_before_rotation(tmp_path: Path, caplog) -> None:
    """Another writer's rewrite() saves derived ids; the rows are still the same.

    The two old rows are identical, so the second one's id is numbered.
    """
    store = SessionStore(sessions_dir=tmp_path)
    lines = [{"model": "opus", "timestamp": ts} for ts in (OLD, OLD, RECENT)]
    store.path.write_text("".join(json.dumps(d) + "\n" for d in lines), encoding="utf-8")
    records = store.load_all()
    store.rewrite(store.load_all())
    assert store.rotate()["archived"] == 2

    with caplog.at_level(logging.WARNING):
        store.rewrite(records)

    assert [r.timestamp for r in store.load_all()] == [RECENT]
    assert not caplog.records  # the caller changed nothing


def test_identical_id_less_rows_are_not_reported_as_changed(tmp_path: Path, caplog) -> None:
    store = SessionStore(sessions_dir=tmp_path)
    lines = [{"model": "opus", "timestamp": ts} for ts in (OLD, OLD, RECENT)]
    store.path.write_text("".join(json.dumps(d) + "\n" for d in lines), encoding="utf-8")
    records = store.load_all()
    store.rotate()

    with caplog.at_level(logging.WARNING):
        store.rewrite(records)

    assert [r.timestamp for r in store.load_all()] == [RECENT]
    assert not caplog.records


def test_change_to_numbered_id_less_row_is_reported(tmp_path: Path, caplog) -> None:
    store = SessionStore(sessions_dir=tmp_path)
    lines = [{"model": "opus", "timestamp": ts} for ts in (OLD, OLD, RECENT)]
    store.path.write_text("".join(json.dumps(d) + "\n" for d in lines), encoding="utf-8")
    records = store.load_all()
    records[1].category = "code"
    store.rotate()

    with caplog.at_level(logging.WARNING):
        store.rewrite(records)

    assert "1 changed record(s) were archived" in caplog.text


def test_new_record_matching_an_archived_row_is_written(tmp_path: Path) -> None:
    """Only rows loaded from the active file are dropped, not deliberate additions."""
    store = _store(tmp_path, ("old", OLD), ("recent", RECENT))
    store.rotate()

    store.rewrite([SessionRecord(session_id="old", timestamp=OLD)])
    assert _ids(store) == ["recent", "old"]


def test_records_loaded_from_archives_are_written(tmp_path: Path) -> None:
    store = _store(tmp_path, ("old", OLD), ("recent", RECENT))
    store.rotate()

    store.rewrite(store.load_all(include_archives=True))
    assert sorted(_ids(store)) == ["old", "recent"]


def test_archives_are_not_read_when_nothing_is_missing(tmp_path: Path) -> None:
    store = _store(tmp_path, ("old", OLD), ("recent", RECENT))
    store.rotate()
    read: list[Path] = []
    original = SessionStore._row_keys

    def spy(path: Path) -> set[tuple[str, str]]:
        read.append(path)
        return original(path)

    with patch.object(SessionStore, "_row_keys", staticmethod(spy)):
        store.rewrite(store.load_all())
    assert read == [store.path]


def test_repair_grades_does_not_undo_rotation(tmp_path: Path) -> None:
    store = _store(tmp_path, ("old", OLD), ("recent", RECENT))
    rotated = False

    def rotate_once(_record: SessionRecord) -> bool:
        nonlocal rotated
        if not rotated:
            rotated = SessionStore(sessions_dir=tmp_path).rotate()["archived"] == 1
        return True

    with patch.object(SessionRecord, "sync_grade_fields", rotate_once):
        result = CliRunner().invoke(cli, ["--sessions-dir", str(tmp_path), "repair-grades"])

    assert result.exit_code == 0, result.output
    assert rotated
    assert _ids(store) == ["recent"]
