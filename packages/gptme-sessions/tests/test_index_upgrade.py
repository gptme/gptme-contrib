"""An index version that touches some harnesses upgrades the live index in place."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from gptme_sessions import archive, index_upgrade, session_index
from gptme_sessions.session_index import IndexMissing, build_index, content_digest, open_reader

V = session_index.INDEX_VERSION
CC_ID = "0b5f0c0e-0000-4000-8000-00000000000{}"


def _write(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    old = time.time() - 30 * 86400
    os.utime(path, (old, old))
    return path.resolve()


def _gptme(root: Path, name: str, text: str) -> Path:
    row = {"role": "user", "content": text, "timestamp": "2026-03-01T10:00:00+00:00"}
    return _write(root / name / "conversation.jsonl", [row])


def _cc(root: Path, n: int, text: str) -> Path:
    session = CC_ID.format(n)
    row = {
        "type": "user",
        "sessionId": session,
        "timestamp": f"2026-03-01T1{n}:00:00.000Z",
        "message": {"role": "user", "content": text},
    }
    return _write(root / ".claude" / "projects" / "-p" / f"{session}.jsonl", [row])


class Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.index = tmp_path / "index.db"
        self.bundles = tmp_path / "bundles"
        self.gptme = [_gptme(tmp_path / "logs", n, f"find the {n}") for n in ("gnu", "yak")]
        self.cc = [_cc(tmp_path, 1, "find the zebra"), _cc(tmp_path, 2, "find the okapi")]
        self.reads: list[Path] = []
        self.on_read: Callable[[Path], None] = lambda _: None
        real = session_index.read_transcript

        def read(path: Path, **kwargs):  # type: ignore[no-untyped-def]
            self.on_read(path)
            self.reads.append(path)
            return real(path, **kwargs)

        monkeypatch.setattr(session_index, "read_transcript", read)
        self.render = session_index.render_turn

    @property
    def paths(self) -> list[Path]:
        return [p for p in (*self.gptme, *self.cc) if p.exists()]

    def build(self, **kwargs) -> session_index.BuildStats:  # type: ignore[no-untyped-def]
        self.reads.clear()
        return build_index(self.index, **{"paths": self.paths, **kwargs})

    def deploy(self, version: int, *harnesses: str) -> None:
        """Release *version*, whose parser writes its number into every turn."""
        self.monkeypatch.setattr(session_index, "INDEX_VERSION", version)
        self.monkeypatch.setitem(index_upgrade.UPGRADES, version, harnesses or None)
        self.monkeypatch.setattr(
            session_index, "render_turn", lambda m: f"v{version} {self.render(m)}"
        )

    def texts(self) -> list[str]:
        with closing(open_reader(self.index, allow_older=True)) as conn:
            return sorted(t for (t,) in conn.execute("SELECT text FROM turns"))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, monkeypatch)


def _no_second_index(env: Env) -> bool:
    return not env.index.with_name(env.index.name + session_index.STAGE_SUFFIX).exists()


def test_only_the_named_harness_is_read_again_in_the_live_index(env: Env) -> None:
    env.build()
    inode = env.index.stat().st_ino
    env.deploy(V + 1, "claude-code")
    env.on_read = lambda _: None if _no_second_index(env) else pytest.fail("built a second index")

    # Also when the run itself is only given other files, as with --days.
    stats = env.build(paths=env.gptme)

    assert (stats.indexed, stats.unchanged) == (2, 2)
    assert env.reads == env.cc
    assert env.index.stat().st_ino == inode
    assert env.texts() == [
        "find the gnu",
        "find the yak",
        f"v{V + 1} find the okapi",
        f"v{V + 1} find the zebra",
    ]
    with closing(open_reader(env.index)) as conn:  # current for strict readers too
        for word, hits in (("okapi", 1), ("gnu", 1), (f"v{V + 1}", 2)):
            query = "SELECT count(*) FROM turns_fts WHERE turns_fts MATCH ?"
            assert conn.execute(query, (word,)).fetchone() == (hits,)
    assert env.build().indexed == 0


def test_upgrade_of_every_harness_equals_a_rebuild(env: Env, tmp_path: Path) -> None:
    env.build()
    env.deploy(V + 1, index_upgrade.EVERY_HARNESS)
    env.build()
    fresh = tmp_path / "fresh.db"
    build_index(fresh, paths=env.paths)

    with closing(open_reader(env.index)) as a, closing(open_reader(fresh)) as b:
        assert content_digest(a) == content_digest(b)


def test_killed_upgrade_continues_and_a_newer_version_adds_only_its_own(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.build()
    monkeypatch.setattr(session_index, "COMMIT_EVERY", 1)
    env.deploy(V + 1, "claude-code")

    def killed(path: Path) -> None:
        if path == env.cc[1]:
            raise KeyboardInterrupt

    env.on_read = killed
    with pytest.raises(KeyboardInterrupt):
        env.build()
    env.on_read = lambda _: None
    # Not finished, so not current, but still answering.
    with pytest.raises(IndexMissing, match=f"built by version {V}"):
        open_reader(env.index)
    assert f"v{V + 1} find the zebra" in env.texts()

    env.deploy(V + 2, "gptme")
    env.build()

    assert sorted(env.reads) == sorted([env.cc[1], *env.gptme])  # cc[0] was done
    with closing(open_reader(env.index)):
        pass


def test_archived_session_is_read_again_from_its_bundle(env: Env) -> None:
    archive.seal([*env.cc, *env.gptme], env.bundles, older_than_days=7)
    env.build(archives=[env.bundles])
    env.cc[0].unlink()  # archived before the upgrade
    env.gptme[0].unlink()  # archived, but not due
    env.build(archives=[env.bundles])
    env.deploy(V + 1, "claude-code")
    env.cc[1].unlink()  # leaves the disk between the old run and the upgrade

    assert env.build(archives=[env.bundles]).reparsed == 2

    assert env.texts() == [
        "find the gnu",
        "find the yak",
        f"v{V + 1} find the okapi",
        f"v{V + 1} find the zebra",
    ]
    assert env.build(archives=[env.bundles]).reparsed == 0


def test_archived_session_waits_for_a_run_that_can_read_its_bundle(env: Env) -> None:
    archive.seal(env.cc, env.bundles, older_than_days=7)
    env.build(archives=[env.bundles])
    env.cc[0].unlink()
    env.build(archives=[env.bundles])
    env.deploy(V + 1, "claude-code")

    assert env.build().reparsed == 0
    assert "find the zebra" in env.texts()
    assert index_upgrade.due_share(env.index) == 0.25  # waits for its bundle
    assert env.build(archives=[env.bundles]).reparsed == 1
    assert f"v{V + 1} find the zebra" in env.texts()
    assert index_upgrade.due_share(env.index) == 0


@pytest.mark.parametrize("failure", ["missing-bundle", "parse-error"])
def test_archived_upgrade_survives_repeated_unsuccessful_bundle_reads(
    env: Env, tmp_path: Path, failure: str
) -> None:
    other = tmp_path / "other-bundles"
    archive.seal(env.cc, env.bundles, older_than_days=7)
    archive.seal(env.gptme, other, older_than_days=7)
    env.build(archives=[env.bundles, other])
    victim = env.cc[0]
    victim.unlink()
    env.build(archives=[env.bundles, other])
    env.deploy(V + 1, "claude-code")

    def broken(path: Path) -> None:
        if failure == "parse-error" and path == victim:
            raise ValueError("sealed transcript cannot be parsed yet")

    env.on_read = broken
    available = [other] if failure == "missing-bundle" else [env.bundles, other]
    for _ in range(3):
        env.build(archives=available)
        with closing(open_reader(env.index)) as conn:
            pending = conn.execute(
                "SELECT value FROM meta WHERE key = ?",
                (session_index.archived_rows.REPARSE_PENDING,),
            ).fetchone()
            assert pending is not None and str(victim) in pending[0]
        assert "find the zebra" in env.texts()

    env.on_read = lambda _: None
    assert env.build(archives=[env.bundles, other]).reparsed == 1
    assert f"v{V + 1} find the zebra" in env.texts()
    assert env.build(archives=[env.bundles, other]).reparsed == 0


@pytest.mark.parametrize("missing_descriptor", [False, True])
def test_step_that_names_no_harness_rebuilds(env: Env, missing_descriptor: bool) -> None:
    env.build()
    env.deploy(V + 1)  # changes a table
    if missing_descriptor:
        env.monkeypatch.delitem(index_upgrade.UPGRADES, V + 1)
    env.deploy(V + 2, "gptme")
    assert index_upgrade.needs_rebuild(env.index)
    assert env.build().indexed == 4


def test_due_share_is_what_the_next_run_reads_again(env: Env) -> None:
    assert index_upgrade.due_share(env.index) == 0  # no index yet
    env.build()
    assert index_upgrade.due_share(env.index) == 0
    env.deploy(V + 1, "claude-code")
    assert index_upgrade.due_share(env.index) == 0.5
    refs_error = "UPDATE files SET refs_error = ? WHERE path = ?"
    with closing(sqlite3.connect(env.index)) as conn:
        conn.execute(refs_error, ("no such repo", str(env.gptme[0])))
        conn.commit()
        assert index_upgrade.due_share(env.index) == 0.75  # tried again too
        conn.execute(refs_error, (None, str(env.gptme[0])))
        conn.commit()
        index_upgrade.begin(conn)
        index_upgrade.done(conn, str(env.cc[0]))
        conn.commit()
    assert index_upgrade.due_share(env.index) == 0.25
    stage = env.index.with_name(env.index.name + session_index.STAGE_SUFFIX)
    stage.touch()  # an unfinished rebuild goes on in a second index
    assert index_upgrade.due_share(env.index) is None
    stage.unlink()
    env.deploy(V + 2)
    assert index_upgrade.due_share(env.index) is None


def test_going_back_during_an_upgrade_rebuilds(env: Env) -> None:
    """Some sessions were read by the newer parser, and nothing says which."""
    env.build()
    with closing(sqlite3.connect(env.index)) as conn:
        env.deploy(V + 1, "gptme")
        index_upgrade.begin(conn)
    env.monkeypatch.setattr(session_index, "INDEX_VERSION", V)
    assert index_upgrade.needs_rebuild(env.index)
    assert env.build().indexed == 4
    assert not index_upgrade.needs_rebuild(env.index)


def test_a_file_that_failed_is_tried_again_whatever_the_harness(env: Env) -> None:
    def broken(path: Path) -> None:
        if path == env.gptme[0]:
            raise ValueError("cannot parse this yet")

    env.on_read = broken
    assert env.build().failed == 1
    env.on_read = lambda _: None
    assert env.build().indexed == 0
    env.deploy(V + 1, "claude-code")
    assert env.build().indexed == 3


@pytest.mark.parametrize("error", [ValueError, OSError])
def test_failed_upgrade_read_stays_due_until_it_succeeds(env: Env, error: type[Exception]) -> None:
    env.build()
    victim = env.cc[0]
    before = victim.stat()
    env.deploy(V + 1, "claude-code")

    def broken(path: Path) -> None:
        if path == victim:
            raise error("cannot read this yet")

    env.on_read = broken
    assert env.build(paths=env.gptme).failed == 1
    with closing(open_reader(env.index)) as conn:
        assert index_upgrade.due(conn) == {str(victim)}
    assert "find the zebra" in env.texts()
    assert index_upgrade.due_share(env.index) == 0.25
    assert env.build(paths=env.gptme).failed == 1

    env.on_read = lambda _: None
    assert victim.stat() == before  # retry must not depend on a changed fingerprint
    assert env.build(paths=env.gptme).indexed == 1
    assert env.reads == [victim]
    assert f"v{V + 1} find the zebra" in env.texts()
    assert index_upgrade.due_share(env.index) == 0
    assert env.build(paths=env.gptme).indexed == 0


def _continue_archived_session(env: Env) -> Path:
    """Seal a session, lose its file, and start a new live segment at its path."""
    archive.seal(env.cc, env.bundles, older_than_days=7)
    env.build(archives=[env.bundles])
    victim = env.cc[0]
    victim.unlink()
    env.build(archives=[env.bundles])
    _write(
        victim,
        [
            {
                "type": "user",
                "sessionId": CC_ID.format(1),
                "timestamp": "2026-04-01T10:00:00.000Z",
                "message": {"role": "user", "content": "live suffix"},
            }
        ],
    )
    env.build(archives=[env.bundles])
    with closing(open_reader(env.index)) as conn:
        assert conn.execute(
            "SELECT archived_prefix FROM sessions WHERE path = ?", (str(victim),)
        ).fetchone() == (1,)
    return victim


def test_failed_continued_suffix_upgrade_stays_due(env: Env) -> None:
    victim = _continue_archived_session(env)
    env.deploy(V + 1, "claude-code")

    def broken(path: Path) -> None:
        if path == victim:
            raise ValueError("live suffix cannot be parsed yet")

    env.on_read = broken
    assert env.build(archives=[env.bundles]).failed == 1
    with closing(open_reader(env.index)) as conn:
        assert str(victim) in index_upgrade.due(conn)
    assert "find the zebra" in env.texts()
    assert "live suffix" in env.texts()

    env.on_read = lambda _: None
    assert env.build(paths=env.gptme, archives=[env.bundles]).indexed == 1
    assert "find the zebra" in env.texts()  # sealed prefix is intentionally last-good
    assert f"v{V + 1} live suffix" in env.texts()
    assert index_upgrade.due_share(env.index) == 0


def test_continued_session_is_not_due_after_a_run_without_archives(env: Env) -> None:
    """Nothing re-reads its sealed prefix, so only the live suffix can be waited for."""
    victim = _continue_archived_session(env)
    env.deploy(V + 1, "claude-code")

    env.build()  # a plain ``index`` run
    assert f"v{V + 1} live suffix" in env.texts()
    assert "find the zebra" in env.texts()
    with closing(open_reader(env.index)) as conn:
        assert str(victim) not in index_upgrade.outdated(conn)
    assert index_upgrade.due_share(env.index) == 0
    assert str(victim) in session_index.indexed_fingerprints(env.index)


@pytest.mark.parametrize("harness", ["claude-code", "gptme", index_upgrade.EVERY_HARNESS])
def test_archived_row_without_a_file_record_tracks_only_its_harness_upgrade(
    env: Env, harness: str
) -> None:
    archive.seal(env.cc, env.bundles, older_than_days=7)
    env.build(archives=[env.bundles])
    victim = env.cc[0]
    victim.unlink()
    env.build(archives=[env.bundles])
    with closing(sqlite3.connect(env.index)) as conn:
        conn.execute("DELETE FROM files WHERE path = ?", (str(victim),))
        conn.commit()
    env.deploy(V + 1, harness)
    touched = harness in {"claude-code", index_upgrade.EVERY_HARNESS}
    with closing(sqlite3.connect(env.index)) as conn:
        index_upgrade.begin(conn)
        assert (str(victim) in index_upgrade.due(conn)) == touched

    env.build(archives=[env.bundles])
    with closing(sqlite3.connect(env.index)) as conn:
        pending, only = session_index.archived_rows.take_reparse_pending(conn)
        assert bool(pending and str(victim) in (only or ())) == touched
    assert "find the zebra" in env.texts()  # no fingerprint: cannot identify a sealed member


def test_fresh_index_needs_no_upgrade_descriptor(env: Env) -> None:
    env.monkeypatch.delitem(index_upgrade.UPGRADES, V)
    assert env.build().indexed == 4
    with closing(open_reader(env.index)):
        pass


def test_version_20_reads_again_without_a_second_index(env: Env) -> None:
    env.monkeypatch.setattr(session_index, "INDEX_VERSION", 19)
    env.build()
    env.monkeypatch.setattr(session_index, "INDEX_VERSION", 20)
    assert index_upgrade.due_share(env.index) == 1.0
    env.on_read = lambda _: None if _no_second_index(env) else pytest.fail("built a second index")
    assert env.build().indexed == 4
    with closing(open_reader(env.index)):
        pass


def test_every_version_says_how_older_indexes_reach_it() -> None:
    assert session_index.INDEX_VERSION in index_upgrade.UPGRADES


@pytest.mark.parametrize("recorded_error", [False, True])
def test_unrelated_file_that_failed_at_an_archived_path_does_not_take_its_rows(
    env: Env, recorded_error: bool
) -> None:
    """After a failed read the stored fingerprint is the new file's, the rows are not."""
    archive.seal(env.gptme, env.bundles, older_than_days=7)
    env.build(archives=[env.bundles])
    victim = env.gptme[0]
    victim.unlink()
    env.build(archives=[env.bundles])
    row = {"role": "user", "content": "find the emu", "timestamp": "2026-04-01T10:00:00+00:00"}
    _write(victim, [row])

    def broken(path: Path) -> None:
        if path == victim:
            raise ValueError("cannot parse this yet")

    env.on_read = broken
    assert env.build(archives=[env.bundles]).failed == 1
    if recorded_error:
        with closing(sqlite3.connect(env.index)) as conn:
            conn.execute(
                "UPDATE files SET error = 'old parser failure' WHERE path = ?", (str(victim),)
            )
            conn.commit()
    env.on_read = lambda _: None
    env.deploy(V + 1, "gptme")
    env.build(archives=[env.bundles])

    assert f"v{V + 1} find the gnu" in env.texts()  # read again from the bundle
    assert env.build(archives=[env.bundles]).reparsed == 0  # and not on every run


