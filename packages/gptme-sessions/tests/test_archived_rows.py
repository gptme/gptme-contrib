"""Archived rows: a sealed transcript that left the disk stays indexed (gptme/gptme-contrib#3690, step 2)."""

from __future__ import annotations

import dataclasses
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import archive, archived_rows, index_upgrade, session_index
from gptme_sessions.cli import cli
from gptme_sessions.github_refs import RefEvent
from gptme_sessions.session_index import SessionIndexError, build_index

DAY = 86400


def _gptme(root: Path, name: str, text: str) -> Path:
    path = root / name / "conversation.jsonl"
    path.parent.mkdir(parents=True)
    lines = [
        {"role": "user", "content": text, "timestamp": "2026-03-01T10:00:00+00:00"},
        {"role": "assistant", "content": "done", "timestamp": "2026-03-01T10:01:00+00:00"},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in lines))
    old = time.time() - 30 * DAY
    os.utime(path, (old, old))
    return path.resolve()


def _rows(index: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(index)) as conn:
        return conn.execute(sql).fetchall()


@pytest.fixture
def env(tmp_path: Path) -> dict:
    logs = tmp_path / "logs"
    paths = [_gptme(logs, "alpha", "find the zebra"), _gptme(logs, "beta", "find the gnu")]
    bundles = tmp_path / "bundles"
    archive.seal(paths, bundles, older_than_days=7)
    return {"paths": paths, "bundles": bundles, "index": tmp_path / "index.db", "logs": logs}


def _citations(index: Path, term: str) -> list[str]:
    with closing(session_index.open_reader(index)) as conn:
        return [
            c
            for (c,) in conn.execute("SELECT citation FROM turns WHERE text LIKE ?", (f"%{term}%",))
        ]


def test_deleted_sealed_transcript_stays_searchable(env: dict) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    before = _citations(index, "zebra")
    assert before

    env["paths"][0].unlink()
    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.archived, stats.removed) == (1, 0)
    assert _citations(index, "zebra") == before
    assert _rows(
        index, "SELECT archived_at IS NOT NULL FROM sessions WHERE turn_count > 0 ORDER BY path"
    ) == [
        (1,),
        (0,),
    ]
    again = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    assert (again.archived, again.removed) == (0, 0)


def test_unbundled_deletion_still_drops(env: dict) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()

    stats = build_index(index, paths=env["paths"][1:])  # no --archive: no proof

    assert (stats.archived, stats.removed) == (0, 1)
    assert not _citations(index, "zebra")


def test_member_that_is_not_the_indexed_file_does_not_archive(env: dict) -> None:
    """A bundle holding other bytes under the same path cannot vouch for the rows."""
    index = env["index"]
    victim = env["paths"][0]
    victim.write_text(victim.read_text() + '{"role":"user","content":"later"}\n')
    old = time.time() - 20 * DAY
    os.utime(victim, (old, old))
    build_index(index, paths=env["paths"])  # indexed after the edit; bundle predates it
    victim.unlink()

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.archived, stats.removed) == (0, 1)


