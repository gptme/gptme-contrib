"""``prune --local-bundle``: replace raw transcripts with their verified bundle (gptme/gptme-contrib#3690)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import prune, sealed_bundles, session_index
from gptme_sessions.cli import cli
from gptme_sessions.prune import prune_local_bundles
from gptme_sessions.session_index import SessionIndexError, build_index

DAY = 86400


def _age(path: Path, days: float = 30) -> None:
    when = time.time() - days * DAY
    os.utime(path, (when, when))


def _gptme(root: Path, name: str, text: str) -> Path:
    path = root / name / "conversation.jsonl"
    path.parent.mkdir(parents=True)
    rows = [
        {"role": "user", "content": text, "timestamp": "2026-03-01T10:00:00+00:00"},
        {"role": "assistant", "content": "done", "timestamp": "2026-03-01T10:01:00+00:00"},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    _age(path)
    return path.resolve()


class Env:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.paths = [
            _gptme(tmp / "logs", n, f"find the {t}") for n, t in (("a", "zebra"), ("b", "gnu"))
        ]
        self.out = tmp / "bundles"
        self.index = tmp / "index.db"

    def seal(self) -> Path:
        (bundle,) = sealed_bundles.seal(self.paths, self.out, older_than_days=7).bundles
        return bundle

    def build(self, **kwargs: object) -> session_index.BuildStats:
        paths = [p for p in self.paths if p.exists()]
        return build_index(self.index, paths=paths, **kwargs)  # type: ignore[arg-type]

    def rows(self, sql: str) -> list[tuple]:
        with closing(session_index.open_reader(self.index)) as conn:
            return conn.execute(sql).fetchall()


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


TURNS = "SELECT citation, text FROM turns ORDER BY citation"


def test_dry_run_counts_and_removes_nothing(env: Env) -> None:
    bundle = env.seal()
    env.build()
    blocks = sum(p.stat().st_blocks * 512 for p in env.paths)

    result = prune_local_bundles([bundle], index=env.index)

    assert (result.applied, result.sessions, result.files) == (False, 2, 2)
    assert result.freed_bytes == blocks
    assert all(p.exists() for p in env.paths)
    assert env.rows("SELECT count(archived_at) FROM sessions") == [(0,)]


def test_apply_frees_the_files_and_keeps_every_citation(env: Env) -> None:
    bundle = env.seal()
    env.build()
    before = env.rows(TURNS)
    expected = prune_local_bundles([bundle], index=env.index).freed_bytes

    result = prune_local_bundles([bundle], index=env.index, apply=True)

    assert (result.sessions, result.files, result.freed_bytes) == (2, 2, expected)
    assert result.kept == {}
    assert not any(p.exists() for p in env.paths)
    assert bundle.exists()
    # An index run that is not told about the archive must not drop them, nor a rebuild.
    assert env.build().removed == 0
    assert env.build(rebuild=True, archives=[env.out]).reparsed == 2
    assert env.rows(TURNS) == before
    again = prune_local_bundles([bundle], index=env.index, apply=True)
    assert (again.sessions, again.already_gone, again.freed_bytes) == (0, 2, 0)


def test_one_bad_member_removes_nothing(env: Env) -> None:
    good = env.seal()
    env.build()
    extra = _gptme(env.tmp / "logs", "c", "find the yak")
    (bad,) = sealed_bundles.seal([extra], env.out, older_than_days=7).bundles
    env.paths.append(extra)
    env.build()
    bad.chmod(0o644)
    data = bytearray(bad.read_bytes())
    data[len(data) // 2] ^= 0xFF
    bad.write_bytes(data)

    with pytest.raises(sealed_bundles.ArchiveError, match="nothing was removed"):
        prune_local_bundles([good, bad], index=env.index, apply=True)

    assert all(p.exists() for p in env.paths)


def test_a_transcript_that_grew_after_sealing_stays(env: Env) -> None:
    bundle = env.seal()
    env.build()
    with env.paths[0].open("a") as f:
        f.write('{"role":"user","content":"later"}\n')

    result = prune_local_bundles([bundle], index=env.index, apply=True)

    assert result.sessions == 1
    assert result.kept == {str(env.paths[0]): "changed since it was sealed"}
    assert env.paths[0].exists()
    assert not env.paths[1].exists()


def test_same_stat_other_bytes_stays(env: Env) -> None:
    """Size, mtime and inode match, so only the content hash can tell."""
    bundle = env.seal()
    env.build()
    st = env.paths[0].stat()
    env.paths[0].write_text(env.paths[0].read_text().replace("zebra", "horse"))
    os.utime(env.paths[0], ns=(st.st_atime_ns, st.st_mtime_ns))

    result = prune_local_bundles([bundle], index=env.index, apply=True)

    assert list(result.kept) == [str(env.paths[0])]
    assert env.paths[0].exists()


def test_unindexed_transcript_stays(env: Env) -> None:
    bundle = env.seal()
    build_index(env.index, paths=env.paths[1:])

    result = prune_local_bundles([bundle], index=env.index, apply=True)

    assert "not indexed" in result.kept[str(env.paths[0])]
    assert env.paths[0].exists()


def test_no_index_is_an_error(env: Env) -> None:
    with pytest.raises(SessionIndexError, match="no session index"):
        prune_local_bundles([env.seal()], index=env.index, apply=True)
    assert all(p.exists() for p in env.paths)


def test_hard_links_go_together_or_not_at_all(env: Env) -> None:
    copies = env.tmp / "copies"
    copies.mkdir()
    link = copies / "a.jsonl"
    os.link(env.paths[0], link)
    bundle = env.seal()
    env.build()
    blocks = [p.stat().st_blocks * 512 for p in env.paths]

    result = prune_local_bundles([bundle], index=env.index, apply=True)
    assert "--link-dir" in result.kept[str(env.paths[0])]
    assert (result.files, result.freed_bytes) == (1, blocks[1])
    assert env.paths[0].exists() and link.exists()

    result = prune_local_bundles([bundle], index=env.index, link_dirs=[copies], apply=True)
    assert (result.sessions, result.files, result.freed_bytes) == (1, 2, blocks[0])
    assert not env.paths[0].exists() and not link.exists()


def test_two_sealed_names_of_one_inode_count_once(env: Env) -> None:
    twin = env.tmp / "logs" / "twin" / "conversation.jsonl"
    twin.parent.mkdir()
    os.link(env.paths[0], twin)
    env.paths.append(twin.resolve())
    bundle = env.seal()
    env.build()
    blocks = sum(p.stat().st_blocks * 512 for p in env.paths[:2])

    result = prune_local_bundles([bundle], index=env.index, apply=True)

    assert (result.sessions, result.files, result.freed_bytes) == (3, 3, blocks)


def test_a_link_indexed_as_an_unsealed_session_keeps_both(env: Env) -> None:
    bundle = env.seal()
    twin = env.tmp / "logs" / "twin" / "conversation.jsonl"
    twin.parent.mkdir()
    os.link(env.paths[0], twin)
    env.paths.append(twin.resolve())
    env.build()

    result = prune_local_bundles(
        [bundle], index=env.index, link_dirs=[env.tmp / "logs"], apply=True
    )

    assert "session that stays" in result.kept[str(env.paths[0])]
    assert env.paths[0].exists() and twin.exists()


def test_an_index_from_an_older_version_is_refused_and_nothing_is_removed(env: Env) -> None:
    bundle = env.seal()
    env.build()
    with closing(session_index._open_writer(env.index, False)) as conn:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'version'",
            (str(session_index.INDEX_VERSION - 1),),
        )
        conn.commit()

    for apply in (False, True):
        with pytest.raises(SessionIndexError, match="another version"):
            prune_local_bundles([bundle], index=env.index, apply=apply)

    assert all(p.exists() for p in env.paths)
    with closing(sqlite3.connect(env.index)) as conn:  # not rebuilt by the writer
        assert conn.execute("SELECT count(*) FROM sessions").fetchone() == (2,)


def test_a_file_that_cannot_be_removed_is_not_archived(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = env.seal()
    env.build()
    real = os.unlink

    def deny(path: str) -> None:
        if path == str(env.paths[0]):
            raise PermissionError(13, "Permission denied")
        real(path)

    monkeypatch.setattr(prune.os, "unlink", deny)
    result = prune_local_bundles([bundle], index=env.index, apply=True)
    monkeypatch.undo()

    assert result.kept == {str(env.paths[0]): "cannot remove: Permission denied"}
    assert result.sessions == 1
    assert env.rows("SELECT path FROM sessions WHERE archived_at IS NULL") == [(str(env.paths[0]),)]


def test_agy_companion_goes_with_its_transcript(tmp_path: Path) -> None:
    logs = tmp_path / "abc" / ".system_generated" / "logs"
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
    for f in files:
        f.write_text(json.dumps(row) + "\n")
        _age(f)
    index = tmp_path / "index.db"
    (bundle,) = sealed_bundles.seal(files[:1], tmp_path / "out", older_than_days=7).bundles
    build_index(index, paths=files[:1])

    result = prune_local_bundles([bundle], index=index, apply=True)

    assert (result.sessions, result.files, result.kept) == (1, 2, {})
    assert not any(f.exists() for f in files)


@pytest.mark.parametrize("grown", [0, 1], ids=["transcript", "companion"])
def test_agy_unit_stays_whole_when_one_file_grows_while_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grown: int
) -> None:
    logs = tmp_path / "abc" / ".system_generated" / "logs"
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
    for f in files:
        f.write_text(json.dumps(row) + "\n")
        _age(f)
    index = tmp_path / "index.db"
    (bundle,) = sealed_bundles.seal(files[:1], tmp_path / "out", older_than_days=7).bundles
    build_index(index, paths=files[:1])

    real_plan = prune._plan

    def plan_then_append(*args: object, **kwargs: object) -> prune._Plan:
        plan = real_plan(*args, **kwargs)  # type: ignore[arg-type]
        with files[grown].open("a") as f:  # a resumed agy session
            f.write(json.dumps({**row, "step_index": 1}) + "\n")
        return plan

    monkeypatch.setattr(prune, "_plan", plan_then_append)
    result = prune_local_bundles([bundle], index=index, apply=True)
    monkeypatch.undo()

    assert all(f.exists() for f in files)
    assert result.kept == dict.fromkeys(map(str, files), "changed while pruning")
    assert (result.sessions, result.files) == (0, 0)
    with closing(session_index.open_reader(index)) as conn:
        assert conn.execute("SELECT count(archived_at) FROM sessions").fetchall() == [(0,)]


def _agy_unit(tmp_path: Path) -> tuple[list[Path], Path, Path]:
    logs = tmp_path / "abc" / ".system_generated" / "logs"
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
    for f in files:
        f.write_text(json.dumps(row) + "\n")
        _age(f)
    index = tmp_path / "index.db"
    (bundle,) = sealed_bundles.seal(files[:1], tmp_path / "out", older_than_days=7).bundles
    build_index(index, paths=files[:1])
    return files, bundle, index


@pytest.mark.parametrize("failing", [0, 1], ids=["transcript", "companion"])
def test_agy_unlink_failure_never_strands_the_index_without_the_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: int
) -> None:
    files, bundle, index = _agy_unit(tmp_path)
    real = os.unlink

    def deny(path: str) -> None:
        if path == str(files[failing].resolve()):
            raise PermissionError(13, "Permission denied")
        real(path)

    monkeypatch.setattr(prune.os, "unlink", deny)
    result = prune_local_bundles([bundle], index=index, apply=True)
    monkeypatch.undo()

    with closing(session_index.open_reader(index)) as conn:
        archived = conn.execute("SELECT archived_at IS NOT NULL FROM sessions").fetchall()
    if failing == 0:  # nothing of the unit was removed, so it is not archived
        assert all(f.exists() for f in files) and archived == [(0,)]
        assert result.sessions == 0
    else:  # the transcript is gone, the bundle vouches for it, the companion is left over
        assert [f.exists() for f in files] == [False, True] and archived == [(1,)]
        assert result.sessions == 1
    assert str(files[failing].resolve()) in result.kept


def test_cli_search_and_read_work_after_prune(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    # Only these logs: every other harness default would scan the host.
    monkeypatch.setattr(session_index, "_DISCOVERERS", {})
    run_env = {
        "GPTME_SESSIONS_INDEX": str(env.index),
        "GPTME_SESSIONS_DIR": str(env.tmp / "ledger"),
    }

    def run(*args: str) -> str:
        result = CliRunner().invoke(cli, list(args), env=run_env)
        assert result.exit_code == 0, result.output
        return result.output

    bundle = env.seal()
    env.build()
    ((citation,),) = env.rows("SELECT citation FROM turns WHERE text LIKE '%zebra%'")
    before = run("search", "zebra", "--json"), run("read", citation, "--around", "1")

    assert "would remove 2 files" in run("prune", "--local-bundle", str(bundle))
    manifest = str(bundle).replace(sealed_bundles.BUNDLE_SUFFIX, sealed_bundles.MANIFEST_SUFFIX)
    assert json.loads(run("prune", "--local-bundle", manifest, "--apply", "--json"))["files"] == 2

    assert (run("search", "zebra", "--json"), run("read", citation, "--around", "1")) == before