def test_source_that_cannot_be_opened_is_read_by_a_later_run(env: Env, tmp_path: Path) -> None:
    """It must not keep the whole index at the older version either."""
    env.build()
    env.deploy(V + 1, "claude-code")
    away = tmp_path / "away.jsonl"
    env.cc[0].rename(away)
    env.cc[0].symlink_to(tmp_path / "unmounted.jsonl")

    assert env.build(paths=env.gptme).failed == 1
    open_reader(env.index).close()  # current
    assert "find the zebra" in env.texts()

    env.cc[0].unlink()
    away.rename(env.cc[0])
    env.build(paths=env.gptme)
    assert f"v{V + 1} find the zebra" in env.texts()


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("bundles_available", [False, True])
def test_archived_collision_does_not_consume_the_bundle_upgrade(
    env: Env, broken: bool, bundles_available: bool
) -> None:
    archive.seal(env.gptme, env.bundles, older_than_days=7)
    env.build(archives=[env.bundles])
    victim = env.gptme[0]
    victim.unlink()
    env.build(archives=[env.bundles])
    _write(
        victim,
        [
            {
                "role": "user",
                "content": "unrelated replacement",
                "timestamp": "2026-04-01T10:00:00+00:00",
            }
        ],
    )
    env.deploy(V + 1, "gptme")

    def read(path: Path) -> None:
        if broken and path == victim:
            raise ValueError("replacement cannot be parsed")

    env.on_read = read
    env.build(archives=[env.bundles] if bundles_available else [])
    open_reader(env.index).close()  # the run completed at the new version
    assert "unrelated replacement" not in env.texts()
    if not bundles_available:
        assert "find the gnu" in env.texts()  # retained until its bundle is supplied

    env.on_read = lambda _: None
    env.build(archives=[env.bundles])
    assert f"v{V + 1} find the gnu" in env.texts()
    assert "unrelated replacement" not in env.texts()
    assert env.build(archives=[env.bundles]).reparsed == 0
    assert index_upgrade.due_share(env.index) == 0  # work moved to the bundle queue, then finished