@pytest.mark.parametrize("damage", ["garbage", "truncated", "missing"])
def test_unverifiable_bundle_keeps_the_rows_and_is_checked_again(env: dict, damage: str) -> None:
    """The transcript is gone, so one bad read of the bundle must not drop the session."""
    index = env["index"]
    build_index(index, paths=env["paths"])
    (bundle,) = env["bundles"].glob(f"*{archive.BUNDLE_SUFFIX}")
    good = bundle.read_bytes()
    bundle.unlink()
    if damage != "missing":
        bundle.write_bytes(b"not an xz stream" if damage == "garbage" else good[: len(good) // 2])
    env["paths"][0].unlink()

    for rebuild in (False, True):
        stats = build_index(
            index, rebuild=rebuild, paths=env["paths"][1:], archives=[env["bundles"]]
        )
        assert (stats.archived, stats.unverified, stats.removed) == (0, 1, 0)
        assert _citations(index, "zebra")

    # A later run that cannot read any bundle, such as a plain cron `index`, keeps them too.
    plain = build_index(index, rebuild=True, paths=env["paths"][1:])
    assert (plain.archived, plain.removed) == (0, 0)
    assert _citations(index, "zebra")

    bundle.write_bytes(good)
    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    assert (stats.archived, stats.unverified, stats.removed) == (1, 0, 0)
    (mark,) = _rows(
        index, "SELECT archived_at FROM sessions WHERE turn_count > 0 AND archived_at IS NOT NULL"
    )
    assert not mark[0].startswith(archived_rows.UNVERIFIED)


def test_unmounted_archive_drive_drops_nothing(env: dict, tmp_path: Path) -> None:
    """An --archive directory with no manifest cannot vouch for anything, so it must not condemn rows."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    mount_point = tmp_path / "usb"
    mount_point.mkdir()

    with pytest.raises(SessionIndexError, match="drive mounted"):
        build_index(index, paths=env["paths"][1:], archives=[mount_point])
    with pytest.raises(SessionIndexError, match="drive mounted"):
        build_index(index, rebuild=True, paths=env["paths"][1:], archives=[mount_point])
    # The refused rebuild left the index as it was: live sessions still answer
    # without another index run.
    assert not index.with_name(index.name + ".carry").exists()
    assert _citations(index, "gnu")

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    assert (stats.archived, stats.removed) == (1, 0)
    assert _citations(index, "zebra")


def test_one_unmounted_archive_among_several_drops_nothing(env: dict, tmp_path: Path) -> None:
    """``--archive`` repeats: a populated directory must not vouch for an empty one."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    mount_point = tmp_path / "usb"
    mount_point.mkdir()

    for rebuild in (False, True):
        with pytest.raises(SessionIndexError, match="drive mounted"):
            build_index(
                index,
                rebuild=rebuild,
                paths=env["paths"][1:],
                archives=[env["bundles"], mount_point],
            )

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    assert (stats.archived, stats.removed) == (1, 0)
    assert _citations(index, "zebra")


def test_rebuild_without_archived_sessions_is_swapped_in_after_the_reader(env: dict) -> None:
    """Nothing here was archived, so a reader only delays the swap to the next run."""
    index = env["index"]
    build_index(index, paths=env["paths"])
    env["paths"][0].unlink()
    with closing(sqlite3.connect(index)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sessions").fetchone()
        with pytest.raises(SessionIndexError, match="is being read"):
            build_index(index, rebuild=True, paths=env["paths"][1:])
        reader.rollback()
    stats = build_index(index, paths=env["paths"][1:])
    assert (stats.indexed, stats.removed) == (0, 0)  # the finished build, from the files on disk
    assert not _citations(index, "zebra")


def test_leftover_carry_is_not_reimported_into_a_later_rebuild(env: dict) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    carry = index.with_name(index.name + archived_rows.CARRY_SUFFIX)
    shutil.copy(index, carry)  # a carry a blocked checkpoint left behind

    build_index(index, rebuild=True, paths=env["paths"][1:])  # no archives: the session is dropped
    assert _citations(index, "zebra")  # carried once from the index being rebuilt
    with closing(sqlite3.connect(index)) as conn:
        conn.execute("UPDATE sessions SET archived_at = NULL")
        conn.commit()
    build_index(index, rebuild=True, paths=env["paths"][1:])
    assert not _citations(index, "zebra")


def test_rebuild_right_after_the_transcript_is_gone(env: dict) -> None:
    """No incremental build saw the deletion, so nothing is marked archived yet."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()

    stats = build_index(index, rebuild=True, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.archived, stats.removed) == (1, 0)
    assert _citations(index, "zebra")


def test_rebuild_still_drops_unsealed_deletions(env: dict) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"])
    env["paths"][0].unlink()

    build_index(index, rebuild=True, paths=env["paths"][1:])

    assert not _citations(index, "zebra")  # a rebuild without --archive starts from the files


def test_rebuild_refuses_while_a_reader_pins_the_wal(env: dict) -> None:
    """The WAL then holds committed rows that parking the main file would lose."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    with closing(sqlite3.connect(index)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sessions").fetchone()
        build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
        with pytest.raises(SessionIndexError, match="being read"):
            build_index(index, rebuild=True, paths=env["paths"][1:])
        reader.rollback()

    build_index(index, rebuild=True, paths=env["paths"][1:])
    assert _citations(index, "zebra")
    assert _rows(index, "SELECT count(*) FROM sessions WHERE archived_at IS NOT NULL") == [(1,)]


def test_transcript_sealed_twice_archives_from_the_matching_version(env: dict) -> None:
    index, victim = env["index"], env["paths"][0]
    build_index(index, paths=env["paths"])  # indexed at the first sealed version
    with victim.open("a") as f:
        f.write('{"role":"user","content":"later"}\n')
    old = time.time() - 20 * DAY
    os.utime(victim, (old, old))
    assert archive.seal([victim], env["bundles"], older_than_days=7).sealed == 1
    victim.unlink()

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.archived, stats.removed) == (1, 0)


def test_agy_session_with_companion_is_archived(tmp_path: Path) -> None:
    logs = tmp_path / "brain" / "abc" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    row = {
        "step_index": 0,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-03-01T10:00:00Z",
        "content": "find the zebra",
    }
    files = [logs / "transcript.jsonl", logs / "transcript_full.jsonl"]
    old = time.time() - 30 * DAY
    for f in files:
        f.write_text(json.dumps(row) + "\n")
        os.utime(f, (old, old))
    index, bundles = tmp_path / "index.db", tmp_path / "bundles"
    archive.seal(files[:1], bundles, older_than_days=7)
    assert build_index(index, paths=files[:1]).indexed == 1
    for f in files:
        f.unlink()

    stats = build_index(index, paths=[], archives=[bundles])
    assert (stats.archived, stats.removed) == (1, 0)
    build_index(index, rebuild=True, paths=[], archives=[bundles])
    assert _citations(index, "zebra")


def test_reparse_keeps_values_read_from_beside_the_transcript(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model came from the session dir and the ref's repo from the cwd; both are gone."""
    index, victim = env["index"], env["paths"][0]
    ref = RefEvent("o/r", 7, None, "pr", "merged", 1, 1, None)
    bare = dataclasses.replace(ref, repo=None)
    monkeypatch.setattr(session_index, "extract_transcript_refs", lambda t, repo_cache=None: [ref])
    (victim.parent / "config.toml").write_text('[chat]\nmodel = "some/model"\n')
    build_index(index, paths=[victim], archives=[env["bundles"]])
    model = _rows(index, "SELECT model FROM sessions")
    assert model == [("some/model",)]
    shutil.rmtree(victim.parent)
    build_index(index, paths=[], archives=[env["bundles"]])

    monkeypatch.setattr(session_index, "extract_transcript_refs", lambda t, repo_cache=None: [bare])
    stats = build_index(index, rebuild=True, paths=[], archives=[env["bundles"]])

    assert stats.reparsed == 1
    assert _rows(index, "SELECT model FROM sessions") == model
    assert _rows(index, "SELECT repo, number FROM session_refs") == [("o/r", 7)]


def test_reparse_does_not_take_the_model_of_a_new_session_in_the_directory(env: dict) -> None:
    index, victim = env["index"], env["paths"][0]
    config = victim.parent / "config.toml"
    config.write_text('[chat]\nmodel = "some/model"\n')
    build_index(index, paths=[victim], archives=[env["bundles"]])
    victim.unlink()
    build_index(index, paths=[], archives=[env["bundles"]])
    config.write_text('[chat]\nmodel = "other/model"\n')

    stats = build_index(index, rebuild=True, paths=[], archives=[env["bundles"]])

    assert stats.reparsed == 1
    assert _rows(index, "SELECT model FROM sessions") == [("some/model",)]


@pytest.mark.parametrize("directory", ["gone", "reused"])
@pytest.mark.parametrize(
    ("chat", "label"),
    [('run_kind = "eval"\n', ("eval", "recorded")), ("", ("unknown", "inferred"))],
)
def test_reparse_keeps_the_kind_and_the_host(
    env: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    directory: str,
    chat: str,
    label: tuple[str, str],
) -> None:
    index, victim = env["index"], env["paths"][0]
    config = victim.parent / "config.toml"
    config.write_text(f"[chat]\n{chat}")
    settings = tmp_path / "sessions.toml"
    settings.write_text(f'[[roots]]\nharness = "gptme"\npath = "{env["logs"]}"\nhost = "laptop"\n')
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(settings))
    build_index(index, paths=[victim], archives=[env["bundles"]])
    victim.unlink()
    build_index(index, paths=[], archives=[env["bundles"]])
    if directory == "gone":
        shutil.rmtree(victim.parent)
    else:
        config.write_text('[chat]\nrun_kind = "work"\n')
    settings.write_text("")  # the copies are gone, so their root was taken out

    stats = build_index(index, rebuild=True, paths=[], archives=[env["bundles"]])

    assert stats.reparsed == 1
    assert _rows(index, "SELECT kind, kind_source, host FROM sessions") == [(*label, "laptop")]


def test_reparse_accepts_a_parser_that_writes_timestamps_differently(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bundle bytes are verified, so nothing in the old rows has to match."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    real = session_index.read_transcript

    def reformatted(*args, **kwargs):
        transcript = real(*args, **kwargs)
        for m in transcript.messages:
            m.timestamp = m.timestamp and m.timestamp.replace("+00:00", "Z")
        return transcript

    monkeypatch.setattr(session_index, "read_transcript", reformatted)
    stats = build_index(index, rebuild=True, paths=env["paths"][1:], archives=[env["bundles"]])

    assert stats.reparsed == 1
    assert _citations(index, "zebra")
    assert _rows(index, "SELECT count(*) FROM turn_rows WHERE ts LIKE '%+00:00'") == [(0,)]


def test_unreadable_manifest_is_an_error_not_a_silent_drop(env: dict) -> None:
    (manifest,) = env["bundles"].glob(f"*{archive.MANIFEST_SUFFIX}")
    manifest.chmod(0o644)
    manifest.write_text("{")
    with pytest.raises(SessionIndexError, match="unreadable manifest"):
        build_index(env["index"], paths=env["paths"], archives=[env["bundles"]])


def test_rebuild_carries_archived_rows_across(env: dict) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    before = _citations(index, "zebra")
    keys = _rows(index, "SELECT key, path FROM sessions ORDER BY path")

    stats = build_index(index, rebuild=True, paths=env["paths"][1:])  # even with no --archive

    assert _citations(index, "zebra") == before
    assert {p for _, p in keys} == {p for (p,) in _rows(index, "SELECT path FROM sessions")}
    assert _rows(index, "SELECT count(*) FROM sessions WHERE archived_at IS NOT NULL") == [(1,)]
    assert not list(index.parent.glob("*.carry"))
    assert stats.indexed == 1
    # the carried turns stay full-text searchable
    with closing(session_index.open_reader(index)) as conn:
        assert conn.execute(
            "SELECT count(*) FROM turns_fts WHERE turns_fts MATCH 'zebra'"
        ).fetchone() == (1,)


def test_version_bump_carries_archived_rows(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    before = _citations(index, "zebra")

    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    build_index(index, paths=env["paths"][1:])

    assert _citations(index, "zebra") == before


def test_interrupted_rebuild_restores_parked_index(env: dict) -> None:
    """A run that stopped after parking the index and before rebuilding loses nothing."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    carry = index.with_name(index.name + archived_rows.CARRY_SUFFIX)
    assert archived_rows.park(index, carry)
    assert not index.exists()

    build_index(index, rebuild=True, paths=env["paths"][1:])

    assert _citations(index, "zebra")
    assert not carry.exists()


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("upgraded", [False, True])
@pytest.mark.parametrize("copied", [False, True])
def test_index_deleted_during_a_rebuild_keeps_the_archived_rows(
    env: dict, monkeypatch: pytest.MonkeyPatch, copied: bool, upgraded: bool, rebuild: bool
) -> None:
    """The unfinished build, or the old index kept beside it, then holds the only copy."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    stage = index.with_name(index.name + session_index.STAGE_SUFFIX)
    carry = stage.with_name(stage.name + archived_rows.CARRY_SUFFIX)

    def crash(done: int, total: int) -> None:
        raise KeyboardInterrupt

    if copied:
        with pytest.raises(KeyboardInterrupt):
            build_index(index, rebuild=True, paths=env["paths"][1:], progress=crash)
        assert stage.exists() and not carry.exists()
    else:
        assert archived_rows.park(index, carry, keep=True)
        stage.touch()
    index.unlink()
    if upgraded:
        monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)

    build_index(index, rebuild=rebuild, paths=env["paths"][1:])

    assert _citations(index, "zebra")
    assert _citations(index, "gnu")
    assert not stage.exists() and not carry.exists()


def test_session_archived_after_an_interrupted_rebuild_is_kept(env: dict) -> None:
    """``prune`` marks sessions in the live index, which the unfinished build lacks."""
    index = env["index"]
    build_index(index, paths=env["paths"])

    def crash(done: int, total: int) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        build_index(index, rebuild=True, paths=env["paths"], progress=crash)
    stage = index.with_name(index.name + session_index.STAGE_SUFFIX)
    assert stage.exists()
    with closing(sqlite3.connect(index)) as conn:
        conn.execute(
            "UPDATE sessions SET archived_at = '2026-03-02' WHERE path = ?", (str(env["paths"][0]),)
        )
        conn.commit()
    env["paths"][0].unlink()

    build_index(index, paths=env["paths"][1:])

    assert _citations(index, "zebra")
    assert not stage.exists()


def test_kept_copy_of_the_index_is_private(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError("no hard links here")

    monkeypatch.setattr(os, "link", refuse)
    carry = index.with_name(index.name + archived_rows.CARRY_SUFFIX)
    old_umask = os.umask(0o022)
    try:
        assert archived_rows.park(index, carry, keep=True)
    finally:
        os.umask(old_umask)
    assert carry.stat().st_mode & 0o777 == 0o600
    assert _citations(carry, "zebra")


def test_reappearing_transcript_wins_over_the_archived_row(env: dict) -> None:
    index = env["index"]
    original = env["paths"][0].read_bytes()
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    env["paths"][0].write_bytes(original)
    stats = build_index(index, paths=env["paths"], archives=[env["bundles"]])

    assert stats.indexed == 1
    assert _rows(index, "SELECT count(*) FROM sessions WHERE archived_at IS NOT NULL") == [(0,)]


@pytest.mark.parametrize("same_text", [True, False])
def test_restored_copy_that_is_deleted_again_stays_searchable(env: dict, same_text: bool) -> None:
    """The copy has its own inode and mtime, so no sealed member matches it exactly."""
    index, victim = env["index"], env["paths"][0]
    original = victim.read_text()
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    victim.unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    restored = original if same_text else original.replace("zebra", "okapi")
    assert len(restored.encode()) == len(original.encode())
    victim.write_text(restored)
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    assert bool(_citations(index, "zebra")) is same_text
    assert bool(_citations(index, "okapi")) is not same_text

    victim.unlink()
    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.archived, stats.removed) == (1, 0)
    assert _citations(index, "zebra")  # what the bundle holds, also after an edit
    assert not _citations(index, "okapi")
    build_index(index, paths=env["paths"][1:])  # the mark holds without --archive
    assert _citations(index, "zebra")


def test_restored_copy_of_another_size_is_dropped(env: dict) -> None:
    """A restored copy that was then resumed matches no sealed member: no member has its size."""
    index, victim = env["index"], env["paths"][0]
    original = victim.read_text()
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    victim.unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    victim.write_text(original + original.splitlines()[-1] + "\n")  # a resumed turn
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    assert _citations(index, "zebra")

    victim.unlink()
    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.archived, stats.removed) == (0, 1)
    assert not _citations(index, "zebra")
    build_index(index, paths=env["paths"][1:])  # and nothing comes back without --archive
    assert not _citations(index, "zebra")


@pytest.mark.parametrize("copy", ["restored", "unrelated", "bundle_damaged"])
def test_restored_agy_pair_that_is_deleted_again(tmp_path: Path, copy: str) -> None:
    """Its row has the size of both files, which no single sealed member has."""
    logs = tmp_path / "brain" / "abc" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    line = {
        "step_index": 0,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-03-01T10:00:00Z",
        "content": "zebra plan",
    }
    text = json.dumps(line) + "\n"
    pair = [logs / "transcript.jsonl", logs / "transcript_full.jsonl"]
    old = time.time() - 30 * DAY
    for path in pair:
        path.write_text(text)
        os.utime(path, (old, old))
    bundles, index = tmp_path / "bundles", tmp_path / "sessions.db"
    assert archive.seal(pair[:1], bundles, older_than_days=7).sealed == 2
    if copy == "unrelated":
        text = text.replace("zebra", "llama").replace("2026-03-01", "2026-06-01")
    for path in pair:
        path.unlink()
        path.write_text(text)
    build_index(index, paths=pair[:1])
    for path in pair:
        path.unlink()
    (bundle,) = bundles.glob(f"*{archive.BUNDLE_SUFFIX}")
    good = bundle.read_bytes()
    if copy == "bundle_damaged":
        bundle.unlink()
        bundle.write_bytes(b"not an xz stream")
        stats = build_index(index, paths=[], archives=[bundles])
        assert (stats.unverified, stats.removed) == (1, 0)
        assert _citations(index, "zebra")
        bundle.write_bytes(good)

    stats = build_index(index, paths=[], archives=[bundles])

    kept = copy != "unrelated"
    assert (stats.archived, stats.removed) == (int(kept), int(not kept))
    assert bool(_citations(index, "zebra")) is kept
    assert not _citations(index, "llama")
    build_index(index, paths=[])
    assert bool(_citations(index, "zebra")) is kept


@pytest.mark.parametrize("edited", ["compact", "companion"])
@pytest.mark.parametrize("damaged", ["none", "bundle", "companion"])
def test_restored_edited_agy_pair_uses_sealed_text(
    tmp_path: Path, edited: str, damaged: str
) -> None:
    """The real index caller must re-read both members, not retain equal-size edits."""
    logs = tmp_path / "brain" / "abc" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    compact = logs / "transcript.jsonl"
    companion = logs / "transcript_full.jsonl"
    row = {
        "step_index": 0,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-03-01T10:00:00Z",
        "content": "zebra plan",
    }
    full = json.dumps(row) + "\n"
    if edited == "companion":
        row.update(content="zebra...", truncated_fields=["content"])
    short = json.dumps(row) + "\n"
    old = time.time() - 30 * DAY
    for path, text in ((compact, short), (companion, full)):
        path.write_text(text)
        os.utime(path, (old, old))
    bundles, index = tmp_path / "bundles", tmp_path / "sessions.db"
    assert archive.seal([compact], bundles, older_than_days=7).sealed == 2
    for path, text in ((compact, short), (companion, full)):
        path.unlink()
        path.write_text(
            text.replace("zebra", "okapi")
            if (
                (edited == "compact" and path == compact)
                or (edited == "companion" and path == companion)
            )
            else text
        )
    build_index(index, paths=[compact])
    assert _citations(index, "okapi")
    fingerprint = _rows(index, "SELECT size, mtime_ns, file_id FROM files")
    compact.unlink()
    companion.unlink()
    (bundle,) = bundles.glob(f"*{archive.BUNDLE_SUFFIX}")
    good = bundle.read_bytes()
    if damaged != "none":
        bundle.unlink()
        if damaged == "companion":
            # The compact member still verifies, but the full companion does not.
            with tarfile.open(fileobj=io.BytesIO(good), mode="r:xz") as src:
                with tarfile.open(bundle, mode="w:xz") as dst:
                    for member in src:
                        stream = src.extractfile(member)
                        assert stream is not None
                        data = stream.read()
                        if member.name.endswith("transcript_full.jsonl"):
                            data = data.replace(b"zebra", b"llama")
                        dst.addfile(member, io.BytesIO(data))
        else:
            bundle.write_bytes(b"not an xz stream")
        stats = build_index(index, paths=[], archives=[bundles])
        assert (stats.unverified, stats.removed) == (1, 0)
        assert _citations(index, "okapi")
        assert _rows(index, "SELECT size, mtime_ns, file_id FROM files") == fingerprint
        build_index(index, paths=[], archives=[bundles], rebuild=True)
        assert _citations(index, "okapi")
        assert _rows(index, "SELECT size, mtime_ns, file_id FROM files") == fingerprint
        bundle.write_bytes(good)
    stats = build_index(index, paths=[], archives=[bundles])
    assert (stats.archived, stats.removed) == (1, 0)
    assert _citations(index, "zebra")
    assert not _citations(index, "okapi")
    build_index(index, paths=[])
    assert _citations(index, "zebra")
    assert not _citations(index, "okapi")


def test_restored_agy_pair_does_not_mix_sealings(tmp_path: Path) -> None:
    logs = tmp_path / "brain" / "abc" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    compact, full = logs / "transcript.jsonl", logs / "transcript_full.jsonl"
    row = {
        "step_index": 0,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-03-01T10:00:00Z",
        "content": "zebra plan",
    }
    bundles, index = tmp_path / "bundles", tmp_path / "sessions.db"
    for word, compact_days, full_days in (("zebra", 30, 30), ("okapi", 20, 40)):
        row["content"] = word + " plan"
        full.write_text(json.dumps(row) + "\n")
        compact.write_text(
            json.dumps(dict(row, content=word + "...", truncated_fields=["content"])) + "\n"
        )
        for path, days in ((compact, compact_days), (full, full_days)):
            old = time.time() - days * DAY
            os.utime(path, (old, old))
        assert archive.seal([compact], bundles, older_than_days=7).sealed == 2
    for path in (compact, full):
        data = path.read_bytes()
        path.unlink()
        path.write_bytes(data)
    build_index(index, paths=[compact])
    assert _citations(index, "okapi")
    compact.unlink()
    full.unlink()
    stats = build_index(index, paths=[], archives=[bundles])
    assert (stats.archived, stats.removed) == (1, 0)
    assert _citations(index, "okapi")
    assert not _citations(index, "zebra")


def test_unrelated_transcript_of_the_same_size_does_not_pass_for_the_sealed_one(env: dict) -> None:
    """gptme reuses a path; the size alone must not mix two sessions into one row."""
    index, victim = env["index"], env["paths"][0]
    build_index(index, paths=env["paths"])
    original = victim.read_text()
    victim.unlink()
    build_index(index, paths=env["paths"][1:])  # not archived: the row is gone
    victim.write_text(original.replace("zebra", "llama").replace("2026-03-01", "2026-06-01"))
    assert victim.stat().st_size == len(original.encode())
    build_index(index, paths=env["paths"])
    victim.unlink()

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.archived, stats.removed) == (0, 1)
    assert not _citations(index, "llama") and not _citations(index, "zebra")


