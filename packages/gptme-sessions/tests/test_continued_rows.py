"""A UUID session can resume into an empty file after seal and prune."""

from __future__ import annotations

import json
import multiprocessing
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
from gptme_sessions.session_index import SessionIndexError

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


def _prune_killed_at(step: str, bundle: Path, index: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prune in a child that dies at *step* as by SIGKILL: no handler of ours runs."""
    from gptme_sessions import prune

    with monkeypatch.context() as patch:
        patch.setattr(prune, step, lambda *args: os._exit(9))
        child = multiprocessing.get_context("fork").Process(
            target=prune_local_bundles, args=([bundle],), kwargs={"index": index, "apply": True}
        )
        child.start()
        child.join(30)
    assert child.exitcode == 9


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


def test_restoring_the_original_after_a_renderer_change_doubles_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    real = session_index.render_turn
    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + real(msg))
    _write(path, "find the zebra", 0)
    _write(path, "zebra found", 1, append=True)
    _write(path, "find the walrus", 2, append=True)
    session_index.build_index(index, paths=[path], archives=[bundles])
    assert [text for _, text in _turns(index)] == [
        "v2 find the zebra",
        "v2 zebra found",
        "v2 find the walrus",
    ]


@pytest.mark.parametrize("minute", [2, 3])
@pytest.mark.parametrize("rebuild", [False, True])
def test_interrupted_second_prune_does_not_promote_live_turns_permanently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minute: int, rebuild: bool
) -> None:
    from gptme_sessions import prune

    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles

    def fail(*args: object) -> None:
        raise RuntimeError("after durable marks, before unlink")

    monkeypatch.setattr(prune, "_remove", fail)
    with pytest.raises(RuntimeError, match="durable marks"):
        prune_local_bundles([bundle], index=index, apply=True)
    assert path.exists()
    _write(path, "find the lynx", minute)
    session_index.build_index(index, paths=[path], rebuild=rebuild)
    assert _turns(index)[:2] == before[:2]
    assert [text for _, text in _turns(index)[2:]] == ["find the lynx"]


@pytest.mark.parametrize("rebuild", [False, True])
def test_intent_of_a_killed_prune_is_void_once_the_file_is_seen_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rebuild: bool
) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
    _prune_killed_at("_remove", bundle, index, monkeypatch)
    assert path.exists()
    session_index.build_index(index, paths=[path], rebuild=rebuild)
    _write(path, "find the lynx", 3)
    session_index.build_index(index, paths=[path])
    assert _turns(index)[:2] == before[:2]
    assert [text for _, text in _turns(index)[2:]] == ["find the lynx"]


def test_session_resumed_while_prune_is_still_running_keeps_its_old_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is back before prune settles its marks, so existence proves nothing."""
    from gptme_sessions import prune

    path = tmp_path / "logs" / f"{SID}.jsonl"
    index, bundles = tmp_path / "index.db", tmp_path / "bundles"
    _write(path, "find the zebra", 0)
    session_index.build_index(index, paths=[path])
    for minute, text in ((1, "find the walrus"), (2, "find the otter")):
        (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
        with monkeypatch.context() as patch:
            patch.setattr(
                prune, "_restore_manifests", lambda _, m=minute, t=text: _write(path, t, m)
            )
            assert prune_local_bundles([bundle], index=index, apply=True).sessions == 1
        session_index.build_index(index, paths=[path], archives=[bundles])
    assert [text for _, text in _turns(index)] == [
        "find the zebra",
        "find the walrus",
        "find the otter",
    ]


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


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("with_archives", [False, True])
def test_deleting_an_unsealed_suffix_drops_only_that_suffix(
    tmp_path: Path, rebuild: bool, with_archives: bool
) -> None:
    """A user who deletes a resumed transcript gets its text out of the index."""
    path, index, bundles = _pruned(tmp_path)
    before = _turns(index)
    archives = [bundles] if with_archives else None
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    saved = tmp_path / "saved"
    path.rename(saved)
    result = session_index.build_index(index, paths=[], archives=archives, rebuild=rebuild)
    assert result.unverified == 0
    assert _turns(index) == before
    with closing(sqlite3.connect(index)) as conn:
        assert conn.execute(
            "SELECT count(*) FROM turns_fts WHERE turns_fts MATCH 'walrus'"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT turn_count, archived_prefix, last_activity, archived_at NOT LIKE 'unverified:%'"
            " FROM sessions"
        ).fetchone() == (2, 2, "2026-03-01T10:01:00+00:00", 1)
    # The same file moved back, inode and mtime intact, is not "unchanged".
    saved.rename(path)
    session_index.build_index(index, paths=[path], archives=archives)
    assert [text for _, text in _turns(index)] == [t for _, t in before] + ["find the walrus"]


def test_missing_suffix_with_an_unreadable_bundle_is_kept_as_unverified(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
    good = bundle.read_bytes()
    bundle.chmod(0o644)
    bundle.write_bytes(b"damaged")
    path.unlink()
    assert session_index.build_index(index, paths=[], archives=[bundles]).unverified == 1
    # Kept by a run without archives too, and verified by the first that can.
    session_index.build_index(index, paths=[])
    assert _turns(index) == before
    bundle.write_bytes(good)
    result = session_index.build_index(index, paths=[], archives=[bundles])
    assert (result.archived, result.unverified) == (1, 0)
    assert _turns(index) == before


@pytest.mark.parametrize("rebuild", [False, True])
def test_unmounted_archive_does_not_drop_a_missing_suffix(tmp_path: Path, rebuild: bool) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    path.unlink()
    (tmp_path / "usb").mkdir()
    with pytest.raises(SessionIndexError, match="drive mounted"):
        session_index.build_index(index, paths=[], archives=[tmp_path / "usb"], rebuild=rebuild)
    assert _turns(index) == before


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("minute", [5, 3, 1])  # later, or not: queued message, clock skew
def test_crash_after_unlink_still_recognizes_the_next_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minute: int, rebuild: bool
) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 4)
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
    _prune_killed_at("_restore_manifests", bundle, index, monkeypatch)
    assert not path.exists()
    with closing(sqlite3.connect(index)) as conn:
        assert conn.execute("SELECT prune_prefix FROM sessions").fetchone() == (3,)
    # No open handle prevents inode reuse. Recovery uses durable prune intent,
    # not a difference in inode numbers.
    _write(path, "find the otter", minute)
    session_index.build_index(index, paths=[path], rebuild=rebuild)
    assert _turns(index)[:3] == before
    assert [text for _, text in _turns(index)[3:]] == ["find the otter"]


@pytest.mark.parametrize("stamped", [True, False])
@pytest.mark.parametrize("rebuild", [False, True])
def test_append_after_a_prune_killed_before_unlink_duplicates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rebuild: bool, stamped: bool
) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    if not stamped:
        _restamp(path, None)
        old = time.time() - 30 * 86400
        os.utime(path, (old, old))
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
    _prune_killed_at("_remove", bundle, index, monkeypatch)
    _write(path, "find the otter", 3, append=True)
    session_index.build_index(index, paths=[path], rebuild=rebuild)
    assert _turns(index)[:3] == before
    assert [text for _, text in _turns(index)[3:]] == ["find the otter"]
    with closing(sqlite3.connect(index)) as conn:
        assert conn.execute("SELECT archived_prefix, prune_prefix FROM sessions").fetchone() == (
            2,
            None,
        )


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