def _scoped_hits(env: Env, source: Path, word: str) -> list[str]:
    scope = {source: session_index.source_fingerprint(source)}
    found = session_index.search_index(word, path=env.index, sources=scope)
    return [r.path for r in found.results]


def _assert_scoped_readers(env: Env, source: Path, word: str, served: bool) -> None:
    """Scoped callers cite turn numbers of the current parser, or read the file themselves."""
    assert (str(source) in session_index.indexed_fingerprints(env.index)) == served
    assert _scoped_hits(env, source, word) == ([str(source)] if served else [])
    scope = {source: session_index.source_fingerprint(source)}
    if served:
        assert session_index.read_turns(str(source), path=env.index, sources=scope)[1] == 1
    else:
        with pytest.raises(session_index.SessionIndexError, match="stale indexed source"):
            session_index.read_turns(str(source), path=env.index, sources=scope)


def test_restored_source_is_not_served_to_scoped_readers_before_its_upgrade(
    env: Env, tmp_path: Path
) -> None:
    env.build()
    victim, other = env.cc
    _assert_scoped_readers(env, victim, "zebra", served=True)
    env.deploy(V + 1, "claude-code")
    away = tmp_path / "away.jsonl"
    victim.rename(away)
    victim.symlink_to(tmp_path / "unmounted.jsonl")
    assert env.build(paths=env.gptme).failed == 1
    victim.unlink()
    away.rename(victim)  # the same bytes, stat and inode as in the old index

    _assert_scoped_readers(env, victim, "zebra", served=False)
    _assert_scoped_readers(env, other, "okapi", served=True)
    assert "find the zebra" in env.texts()  # the snapshot keeps it

    env.build(paths=env.gptme)
    _assert_scoped_readers(env, victim, "zebra", served=True)