@pytest.mark.parametrize("damage", ["none", "matching", "unrelated", "both"])
def test_restored_copy_checks_older_sealed_identities(env: dict, damage: str) -> None:
    """The newest member at a reused path need not hold the restored session."""
    index, victim, bundles = env["index"], env["paths"][0], env["bundles"]
    original = victim.read_text()
    (older,) = bundles.glob(f"*{archive.BUNDLE_SUFFIX}")
    victim.unlink()
    victim.write_text(original.replace("zebra", "llama").replace("2026-03-01", "2026-06-01"))
    old = time.time() - 20 * DAY
    os.utime(victim, (old, old))
    assert archive.seal([victim], bundles, older_than_days=7).sealed == 1
    (newer,) = set(bundles.glob(f"*{archive.BUNDLE_SUFFIX}")) - {older}
    victim.unlink()
    victim.write_text(original)
    build_index(index, paths=env["paths"])
    fingerprint = _rows(index, "SELECT size, mtime_ns, file_id FROM files ORDER BY path")
    victim.unlink()
    good = {bundle: bundle.read_bytes() for bundle in (older, newer)}
    for bundle, label in ((older, "matching"), (newer, "unrelated")):
        if damage in (label, "both"):
            bundle.unlink()
            bundle.write_bytes(b"not an xz stream")

    stats = build_index(index, paths=env["paths"][1:], archives=[bundles])

    unknown = damage in ("matching", "both")
    assert (stats.archived, stats.unverified, stats.removed) == (
        (0, 1, 0) if unknown else (1, 0, 0)
    )
    assert _citations(index, "zebra") and not _citations(index, "llama")
    if unknown:
        assert (
            _rows(index, "SELECT size, mtime_ns, file_id FROM files ORDER BY path") == fingerprint
        )
    for bundle, data in good.items():
        bundle.chmod(0o644)
        bundle.write_bytes(data)
    stats = build_index(index, paths=env["paths"][1:], archives=[bundles])
    assert (stats.archived, stats.unverified, stats.removed) == (int(unknown), 0, 0)
    assert _citations(index, "zebra") and not _citations(index, "llama")


