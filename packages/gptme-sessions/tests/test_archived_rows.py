"""Archived rows: a sealed transcript that left the disk stays indexed (gptme/gptme-contrib#3690, step 2)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import archive, session_index
from gptme_sessions.cli import cli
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


def test_corrupt_bundle_does_not_archive(env: dict) -> None:
    index = env["index"]
    build_index(index, paths=env["paths"])
    for bundle in env["bundles"].glob(f"*{archive.BUNDLE_SUFFIX}"):
        bundle.chmod(0o644)
        bundle.write_bytes(b"not an xz stream")
    env["paths"][0].unlink()

    stats = build_index(index, paths=env["paths"][1:], archives=[env["bundles"]])

    assert (stats.archived, stats.removed) == (0, 1)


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
    carry = index.with_name(index.name + session_index.CARRY_SUFFIX)
    assert session_index._park_archived(index, carry)
    assert not index.exists()

    build_index(index, rebuild=True, paths=env["paths"][1:])

    assert _citations(index, "zebra")
    assert not carry.exists()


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


def test_cli_index_archive_option(env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    # Only the --root gptme logs: every other harness default would scan the host.
    monkeypatch.setattr(session_index, "_DISCOVERERS", {})
    runner = CliRunner()
    args = ["index", "--archive", str(env["bundles"]), "--root", f"gptme={env['logs']}", "--json"]
    result = runner.invoke(cli, args, env={"GPTME_SESSIONS_INDEX": str(env["index"])})
    assert result.exit_code == 0, result.output
    env["paths"][0].unlink()
    result = runner.invoke(cli, args, env={"GPTME_SESSIONS_INDEX": str(env["index"])})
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
