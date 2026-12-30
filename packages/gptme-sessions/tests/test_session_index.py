"""Tests for the SQLite/FTS5 transcript index and its CLI."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from gptme_sessions import index_stage, index_upgrade, session_index
from gptme_sessions.cli import cli
from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore
from gptme_sessions.session_index import (
    IndexMissing,
    SessionIndexError,
    build_index,
    content_digest,
    default_index_path,
    open_reader,
    parse_citation,
    query_terms,
    read_turns,
    run_sql,
    search_index,
)


def _write(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _gptme(root: Path, name: str, messages: list[tuple[str, str]]) -> Path:
    return _write(
        root / name / "conversation.jsonl",
        [
            {"role": r, "content": c, "timestamp": f"2026-03-01T10:{i:02d}:00+00:00"}
            for i, (r, c) in enumerate(messages)
        ],
    )


def _cc(root: Path, name: str, prompt: str, command: str, output: str) -> Path:
    ts = "2026-03-02T10:00:00.000Z"
    return _write(
        root / f"{name}.jsonl",
        [
            {"type": "user", "timestamp": ts, "message": {"role": "user", "content": prompt}},
            {
                "type": "assistant",
                "timestamp": ts,
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Running it."},
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "Bash",
                            "input": {"command": command},
                        },
                    ],
                },
            },
            {
                "type": "user",
                "timestamp": ts,
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": output}],
                },
            },
        ],
    )


@pytest.fixture
def corpus(tmp_path: Path) -> list[Path]:
    root = tmp_path / "logs"
    return [
        _gptme(
            root,
            "2026-03-01-alpha",
            [
                ("user", "Please rename the merge queue to landing strip"),
                ("assistant", "Erik decided on copy-on-write snapshots, not full clones."),
                ("user", "thanks"),
            ],
        ),
        _gptme(root, "2026-03-01-beta", [("user", "Investigate the flaky websocket test")]),
        _cc(
            root,
            "cc-0001",
            "why is the typed prompt lost?",
            "ls -la\necho second",
            "permission denied",
        ),
    ]


def _digest() -> str:
    with closing(open_reader()) as conn:
        return content_digest(conn)


# -- building ----------------------------------------------------------------


def test_second_run_only_reads_changed_files(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = build_index(paths=corpus)
    assert (first.indexed, first.unchanged) == (3, 0)

    read: list[Path] = []
    real = session_index.read_transcript
    monkeypatch.setattr(session_index, "read_transcript", lambda p: (read.append(p), real(p))[1])
    second = build_index(paths=corpus)
    assert (second.indexed, second.unchanged, read) == (0, 3, [])

    with corpus[1].open("a") as f:
        f.write(json.dumps({"role": "assistant", "content": "It was a zeppelin race."}) + "\n")
    third = build_index(paths=corpus)
    assert (third.indexed, third.unchanged) == (1, 2)
    assert read == [corpus[1].resolve()]
    assert search_index("zeppelin").results[0].snippets[0].citation == "2026-03-01-beta:1"


def test_incremental_result_equals_rebuild(corpus: list[Path]) -> None:
    build_index(paths=corpus[:2])
    _gptme(corpus[0].parents[1], "2026-03-01-alpha", [("user", "entirely new content")])
    corpus[1].unlink()
    build_index(paths=[corpus[0], corpus[2]])
    incremental = _digest()
    ranked = [r.session_id for r in search_index("prompt content").results]

    build_index(paths=[corpus[0], corpus[2]], rebuild=True)
    assert _digest() == incremental
    assert [r.session_id for r in search_index("prompt content").results] == ranked
    # Nothing from the replaced or deleted sessions is still searchable.
    assert search_index("websocket").results == []
    assert search_index("landing").results == []


def test_fts_matches_the_stored_turns_after_updates(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    _gptme(corpus[0].parents[1], "2026-03-01-alpha", [("user", "replacement")])
    build_index(paths=corpus)
    with closing(sqlite3.connect(default_index_path())) as conn:
        # Raises "database disk image is malformed" when FTS and content disagree.
        conn.execute("INSERT INTO turns_fts(turns_fts, rank) VALUES ('integrity-check', 1)")


def test_unreadable_transcript_does_not_stop_the_build(corpus: list[Path], tmp_path: Path) -> None:
    bad = tmp_path / "bad.jsonl"
    bad.write_bytes(b'\xff\xfe{"role": "user"}\n')
    stats = build_index(paths=[bad, *corpus])
    assert stats.indexed == 3
    assert build_index(paths=[bad, *corpus]).indexed == 0


def test_transcript_that_becomes_readable_is_indexed(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """chmod and chown change neither size nor mtime, so the retry must not need them to."""
    real = session_index.read_transcript

    def _refused(path: Path, **kwargs: object) -> object:
        if path == corpus[0]:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, **kwargs)

    monkeypatch.setattr(session_index, "read_transcript", _refused)
    assert build_index(paths=corpus).failed == 1
    assert build_index(paths=corpus).failed == 1  # still reported, not "unchanged"

    monkeypatch.setattr(session_index, "read_transcript", real)
    stats = build_index(paths=corpus)
    assert (stats.indexed, stats.failed) == (1, 0)
    assert build_index(paths=corpus).unchanged == len(corpus)


def test_refs_extractor_failure_keeps_transcript_searchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _gptme(
        tmp_path / "logs",
        "2026-03-01-beta",
        [("user", "Investigate the flaky websocket test")],
    )
    assert build_index(paths=[path]).indexed == 1
    assert search_index("websocket").results

    def _boom(*_args: object, **_kwargs: object) -> list[object]:
        raise RuntimeError("boom")

    monkeypatch.setattr(session_index, "extract_transcript_refs", _boom)
    with path.open("a") as fh:
        fh.write(json.dumps({"role": "assistant", "content": "still valid"}) + "\n")

    stats = build_index(paths=[path])
    assert stats.indexed == 1
    assert stats.failed == 0
    assert search_index("websocket").results
    assert search_index("still valid").results
    with closing(sqlite3.connect(default_index_path())) as conn:
        row = conn.execute(
            "SELECT error, refs_error FROM files WHERE path = ?", (str(path),)
        ).fetchone()
    assert row == (None, "RuntimeError: boom")


def test_undiscovered_but_existing_session_is_kept(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    assert build_index(paths=corpus[:1]).removed == 0
    assert search_index("websocket").results


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("kind", ["text", "sqlite", "empty"])
def test_non_index_files_are_preserved(corpus: list[Path], rebuild: bool, kind: str) -> None:
    path = default_index_path()
    if kind == "sqlite":
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE precious (value TEXT)")
            conn.execute("INSERT INTO precious VALUES ('keep me')")
            conn.commit()
    else:
        path.write_bytes(b'[{"session_id": "precious"}]\n' if kind == "text" else b"")
    path.chmod(0o640)
    before = path.read_bytes()
    sidecar = path.with_name(path.name + "-wal")
    sidecar.write_bytes(b"not ours either")
    with pytest.raises(SessionIndexError, match="refusing to overwrite"):
        build_index(paths=corpus, rebuild=rebuild)
    assert path.read_bytes() == before
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert sidecar.read_bytes() == b"not ours either"


def test_corrupt_and_outdated_indexes_are_rebuilt(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(paths=corpus)
    path = default_index_path()
    path.write_bytes(b"not a database" * 500)
    with pytest.raises(IndexMissing):
        open_reader()
    with pytest.raises(SessionIndexError, match="refusing to overwrite"):
        build_index(paths=corpus)
    assert path.read_bytes() == b"not a database" * 500
    # An unrecognizable file requires an explicit move by the owner.
    path.rename(path.with_suffix(".corrupt"))
    assert build_index(paths=corpus).indexed == 3

    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    with pytest.raises(IndexMissing):
        open_reader()
    assert build_index(paths=corpus).indexed == 3


@pytest.fixture(autouse=True)
def _version_that_needs_a_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests go back one version for a rebuild; test_index_upgrade.py has upgrades in place."""
    monkeypatch.setitem(index_upgrade.UPGRADES, session_index.INDEX_VERSION, None)