@pytest.mark.parametrize("rebuilt", [False, True])
def test_archived_session_restored_before_its_bundle_was_read_is_upgraded(
    env: Env, tmp_path: Path, rebuilt: bool
) -> None:
    archive.seal(env.cc, env.bundles, older_than_days=7)
    env.build(archives=[env.bundles])
    victim = env.cc[0]
    away = tmp_path / "away.jsonl"
    victim.rename(away)
    env.build(archives=[env.bundles])
    env.deploy(V + 1, *([] if rebuilt else ["claude-code"]))
    env.build()  # no bundles: the archived session waits
    assert index_upgrade.due_share(env.index) == 0.25
    away.rename(victim)
    _assert_scoped_readers(env, victim, "zebra", served=False)

    env.build(paths=env.gptme)  # still without bundles, and the file is not named

    assert f"v{V + 1} find the zebra" in env.texts()
    assert index_upgrade.due_share(env.index) == 0
    _assert_scoped_readers(env, victim, "zebra", served=True)


def test_upgrade_killed_while_reading_a_bundle_forgets_no_archived_session(env: Env) -> None:
    archive.seal(env.cc, env.bundles, older_than_days=7)
    env.build(archives=[env.bundles])
    gone = {str(p) for p in env.cc}
    for path in env.cc:
        path.unlink()
    env.build(archives=[env.bundles])
    env.deploy(V + 1, "claude-code")

    def killed(path: Path) -> None:
        raise KeyboardInterrupt

    env.on_read = killed
    with pytest.raises(KeyboardInterrupt):
        env.build(archives=[env.bundles])
    with closing(open_reader(env.index, allow_older=True)) as conn:
        assert index_upgrade.outdated(conn) == gone

    env.on_read = lambda _: None
    assert env.build(archives=[env.bundles]).reparsed == 2
    assert index_upgrade.due_share(env.index) == 0