@pytest.mark.parametrize("related", [True, False])
@pytest.mark.parametrize("damage", ["missing", "garbage", "truncated", "parse"])
def test_restored_copy_identity_is_retried_after_bundle_recovery(
    env: dict, related: bool, damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    index, victim = env["index"], env["paths"][0]
    original = victim.read_text()
    victim.unlink()
    copy = (
        original
        if related
        else original.replace("zebra", "llama").replace("2026-03-01", "2026-06-01")
    )
    victim.write_text(copy)
    build_index(index, paths=env["paths"])
    fingerprint = _rows(index, "SELECT size, mtime_ns, file_id FROM files ORDER BY path")
    victim.unlink()
    (bundle,) = env["bundles"].glob(f"*{archive.BUNDLE_SUFFIX}")
    good = bundle.read_bytes()
    bundle.unlink()
    if damage == "parse":
        bundle.write_bytes(good)

        def fail_parse(*args: object, **kwargs: object) -> None:
            raise ValueError("unreadable transcript")

        monkeypatch.setattr(archived_rows, "read_transcript", fail_parse)
    elif damage != "missing":
        bundle.write_bytes(b"not an xz stream" if damage == "garbage" else good[: len(good) // 2])

    for rebuild in (False, True):
        stats = build_index(
            index, paths=env["paths"][1:], archives=[env["bundles"]], rebuild=rebuild
        )
        assert (stats.unverified, stats.removed) == (1, 0)
        assert _citations(index, "zebra" if related else "llama")
        assert (
            _rows(index, "SELECT size, mtime_ns, file_id FROM files ORDER BY path") == fingerprint
        )
    build_index(index, paths=env["paths"][1:])  # no bundle still keeps the only readable rows
    assert _citations(index, "zebra" if related else "llama")

    monkeypatch.undo()
    bundle.write_bytes(good)
    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    assert (stats.archived, stats.removed) == ((1, 0) if related else (0, 1))
    assert bool(_citations(index, "zebra")) is related
    assert not _citations(index, "llama")


def test_unread_bundle_is_not_forgotten_when_another_directory_is_named(
    env: dict, tmp_path: Path
) -> None:
    """Only the bundle that could not be read can say whose session the rows are;
    an unrelated chat of the same size in another directory can't."""
    index, victim, bundles = env["index"], env["paths"][0], env["bundles"]
    original = victim.read_text()
    victim.unlink()
    victim.write_text(original.replace("zebra", "llama").replace("2026-03-01", "2026-06-01"))
    old = time.time() - 20 * DAY
    os.utime(victim, (old, old))
    other = tmp_path / "other-bundles"
    assert archive.seal([victim], other, older_than_days=7).sealed == 1
    victim.unlink()
    victim.write_text(original)
    build_index(index, paths=env["paths"])
    victim.unlink()
    (bundle,) = bundles.glob(f"*{archive.BUNDLE_SUFFIX}")
    good = bundle.read_bytes()
    bundle.unlink()

    for archives in ([bundles], [other], [bundles, other], [other]):
        stats = build_index(index, paths=env["paths"][1:], archives=archives)
        assert (stats.archived, stats.unverified, stats.removed) == (0, 1, 0)
        assert _citations(index, "zebra") and not _citations(index, "llama")

    bundle.write_bytes(good)
    stats = build_index(index, paths=env["paths"][1:], archives=[bundles])
    assert (stats.archived, stats.unverified, stats.removed) == (1, 0, 0)
    assert _citations(index, "zebra") and not _citations(index, "llama")


def test_restored_copy_stays_while_the_bundle_cannot_be_read(env: dict) -> None:
    index, victim = env["index"], env["paths"][0]
    original = victim.read_bytes()
    (bundle,) = env["bundles"].glob(f"*{archive.BUNDLE_SUFFIX}")
    good = bundle.read_bytes()
    victim.unlink()
    victim.write_bytes(original)
    build_index(index, paths=env["paths"])
    victim.unlink()
    bundle.unlink()  # sealed read-only
    bundle.write_bytes(b"not an xz stream")

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    assert (stats.unverified, stats.removed) == (1, 0)
    assert _citations(index, "zebra")

    bundle.write_bytes(good)
    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    assert (stats.archived, stats.removed) == (1, 0)
    assert _citations(index, "zebra")


def test_unrelated_transcript_at_an_archived_path_does_not_take_its_rows(env: dict) -> None:
    """gptme names conversations by date and title: a new one can reuse the path."""
    index, victim = env["index"], env["paths"][0]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    victim.unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    victim.write_text(
        "".join(
            json.dumps({"role": role, "content": text, "timestamp": ts}) + "\n"
            for role, text, ts in [
                ("user", "find the llama", "2026-06-01T10:00:00+00:00"),
                ("assistant", "done", "2026-06-01T10:01:00+00:00"),
            ]
        )
    )
    stats = build_index(index, paths=env["paths"], archives=[env["bundles"]])

    assert (stats.failed, stats.indexed) == (1, 0)
    assert _citations(index, "zebra")
    assert not _citations(index, "llama")
    assert _rows(index, "SELECT count(*) FROM sessions WHERE archived_at IS NOT NULL") == [(1,)]

    victim.unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    assert _citations(index, "zebra")


def test_transcript_moved_back_is_no_longer_archived(env: dict, tmp_path: Path) -> None:
    """Same inode, size and mtime: unchanged for the index, but live again."""
    index, victim = env["index"], env["paths"][0]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    victim.rename(tmp_path / "aside")
    assert build_index(index, paths=env["paths"][1:], archives=[env["bundles"]]).archived == 1

    (tmp_path / "aside").rename(victim)
    assert build_index(index, paths=env["paths"], archives=[env["bundles"]]).unchanged == 2

    assert _rows(index, "SELECT count(*) FROM sessions WHERE archived_at IS NOT NULL") == [(0,)]


def test_reparse_keeps_the_claude_code_project(tmp_path: Path) -> None:
    """The cwd is read from the file; without it only a lossy guess is left."""
    path = tmp_path / "-tmp-my-project" / "0b7c1c52-0000-4000-8000-000000000001.jsonl"
    path.parent.mkdir()
    row = {
        "type": "user",
        "cwd": "/tmp/my-project",
        "sessionId": path.stem,
        "timestamp": "2026-03-01T10:00:00Z",
        "message": {"role": "user", "content": "find the zebra"},
    }
    path.write_text(json.dumps(row) + "\n")
    old = time.time() - 30 * DAY
    os.utime(path, (old, old))
    index, bundles = tmp_path / "index.db", tmp_path / "bundles"
    archive.seal([path], bundles, older_than_days=7)
    build_index(index, paths=[path])
    assert _rows(index, "SELECT project FROM sessions") == [("/tmp/my-project",)]
    path.unlink()

    stats = build_index(index, rebuild=True, paths=[], archives=[bundles])

    assert (stats.archived, stats.reparsed) == (1, 1)
    assert _rows(index, "SELECT project FROM sessions") == [("/tmp/my-project",)]


def test_cli_index_archive_option(
    env: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the --root gptme logs: every other harness default would scan the host.
    monkeypatch.setattr(session_index, "_DISCOVERERS", {})
    runner = CliRunner()
    run_env = {
        "GPTME_SESSIONS_INDEX": str(env["index"]),
        "GPTME_SESSIONS_DIR": str(tmp_path / "ledger"),
    }
    args = ["index", "--archive", str(env["bundles"]), "--root", f"gptme={env['logs']}", "--json"]
    result = runner.invoke(cli, args, env=run_env)
    assert result.exit_code == 0, result.output
    env["paths"][0].unlink()
    result = runner.invoke(cli, args, env=run_env)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output.splitlines()[-1])["archived"] == 1


def test_version_bump_with_archives_reparses_from_the_bundle(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    before = _rows(index, "SELECT path, session_name, project FROM sessions ORDER BY path")

    real = session_index.render_turn
    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + real(msg))
    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.reparsed, stats.archived, stats.removed) == (1, 0, 0)
    assert _citations(index, "v2 find the zebra")  # re-rendered by the current parser
    assert _rows(index, "SELECT path, session_name, project FROM sessions ORDER BY path") == before
    assert _rows(index, "SELECT count(*) FROM sessions WHERE archived_at IS NOT NULL") == [(1,)]
    with closing(session_index.open_reader(index)) as conn:
        assert conn.execute(
            "SELECT count(*) FROM turns_fts WHERE turns_fts MATCH 'zebra'"
        ).fetchone() == (1,)


def test_version_bump_without_archives_reparses_on_the_next_archive_run(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cron ``index`` bump carries the rows; the later ``--archive`` run re-reads them."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    real = session_index.render_turn
    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + real(msg))
    # The version bump lands on a plain index run, with no bundle to re-read from.
    assert build_index(index, paths=env["paths"][1:]).reparsed == 0
    assert not _citations(index, "v2 find the zebra")

    # The next --archive run sees the current version, so no carry is left to
    # trigger a re-read: the pending mark has to.
    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert stats.reparsed == 1
    assert _citations(index, "v2 find the zebra")
    assert _rows(index, "SELECT count(*) FROM sessions WHERE archived_at IS NOT NULL") == [(1,)]


@pytest.mark.parametrize("archives_first", [True, False])
def test_version_bump_reparses_a_session_whose_path_holds_another_one(
    env: dict, monkeypatch: pytest.MonkeyPatch, archives_first: bool
) -> None:
    """The new file is refused at that path, so only the bundle can refresh the rows."""
    index, victim, paths = env["index"], env["paths"][0], env["paths"]
    build_index(index, paths=paths, archives=[env["bundles"]])
    victim.unlink()
    build_index(index, paths=paths[1:], archives=[env["bundles"]])
    row = {"role": "user", "content": "find the okapi", "timestamp": "2026-04-01T10:00:00+00:00"}
    victim.write_text(json.dumps(row) + "\n")

    real = session_index.render_turn
    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + real(msg))
    if not archives_first:  # the bump lands on a plain run; a later one has the bundle
        assert build_index(index, paths=paths).reparsed == 0
        assert _citations(index, "zebra") and not _citations(index, "v2 find the zebra")
    stats = build_index(index, paths=paths, archives=[env["bundles"]])

    assert stats.reparsed == 1
    assert _citations(index, "v2 find the zebra")
    assert not _citations(index, "okapi")
    assert _rows(index, "SELECT count(*) FROM sessions WHERE archived_at IS NOT NULL") == [(1,)]
    assert build_index(index, paths=paths, archives=[env["bundles"]]).reparsed == 0


def test_pending_reparse_survives_a_damaged_bundle(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bundle unreadable on the retry run keeps the pending mark for the next one."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    good = {
        bundle: bundle.read_bytes() for bundle in env["bundles"].glob(f"*{archive.BUNDLE_SUFFIX}")
    }
    real = session_index.render_turn
    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + real(msg))
    # Version bump on a plain index run: rows carried, no bundle to re-read from.
    assert build_index(index, paths=env["paths"][1:]).reparsed == 0
    for bundle, data in good.items():
        bundle.chmod(0o644)
        bundle.write_bytes(b"damaged")

    # The retry run cannot read the bundle: nothing re-read, mark kept.
    assert build_index(index, paths=env["paths"][1:], archives=[env["bundles"]]).reparsed == 0
    for bundle, data in good.items():
        bundle.write_bytes(data)

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert stats.reparsed == 1
    assert _citations(index, "v2 find the zebra")


