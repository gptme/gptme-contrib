"""A forked Claude Code session copies rows under its own ``sessionId``.

Unlike a resumed transcript, nothing in the copied rows names the session they
came from: only their ``uuid`` is unchanged.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import pytest

from aw_watcher_agent import cc_tailer, cli, core
from aw_watcher_agent.client import AWClient


def _dt(clock: str) -> datetime:
    return datetime.fromisoformat(f"2026-11-10T{clock}:00+00:00")


class _Client(AWClient):
    def __init__(self):
        super().__init__("http://test")
        self.posted: list = []

    def ensure_bucket(self, bid, etype, client_name, host):
        return True

    def post_event(self, bucket_id, event):
        self.posted.append(event)
        return len(self.posted)


class _Tailer:
    """Runs ``tail-claude-code`` over transcripts in the order a test gives."""

    def __init__(self, tmp_path: Path, monkeypatch, capsys):
        self.client = _Client()
        self.now = _dt("23:00")
        self._tmp_path = tmp_path
        self._monkeypatch = monkeypatch
        self._capsys = capsys
        tailer = self

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return tailer.now

        monkeypatch.setattr(core, "state_dir", lambda: tmp_path / "state")
        monkeypatch.setattr(cc_tailer, "datetime", _Clock)
        monkeypatch.setattr(cli, "AWClient", lambda *args, **kwargs: self.client)

    def write(self, session: str, *rows: tuple[str, object]) -> Path:
        """Write ``(clock, uuid)`` rows, all carrying the transcript's own session id."""
        path = self._tmp_path / f"{session}.jsonl"
        lines = []
        for clock, uuid in rows:
            row: dict[str, object] = {
                "type": "user",
                "timestamp": _dt(clock).isoformat(),
                "sessionId": session,
                "cwd": "/work/proj",
            }
            if uuid is not None:
                row["uuid"] = uuid
            lines.append(json.dumps(row))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def scan(self, *paths: Path) -> list[tuple[str, str, float]]:
        """Scan ``paths`` and return the ``(session, start, minutes)`` posted by this run."""
        self._monkeypatch.setattr(cc_tailer, "transcripts", lambda: list(paths))
        return self._run("tail-claude-code", "--hostname", "host")

    def tail_file(self, path: Path) -> list[tuple[str, str, float]]:
        return self._run("tail-claude-code", "--hostname", "host", "--file", str(path))

    def cursor(self, path: Path) -> Path:
        return cc_tailer._cursor_path(path, self.client.server, "host")

    def _run(self, *argv: str) -> list[tuple[str, str, float]]:
        before = len(self.client.posted)
        status = cli.main(["--strict", *argv])
        assert status == 0, self._capsys.readouterr().err
        return [
            (
                event.data["session_id"],
                datetime.fromisoformat(event.timestamp).strftime("%H:%M"),
                event.duration / 60,
            )
            for event in self.client.posted[before:]
        ]


@pytest.fixture
def tailer(tmp_path, monkeypatch, capsys):
    return _Tailer(tmp_path, monkeypatch, capsys)


SHARED = (("09:00", "a"), ("09:10", "b"), ("10:00", "c"), ("10:05", "d"))
SHARED_BLOCKS = [("original", "09:00", 10), ("original", "10:00", 5)]


def test_fork_posts_only_its_own_rows(tailer):
    original = tailer.write("original", *SHARED)
    # The fork goes on 7 min after the last copied row, within the same idle gap.
    fork = tailer.write("fork", *SHARED, ("10:12", "e"), ("10:20", "f"), ("12:00", "g"))

    assert tailer.scan(original, fork) == [
        *SHARED_BLOCKS,
        ("fork", "10:12", 8),
        ("fork", "12:00", 0),
    ]
    assert tailer.scan(original, fork) == []