def _turn_ids(env: Env) -> dict[str, int]:
    with closing(open_reader(env.index, allow_older=True)) as conn:
        return dict(conn.execute("SELECT text, id FROM turns").fetchall())


def test_upgrade_that_changes_no_turn_writes_only_the_rest(env: Env, tmp_path: Path) -> None:
    """Version 20 changed the refs only; writing every turn again would be most of the index."""
    push = "To github.com:o/r.git\n   1111111..2222222  fix -> fix"
    call = {"role": "assistant", "timestamp": "2026-03-01T10:00:01+00:00"}
    call["content"] = "```shell\ngit push origin fix\n```"
    result = {"role": "system", "content": push, "timestamp": "2026-03-01T10:00:02+00:00"}
    first = json.loads(env.gptme[0].read_text())
    _write(env.gptme[0], [first, call, result])
    monkeypatch = env.monkeypatch
    real_refs = session_index.extract_transcript_refs
    with monkeypatch.context() as older:
        older.setattr(session_index, "extract_transcript_refs", lambda *_a, **_k: [])
        env.build()
    before = _turn_ids(env)
    monkeypatch.setattr(session_index, "INDEX_VERSION", V + 1)
    monkeypatch.setitem(index_upgrade.UPGRADES, V + 1, (index_upgrade.EVERY_HARNESS,))
    made: list[int] = []

    def refs(transcript, **kwargs):  # type: ignore[no-untyped-def]
        found = real_refs(transcript, **kwargs)
        made.append(len(found))
        return found

    monkeypatch.setattr(session_index, "extract_transcript_refs", refs)
    assert env.build().indexed == 4

    assert _turn_ids(env) == before
    fresh = tmp_path / "fresh.db"
    build_index(fresh, paths=env.paths)
    with closing(open_reader(env.index)) as a, closing(open_reader(fresh)) as b:
        assert content_digest(a) == content_digest(b)
        assert a.execute("SELECT count(*) FROM session_refs").fetchone() == (sum(made[:4]),)
        assert sum(made[:4]) > 0