def test_a_damaged_bundle_does_not_make_every_run_reread_the_good_ones(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    index, logs = env["index"], env["logs"]
    more = _gptme(logs, "gamma", "find the yak")
    archive.seal([more], env["bundles"], older_than_days=7)
    build_index(index, paths=[*env["paths"], more], archives=[env["bundles"]])
    for path in (*env["paths"], more):
        path.unlink()
    build_index(index, paths=[], archives=[env["bundles"]])
    (bad,) = {m.bundle for m in session_index.load_sealed([env["bundles"]])[str(more.resolve())]}
    good = bad.read_bytes()
    bad.chmod(0o644)
    bad.write_bytes(b"damaged")
    real = session_index.render_turn
    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + real(msg))

    runs = [build_index(index, paths=[], archives=[env["bundles"]]).reparsed for _ in range(3)]
    assert runs == [2, 0, 0]
    build_index(index, paths=[])  # a run without bundles keeps the short list
    bad.write_bytes(good)
    assert build_index(index, paths=[], archives=[env["bundles"]]).reparsed == 1
    assert _citations(index, "v2 find the yak")


def test_carrying_sessions_does_not_hold_all_their_text_in_memory(tmp_path: Path) -> None:
    """Archived sessions add up to many GB of text; the copy must not collect it first."""
    logs, carry, new = tmp_path / "logs", tmp_path / "old.db", tmp_path / "index.db"
    paths = [_gptme(logs, f"s{i}", f"zebra{i} " * 120_000) for i in range(20)]
    build_index(carry, paths=paths)
    build_index(new, paths=[])
    for path in paths:
        path.unlink()
    script = """
import sqlite3, sys
from pathlib import Path
from gptme_sessions import archived_rows
conn = sqlite3.connect(sys.argv[1])
conn.execute("PRAGMA temp_store=MEMORY")  # as the index writer sets it
# Read back: a SQLite without this pragma ignores it, and the test would prove nothing.
assert conn.execute("PRAGMA hard_heap_limit=12000000").fetchone() == (12000000,)
print(archived_rows.carry_over(conn, Path(sys.argv[2])))
"""
    # The heap limit is per process and cannot be raised again.
    run = subprocess.run(
        [sys.executable, "-c", script, str(new), str(carry)], capture_output=True, text=True
    )
    assert (run.returncode, run.stdout) == (0, "20\n"), run.stderr
    assert _rows(new, "SELECT count(*) FROM turns_fts WHERE turns_fts MATCH 'zebra7'") == [(1,)]