def _restamp(path: Path, timestamp: str | None) -> None:
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        row.pop("timestamp", None)
        if timestamp:
            row["timestamp"] = timestamp
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("timestamp", ["2026-03-01T10:00:30Z", None])
def test_first_continuation_does_not_depend_on_the_clock(
    tmp_path: Path, timestamp: str | None, rebuild: bool
) -> None:
    """A queued message is stamped before the last sealed turn; some rows have no stamp."""
    path, index, bundles = _pruned(tmp_path)
    before = _turns(index)
    _write(path, "find the walrus", 2)
    _restamp(path, timestamp)
    session_index.build_index(index, paths=[path], archives=[bundles], rebuild=rebuild)
    assert _turns(index)[:2] == before
    assert [text for _, text in _turns(index)[2:]] == ["find the walrus"]


def test_recreated_file_without_turns_keeps_the_archived_ones(tmp_path: Path) -> None:
    path, index, bundles = _pruned(tmp_path)
    before = _turns(index)
    path.write_text(json.dumps({"type": "summary", "summary": "x", "pad": "x" * 6000}) + "\n")
    session_index.build_index(index, paths=[path], archives=[bundles])
    assert _turns(index) == before
    _write(path, "find the walrus", 2, append=True)
    session_index.build_index(index, paths=[path], archives=[bundles])
    assert _turns(index)[:2] == before
    assert [text for _, text in _turns(index)[2:]] == ["find the walrus"]


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("continued", [False, True])
@pytest.mark.parametrize("timestamped", [False, True])
def test_restored_history_is_not_doubled_or_truncated(
    tmp_path: Path, rebuild: bool, partial: bool, continued: bool, timestamped: bool
) -> None:
    path, index = tmp_path / "logs" / f"{SID}.jsonl", tmp_path / "index.db"
    bundles = tmp_path / "bundles"
    _write(path, "find the zebra", 0)
    _write(path, "zebra found", 1, append=True)
    if not timestamped:
        _restamp(path, None)
    old = time.time() - 30 * 86400
    os.utime(path, (old, old))
    original = path.read_text()
    session_index.build_index(index, paths=[path])
    before = _turns(index)
    (bundle,) = archive.seal([path], bundles, older_than_days=7).bundles
    assert prune_local_bundles([bundle], index=index, apply=True).files == 1
    if continued:
        _write(path, "find the walrus", 2)
        if not timestamped:
            _restamp(path, None)
        session_index.build_index(index, paths=[path], archives=[bundles])
        assert [text for _, text in _turns(index)] == [t for _, t in before] + ["find the walrus"]
    # Restore the complete prefix or just its final turn, followed by new text.
    path.write_text(original.splitlines(keepends=True)[-1] if partial else original)
    _write(path, "find the otter", 3, append=True)
    if not timestamped:
        _restamp(path, None)
    session_index.build_index(index, paths=[path], rebuild=rebuild)
    assert _turns(index)[:2] == before
    assert [text for _, text in _turns(index)[2:]] == ["find the otter"]
    session_index.build_index(index, paths=[path])
    assert [text for _, text in _turns(index)[2:]] == ["find the otter"]


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("timestamped", [False, True])
def test_partial_restore_after_killed_second_prune_preserves_whole_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rebuild: bool, timestamped: bool
) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    _write(path, "find the otter", 3, append=True)
    if not timestamped:
        _restamp(path, None)
    last_turn = path.read_text().splitlines(keepends=True)[-1]
    old = time.time() - 30 * 86400
    os.utime(path, (old, old))
    session_index.build_index(index, paths=[path], archives=[bundles])
    before = _turns(index)
    second = archive.seal([path], bundles, older_than_days=7).bundles[0]
    _prune_killed_at("_restore_manifests", second, index, monkeypatch)
    assert not path.exists()
    path.write_text(last_turn)
    _write(path, "find the lynx", 4, append=True)
    if not timestamped:
        _restamp(path, None)
    session_index.build_index(index, paths=[path], archives=[bundles], rebuild=rebuild)
    assert _turns(index)[:4] == before
    assert [text for _, text in _turns(index)[4:]] == ["find the lynx"]


