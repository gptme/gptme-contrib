"""gptme rewrites conversation.jsonl (undo/edit/fork) via temp file + os.replace."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from gptme_sessions.session_index import (
    SessionIndexError,
    build_index,
    indexed_fingerprints,
    read_turns,
    search_index,
    source_fingerprint,
)


def _log(path: Path, word: str) -> str:
    return "".join(
        json.dumps({"role": r, "content": c, "timestamp": f"2026-12-11T10:0{i}:00"}) + "\n"
        for i, (r, c) in enumerate([("user", f"hello {word}"), ("assistant", "hi there friend")])
    )


def test_same_size_same_tick_atomic_rewrite_is_reindexed(tmp_path):
    log = tmp_path / "logs" / "2026-12-11-test" / "conversation.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_log(log, "oldword"))
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    assert len(search_index("oldword", path=db).results) == 1

    before = log.stat()
    tmp = log.with_name(".conversation.tmp")
    tmp.write_text(_log(log, "newword"))
    os.utime(tmp, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(tmp, log)
    after = log.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert after.st_ino != before.st_ino

    stats = build_index(db, paths=[log])
    assert stats.unchanged == 0
    assert len(search_index("newword", path=db).results) == 1
    assert len(search_index("oldword", path=db).results) == 0


@pytest.mark.parametrize("surface", ["fingerprints", "search", "read"])
def test_atomic_rewrite_invalidates_public_staleness_surfaces(tmp_path, surface):
    log = tmp_path / "logs" / "2026-12-11-test" / "conversation.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_log(log, "oldword"))
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    before = log.stat()
    expected = source_fingerprint(log)
    tmp = log.with_name(".conversation.tmp")
    tmp.write_text(_log(log, "newword"))
    os.utime(tmp, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(tmp, log)
    assert source_fingerprint(log) != expected

    if surface == "fingerprints":
        assert str(log) not in indexed_fingerprints(db)
    elif surface == "search":
        assert not search_index("oldword", path=db, sources={log: expected}).results
    else:
        with pytest.raises(SessionIndexError, match="stale"):
            read_turns(f"{log}:0", path=db, sources={log: expected})

    build_index(db, paths=[log])
    with pytest.raises(SessionIndexError, match="stale"):
        read_turns(f"{log}:0", path=db, sources={log: expected})
    current = source_fingerprint(log)
    assert indexed_fingerprints(db)[str(log)] == current
    assert search_index("newword", path=db, sources={log: current}).results
    assert "newword" in read_turns(f"{log}:0", path=db, sources={log: current})[2][0].text


def test_unchanged_file_is_not_reindexed(tmp_path):
    log = tmp_path / "logs" / "2026-12-11-test" / "conversation.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_log(log, "oldword"))
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    assert build_index(db, paths=[log]).unchanged == 1


def test_append_is_reindexed(tmp_path):
    log = tmp_path / "logs" / "2026-12-11-test" / "conversation.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_log(log, "oldword"))
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {"role": "user", "content": "appended word", "timestamp": "2026-12-11T10:05:00"}
            )
            + "\n"
        )
    assert build_index(db, paths=[log]).unchanged == 0
    assert len(search_index("appended", path=db).results) == 1