@pytest.mark.parametrize("killed_after", [0, 1])
def test_a_killed_reread_is_continued_by_the_next_run(
    env: dict, monkeypatch: pytest.MonkeyPatch, killed_after: int
) -> None:
    """Only the pending mark in the unfinished build can say what is left."""
    index = env["index"]
    more = _gptme(env["logs"], "gamma", "find the yak")
    archive.seal([more], env["bundles"], older_than_days=7)
    build_index(index, paths=[*env["paths"], more], archives=[env["bundles"]])
    for path in (*env["paths"], more):
        path.unlink()
    build_index(index, paths=[], archives=[env["bundles"]])
    render, read_bundle = session_index.render_turn, archived_rows.iter_verified
    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + render(msg))
    opened: list[Path] = []

    def killed(bundle: Path, expected: dict[str, str]):
        if len(opened) == killed_after:
            raise KeyboardInterrupt
        opened.append(bundle)
        return read_bundle(bundle, expected)

    with monkeypatch.context() as patch:
        patch.setattr(archived_rows, "iter_verified", killed)
        with pytest.raises(KeyboardInterrupt):
            build_index(index, paths=[], archives=[env["bundles"]])
    stage = index.with_name(index.name + session_index.STAGE_SUFFIX)
    first = len(_citations(stage, "v2 find"))
    assert bool(first) == bool(killed_after)  # a finished bundle is kept

    stats = build_index(index, paths=[], archives=[env["bundles"]])

    assert (stats.reparsed, stats.removed) == (3 - first, 0)
    assert len(_citations(index, "v2 find")) == 3
    assert build_index(index, paths=[], archives=[env["bundles"]]).reparsed == 0