def test_continuation_indexes_tool_reference_with_concrete_turn_number(tmp_path: Path) -> None:
    from gptme_sessions.github_refs import extract_transcript_refs
    from gptme_sessions.transcript import read_transcript

    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    record = {
        "type": "assistant",
        "sessionId": SID,
        "timestamp": "2026-03-01T10:03:00Z",
        "message": {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "call_pr",
                    "name": "Bash",
                    "input": {"command": "gh pr view 4179 --repo gptme/gptme-contrib"},
                }
            ],
        },
    }
    with path.open("a") as stream:
        stream.write(json.dumps(record) + "\n")
    refs = extract_transcript_refs(read_transcript(path))
    assert refs and all(type(ref.seq) is int for ref in refs)
    assert session_index.build_index(index, paths=[path], archives=[bundles]).indexed == 1
    with closing(sqlite3.connect(index)) as conn:
        assert conn.execute("SELECT seq FROM session_refs").fetchall() == [
            (ref.seq + 2,) for ref in refs
        ]
    assert [text for _, text in _turns(index)[:2]] == ["find the zebra", "zebra found"]


@pytest.mark.parametrize("operation", ["search", "read"])
def test_scoped_api_refuses_combined_coordinates(tmp_path: Path, operation: str) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)
    session_index.build_index(index, paths=[path], archives=[bundles])
    sources = {path: session_index.source_fingerprint(path)}
    # The unscoped snapshot retains its combined history and stable citations.
    result = session_index.search_index("walrus", path=index)
    assert result.results[0].snippets[0].citation == f"{SID}:2"
    with pytest.raises(SessionIndexError, match="continued archived session"):
        if operation == "search":
            session_index.search_index("walrus", path=index, sources=sources)
        else:
            session_index.read_turns(f"{path}:2", path=index, sources=sources)


def test_restored_session_without_timestamps_is_not_doubled(tmp_path: Path) -> None:
    path, index = tmp_path / "logs" / f"{SID}.jsonl", tmp_path / "index.db"
    _write(path, "find the zebra", 0)
    _restamp(path, None)
    old = time.time() - 30 * 86400
    os.utime(path, (old, old))
    content = path.read_text()
    session_index.build_index(index, paths=[path])
    before = _turns(index)
    (bundle,) = archive.seal([path], tmp_path / "bundles", older_than_days=7).bundles
    assert prune_local_bundles([bundle], index=index, apply=True).files == 1
    path.write_text(content)
    session_index.build_index(index, paths=[path])
    assert _turns(index) == before and len(before) == 1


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


def test_upgrade_renders_the_archived_prefix_with_the_current_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, index, bundles = _pruned(tmp_path)
    _write(path, "find the walrus", 2)  # back on disk, not indexed yet
    real = session_index.render_turn
    monkeypatch.setattr(session_index, "INDEX_VERSION", session_index.INDEX_VERSION + 1)
    monkeypatch.setattr(session_index, "render_turn", lambda msg: "v2 " + real(msg))
    stats = session_index.build_index(index, paths=[path], archives=[bundles])
    assert stats.reparsed == 1
    assert [text for _, text in _turns(index)] == [
        "v2 find the zebra",
        "v2 zebra found",
        "v2 find the walrus",
    ]
