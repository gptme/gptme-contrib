"""``tail-codex`` without ``--file`` follows every session, each call once."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aw_watcher_agent import cli, core, tailer
from aw_watcher_agent.client import AWClientError, AWConnectionError


class Server:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.error: Exception | None = None
        self.reject: str | None = None

    def ensure_bucket(self, *args):
        return False

    def heartbeat(self, bucket_id, event, pulsetime):
        if self.error:
            raise self.error
        if event.data["tool"] == self.reject:
            raise AWClientError("rejected")
        self.calls.append((event.data["session_id"], event.data["tool"]))
        return len(self.calls)


@pytest.fixture
def server(tmp_path, monkeypatch):
    fake = Server()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(cli, "AWClient", lambda url: fake)
    return fake


def rollout(
    session: str,
    tools: list[str],
    *,
    age: float = 0,
    parent: str | None = None,
    pending: tuple[str, ...] = (),
    started: datetime | None = None,
    own_from: int | None = None,
) -> Path:
    """Write a rollout whose calls use their tool name as call id."""
    stamp = (started or datetime(2026, 12, 31, 9, tzinfo=timezone.utc)).isoformat()
    meta: dict[str, object] = {"id": session}
    if parent:
        meta["forked_from_id"] = parent
    if own_from is not None:
        meta["subagent_history_start_ordinal"] = own_from
    rows = [("session_meta", meta)]
    for tool in tools:
        rows.append(("response_item", {"type": "function_call", "name": tool, "call_id": tool}))
        if tool not in pending:
            rows.append(("response_item", {"type": "function_call_output", "call_id": tool}))
    path = tailer.default_sessions_dir() / "2026/12/31" / f"rollout-2026-12-31-{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            json.dumps({"timestamp": stamp, "ordinal": i, "type": kind, "payload": payload}) + "\n"
            for i, (kind, payload) in enumerate(rows)
        )
    )
    os.utime(path, (time.time() - age,) * 2)
    return path


def scan(*flags: str) -> int:
    return cli.main([*flags, "tail-codex", "--hostname", "h"])


def first_scan_long_ago() -> None:
    """Run the first scan, and date it before any file a test writes."""
    scan()
    record = tailer._scan_path(tailer.default_sessions_dir(), ".json")
    state = json.loads(record.read_text())
    record.write_text(json.dumps({**state, "first": [0, state["first"][1]]}))


def test_first_scan_takes_only_the_latest_rollout(server):
    rollout("old", ["a"], age=7200)
    rollout("new", ["b"])
    assert scan() == 0
    assert server.calls == [("new", "b")]


def test_rollouts_left_out_by_the_first_scan_stay_out(server):
    """Also when they were written within the time held calls are looked at again."""
    rollout("earlier", ["a"], age=300)
    rollout("latest", ["b"], age=60)
    scan()
    scan()
    assert server.calls == [("latest", "b")]
    rollout("earlier", ["a", "c"])  # resumed
    scan()
    assert server.calls == [("latest", "b"), ("earlier", "a"), ("earlier", "c")]


def test_end_of_a_session_is_posted_after_a_newer_one_started(server):
    rollout("one", ["a"], age=3600)
    scan()
    rollout("one", ["a", "b"], age=1)
    rollout("two", ["c"])
    scan()
    scan()
    assert server.calls == [("one", "a"), ("one", "b"), ("two", "c")]


def test_sessions_started_after_an_empty_first_scan_are_all_posted(server):
    assert scan() == 0
    rollout("one", ["a"])
    rollout("two", ["b"])
    scan()
    assert sorted(server.calls) == [("one", "a"), ("two", "b")]


def test_lost_connection_repeats_the_whole_scan_later(server):
    rollout("one", ["a"], age=7200)
    first_scan_long_ago()
    rollout("two", ["b"], age=2)
    rollout("three", ["c"], age=1)
    server.error = AWConnectionError("refused")
    assert scan("--strict") == 1
    server.error = None
    # Much later: the age of the files alone would no longer select them.
    for path in tailer.default_sessions_dir().rglob("*.jsonl"):
        os.utime(path, (time.time() - 7200,) * 2)
    scan()
    assert sorted(server.calls) == [("one", "a"), ("three", "c"), ("two", "b")]


def test_failed_rollout_is_retried_without_stopping_the_others(server, capsys):
    first_scan_long_ago()
    bad = rollout("bad", ["x"], age=2)
    rollout("good", ["a"])
    server.reject = "x"
    assert scan("--strict") == 1
    assert bad.name in capsys.readouterr().err
    assert server.calls == [("good", "a")]
    os.utime(bad, (time.time() - 7200,) * 2)
    server.reject = None
    assert scan("--strict") == 0
    assert server.calls == [("good", "a"), ("bad", "x")]


@pytest.mark.parametrize(
    "content",
    [
        "{",
        "[]",
        '{"since": 1}',
        # ``first`` shorter than [time, path] used to raise IndexError out of main().
        '{"since": 1, "unfinished": [], "first": []}',
        '{"since": 1, "unfinished": [], "first": [0]}',
        # A string ``unfinished`` is one character per pending path, so retries vanish.
        '{"since": 1, "unfinished": "left.jsonl", "first": [1, "kept"]}',
        # float("NaN") and float("Infinity") succeed, then every mtime comparison
        # is false and the scan replaces the record with a new watermark.
        '{"since":"NaN","unfinished":[],"first":[0,""]}',
        '{"since":NaN,"unfinished":[],"first":[0,""]}',
        '{"since":"Infinity","unfinished":[],"first":[0,""]}',
        '{"since":1,"unfinished":[],"first":["NaN","kept"]}',
        '{"since":1,"unfinished":[],"first":["-Infinity","kept"]}',
    ],
)
@pytest.mark.parametrize("strict", [False, True])
def test_unreadable_scan_record_is_kept_and_named(server, capsys, content, strict):
    """Taking it for a first scan would forget the rollouts still to be retried."""
    rollout("one", ["a"])
    record = tailer._scan_path(tailer.default_sessions_dir(), ".json")
    record.parent.mkdir(parents=True)
    record.write_text(content)
    assert scan(*(("--strict",) if strict else ())) == int(strict)
    err = capsys.readouterr().err
    assert str(record) in err
    assert "delete it to start over" in err
    assert record.read_text() == content
    assert server.calls == []


def test_scan_record_that_cannot_be_opened_is_kept(server, capsys):
    rollout("one", ["a"])
    record = tailer._scan_path(tailer.default_sessions_dir(), ".json")
    record.mkdir(parents=True)  # any OSError other than "not found"
    assert scan("--strict") == 1
    assert record.is_dir()
    assert server.calls == []


def test_held_call_is_posted_without_another_write(server):
    """A call without output is held for ORPHAN_GRACE, and its file may never change again."""
    started = datetime.now(timezone.utc) - timedelta(minutes=9)
    first_scan_long_ago()
    rollout("one", ["slow", "b"], pending=("slow",), started=started, age=9 * 60)
    scan()
    assert server.calls == []
    # Two minutes pass: move every recorded time back instead of the clock.
    started -= timedelta(minutes=2)
    rollout("one", ["slow", "b"], pending=("slow",), started=started, age=11 * 60)
    record = tailer._scan_path(tailer.default_sessions_dir(), ".json")
    state = json.loads(record.read_text())
    record.write_text(json.dumps({**state, "since": state["since"] - 120}))
    scan()
    assert server.calls == [("one", "slow"), ("one", "b")]


@pytest.mark.parametrize("explicit", [False, True])
def test_calls_copied_into_a_fork_are_left_out(server, explicit):
    first_scan_long_ago()
    parent = rollout("parent", ["a", "spawn"], pending=("spawn",), age=3)
    # The spawning call has no output in the copy, which must not hold the fork back.
    now = datetime.now(timezone.utc)
    fork = rollout(
        "fork", ["a", "spawn", "own"], parent="parent", pending=("spawn",), started=now, age=1
    )
    nested = rollout("nested", ["a", "own", "deep"], parent="fork", started=now)
    if explicit:
        for path in (parent, fork, nested):
            assert cli.main(["tail-codex", "--hostname", "h", "--file", str(path)]) == 0
    else:
        scan()
    assert server.calls == [("parent", "a"), ("fork", "own"), ("nested", "deep")]


def test_cursor_on_a_copied_call_still_continues(server):
    """Earlier versions posted the copies, so a cursor can point at one."""
    rollout("parent", ["a", "b"], age=7200)
    fork = rollout("fork", ["a", "b", "own"], parent="parent")
    tailer._write_cursor(fork, 0, "2026-12-31T09:00:00Z", "a")
    scan()
    assert server.calls == [("fork", "own")]


def test_fork_without_its_parent_is_posted_as_it_is(server):
    rollout("fork", ["a", "own"], parent="gone")
    scan()
    assert server.calls == [("fork", "a"), ("fork", "own")]


@pytest.mark.parametrize("numbered", [True, False])
def test_sub_agent_says_itself_where_its_work_starts(server, numbered):
    path = rollout("fork", ["a", "own"], parent="gone", own_from=3)
    if not numbered:
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for row in rows:
            del row["ordinal"]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    scan()
    assert server.calls == [("fork", "own")]


@pytest.mark.parametrize("explicit", [False, True])
def test_second_run_at_the_same_time_is_skipped(server, capsys, explicit):
    path = rollout("one", ["a"])
    extra = ["--file", str(path)] if explicit else []
    with tailer.scan_lock(tailer.default_sessions_dir()) as acquired:
        assert acquired
        assert cli.main(["tail-codex", "--hostname", "h", *extra]) == 0
        # The running scan covers a second scan, but not a file named by hand.
        assert cli.main(["--strict", "tail-codex", "--hostname", "h", *extra]) == int(explicit)
    assert server.calls == []
    assert "another tail-codex is running" in capsys.readouterr().err
    assert core.state_dir().exists()