@pytest.mark.parametrize("change", ["grows", "edits its last turn", "loses its last turn"])
def test_reread_session_keeps_its_stored_turns_only_if_all_are_still_there(
    env: Env, tmp_path: Path, change: str
) -> None:
    def rows(*texts: str) -> list[dict]:
        return [
            {"role": "user", "content": t, "timestamp": f"2026-03-01T10:00:0{i}+00:00"}
            for i, t in enumerate(texts)
        ]

    source = env.gptme[0]
    _write(source, rows("find the gnu", "then the emu"))
    env.build()
    before = _turn_ids(env)
    now = {
        "grows": ("find the gnu", "then the emu", "and the ibis"),
        "edits its last turn": ("find the gnu", "then the kiwi"),
        "loses its last turn": ("find the gnu",),
    }[change]
    _write(source, rows(*now))
    assert env.build().indexed == 1

    after = _turn_ids(env)
    assert (after["find the gnu"] == before["find the gnu"]) == (change == "grows")
    fresh = tmp_path / "fresh.db"
    build_index(fresh, paths=env.paths)
    with closing(open_reader(env.index)) as a, closing(open_reader(fresh)) as b:
        assert content_digest(a) == content_digest(b)
        for word in ("gnu", "emu", "ibis", "kiwi"):
            query = "SELECT count(*) FROM turns_fts WHERE turns_fts MATCH ?"
            assert a.execute(query, (word,)).fetchone() == b.execute(query, (word,)).fetchone()
