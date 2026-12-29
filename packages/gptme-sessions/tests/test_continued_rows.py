"""A UUID session can resume into an empty file after seal and prune."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from gptme_sessions import archive, session_index
from gptme_sessions.prune import prune_local_bundles

SID = "11111111-2222-4333-8444-555555555555"


def _write(path: Path, text: str, minute: int, *, append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "type": "user",
        "sessionId": SID,
        "cwd": "/work/app",
        "timestamp": f"2026-03-01T10:{minute:02}:00Z",
        "message": {"role": "user", "content": text},
        # A single recreated turn must clear discovery's 4096-byte floor.
        "pad": "x" * 6000,
    }
    with path.open("a" if append else "w") as stream:
        stream.write(json.dumps(row) + "\n")
    old = time.time() - 30 * 86400
    os.utime(path, (old, old))


def _turns(index: Path) -> list[tuple]:
    with closing(sqlite3.connect(index)) as conn:
        return conn.execute("SELECT citation, text FROM turns ORDER BY seq").fetchall()


def _pruned(tmp: Path) -> tuple[Path, Path, Path]:
    path = tmp / "logs" / f"{SID}.jsonl"
    _write(path, "find the zebra", 0)
    _write(path, "zebra found", 1, append=True)
    index, bundles = tmp / "index.db", tmp / "bundles"
    session_index.build_index(index, paths=[path])
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
    result = prune_local_bundles([bundle], index=index, apply=True)
    assert result.files == 1 and not path.exists()
    return path, index, bundles


@pytest.mark.slow
def test_real_cli_session_continued_after_prune(tmp_path: Path) -> None:
    path = tmp_path / ".claude" / "projects" / "-work-app" / f"{SID}.jsonl"
    _write(path, "find the zebra", 0)
    _write(path, "zebra found", 1, append=True)

    def cli(*args: str) -> str:
        env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
        result = subprocess.run(
            [sys.executable, "-m", "gptme_sessions", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    cli("index")
    cli("seal", "--out", str(tmp_path / "bundles"))
    (bundle,) = (tmp_path / "bundles").glob("*.tar.xz")
    cli("prune", "--local-bundle", str(bundle), "--apply")
    assert not path.exists()
    _write(path, "now find the walrus", 2)
    cli("index", "--archive", str(tmp_path / "bundles"))
    assert SID in cli("search", "zebra")
    assert SID in cli("search", "walrus")
    cli("index", "--rebuild", "--archive", str(tmp_path / "bundles"))
    assert SID in cli("search", "zebra")
    assert SID in cli("search", "walrus")


@pytest.mark.parametrize("rebuild", [False, True])
def test_continuation_keeps_prefix_citations_and_replaces_live_tail(
    tmp_path: Path, rebuild: bool
) -> None:
    path, index, bundles = _pruned(tmp_path)
    before = _turns(index)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    assert _turns(index)[:2] == before
    assert len(_turns(index)) == 3
    _write(path, "find the otter", 3, append=True)
    session_index.build_index(index, paths=[path], archives=[bundles], rebuild=rebuild)
    turns = _turns(index)
    assert turns[:2] == before
    assert len(turns) == 4
    assert turns[2][1] == "find the walrus" and turns[3][1] == "find the otter"
    # Rewriting the live suffix must not make its stale text immortal.
    _write(path, "find the lynx", 2)
    session_index.build_index(index, paths=[path])
    assert _turns(index)[:2] == before
    assert [text for _, text in _turns(index)[2:]] == ["find the lynx"]


def test_a_second_prune_preserves_all_earlier_segments(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
    assert prune_local_bundles([bundle], index=index, apply=True).files == 1
    _write(path, "find the otter", 3)
    session_index.build_index(index, paths=[path], archives=[bundles], rebuild=True)
    assert _turns(index)[:3] == before
    assert [text for _, text in _turns(index)[3:]] == ["find the otter"]


def test_rebuild_keeps_prefix_even_when_bundles_are_unavailable(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    session_index.build_index(index, paths=[path], rebuild=True)
    assert _turns(index) == before
    # An unreadable/empty suffix retains the last-good row, as for live files.
    path.write_text("")
    session_index.build_index(index, paths=[path])
    assert _turns(index) == before


def test_restoring_full_original_file_replaces_the_combined_row(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    before = _turns(index)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    _write(path, "find the zebra", 0)
    _write(path, "zebra found", 1, append=True)
    session_index.build_index(index, paths=[path])
    assert _turns(index) == before
    with closing(sqlite3.connect(index)) as conn:
        assert conn.execute("SELECT archived_prefix, archived_at FROM sessions").fetchall() == [
            (0, None)
        ]


def test_interrupted_second_prune_does_not_promote_live_turns_permanently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gptme_sessions import prune

    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles

    def crash(*args: object) -> None:
        raise RuntimeError("crash after durable marks, before unlink")

    monkeypatch.setattr(prune, "_remove", crash)
    with pytest.raises(RuntimeError, match="durable marks"):
        prune_local_bundles([bundle], index=index, apply=True)
    assert path.exists()
    _write(path, "find the lynx", 2)
    session_index.build_index(index, paths=[path], rebuild=True)
    assert _turns(index)[:2] == before[:2]
    assert [text for _, text in _turns(index)[2:]] == ["find the lynx"]


def test_restoring_a_short_segment_cannot_shrink_a_sealed_prefix(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
    prune_local_bundles([bundle], index=index, apply=True)
    _write(path, "find the walrus", 2)  # restore only segment 2, not the complete history
    session_index.build_index(index, paths=[path], rebuild=True)
    assert _turns(index) == before


def test_untimestamped_head_cannot_erase_the_prefix(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    before = _turns(index)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    _write(path, "unrelated untimestamped text", 0)
    row = json.loads(path.read_text())
    del row["timestamp"]
    path.write_text(json.dumps(row) + "\n")
    _write(path, "zebra found", 1, append=True)
    session_index.build_index(index, paths=[path], archives=[bundles])
    assert _turns(index)[:2] == before


def test_unsealed_missing_suffix_is_kept_but_not_called_verified(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    path.unlink()
    result = session_index.build_index(index, paths=[])
    assert result.unverified == 1
    assert _turns(index) == before
    with closing(sqlite3.connect(index)) as conn:
        (mark,) = conn.execute("SELECT archived_at FROM sessions").fetchone()
        assert mark.startswith("unverified:")


def test_crash_after_unlink_still_recognizes_the_next_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gptme_sessions import prune

    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles

    def crash(*args: object) -> None:
        raise RuntimeError("crash after unlink")

    monkeypatch.setattr(prune, "_restore_manifests", crash)
    with pytest.raises(RuntimeError, match="after unlink"):
        prune_local_bundles([bundle], index=index, apply=True)
    assert not path.exists()
    with closing(sqlite3.connect(index)) as conn:
        assert conn.execute("SELECT prune_prefix FROM sessions").fetchone() == (3,)
    # No open handle prevents inode reuse. Recovery uses durable prune intent,
    # not a difference in inode numbers.
    _write(path, "find the otter", 3)
    session_index.build_index(index, paths=[path], rebuild=True)
    assert _turns(index)[:3] == before
    assert [text for _, text in _turns(index)[3:]] == ["find the otter"]


def test_rebuild_keeps_the_missing_suffix_fingerprint_for_verification(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    archive.seal([path], bundles, older_than_days=7)
    path.unlink()
    result = session_index.build_index(index, paths=[], archives=[bundles], rebuild=True)
    assert result.unverified == 0
    assert _turns(index) == before
    with closing(sqlite3.connect(index)) as conn:
        (mark,) = conn.execute("SELECT archived_at FROM sessions").fetchone()
        assert mark is not None and not mark.startswith("unverified:")


def test_upgrade_keeps_archived_rows_when_the_file_already_reappeared(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    before = _turns(index)
    # The version being upgraded has no continuation-boundary columns. Its old
    # guard has already left the recreated file unindexed beside archived rows.
    with closing(sqlite3.connect(index)) as conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN archived_prefix")
        conn.execute("ALTER TABLE sessions DROP COLUMN prune_prefix")
        conn.execute("UPDATE meta SET value = '15' WHERE key = 'version'")
        conn.commit()
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    assert _turns(index)[:2] == before
    assert [text for _, text in _turns(index)[2:]] == ["find the walrus"]


@pytest.mark.parametrize("new_head", [False, True])
def test_restored_segment_does_not_hide_new_turns(tmp_path: Path, new_head: bool) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
    prune_local_bundles([bundle], index=index, apply=True)
    if new_head:
        _write(path, "find the otter", 3)
        _write(path, "find the zebra", 0, append=True)
    else:
        _write(path, "find the zebra", 0)
        _write(path, "zebra found", 1, append=True)
        _write(path, "find the otter", 3, append=True)
    session_index.build_index(index, paths=[path])
    assert _turns(index)[:3] == before
    assert "find the otter" in [text for _, text in _turns(index)[3:]]
    _write(path, "find the lynx", 4, append=True)
    session_index.build_index(index, paths=[path])
    assert "find the otter" in [text for _, text in _turns(index)[3:]]
    assert "find the lynx" in [text for _, text in _turns(index)[3:]]