def test_fork_created_between_runs_is_not_reposted(tailer):
    original = tailer.write("original", *SHARED)
    assert tailer.scan(original) == SHARED_BLOCKS

    # The original goes on after the fork, so it can be listed last.
    original = tailer.write("original", *SHARED, ("13:00", "h"))
    fork = tailer.write("fork", *SHARED, ("12:00", "g"))
    assert sorted(tailer.scan(fork, original)) == [("fork", "12:00", 0), ("original", "13:00", 0)]
    assert tailer.scan(fork, original) == []


def test_rows_of_an_abandoned_branch_stay_with_the_original(tailer):
    # A fork copies one branch of the conversation, so the original can own rows
    # that are older than the last copied one.
    original = tailer.write("original", ("09:00", "a"), ("11:00", "abandoned"), ("13:00", "b"))
    fork = tailer.write("fork", ("09:00", "a"), ("13:00", "b"), ("15:00", "c"))

    assert tailer.scan(fork, original) == [
        ("fork", "09:00", 0),
        ("fork", "13:00", 0),
        ("fork", "15:00", 0),
        ("original", "11:00", 0),
    ]
    assert tailer.scan(original, fork) == []


def test_owner_of_shared_rows_does_not_change_while_its_block_is_open(tailer):
    original = tailer.write("original", ("09:00", "a"), ("11:00", "abandoned"))
    fork = tailer.write("fork", ("09:00", "a"), ("09:10", "b"))
    tailer.now = _dt("09:20")
    assert tailer.scan(fork, original) == []

    tailer.now = _dt("23:00")
    assert tailer.scan(original, fork) == [("original", "11:00", 0), ("fork", "09:00", 10)]


@pytest.mark.parametrize("own_rows", [(), (("12:00", "g"),)])
def test_fork_outlives_the_original_transcript(tailer, own_rows):
    # Claude Code deletes old transcripts, so the fork can be the only copy left.
    original = tailer.write("original", *SHARED)
    fork = tailer.write("fork", *SHARED, *own_rows)
    tailer.scan(original, fork)
    original.unlink()

    assert tailer.scan(fork) == []
    fork = tailer.write("fork", *SHARED, *own_rows, ("14:00", "i"))
    second_fork = tailer.write("second-fork", *SHARED, ("16:00", "j"))
    assert tailer.scan(second_fork, fork) == [("fork", "14:00", 0), ("second-fork", "16:00", 0)]


def test_cursor_from_an_older_version_keeps_working(tailer):
    original = tailer.write("original", *SHARED)
    fork = tailer.write("fork", *SHARED)
    tailer.scan(original)
    tailer.scan(fork)
    for path in (original, fork):
        cursor = json.loads(tailer.cursor(path).read_text(encoding="utf-8"))
        cursor.pop("copied_uuids", None)
        cursor["emitted_blocks"] = 2
        cursor["prefix_digest"] = cc_tailer._prefix_digests(
            cc_tailer.parse_session(path.read_text(encoding="utf-8").splitlines())
        )[1]
        tailer.cursor(path).write_text(json.dumps(cursor), encoding="utf-8")

    fork = tailer.write("fork", *SHARED, ("12:00", "g"))
    assert tailer.scan(original, fork) == [("fork", "12:00", 0)]


def test_rows_without_uuid_are_never_treated_as_copies(tailer):
    first = tailer.write("first", ("09:00", None))
    second = tailer.write("second", ("09:00", None))
    assert tailer.scan(first, second) == [("first", "09:00", 0), ("second", "09:00", 0)]


def test_transcript_locked_by_another_run_still_claims_its_rows(tailer):
    original = tailer.write("original", *SHARED)
    tailer.now = _dt("09:20")
    assert tailer.scan(original) == []

    tailer.now = _dt("23:00")
    fork = tailer.write("fork", *SHARED, ("12:00", "g"))
    lock = sqlite3.connect(tailer.cursor(original).with_suffix(".lock.sqlite3"))
    try:
        lock.execute("BEGIN IMMEDIATE")
        assert tailer.scan(original, fork) == [("fork", "12:00", 0)]
    finally:
        lock.close()
    assert tailer.scan(original, fork) == SHARED_BLOCKS


