"""The index holds text from private transcripts, so only its owner may read it."""

from __future__ import annotations

import os
import sqlite3
import stat
from datetime import datetime
from pathlib import Path
from typing import Iterator

import pytest
from gptme_wisdom_mcp.indexer import SessionIndex
from gptme_wisdom_mcp.parsers import SessionDocument

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


@pytest.fixture(autouse=True)
def usual_umask() -> Iterator[None]:
    previous = os.umask(0o022)
    yield
    os.umask(previous)


def _modes(db: Path) -> dict[str, int]:
    return {p.name: stat.S_IMODE(p.stat().st_mode) for p in db.parent.glob(f"{db.name}*")}


def _add(index: SessionIndex) -> None:
    doc = SessionDocument(
        source="gptme",
        path="/logs/a",
        date=datetime(2026, 12, 31),
        title="t",
        content="needle",
        summary="s",
        metadata={},
    )
    assert index.add(doc)


def test_new_index_and_its_wal_are_private(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    with SessionIndex(db) as index:
        _add(index)
        modes = _modes(db)
    assert set(modes) == {"s.db", "s.db-wal", "s.db-shm"}
    assert set(modes.values()) == {0o600}


def test_new_index_is_never_readable_by_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "s.db"
    seen = []
    connect = sqlite3.connect

    def spy(*args, **kwargs):
        seen.append(_modes(db))
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    SessionIndex(db).close()
    assert seen == [{"s.db": 0o600}]


def test_existing_readable_index_is_tightened_and_keeps_its_rows(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    first = SessionIndex(db)
    _add(first)
    # As an older version left it, with a WAL still in use.
    for path in tmp_path.glob("s.db*"):
        path.chmod(0o644)
    with SessionIndex(db) as index:
        assert set(_modes(db).values()) == {0o600}
        assert index.search("needle")
    first.close()


@pytest.mark.parametrize("readable", ["s.db", "s.db-wal"])
def test_index_that_stays_readable_opens_with_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readable: str
) -> None:
    db = tmp_path / "s.db"
    first = SessionIndex(db)
    _add(first)
    (tmp_path / readable).chmod(0o644)

    def refuse(*args, **kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "chmod", refuse)
    with pytest.warns(UserWarning, match=f"{readable} holds"), SessionIndex(db) as index:
        assert index.search("needle")
    first.close()