def test_version_bump_keeps_carried_rows_when_the_bundle_is_damaged(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    before = _citations(index, "zebra")
    for bundle in env["bundles"].glob(f"*{archive.BUNDLE_SUFFIX}"):
        bundle.chmod(0o644)
        bundle.write_bytes(b"damaged")

    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert stats.reparsed == 0
    assert _citations(index, "zebra") == before


def test_manifests_are_read_under_the_writer_lock(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``prune --receipt --apply`` retires a bundle under the writer lock, so the
    manifest snapshot must be taken under it too, or an index run can act on a
    bundle that has just been removed."""
    index = env["index"]
    real = session_index.load_sealed
    seen: list[bool] = []

    def probe(archives):  # type: ignore[no-untyped-def]
        # A second writer is refused only while the lock is held.
        try:
            with session_index._writer_lock(index.resolve()):
                seen.append(False)
        except SessionIndexError:
            seen.append(True)
        return real(archives)

    monkeypatch.setattr(session_index, "load_sealed", probe)
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    assert seen == [True]


def test_a_reparse_the_parser_fails_on_keeps_the_rows_and_is_retried(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    real = session_index.render_turn

    def broken(msg):
        raise ValueError("parser regression")

    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", broken)
    assert build_index(index, paths=[], archives=[env["bundles"]]).reparsed == 0
    archived = "SELECT f.error FROM files f JOIN sessions s USING (path) WHERE s.archived_at > ''"
    assert _rows(index, archived) == [(None,)]
    assert _citations(index, "find the zebra")

    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + real(msg))
    assert build_index(index, paths=[], archives=[env["bundles"]]).reparsed == 1
    assert _citations(index, "v2 find the zebra")


def test_pending_reparse_waits_for_the_directory_that_holds_the_bundle(
    env: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index, logs = env["index"], env["logs"]
    more, other = _gptme(logs, "gamma", "find the yak"), tmp_path / "other"
    archive.seal([more], other, older_than_days=7)
    build_index(index, paths=[*env["paths"], more])
    for path in (*env["paths"], more):
        path.unlink()
    build_index(index, paths=[], archives=[env["bundles"], other])
    real = session_index.render_turn
    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + real(msg))

    build_index(index, paths=[])  # the version bump, with no bundle at hand
    runs = [
        build_index(index, paths=[], archives=[d]).reparsed for d in (env["bundles"], other, other)
    ]

    assert runs == [2, 1, 0]
    assert _citations(index, "v2 find the yak")


@pytest.mark.parametrize("sealed", [True, False])
def test_upgrade_from_an_index_without_archived_at(env: dict, sealed: bool) -> None:
    """Sealed and deleted before the first run of the version that knows about bundles."""
    index = env["index"]
    build_index(index, paths=env["paths"])
    before = _citations(index, "zebra")
    with closing(sqlite3.connect(index)) as conn, conn:
        conn.execute("ALTER TABLE sessions RENAME COLUMN archived_at TO not_there_yet")
        conn.execute("UPDATE meta SET value = '11' WHERE key = 'version'")
    env["paths"][0].unlink()

    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]] if sealed else None)

    assert _citations(index, "zebra") == (before if sealed else [])
    assert _citations(index, "gnu")


def test_copying_archived_sessions_needs_no_second_copy_of_them_on_disk(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy is one transaction: in a WAL it was all archived text once more (13 GB once)."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    size = 8_000_000
    with closing(sqlite3.connect(index)) as conn:
        conn.execute(
            "UPDATE turn_rows SET text = hex(randomblob(?)) WHERE id = (SELECT min(id) FROM"
            " turn_rows JOIN sessions s ON s.key = session_key WHERE s.path = ?)",
            (size // 2, str(env["paths"][0])),
        )
        conn.commit()
    carry_over = archived_rows.carry_over
    beside = [index.with_name(index.name + s) for s in (".new-wal", ".new-journal")]
    peak: list[int] = []

    def measured(conn: sqlite3.Connection, carry: Path) -> int:
        def look() -> int:
            peak.append(sum(p.stat().st_size for p in beside if p.exists()))
            return 0

        conn.execute("PRAGMA cache_size=10")  # write during the transaction, not at its end
        conn.set_progress_handler(look, 10)
        carried = carry_over(conn, carry)
        conn.set_progress_handler(None, 0)
        look()
        return carried

    monkeypatch.setattr(archived_rows, "carry_over", measured)
    build_index(index, rebuild=True, paths=env["paths"][1:], archives=[env["bundles"]])

    assert len(peak) > 1
    assert max(peak) < size / 10
    assert _citations(index, "zebra")


def test_interrupted_rebuild_is_not_continued_after_a_sealed_transcript_is_deleted(
    env: dict,
) -> None:
    """The stage never saw the session, and the unchanged old index must not be replaced by it."""
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])

    def crash(done: int, total: int) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        build_index(
            index, rebuild=True, paths=env["paths"], archives=[env["bundles"]], progress=crash
        )
    assert index.with_name(index.name + session_index.STAGE_SUFFIX).exists()
    env["paths"][0].unlink()

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.archived, stats.removed) == (1, 0)
    assert _citations(index, "zebra")


def test_rebuild_with_archives_survives_an_unsealed_deletion_and_two_interruptions(
    env: dict,
) -> None:
    """No bundle holds the deleted session, so each run drops it; that must not restart the build."""
    index = env["index"]
    unsealed = _gptme(env["logs"], "gamma", "find the yak")
    paths, sealed = env["paths"], [env["bundles"]]
    build_index(index, paths=[*paths, unsealed], archives=sealed)

    def crash(done: int, total: int) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        build_index(index, rebuild=True, paths=paths, archives=sealed, progress=crash)
    stage = index.with_name(index.name + session_index.STAGE_SUFFIX)
    inode = stage.stat().st_ino
    unsealed.unlink()
    with pytest.raises(KeyboardInterrupt):
        build_index(index, paths=paths, archives=sealed, progress=crash)
    build_index(index, paths=paths, archives=sealed)

    assert index.stat().st_ino == inode
    assert _citations(index, "zebra") and not _citations(index, "yak")


def test_unmounted_archive_does_not_throw_away_an_interrupted_rebuild(
    env: dict, tmp_path: Path
) -> None:
    """The run is refused anyway, so the hours of staged work must survive it."""
    index = env["index"]
    build_index(index, paths=env["paths"])

    def crash(done: int, total: int) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        build_index(index, rebuild=True, paths=env["paths"], progress=crash)
    stage = index.with_name(index.name + session_index.STAGE_SUFFIX)
    inode = stage.stat().st_ino
    env["paths"][0].unlink()
    mount_point = tmp_path / "usb"
    mount_point.mkdir()

    with pytest.raises(SessionIndexError, match="drive mounted"):
        build_index(index, paths=env["paths"][1:], archives=[mount_point])

    assert stage.exists() and stage.stat().st_ino == inode
    assert _citations(index, "gnu")


def test_failed_copy_of_the_index_leaves_no_carry(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    carry = index.with_name(index.name + archived_rows.CARRY_SUFFIX)

    def refuse(src: Path, dst: Path) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(archived_rows.os, "link", refuse)
    monkeypatch.setattr(archived_rows.shutil, "copyfile", refuse)
    with pytest.raises(SessionIndexError, match="room for three indexes"):
        archived_rows.park(index, carry, keep=True)
    assert not carry.exists()


def test_upgrade_stopped_before_the_bundles_are_read_still_reads_them(
    env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A version that changed a table, so this is a rebuild.
    monkeypatch.setitem(index_upgrade.UPGRADES, session_index.INDEX_VERSION, None)
    index = env["index"]
    build_index(index, paths=env["paths"], archives=[env["bundles"]])
    env["paths"][0].unlink()
    build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    with closing(sqlite3.connect(index)) as conn:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'version'", (session_index.INDEX_VERSION - 1,)
        )
        conn.commit()

    def killed(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(archived_rows, "archive_gone", killed)
        with pytest.raises(KeyboardInterrupt):
            build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])
    assert index.with_name(index.name + session_index.STAGE_SUFFIX).exists()

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert stats.reparsed == 1
    assert _citations(index, "zebra")