def _downgrade(path: Path, version: int) -> None:
    """Make the index at *path* look like one built by an older release.

    Version 15 changed which messages are turns, not a table or a column.
    """
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'version'", (str(version),))
        conn.commit()


def test_older_index_keeps_answering_during_and_until_the_rebuild(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(paths=corpus)
    path = default_index_path()
    _downgrade(path, session_index.INDEX_VERSION - 1)
    before = _digest_older()

    with pytest.raises(IndexMissing, match=rf"built by version {session_index.INDEX_VERSION - 1}"):
        open_reader()
    assert session_index.stale_index_note() is not None
    # A library caller must ask for an older index: its turn numbers change at the rebuild.
    with pytest.raises(IndexMissing, match="built by version"):
        search_index("websocket")
    with pytest.raises(IndexMissing, match="built by version"):
        read_turns("2026-03-01-alpha")
    assert search_index("websocket", allow_older=True).results
    assert read_turns("2026-03-01-alpha", allow_older=True)[1] == 3
    for refused in (
        lambda: run_sql("SELECT count(*) FROM sessions"),
        lambda: session_index.describe(),
        lambda: session_index.refs_for("gptme/gptme#1"),
        lambda: session_index.refs_of("2026-03-01-alpha"),
    ):
        with pytest.raises(IndexMissing, match="built by version"):
            refused()
    assert run_sql("SELECT count(*) FROM sessions", allow_older=True)[1] == [(3,)]
    assert any(t["table"] == "sessions" for t in session_index.describe(allow_older=True))

    seen: list[object] = []

    def during(done: int, total: int) -> None:
        # The build is under way: the old index is still the one readers get.
        assert (path.parent / (path.name + ".new")).exists()
        assert run_sql("SELECT count(*) FROM sessions", allow_older=True)[1] == [(3,)]
        seen.append(search_index("websocket", allow_older=True).results)

    assert build_index(paths=corpus, progress=during).indexed == 3
    assert seen and all(seen)
    assert session_index.stale_index_note() is None
    assert not path.with_name(path.name + ".new").exists()
    assert _digest() == before
    with closing(open_reader()) as conn:
        assert session_index._stored_version(conn) == session_index.INDEX_VERSION


def test_interrupted_rebuild_is_continued_after_an_unsealed_transcript_is_deleted(
    corpus: list[Path],
) -> None:
    """Harnesses clean up old transcripts all the time; that must not restart a long rebuild."""
    build_index(paths=corpus)

    def stop(done: int, total: int) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        build_index(paths=corpus, rebuild=True, progress=stop)
    stage = default_index_path().with_name(default_index_path().name + session_index.STAGE_SUFFIX)
    inode = stage.stat().st_ino
    corpus[-1].unlink()

    build_index(paths=corpus[:-1])

    assert default_index_path().stat().st_ino == inode
    assert run_sql("SELECT count(*) FROM sessions")[1] == [(len(corpus) - 1,)]


def test_note_about_an_older_index_survives_a_swap_during_the_query(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(paths=corpus)
    _downgrade(default_index_path(), session_index.INDEX_VERSION - 1)
    real = session_index.read_turns

    def swapped(*args: Any, **kwargs: Any) -> Any:
        answer = real(*args, **kwargs)
        build_index(paths=corpus)
        return answer

    monkeypatch.setattr(session_index, "read_turns", swapped)
    result = CliRunner().invoke(cli, ["read", "2026-03-01-alpha"])

    assert result.exit_code == 0, result.output
    assert "the session index is from version" in result.stderr


@pytest.mark.parametrize("start", ["version bump", "interrupted rebuild"])
def test_a_narrow_run_does_not_swap_in_a_narrower_index(corpus: list[Path], start: str) -> None:
    build_index(paths=corpus)
    before = _digest()
    if start == "version bump":
        _downgrade(default_index_path(), session_index.INDEX_VERSION - 1)
    else:

        def stop(done: int, total: int) -> None:
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            build_index(paths=corpus, rebuild=True, progress=stop)

    assert build_index(paths=corpus[:1]).discovered == len(corpus)
    assert _digest() == before
    assert build_index(paths=corpus[:1], rebuild=True).discovered == 1  # asked for


def test_older_index_is_refused_for_calls_scoped_to_sources(corpus: list[Path]) -> None:
    """Their callers match ``seq`` against the current reader, and a version can renumber turns."""
    build_index(paths=corpus)
    sources = {p.resolve(): session_index.source_fingerprint(p.resolve()) for p in corpus}
    assert search_index("websocket", sources=sources).results
    _downgrade(default_index_path(), session_index.INDEX_VERSION - 1)

    with pytest.raises(IndexMissing):
        search_index("websocket", sources=sources)
    with pytest.raises(IndexMissing):
        read_turns("2026-03-01-alpha", sources=sources)
    with pytest.raises(IndexMissing):
        search_index("websocket", sources=sources, allow_older=True)
    assert search_index("websocket", allow_older=True).results


def _digest_older() -> str:
    with closing(open_reader(allow_older=True)) as conn:
        return content_digest(conn)


def test_index_too_old_to_read_is_refused_with_its_version(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(paths=corpus)
    path = default_index_path()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE meta SET value = '10' WHERE key = 'version'")
        conn.commit()
    with pytest.raises(IndexMissing, match="built by version 10"):
        open_reader(allow_older=True)
    with pytest.raises(IndexMissing, match="built by version 10"):
        run_sql("SELECT 1")
    path.write_bytes(b"not a database" * 500)
    with pytest.raises(IndexMissing, match="unreadable"):
        open_reader(allow_older=True)


def test_interrupted_rebuild_leaves_the_old_index_and_is_continued(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(paths=corpus)
    path = default_index_path()
    stage = path.with_name(path.name + ".new")
    _downgrade(path, session_index.INDEX_VERSION - 1)
    old_bytes = path.read_bytes()

    def crash(done: int, total: int) -> None:
        if done == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(index_stage, "COMMIT_EVERY", 1)
    with pytest.raises(KeyboardInterrupt):
        build_index(paths=corpus, progress=crash)
    assert stage.exists()
    assert path.read_bytes() == old_bytes
    assert run_sql("SELECT count(*) FROM sessions", allow_older=True)[1] == [(3,)]

    # Only what the first run had not committed is read again.
    assert 0 < build_index(paths=corpus).indexed < 3
    assert not stage.exists()
    with closing(open_reader()) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone() == (3,)

    # An explicit rebuild discards a half-finished one instead of continuing it.
    shutil.copyfile(path, stage)
    _downgrade(stage, session_index.INDEX_VERSION - 1)
    assert build_index(paths=corpus, rebuild=True).indexed == 3
    assert not stage.exists()


def test_rebuild_killed_while_writing_a_page_is_rolled_back_and_continued(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(paths=corpus)
    path = default_index_path()
    stage = path.with_name(path.name + ".new")
    journal = stage.with_name(stage.name + "-journal")
    with closing(open_reader()) as conn:
        expected = content_digest(conn)
    _downgrade(path, session_index.INDEX_VERSION - 1)

    def crash(done: int, total: int) -> None:
        if done == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(index_stage, "COMMIT_EVERY", 1)
    with pytest.raises(KeyboardInterrupt):
        build_index(paths=corpus, progress=crash)
    # What a kill leaves: pages of an open transaction in the main file, the old ones in the journal.
    with closing(sqlite3.connect(stage)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        conn.execute("PRAGMA cache_size=1")
        conn.execute("UPDATE turn_rows SET text = 'half written'")
        conn.execute("CREATE TABLE filler AS SELECT randomblob(200000) AS x")
        torn, undo = stage.read_bytes(), journal.read_bytes()
    stage.write_bytes(torn)
    journal.write_bytes(undo)
    assert b"half written" in torn

    assert 0 < build_index(paths=corpus).indexed < 3
    with closing(open_reader()) as conn:
        assert content_digest(conn) == expected
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_discarded_build_takes_its_journal_along(corpus: list[Path], tmp_path: Path) -> None:
    """SQLite would apply it to the next file of that name."""
    build_index(paths=corpus)
    stage = tmp_path / "index.db.new"
    journal = tmp_path / "index.db.new-journal"
    shutil.copyfile(default_index_path(), stage)
    journal.write_bytes(b"left by a killed build")
    index_stage.discard(stage)
    assert not stage.exists()
    assert not journal.exists()


def test_rebuilt_index_does_not_keep_the_large_buffer_of_the_build(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    build_index(paths=corpus, rebuild=True)
    with closing(sqlite3.connect(default_index_path())) as conn:
        stored = conn.execute("SELECT v FROM turns_fts_config WHERE k = 'hashsize'").fetchall()
    assert stored in ([], [(1024 * 1024,)])


def test_finished_rebuild_that_could_not_be_swapped_in_is_kept(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(paths=corpus)

    def killed(src: Path, dst: Path) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(session_index.os, "replace", killed)
        with pytest.raises(KeyboardInterrupt):
            build_index(paths=corpus, rebuild=True)

    stage = default_index_path().with_name(default_index_path().name + ".new")
    finished = stage.stat().st_ino
    stats = build_index(paths=corpus)
    assert (stats.indexed, stats.unchanged) == (0, 3)
    assert not stage.exists()
    assert default_index_path().stat().st_ino == finished


def test_finished_rebuild_waits_for_a_reader_that_holds_the_wal(corpus: list[Path]) -> None:
    """The old index is only complete with its WAL, so it is not swapped out from under a reader."""
    build_index(paths=corpus)
    path = default_index_path()
    stage = path.with_name(path.name + ".new")
    # An open reader keeps the last writer from emptying the WAL.
    with closing(sqlite3.connect(path)) as reader, closing(sqlite3.connect(path)) as writer:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM meta").fetchone()
        writer.execute("INSERT INTO meta VALUES ('later', '1')")
        writer.commit()
        with pytest.raises(SessionIndexError, match="is being read"):
            build_index(paths=corpus, rebuild=True)
        finished = stage.stat().st_ino
        assert run_sql("SELECT value FROM meta WHERE key = 'later'")[1] == [("1",)]

    stats = build_index(paths=corpus)
    assert (stats.indexed, stats.unchanged) == (0, 3)
    assert path.stat().st_ino == finished


def test_old_index_is_whole_without_its_wal_when_the_swap_fails(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(paths=corpus)
    path = default_index_path()

    def killed(src: Path, dst: Path) -> None:
        raise KeyboardInterrupt

    # A writer that died: its rows are only in the WAL, and nobody has the index open.
    wal = path.with_name(path.name + "-wal")
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("INSERT INTO meta VALUES ('later', '1')")
        writer.commit()
        main_bytes, wal_bytes = path.read_bytes(), wal.read_bytes()
    assert wal_bytes
    path.write_bytes(main_bytes)
    wal.write_bytes(wal_bytes)
    with monkeypatch.context() as patch:
        patch.setattr(index_stage.os, "replace", killed)
        with pytest.raises(KeyboardInterrupt):
            build_index(paths=corpus, rebuild=True)
    assert not wal.exists()
    assert run_sql("SELECT value FROM meta WHERE key = 'later'")[1] == [("1",)]


def test_finished_rebuild_waits_for_an_idle_reader(corpus: list[Path]) -> None:
    """A reader that outlived the swap would share the WAL files of the new index."""
    build_index(paths=corpus)
    path = default_index_path()
    old = path.stat().st_ino
    with closing(session_index.open_reader()) as reader:
        with pytest.raises(SessionIndexError, match="is being read"):
            build_index(paths=corpus, rebuild=True)
        assert path.stat().st_ino == old
        assert reader.execute("SELECT count(*) FROM sessions").fetchone() == (3,)
    assert build_index(paths=corpus).unchanged == 3
    assert path.stat().st_ino != old


def test_reader_that_opens_just_before_the_swap_leaves_nothing_beside_the_new_index(
    corpus: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(paths=corpus)
    path = default_index_path()
    readers: list[sqlite3.Connection] = []
    real = index_stage.os.replace

    def replace(src: Path, dst: Path) -> None:
        readers.append(session_index.open_reader())
        real(src, dst)

    monkeypatch.setattr(index_stage.os, "replace", replace)
    build_index(paths=corpus, rebuild=True)
    with closing(readers[0]) as reader:
        assert not [p for p in path.parent.iterdir() if p.name.endswith(("-wal", "-shm"))]
        assert reader.execute("SELECT count(*) FROM sessions").fetchone() == (3,)


@pytest.mark.parametrize("index_exists", [True, False])
def test_unrelated_file_with_the_name_of_an_unfinished_build_is_kept(
    corpus: list[Path], index_exists: bool
) -> None:
    path = default_index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if index_exists:
        build_index(paths=corpus)
    other = path.with_name(path.name + ".new")
    other.write_bytes(b"a backup")
    with pytest.raises(SessionIndexError, match="move it aside"):
        build_index(paths=corpus)
    assert other.read_bytes() == b"a backup"


def test_refused_index_is_not_said_to_be_answering(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    for version in (session_index.MIN_READABLE_VERSION - 1, session_index.INDEX_VERSION + 1):
        _downgrade(default_index_path(), version)
        result = CliRunner().invoke(cli, ["sql", "SELECT 1"])
        assert result.exit_code != 0
        assert f"was built by version {version}" in result.output
        assert "answering from it" not in result.output


def test_failed_query_on_an_older_index_says_that_it_is_older(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    with closing(sqlite3.connect(default_index_path())) as conn:
        conn.execute("ALTER TABLE sessions RENAME COLUMN archived_at TO not_there_yet")
        conn.commit()
    _downgrade(default_index_path(), session_index.INDEX_VERSION - 1)

    result = CliRunner().invoke(cli, ["sql", "SELECT archived_at FROM sessions"])

    assert result.exit_code != 0
    assert "no such column" in result.output
    assert "the session index is from version" in result.output


def test_nested_tool_input_rendering_rebuilds_version_10_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool_input = {"edits": [{"old_string": 'print("hi")'}]}
    paths = [
        _write(
            tmp_path / f"nested-{name}.jsonl",
            [
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "name": "Edit", "input": tool_input}],
                    },
                }
            ],
        )
        for name in ("unchanged", "changed")
    ]
    legacy_text = "edits: " + json.dumps(tool_input["edits"], ensure_ascii=False)
    # Seed a real version-10 index with its old top-level JSON rendering.
    with monkeypatch.context() as old:
        old.setattr(session_index, "INDEX_VERSION", 10)
        old.setattr(session_index, "render_turn", lambda msg: legacy_text)
        assert build_index(paths=paths).indexed == 2
        assert run_sql("SELECT text FROM turns")[1] == [(legacy_text,), (legacy_text,)]

    unchanged_fingerprint = session_index.source_fingerprint(paths[0])
    with paths[1].open("a") as fh:
        fh.write(
            json.dumps({"type": "user", "message": {"role": "user", "content": "later"}}) + "\n"
        )

    with pytest.raises(IndexMissing):
        open_reader()
    stats = build_index(paths=paths)
    assert (stats.indexed, stats.unchanged) == (2, 0)
    assert session_index.source_fingerprint(paths[0]) == unchanged_fingerprint
    expected = 'edits.old_string: print("hi")'
    assert run_sql("SELECT text FROM turns WHERE tool_name = 'Edit' ORDER BY session_id")[1] == [
        (expected,),
        (expected,),
    ]
    for name in ("unchanged", "changed"):
        assert read_turns(f"nested-{name}", find='print("hi")')[2][0].text == expected
    assert len(search_index('print("hi")', file_path="edits.old_string").results) == 2
    assert build_index(paths=paths).unchanged == 2


def test_new_index_schema_is_checkpointed_before_indexing(corpus: list[Path]) -> None:
    path = default_index_path()
    with closing(session_index._open_writer(path, False)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO meta VALUES ('pending', 'committed in WAL')")
        writer.commit()
        with closing(sqlite3.connect(f"{path.as_uri()}?immutable=1", uri=True)) as probe:
            assert session_index._stored_version(probe) == session_index.INDEX_VERSION
        # A writer with an uncheckpointed batch must still be recognizable.
        assert build_index(paths=corpus).indexed == 3


def test_concurrent_build_is_refused(corpus: list[Path]) -> None:
    path = default_index_path()
    with session_index._writer_lock(path), pytest.raises(SessionIndexError, match="in progress"):
        build_index(paths=corpus)


def test_copilot_sessions_are_named_by_directory(tmp_path: Path) -> None:
    for name in ("uuid-1", "uuid-2"):
        _write(tmp_path / name / "events.jsonl", [{"role": "user", "content": f"hello {name}"}])
    build_index(paths=sorted(tmp_path.glob("*/events.jsonl")))
    _, rows, _ = run_sql("SELECT session_id FROM sessions ORDER BY 1")
    assert rows == [("uuid-1",), ("uuid-2",)]


def test_session_record_fields_are_joined_and_refreshed(corpus: list[Path]) -> None:
    def record(outcome: str) -> SessionRecord:
        return SessionRecord(
            session_id="rec1",
            outcome=outcome,
            category="code",
            deliverables=["abc123"],
            trajectory_path=str(corpus[0]),
        )

    query = "SELECT record_id, outcome, category, deliverables FROM sessions WHERE session_id LIKE '%alpha'"
    build_index(paths=corpus, records=[record("unknown")])
    assert run_sql(query)[1] == [("rec1", "unknown", "code", '["abc123"]')]
    build_index(paths=corpus, records=[record("productive")])
    assert run_sql(query)[1] == [("rec1", "productive", "code", '["abc123"]')]
    assert read_turns("rec1")[0] == "2026-03-01-alpha"


def test_index_joins_structural_records_without_sessionrecord(corpus: list[Path]) -> None:
    """The index joins records by attribute, so any object with the fields works.

    This pins the runtime shape the index depends on. The import boundary itself
    is enforced statically in ``test_transcript_layer_imports.py``
    (``session_index`` must not reach ``record``), which a runtime check here
    could not match.
    """
    rec = SimpleNamespace(
        session_id="rec1",
        outcome="productive",
        category="code",
        deliverables=["abc123"],
        trajectory_path=str(corpus[0]),
        duration_seconds=0,
        token_count=None,
        cost_usd=None,
    )
    build_index(paths=corpus, records=[rec])
    query = "SELECT record_id, outcome, category, deliverables FROM sessions WHERE session_id LIKE '%alpha'"
    assert run_sql(query)[1] == [("rec1", "productive", "code", '["abc123"]')]


def test_build_index_without_records_preserves_join_columns(corpus: list[Path]) -> None:
    rec = SessionRecord(
        session_id="rec-join",
        outcome="productive",
        category="code",
        deliverables=["abc123"],
        trajectory_path=str(corpus[0]),
    )
    query = "SELECT record_id, outcome, category, deliverables FROM sessions WHERE session_id LIKE '%alpha'"
    build_index(paths=corpus, records=[rec])
    assert run_sql(query)[1] == [("rec-join", "productive", "code", '["abc123"]')]

    build_index(paths=corpus)
    assert run_sql(query)[1] == [("rec-join", "productive", "code", '["abc123"]')]


def test_build_index_without_records_preserves_join_of_changed_session(
    corpus: list[Path],
) -> None:
    rec = SessionRecord(
        session_id="rec-join",
        outcome="productive",
        category="code",
        deliverables=["abc123"],
        trajectory_path=str(corpus[0]),
    )
    query = "SELECT record_id, outcome, category, deliverables FROM sessions WHERE session_id LIKE '%alpha'"
    build_index(paths=corpus, records=[rec])
    with corpus[0].open("a") as f:
        f.write(corpus[0].read_text().splitlines()[-1] + "\n")

    stats = build_index(paths=corpus)

    assert stats.indexed == 1
    assert run_sql(query)[1] == [("rec-join", "productive", "code", '["abc123"]')]


def _joined_log(tmp_path: Path, rows: list[dict]) -> Path:
    log = _write(tmp_path / "2026-03-01-reused" / "conversation.jsonl", rows)
    rec = SessionRecord(
        session_id="rec-old", outcome="productive", cost_usd=1.5, trajectory_path=str(log)
    )
    build_index(paths=[log], records=[rec])
    assert run_sql("SELECT record_id, outcome, cost_usd FROM sessions")[1] == [
        ("rec-old", "productive", 1.5)
    ]
    return log


def _row(role: str, content: str, ts: str | None) -> dict:
    return {"role": role, "content": content, **({"timestamp": ts} if ts else {})}


def test_reused_path_does_not_inherit_the_previous_session_join(tmp_path: Path) -> None:
    """gptme reuses date-names, so a new conversation can appear at an old path."""
    log = _joined_log(tmp_path, [_row("user", "old topic", "2026-03-01T10:00:00+00:00")])
    shutil.rmtree(log.parent)
    _write(log, [_row("user", "new topic", "2026-03-01T18:00:00+00:00")])

    assert build_index(paths=[log]).indexed == 1

    assert run_sql("SELECT record_id, outcome, cost_usd FROM sessions")[1] == [(None, None, None)]
    with pytest.raises(SessionIndexError):
        read_turns("rec-old")


@pytest.mark.parametrize(
    "rows",
    [
        # Undo: the tail is gone.
        [_row("system", "prompt", "2026-03-01T10:00:00+00:00")],
        # The first message was replaced, a later one was kept.
        [
            _row("system", "other prompt", "2026-03-01T11:00:00+00:00"),
            _row("user", "topic", "2026-03-01T10:01:00+00:00"),
        ],
    ],
    ids=["undo", "first-message-replaced"],
)
def test_rewritten_session_keeps_its_join(tmp_path: Path, rows: list[dict]) -> None:
    log = _joined_log(
        tmp_path,
        [
            _row("system", "prompt", "2026-03-01T10:00:00+00:00"),
            _row("user", "topic", "2026-03-01T10:01:00+00:00"),
        ],
    )
    _write(log, rows)

    assert build_index(paths=[log]).indexed == 1

    assert run_sql("SELECT record_id FROM sessions")[1] == [("rec-old",)]


def test_undated_session_keeps_its_join_when_it_grows(tmp_path: Path) -> None:
    log = _joined_log(tmp_path, [_row("user", "topic", None)])
    _write(log, [_row("user", "topic", None), _row("assistant", "reply", None)])

    assert build_index(paths=[log]).indexed == 1

    assert run_sql("SELECT record_id, turn_count FROM sessions")[1] == [("rec-old", 2)]


def test_build_index_without_records_preserves_join_after_unreadable_reread(
    corpus: list[Path],
) -> None:
    """A torn/invalid rewrite must not drop the ledger join for records=None.

    The reviewer path: join, write the same invalid UTF-8 prefix
    ``test_unreadable_transcript_does_not_stop_the_build`` uses, rebuild
    without records, restore the file, rebuild without records again.
    """
    rec = SessionRecord(
        session_id="rec-join",
        outcome="productive",
        category="code",
        deliverables=["abc123"],
        trajectory_path=str(corpus[0]),
    )
    query = "SELECT record_id, outcome, category, deliverables FROM sessions WHERE session_id LIKE '%alpha'"
    build_index(paths=corpus, records=[rec])
    original = corpus[0].read_bytes()
    corpus[0].write_bytes(b'\xff\xfe{"role": "user"}\n')

    stats = build_index(paths=corpus)
    assert stats.failed == 1
    assert run_sql(query)[1] == [("rec-join", "productive", "code", '["abc123"]')]

    corpus[0].write_bytes(original)
    stats = build_index(paths=corpus)
    assert stats.indexed == 1
    assert run_sql(query)[1] == [("rec-join", "productive", "code", '["abc123"]')]
    assert read_turns("rec-join")[0] == "2026-03-01-alpha"


def test_build_index_with_empty_records_stream_preserves_join_columns(
    corpus: list[Path],
) -> None:
    """An empty stream is a no-op, not a clear (issue #3411).

    A reader-only install or a ``--sessions-dir`` with no ledger yields an empty
    iterator, which the CLI cannot distinguish from a deliberate clear.
    """
    rec = SessionRecord(
        session_id="rec-join",
        outcome="productive",
        category="code",
        deliverables=["abc123"],
        trajectory_path=str(corpus[0]),
    )
    query = "SELECT record_id, outcome, category, deliverables FROM sessions WHERE session_id LIKE '%alpha'"
    build_index(paths=corpus, records=[rec])
    assert run_sql(query)[1] == [("rec-join", "productive", "code", '["abc123"]')]

    build_index(paths=corpus, records=iter(()))
    assert run_sql(query)[1] == [("rec-join", "productive", "code", '["abc123"]')]


def test_build_index_with_empty_session_store_preserves_join_columns(
    corpus: list[Path], tmp_path: Path
) -> None:
    """The CLI path: ``index_cli`` passes ``SessionStore.iter_all()``, never None.

    With ``--sessions-dir`` pointing at a directory that has no ledger file,
    ``iter_all`` yields nothing and must not clear the join columns.
    """
    rec = SessionRecord(
        session_id="rec-join",
        outcome="productive",
        category="code",
        deliverables=["abc123"],
        trajectory_path=str(corpus[0]),
    )
    query = "SELECT record_id, outcome, category, deliverables FROM sessions WHERE session_id LIKE '%alpha'"
    build_index(paths=corpus, records=[rec])

    store = SessionStore(sessions_dir=tmp_path / "empty")
    assert list(store.iter_all(include_archives=True)) == []
    build_index(paths=corpus, records=store.iter_all(include_archives=True))
    assert run_sql(query)[1] == [("rec-join", "productive", "code", '["abc123"]')]
    assert read_turns("rec-join")[0] == "2026-03-01-alpha"


def test_indexed_fingerprints_track_source_changes(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    indexed = session_index.indexed_fingerprints()
    assert set(indexed) == {str(p.resolve()) for p in corpus}
    assert indexed[str(corpus[1].resolve())] == session_index.source_fingerprint(corpus[1])

    with corpus[1].open("a") as f:
        f.write(json.dumps({"role": "assistant", "content": "later"}) + "\n")
    assert session_index.indexed_fingerprints()[str(corpus[1].resolve())] != (
        session_index.source_fingerprint(corpus[1])
    )


# -- permissions -------------------------------------------------------------


def test_index_files_are_private_even_with_a_loose_umask(corpus: list[Path]) -> None:
    path = default_index_path().parent / "nested" / "index.db"
    old = os.umask(0)
    try:
        build_index(path, paths=corpus)
        conn = sqlite3.connect(path)
        with closing(conn):
            conn.execute("UPDATE meta SET value = 'x' WHERE key = 'updated_at'")
            conn.commit()
            for file in path.parent.iterdir():
                assert stat.S_IMODE(file.stat().st_mode) == 0o600, file
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_rebuild_keeps_symlink_target_outside_git(corpus: list[Path], tmp_path: Path) -> None:
    target = default_index_path()
    build_index(paths=corpus)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    link = repo / "index.db"
    link.symlink_to(target)
    build_index(link, paths=corpus, rebuild=True)
    assert link.is_symlink()
    assert link.resolve() == target
    assert {p.name for p in repo.iterdir()} == {".git", "index.db"}
    assert search_index("websocket", path=target).results


def test_index_is_refused_inside_a_git_work_tree(
    corpus: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(repo)
    monkeypatch.setenv("GPTME_SESSIONS_INDEX", str(link / "data" / "index.db"))
    with pytest.raises(SessionIndexError, match="git work tree"):
        build_index(paths=corpus)
    assert list(repo.iterdir()) == [repo / ".git"]


# -- search ------------------------------------------------------------------


def test_query_terms_neutralize_fts_syntax() -> None:
    assert query_terms('foo "merge queue" a-b OR NEAR( * ') == [
        '"foo"',
        '"merge queue"',
        '"a-b"',
        '"OR"',
        '"NEAR("',
    ]


@pytest.mark.parametrize(
    "query", ['"', "foo'", "a AND", "col:x", "(", "-", "^x*", "landing, strip?"]
)
def test_punctuation_never_raises(corpus: list[Path], query: str) -> None:
    build_index(paths=corpus)
    search_index(query)


def test_search_matches_identifiers_tool_input_and_typed_prompts(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    assert search_index("copy-on-write").results[0].session_id == "2026-03-01-alpha"
    # Tool arguments are stored verbatim, so a word after a newline still matches.
    assert search_index("echo second").results[0].snippets[0].citation == "cc-0001:2"
    typed = search_index("typed prompt lost", role="user").results
    assert typed[0].snippets[0].citation == "cc-0001:0"


def test_all_terms_first_then_partial(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    assert not search_index("merge landing").partial
    found = search_index("websocket zebra")
    assert found.partial and found.results[0].session_id == "2026-03-01-beta"


def test_search_filters(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    assert search_index("permission", harness="claude-code").results
    assert not search_index("permission", harness="gptme").results
    assert not search_index("permission", days=1).results
    assert search_index("permission", file_path="LS -LA").results
    assert not search_index("permission", file_path="nowhere.py").results


def test_a_long_session_does_not_crowd_out_others(tmp_path: Path) -> None:
    logs = [_gptme(tmp_path, "2026-03-01-huge", [("user", "zebra")] * 900)]
    for i in range(5):
        logs.append(
            _gptme(tmp_path, f"2026-03-02-s{i}", [("user", f"a zebra with more words {i}")])
        )
    build_index(paths=logs)
    results = search_index("zebra", max_results=6).results
    assert len(results) == 6
    assert results[0].hit_count == 900 and len(results[0].snippets) == 3


def test_search_keeps_one_snapshot_during_concurrent_indexing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "Please investigate the walrus original session"
    original = _gptme(tmp_path, "2026-03-01-original", [("user", text)])
    replacement = _gptme(tmp_path, "2026-03-02-replacement", [("user", "walrus replacement")])
    build_index(paths=[original])
    rank = session_index._ranked_turns

    def rank_then_update(*args, **kwargs):
        rows = rank(*args, **kwargs)
        original.unlink()
        build_index(paths=[replacement])
        return rows

    monkeypatch.setattr(session_index, "_ranked_turns", rank_then_update)
    (result,) = search_index("walrus").results
    assert result.session_id == "2026-03-01-original"
    assert result.snippets[0].text == text
    assert result.summary == text


def test_copies_with_one_id_are_cited_by_path_and_readable(tmp_path: Path) -> None:
    logs = [_gptme(tmp_path / d, "2026-03-01-twin", [("user", f"walrus {d}")]) for d in "ab"]
    build_index(paths=logs)
    for result in search_index("walrus").results:
        citation = result.snippets[0].citation
        assert citation == f"{result.path}:0"
        turn = read_turns(citation)[2][0]
        assert turn.text == f"walrus {Path(result.path).parents[1].name}"
        assert read_turns(turn.citation)[2][0].text == turn.text
    for (citation,) in run_sql("SELECT citation FROM turns")[1]:
        assert read_turns(citation)[2][0].citation == citation


def test_scan_cites_copilot_sessions_by_directory(tmp_path: Path) -> None:
    from gptme_sessions.search import search_sessions

    log = _write(
        tmp_path / "uuid-9" / "events.jsonl", [{"role": "user", "content": "hello walrus"}]
    )
    with pytest.MonkeyPatch.context() as mp:
        for name in ("gptme", "cc", "codex", "copilot"):
            mp.setattr(f"gptme_sessions.search.discover_{name}_sessions", lambda *_a: [])
        # Also covers the Pi branch of the scan.
        mp.setattr("gptme_sessions.search.discover_pi_sessions", lambda *_a: [log])
        (result,) = search_sessions("walrus", harness="pi")
    assert result.session_id == "uuid-9" and result.snippets[0].citation == "uuid-9:0"


def test_base64_blobs_and_lone_surrogates_are_storable(tmp_path: Path) -> None:
    log = _gptme(tmp_path, "2026-03-01-img", [("user", "see " + "A" * 5000 + " ok \ud83d end")])
    build_index(paths=[log])
    text = read_turns("2026-03-01-img")[2][0].text
    assert text == "see [5000 base64 chars omitted] ok ? end"


# -- read --------------------------------------------------------------------


def test_parse_citation() -> None:
    assert parse_citation("abc:12") == ("abc", 12)
    assert parse_citation("abc") == ("abc", None)
    assert parse_citation("a:b") == ("a:b", None)


def test_read_window_is_verbatim_and_bounded(tmp_path: Path) -> None:
    messages = [("user", f"line {i}\n\tindented  spaces") for i in range(20)]
    build_index(paths=[_gptme(tmp_path, "2026-03-01-long", messages)])
    _, total, turns = read_turns("2026-03-01-long:10", window=2)
    assert total == 20
    assert [t.seq for t in turns] == [8, 9, 10, 11, 12]
    assert turns[2].text == messages[10][1]
    assert [t.seq for t in read_turns("2026-03-01-long", around=0, window=1)[2]] == [0, 1]

    centered = read_turns("2026-03-01-long:10", window=0, max_chars=4, offset=5)[2][0]
    assert centered.text == messages[10][1][5:9]
    assert centered.total_chars == len(messages[10][1])


def test_read_find_jumps_to_the_text(tmp_path: Path) -> None:
    text = "é" * 3000 + " The Needle is here " + "y " * 1500
    build_index(paths=[_gptme(tmp_path, "2026-03-01-hay", [("user", text)])])
    turn = read_turns("2026-03-01-hay:0", find="the needle", max_chars=100)[2][0]
    assert "The Needle" in turn.text
    assert text[turn.offset : turn.offset + 100] == turn.text
    with pytest.raises(SessionIndexError, match="does not contain"):
        read_turns("2026-03-01-hay:0", find="absent")


def test_sql_fts_error_suggests_quoting(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    with pytest.raises(SessionIndexError, match="double-quote"):
        run_sql("SELECT rowid FROM turns_fts WHERE turns_fts MATCH 'gptme.ai'")


def test_read_rejects_unknown_ambiguous_and_out_of_range(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    with pytest.raises(SessionIndexError, match="no indexed session"):
        read_turns("nope")
    with pytest.raises(SessionIndexError, match="more than one"):
        read_turns("2026-03-01")
    with pytest.raises(SessionIndexError, match="turns 0..0"):
        read_turns("2026-03-01-beta:7")
    with pytest.raises(SessionIndexError, match="no indexed session"):
        read_turns("%")


# -- sql ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "INSERT INTO meta VALUES ('a', 'b')",
        "UPDATE sessions SET model = 'x'",
        "DELETE FROM turn_rows",
        "DROP TABLE sessions",
        "CREATE TABLE evil (x)",
        "CREATE TEMP TABLE evil (x)",
        "ATTACH DATABASE '/tmp/evil.db' AS evil",
        "VACUUM INTO '/tmp/evil.db'",
        "PRAGMA writable_schema = ON",
        "PRAGMA query_only = OFF",
        "PRAGMA journal_mode = DELETE",
        "BEGIN",
        "INSERT INTO turns_fts(turns_fts) VALUES ('rebuild')",
        "WITH x AS (SELECT 1) DELETE FROM sessions",
        "SELECT load_extension('/tmp/evil.so')",
        "SELECT 1; DROP TABLE sessions",
    ],
)
def test_sql_rejects_everything_but_reads(corpus: list[Path], query: str) -> None:
    build_index(paths=corpus)
    before = _digest()
    with pytest.raises(SessionIndexError):
        run_sql(query)
    assert _digest() == before


def test_sql_reads_views_fts_and_caps_rows(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    columns, rows, truncated = run_sql(
        "SELECT t.citation FROM turns_fts f JOIN turns t ON t.id = f.rowid"
        " WHERE turns_fts MATCH 'websocket' ORDER BY f.rank"
    )
    assert (columns, rows, truncated) == (["citation"], [("2026-03-01-beta:0",)], False)
    _, rows, truncated = run_sql("SELECT * FROM turns", limit=2)
    assert len(rows) == 2 and truncated
    assert run_sql("PRAGMA table_info(sessions)")[1]


def test_sql_stops_runaway_queries(corpus: list[Path]) -> None:
    build_index(paths=corpus)
    with pytest.raises(SessionIndexError, match="stopped after"):
        run_sql(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT max(i) FROM n",
            timeout=0.2,
        )


# -- CLI ---------------------------------------------------------------------


@pytest.fixture
def run(corpus: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(session_index, "discover_paths", lambda days=None, roots=None, **_: corpus)

    def invoke(*args: str):
        return CliRunner().invoke(cli, ["--sessions-dir", str(tmp_path / "store"), *args])

    return invoke


def test_cli_end_to_end(run) -> None:
    missing = run("read", "x:1")
    assert missing.exit_code == 1 and "gptme-sessions index" in missing.output

    built = json.loads(run("index", "--json").stdout)
    assert (built["discovered"], built["indexed"]) == (3, 3)

    found = json.loads(run("search", "landing strip", "--json").stdout)
    citation = found[0]["snippets"][0]["citation"]
    assert citation == "2026-03-01-alpha:0"

    text = run("read", citation, "--window", "0").output
    assert "Please rename the merge queue to landing strip" in text and citation in text

    rows = json.loads(run("sql", "SELECT count(*) AS n FROM turns", "--json").stdout)
    assert rows == {"columns": ["n"], "rows": [[8]], "truncated": False}
    denied = run("sql", "DELETE FROM turn_rows")
    assert denied.exit_code == 1 and "read-only" in denied.output

    schema = run("schema").output
    assert "sessions  (3 rows)" in schema and "turns  (8 rows)" in schema and "citation" in schema


def test_cli_index_streams_session_records(
    run, corpus: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Holding every record at once cost ~1.6 GB on a host with ~93k records.
    store = SessionStore(sessions_dir=tmp_path / "store")
    store.append(
        SessionRecord(
            session_id="rec1",
            timestamp="2026-03-01T00:00:00+00:00",
            outcome="productive",
            trajectory_path=str(corpus[0]),
        )
    )
    store.rotate(keep_days=1)
    assert store.archive_paths() and not store.load_all()

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("index must not load every record into memory")

    monkeypatch.setattr(SessionStore, "load_all", refuse)
    assert run("index").exit_code == 0
    query = "SELECT record_id, outcome FROM sessions WHERE session_id LIKE '%alpha'"
    assert run_sql(query)[1] == [("rec1", "productive")]


def test_cli_read_pages_through_a_long_turn(run, corpus: list[Path]) -> None:
    _gptme(corpus[1].parents[1], "2026-03-01-beta", [("user", "0123456789" * 10)])
    run("index")
    first = run("read", "2026-03-01-beta:0", "--max-chars", "15").output
    assert "012345678901234\n" in first and "--offset 15" in first
    assert (
        "\n567890123456789"
        in run("read", "2026-03-01-beta:0", "--max-chars", "15", "--offset", "15").output
    )


def test_cli_output_is_bounded_and_free_of_control_characters(run, corpus: list[Path]) -> None:
    _gptme(
        corpus[1].parents[1],
        "2026-03-01-beta",
        [("user", "\x1b[31m red \x9b1m " + "x " * 5000)] * 30,
    )
    run("index")
    out = run("search", "red").output
    assert "beta:0" in out and "\x1b" not in out and "\x9b" not in out
    out = run("read", "2026-03-01-beta:15", "--window", "50", "--max-chars", "20000").output
    assert "\x1b" not in out
    assert len(out) < 110_000 and "dropped by the output cap" in out
    assert "beta:15" in out
    out = run("sql", "SELECT text FROM turns WHERE session_id LIKE '%beta'").output
    assert "\x1b" not in out and len(out) < 30 * 400


def test_cli_read_error_strips_untrusted_controls(run, tmp_path: Path) -> None:
    log = _gptme(tmp_path, "2026-03-01-\x1b]0;title\x07", [("user", "hello")])
    build_index(paths=[log])
    result = run("read", f"{log}:999")
    assert result.exit_code == 1 and "there is no turn 999" in result.output
    assert "\x1b" not in result.output and "\x07" not in result.output


@pytest.mark.parametrize(
    "args",
    [
        ("read", "2026-03-01-beta:0", "--json"),
        ("sql", "SELECT text FROM turns WHERE session_id LIKE '%beta'", "--json"),
        ("schema", "--json"),
    ],
)
def test_cli_json_escapes_terminal_controls_without_losing_text(
    run, corpus: list[Path], args: tuple[str, ...]
) -> None:
    text = "café \x7f \x85"
    log = _gptme(corpus[1].parents[1], "2026-03-01-beta", [("user", text)])
    build_index(paths=[log])
    result = run(*args)
    assert result.exit_code == 0, result.output
    assert "\x7f" not in result.stdout and "\x85" not in result.stdout
    assert text in json.dumps(json.loads(result.stdout), ensure_ascii=False)


def test_cli_search_falls_back_to_the_scan(run, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "gptme_sessions.search.search_sessions", lambda **kw: calls.append(kw) or []
    )
    assert run("search", "landing").exit_code == 0
    run("index")
    run("search", "landing", "--scan")
    run("search", "landing", "--case-sensitive", "--days", "5")
    assert [c["days"] for c in calls] == [30, 30, 5]
    run("search", "landing")
    assert len(calls) == 3