def test_rows_are_not_lost_when_the_original_cannot_be_checkpointed(tailer, monkeypatch):
    original = tailer.write("original", *SHARED)
    fork = tailer.write("fork", *SHARED, ("12:00", "g"))
    write_emitted = cc_tailer._write_emitted

    def failing_write(transcript, *args, **kwargs):
        if transcript == original:
            raise PermissionError("cursor is in use")
        write_emitted(transcript, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cc_tailer, "_write_emitted", failing_write)
        with pytest.raises(AssertionError, match="cursor is in use"):
            tailer.scan(original, fork)
    tailer.scan(original, fork)
    assert [event.duration / 60 for event in tailer.client.posted] == [10, 5, 0]


def test_fork_first_seen_before_its_rows_are_written(tailer):
    original = tailer.write("original", *SHARED)
    fork = tailer.write("fork")
    assert tailer.scan(original, fork) == SHARED_BLOCKS

    fork = tailer.write("fork", *SHARED, ("12:00", "g"))
    assert tailer.scan(original, fork) == [("fork", "12:00", 0)]


def test_overlapping_first_scan_does_not_post_shared_rows_twice(tailer, monkeypatch):
    original = tailer.write("original", *SHARED)
    fork = tailer.write("fork", *SHARED, ("12:00", "g"))
    write_emitted = cc_tailer._write_emitted
    overlapping = []

    def write_after_another_scan(*args, **kwargs):
        # The original is locked and has no cursor yet when the other scan starts.
        monkeypatch.setattr(cc_tailer, "_write_emitted", write_emitted)
        overlapping.append(tailer.scan(original, fork))
        write_emitted(*args, **kwargs)

    monkeypatch.setattr(cc_tailer, "_write_emitted", write_after_another_scan)
    tailer.scan(original, fork)
    assert overlapping == [[]]
    assert [event.duration / 60 for event in tailer.client.posted] == [10, 5, 0]


@pytest.mark.parametrize("uuid", [["a"], {"a": 1}])
def test_row_with_an_unusable_uuid_does_not_stop_the_scan(tailer, uuid):
    odd = tailer.write("odd", ("09:00", uuid))
    good = tailer.write("good", ("10:00", "b"))
    assert tailer.scan(odd, good) == [("odd", "09:00", 0), ("good", "10:00", 0)]
    assert tailer.tail_file(odd) == []


def test_unverifiable_cursor_still_claims_its_rows(tailer, capsys):
    original = tailer.write("original", *SHARED)
    fork = tailer.write("fork", *SHARED, ("12:00", "g"))
    tailer.cursor(original).parent.mkdir(parents=True)
    tailer.cursor(original).write_text(
        '{"emitted_blocks": 0, "copied_uuids": "a"}', encoding="utf-8"
    )
    with pytest.raises(AssertionError, match="copied_uuids"):
        tailer.scan(original, fork)
    assert [event.data["session_id"] for event in tailer.client.posted] == ["fork"]


def test_explicit_file_is_processed_as_given(tailer):
    original = tailer.write("original", *SHARED)
    fork = tailer.write("fork", *SHARED)
    assert tailer.scan(original) == SHARED_BLOCKS
    assert tailer.tail_file(fork) == [("fork", "09:00", 10), ("fork", "10:00", 5)]


@pytest.mark.skipif(
    not hasattr(os.stat_result, "st_birthtime"), reason="no creation time on this platform"
)
def test_transcripts_are_listed_by_creation_not_last_write(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    project = tmp_path / "projects" / "-work-proj"
    project.mkdir(parents=True)
    original, fork = project / "original.jsonl", project / "fork.jsonl"
    original.write_text("", encoding="utf-8")
    time.sleep(0.05)
    fork.write_text("", encoding="utf-8")
    later = fork.stat().st_mtime + 3600
    os.utime(original, (later, later))
    assert cc_tailer.transcripts() == [original, fork]
