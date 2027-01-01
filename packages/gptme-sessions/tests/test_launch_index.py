"""Launch ledgers in the index: ``launches`` table, transcript links, ``launches`` command.

The ledgers come from the real ``run_launch`` wrapper around a stub program, and the
index is built and read through the real CLI, so a field the wrapper writes and the
index does not read shows up here.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import launch_index, lineage, session_index
from gptme_sessions.launch import (
    _CALLER_ENV_VARS,
    append_launch_event,
    read_launch_events,
    run_launch,
)
from gptme_sessions.reader_cli import cli

STAMP = "2026-03-01T10:00:00Z"
PARENT = "11111111-1111-4111-8111-111111111111"
CHILD = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
HOST = "here"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name, sub in (
        ("CLAUDE_HOME", "claude"),
        ("CODEX_HOME", "codex"),
        ("GPTME_LOGS_DIR", "gptme"),
        ("COPILOT_STATE_DIR", "copilot"),
        ("AGY_BRAIN_DIR", "agy"),
        ("PI_CODING_AGENT_DIR", "pi"),
    ):
        (tmp_path / sub).mkdir()
        monkeypatch.setenv(name, str(tmp_path / sub))
    monkeypatch.delenv("CODEX_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("GPTME_SESSIONS_INDEX", str(tmp_path / "index" / "index.db"))
    monkeypatch.setenv("GPTME_SESSIONS_LAUNCH_LEDGER", str(tmp_path / "launches.jsonl"))
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(tmp_path / "no-config.toml"))
    monkeypatch.setattr(lineage, "host_name", lambda: HOST)
    (tmp_path / "records").mkdir()
    for name in list(os.environ):
        if name in {n for n, _ in _CALLER_ENV_VARS} or name.startswith(
            ("GPTME_SESSIONS_CALLER_", "GPTME_SESSIONS_LAUNCH_ID", "GPTME_SESSIONS_LAUNCH_F")
        ):
            monkeypatch.delenv(name)
    return tmp_path


def _write(path: Path, *rows: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def _claude(projects: Path, session: str, text: str = "main work") -> Path:
    row = {"type": "user", "sessionId": session, "timestamp": STAMP, "cwd": "/home/me/repo"}
    message = {"role": "user", "content": f"{text} " * 600}
    return _write(projects / "-repo" / f"{session}.jsonl", {**row, "message": message})


def _codex(root: Path, thread: str, source: object = "cli") -> Path:
    meta = {"id": thread, "originator": "codex_cli_rs", "source": source, "cwd": "/home/me/repo"}
    text = [{"type": "input_text", "text": "codex text"}]
    message = {"type": "message", "role": "user", "content": text}
    return _write(
        root / "sessions/2026/03/01" / f"rollout-2026-03-01T10-00-00-{thread}.jsonl",
        {"type": "session_meta", "timestamp": STAMP, "payload": meta},
        {"type": "response_item", "timestamp": STAMP, "payload": message},
    )


def _stub(directory: Path, name: str, body: str = "#!/bin/sh\nexit 0\n") -> str:
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / name
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def _launch(home: Path, *cmd: str, caller: str | None = PARENT, **kwargs) -> int:
    """Run *cmd* under the real wrapper, as a Claude Code session would."""
    env = {"PATH": os.environ.get("PATH", "")}
    if caller:
        env["CLAUDE_CODE_SESSION_ID"] = caller
    kwargs.setdefault("host", HOST)
    return run_launch(list(cmd), ledger_path=home / "launches.jsonl", env=env, **kwargs)


def _cli(home: Path, *args: str):
    # An empty records directory: the ledger join must not read the host's real one.
    return CliRunner().invoke(cli, ["--sessions-dir", str(home / "records"), *args])


def _index(home: Path, *args: str) -> dict:
    result = _cli(home, "index", "--json", *args)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _launches(home: Path, *args: str) -> list[dict]:
    result = _cli(home, "launches", "--json", *args)
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _rows(query: str) -> list[tuple]:
    return session_index.run_sql(query, limit=1000)[1]


def _digest() -> str:
    with closing(session_index.open_reader()) as conn:
        return session_index.content_digest(conn)


def test_launch_links_transcript_without_changing_session_ancestry(home: Path) -> None:
    claude = _stub(home / "bin", "claude")
    assert _launch(home, claude, "-p", "hello", "--session-id", CHILD) == 0
    _claude(home / "claude" / "projects", CHILD)
    _claude(home / "claude" / "projects", PARENT)
    _index(home)
    got = _rows("SELECT session_id, parent_session_id, parent_reason FROM sessions")
    assert set(got) == {(CHILD, None, None), (PARENT, None, None)}
    [row] = _launches(home)
    assert (row["state"], row["transcript_session_id"], row["host"]) == ("linked", CHILD, HOST)
    assert (row["caller_harness"], row["caller_session_id"]) == ("claude-code", PARENT)
    assert (row["child_harness"], row["exit_code"], row["status"]) == ("claude-code", 0, "ok")
    # Launched sessions stay sessions of their own: the default counts do not move.
    where, params = lineage.run_filter(None, False)
    assert _rows("SELECT count(*) FROM sessions") == [(2,)]
    with closing(session_index.open_reader()) as conn:
        counted = conn.execute(f"SELECT count(*) FROM sessions s WHERE {where}", params).fetchone()  # noqa: S608
        covered = lineage.coverage(conn, None, False)
    assert counted == (2,)
    assert covered.included == {"work": 2} and not covered.excluded and covered.subagents == 0


def test_both_arrival_orders_and_repeated_imports_agree(home: Path) -> None:
    claude = _stub(home / "bin", "claude")
    _launch(home, claude, "-p", "x", "--session-id", CHILD)
    stats = _index(home)
    # Launch first: a launch row, no session invented for it.
    assert stats["discovered"] == 0 and stats["launches"] == 1
    assert _rows("SELECT count(*) FROM sessions") == [(0,)]
    assert [r["state"] for r in _launches(home)] == ["unmatched"]
    # The transcript arrives later and links without the ledger changing.
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    assert [r["state"] for r in _launches(home)] == ["linked"]
    first = _digest()
    _index(home)
    assert _digest() == first
    _index(home, "--rebuild")
    assert _digest() == first
    assert _rows("SELECT count(*) FROM launches") == [(1,)]
    # A ledger that goes away removes only the launch, not session evidence.
    (home / "launches.jsonl").unlink()
    _index(home)
    assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(None, None)]
    assert _rows("SELECT count(*) FROM launches") == [(0,)]


def test_transcript_first_then_ledger(home: Path) -> None:
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    assert _rows("SELECT parent_reason FROM sessions") == [(None,)]
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    stats = _index(home)
    assert stats["unchanged"] == 1  # the transcript was not read again
    assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(None, None)]
    assert _launches(home)[0]["transcript_session_id"] == CHILD


def test_states_of_launches_without_a_session(home: Path) -> None:
    claude = _stub(home / "bin", "claude")
    # Persistence off: ended, never a transcript.
    _launch(home, claude, "-p", "x", "--no-session-persistence", "--session-id", CHILD)
    # A command that ran and exited nonzero still ran; one that could not start did not.
    _launch(home, _stub(home / "bin", "codex", "#!/bin/sh\nexit 3\n"), "exec", "hi")
    _launch(home, str(home / "bin" / "missing"), "--version", child_harness="claude-code")
    # A wrapper that died after its start row: unknown outcome, not success.
    started = read_launch_events(home / "launches.jsonl")[0]
    append_launch_event(
        home / "launches.jsonl",
        {**started, "launch_id": "a" * 32, "event": "start", "child_session_id": OTHER},
    )
    _index(home)
    states = {(r["child_harness"], r["state"]): r for r in _launches(home)}
    assert set(states) == {
        ("claude-code", "no-transcript"),
        ("codex", "unresolved"),
        ("claude-code", "failed"),
        ("claude-code", "running"),
    }
    by_state = {r["state"]: r for r in _launches(home)}
    assert (
        by_state["unresolved"]["exit_code"] == 3 and by_state["unresolved"]["status"] == "nonzero"
    )
    assert by_state["failed"]["exit_code"] is None
    assert by_state["running"]["ended_at"] is None
    assert _rows("SELECT count(*) FROM sessions") == [(0,)]
    only = _launches(home, "--state", "failed", "--state", "running")
    assert sorted(r["state"] for r in only) == ["failed", "running"]


def test_failed_spawn_never_links_to_an_existing_session(home: Path) -> None:
    _claude(home / "claude" / "projects", CHILD)
    _launch(home, str(home / "bin" / "claude"), "-p", "x", "--session-id", CHILD)
    _index(home)
    assert [r["state"] for r in _launches(home)] == ["failed"]
    assert _rows("SELECT parent_reason FROM sessions") == [(None,)]


def test_native_parent_wins_over_a_launch(home: Path) -> None:
    spawn = {"subagent": {"thread_spawn": {"parent_thread_id": PARENT}}}
    child = _codex(home / "codex", CHILD, spawn)
    parent = _codex(home / "codex", PARENT)
    _launch(
        home,
        _stub(home / "bin", "codex"),
        "exec",
        "x",
        caller=OTHER,
        child_session_id=CHILD,
    )
    _index(home)
    got = {
        r[0]: r[1:]
        for r in _rows("SELECT session_id, parent_session_id, parent_reason FROM sessions")
    }
    assert got == {child.stem: (parent.stem, "subagent"), parent.stem: (None, None)}
    assert [r["state"] for r in _launches(home)] == ["linked"]
    _index(home, "--rebuild")
    assert _rows("SELECT parent_reason FROM sessions WHERE session_id = '%s'" % child.stem) == [
        ("subagent",)
    ]


def test_codex_caller_is_recorded_without_normalizing_session_parent(home: Path) -> None:
    _codex(home / "codex", PARENT)
    _claude(home / "claude" / "projects", CHILD)
    env = {"PATH": os.environ["PATH"], "CODEX_THREAD_ID": PARENT}
    run_launch(
        [_stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD],
        ledger_path=home / "launches.jsonl",
        env=env,
        host=HOST,
    )
    _index(home)
    assert _rows(
        "SELECT parent_session_id, parent_reason FROM sessions WHERE session_id = '%s'" % CHILD
    ) == [(None, None)]
    [row] = _launches(home)
    assert (row["caller_harness"], row["caller_session_id"]) == ("codex", PARENT)
    assert row["transcript_session_id"] == CHILD


def test_same_child_id_on_two_hosts_links_only_its_own_host(home: Path) -> None:
    claude = _stub(home / "bin", "claude")
    _launch(home, claude, "-p", "x", "--session-id", CHILD)
    _launch(home, claude, "-p", "x", "--session-id", CHILD, host="elsewhere")
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    assert {r["host"]: r["state"] for r in _launches(home)} == {
        HOST: "linked",
        "elsewhere": "unmatched",
    }
    # The same launch id on two hosts is two launches.
    first = read_launch_events(home / "launches.jsonl")[0]
    append_launch_event(home / "launches.jsonl", {**first, "host": "third"})
    _index(home)
    assert _rows("SELECT count(*) FROM launches") == [(3,)]


def test_contradicting_rows_are_rejected_not_picked_by_order(home: Path) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    start = read_launch_events(home / "launches.jsonl")[0]
    append_launch_event(home / "launches.jsonl", {**start, "child_session_id": OTHER})
    # Junk and foreign rows are skipped, and never read beyond the typed fields.
    append_launch_event(home / "launches.jsonl", {"event": "start", "launch_id": "no"})
    append_launch_event(
        home / "launches.jsonl", {**start, "launch_id": "b" * 32, "schema_version": 99}
    )
    append_launch_event(
        home / "launches.jsonl",
        {**start, "launch_id": "c" * 32, "caller_session_id": "x; DROP TABLE sessions"},
    )
    stats = _index(home)
    assert stats["launches"] == 0
    assert stats["launches_skipped"] == 4
    assert _rows("SELECT count(*) FROM launches") == [(0,)]


@pytest.mark.parametrize("status", [[], {}, ["ok"], {"value": "ok"}, None, True, 0, "unknown"])
def test_invalid_end_status_is_skipped_without_aborting_index(home: Path, status: object) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    # Corrupt only the end status of a real wrapper row. Keep another valid launch
    # after it to prove validation does not stop reading the ledger.
    _write(ledger, start, {**end, "status": status})
    _launch(home, str(home / "bin" / "claude"), "-p", "x", "--session-id", OTHER)
    stats = _index(home)
    assert (stats["launches"], stats["launches_skipped"]) == (2, 1)
    assert {r["child_session_id"]: (r["state"], r["status"]) for r in _launches(home)} == {
        CHILD: ("running", None),
        OTHER: ("unmatched", "ok"),
    }
    _index(home, "--rebuild")
    assert _rows("SELECT count(*) FROM launches") == [(2,)]


@pytest.mark.parametrize("code", [-(2**63) - 1, 2**63, 10**100])
def test_out_of_range_exit_code_is_skipped(home: Path, code: int) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    _write(ledger, start, {**end, "exit_code": code})
    stats = _index(home)
    assert (stats["launches"], stats["launches_skipped"]) == (1, 1)
    assert _launches(home)[0]["state"] == "running"


@pytest.mark.parametrize("code", [-(2**63), 2**63 - 1])
def test_signed_64_bit_exit_code_is_retained(home: Path, code: int) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    _write(ledger, start, {**end, "exit_code": code, "status": "nonzero"})
    stats = _index(home)
    assert (stats["launches"], stats["launches_skipped"]) == (1, 0)
    assert _launches(home)[0]["exit_code"] == code


@pytest.mark.parametrize("ts", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
def test_timestamp_outside_utc_range_is_skipped(home: Path, ts: str) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    _write(ledger, start, {**end, "ts": ts})
    stats = _index(home)
    assert (stats["launches"], stats["launches_skipped"]) == (1, 1)
    assert _launches(home)[0]["state"] == "running"


def test_persistence_off_does_not_link_an_existing_transcript(home: Path) -> None:
    _claude(home / "claude" / "projects", CHILD)
    _launch(
        home,
        _stub(home / "bin", "claude"),
        "-p",
        "x",
        "--session-id",
        CHILD,
        "--no-session-persistence",
    )
    for options in ((), (), ("--rebuild",)):
        _index(home, *options)
        launch = _launches(home)[0]
        assert (launch["state"], launch["transcript_session_id"]) == ("no-transcript", None)
        assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(None, None)]


def test_explicit_empty_options_are_unknown_not_invalid(home: Path) -> None:
    _launch(
        home, _stub(home / "bin", "claude"), "-p", "x", caller_session_id="", child_session_id=""
    )
    start = read_launch_events(home / "launches.jsonl")[0]
    append_launch_event(
        home / "launches.jsonl", {**start, "launch_id": "d" * 32, "schema_version": True}
    )
    stats = _index(home)
    assert (stats["launches"], stats["launches_skipped"]) == (1, 1)
    [row] = _launches(home)
    assert (row["caller_session_id"], row["child_session_id"], row["state"]) == (
        None,
        None,
        "unresolved",
    )


def test_duplicate_copy_of_a_ledger_changes_nothing(home: Path) -> None:
    claude = _stub(home / "bin", "claude")
    _launch(home, claude, "-p", "x", "--session-id", CHILD)
    copy = home / "copy.jsonl"
    copy.write_text((home / "launches.jsonl").read_text())
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    one = _digest()
    stats = _index(
        home, "--launch-ledger", str(home / "launches.jsonl"), "--launch-ledger", str(copy)
    )
    assert stats["launches"] == 1
    assert _digest() == one


def test_quotes_mail_and_issue_handoffs_are_not_launches(home: Path) -> None:
    claude_line = f"claude -p 'do it' --session-id {CHILD}"
    rows = [
        {"type": "user", "sessionId": PARENT, "timestamp": STAMP, "cwd": "/home/me/repo"},
        {
            "type": "assistant",
            "sessionId": PARENT,
            "timestamp": STAMP,
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Bash",
                        "input": {"command": f'echo "{claude_line}"'},
                    },
                    {
                        "type": "tool_use",
                        "id": "t2",
                        "name": "Bash",
                        "input": {"command": f"gptmail agent send bob 'run: {claude_line}'"},
                    },
                    {
                        "type": "tool_use",
                        "id": "t3",
                        "name": "Bash",
                        "input": {"command": f"gh issue create --title t --body '{claude_line}'"},
                    },
                ],
            },
        },
    ]
    rows[0]["message"] = {"role": "user", "content": "handoffs " * 600}
    _write(home / "claude" / "projects" / "-repo" / f"{PARENT}.jsonl", *rows)
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    assert _rows("SELECT count(*) FROM launches") == [(0,)]
    assert _rows("SELECT count(*) FROM sessions WHERE parent_reason IS NOT NULL") == [(0,)]
    assert _launches(home) == []


def test_two_launches_with_different_callers_leave_the_child_without_a_parent(home: Path) -> None:
    claude = _stub(home / "bin", "claude")
    _launch(home, claude, "-p", "x", "--session-id", CHILD)
    _launch(home, claude, "-p", "x", "--session-id", CHILD, caller=OTHER)
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    assert [r["state"] for r in _launches(home)] == ["linked", "linked"]
    assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(None, None)]


def test_a_caller_is_not_its_own_parent(home: Path) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD, caller=CHILD)
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(None, None)]


def test_pending_needs_a_configured_remote_root(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude = _stub(home / "bin", "claude")
    _launch(home, claude, "-p", "x", "--session-id", CHILD, host="far")
    _launch(home, claude, "-p", "x", "--session-id", OTHER, host="near")
    monkeypatch.setattr(launch_index, "configured_hosts", lambda: {Path("/mnt/far"): "far"})
    _index(home)
    assert {r["host"]: r["state"] for r in _launches(home)} == {
        "far": "pending",
        "near": "unmatched",
    }


def test_index_of_the_previous_version_gains_the_table(home: Path) -> None:
    _claude(home / "claude" / "projects", CHILD)
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _index(home)
    path = session_index.default_index_path()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TABLE launches")
        conn.execute("UPDATE meta SET value = '22' WHERE key = 'version'")
        conn.execute("UPDATE sessions SET parent_session_id = NULL, parent_reason = NULL")
        conn.commit()
    # Served read-only until upgraded: the command says so instead of failing in SQL.
    shown = _cli(home, "launches")
    assert shown.exit_code != 0 and "run 'gptme-sessions index'" in shown.output
    names = [t["table"] for t in session_index.describe(allow_older=True)]
    assert "launches" not in names and "sessions" in names
    # The digest of an index that is still served has no launches part, and does not fail.
    with closing(session_index.open_reader(allow_older=True)) as conn:
        assert len(session_index.content_digest(conn)) == 64
    stats = _index(home)
    assert stats["indexed"] == 0 and stats["launches"] == 1  # upgraded in place, not rebuilt
    assert [r["state"] for r in _launches(home)] == ["linked"]
    assert _rows("SELECT parent_reason FROM sessions") == [(None,)]
    assert "launches" in [t["table"] for t in session_index.describe()]


def test_launches_command_text_output_and_empty(home: Path) -> None:
    _index(home)
    assert _cli(home, "launches").output.strip() == "No launches."
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _index(home)
    out = _cli(home, "launches").output
    assert "unmatched" in out and f"claude-code:{CHILD}" in out and f"claude-code:{PARENT}" in out
    [row] = _launches(home)
    assert row["started_at"] in out  # retain the UTC offset, not just the wall-clock time


def test_remote_launch_is_pending_until_its_root_delivers_the_transcript(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller's ledger names the target host; the child's transcript arrives later through
    a root configured for that host, with the host stored. Real SSH was walked by hand."""
    remote = home / "remote-projects"
    _claude(remote, OTHER)  # a session of the same host, so its root is not empty
    config = home / "config.toml"
    config.write_text(f'[[roots]]\nharness = "claude-code"\npath = "{remote}"\nhost = "far"\n')
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(config))
    # ``ssh`` is the executable, so the wrapper cannot read the remote command: the
    # caller names the child, as the README says.
    _launch(
        home,
        _stub(home / "bin", "ssh"),
        "far",
        "claude-stub",
        host="far",
        child_harness="claude-code",
        child_session_id=CHILD,
    )
    _index(home)
    assert [(r["host"], r["state"]) for r in _launches(home)] == [("far", "pending")]
    _claude(remote, CHILD)
    _index(home)
    assert [(r["host"], r["state"]) for r in _launches(home)] == [("far", "linked")]
    query = (
        f"SELECT host, parent_session_id, parent_reason FROM sessions WHERE session_id = '{CHILD}'"
    )
    assert _rows(query) == [("far", None, None)]


@pytest.mark.parametrize("options", [(), ("--rebuild",)])
@pytest.mark.parametrize("entrypoint", ["cli", "library"])
def test_missing_explicit_ledger_does_not_change_index(
    home: Path, options: tuple[str, ...], entrypoint: str
) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    before = _digest()
    missing = home / "far" / "launchs.jsonl"
    if entrypoint == "cli":
        result = _cli(home, "index", "--launch-ledger", str(missing), *options)
        assert result.exit_code != 0, result.output
        assert str(missing) in result.output
    else:
        with pytest.raises(session_index.SessionIndexError, match="launch ledger"):
            session_index.build_index(launch_ledgers=[missing], rebuild=bool(options))
    assert _digest() == before
    assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(None, None)]


def test_configured_ledgers_survive_plain_index_and_rebuild(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude = _stub(home / "bin", "claude")
    _launch(home, claude, "-p", "x", "--session-id", CHILD)
    remote = home / "far.jsonl"
    assert (
        run_launch(
            [claude, "-p", "x", "--session-id", OTHER],
            ledger_path=remote,
            host="far",
            env={"CLAUDE_CODE_SESSION_ID": PARENT},
        )
        == 0
    )
    _claude(home / "claude" / "projects", CHILD)
    remote_root = home / "remote-projects"
    _claude(remote_root, OTHER)
    config = home / "config.toml"
    config.write_text(
        f'launch_ledgers = ["{remote}"]\n'
        f'[[roots]]\nharness = "claude-code"\npath = "{remote_root}"\nhost = "far"\n'
    )
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(config))
    _index(home)
    before = _digest()
    for options in ((), ("--rebuild",)):
        _index(home, *options)
        assert _digest() == before
        assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [
            (None, None),
            (None, None),
        ]
        assert len(_launches(home)) == 2
    # The existing explicit override remains scoped to this run, like --root.
    _index(home, "--launch-ledger", str(remote))
    assert [r["child_session_id"] for r in _launches(home)] == [OTHER]
    _index(home)
    assert _digest() == before
    for options in ((), ("--rebuild",)):
        # A ledger that is gone costs its own launches, until a later run finds it again.
        remote.rename(home / "unmounted.jsonl")
        assert _index(home, *options)["launches_skipped"] == 1
        assert [r["child_session_id"] for r in _launches(home)] == [CHILD]
        (home / "unmounted.jsonl").rename(remote)
        _index(home)
        assert _digest() == before


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ('"/some/file"', "launch_ledgers must be a list of file paths"),
        ("[1]", "launch_ledgers must be a list of file paths"),
        ('["relative.jsonl"]', "must be an absolute path or start with ~"),
    ],
)
def test_invalid_configured_ledger_is_an_error(home: Path, value: str, message: str) -> None:
    (home / "no-config.toml").write_text(f"launch_ledgers = {value}\n")
    result = _cli(home, "index")
    assert result.exit_code != 0
    assert message in result.output


@pytest.mark.parametrize("options", [(), ("--rebuild",)])
@pytest.mark.parametrize("paths", [None, []])
def test_library_invalid_ledger_config_preserves_index(
    home: Path, options: tuple[str, ...], paths: list[Path] | None
) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _index(home)
    before = _digest()
    (home / "no-config.toml").write_text('launch_ledgers = "one"\n')
    with pytest.raises(session_index.SessionIndexError, match="launch_ledgers must be a list"):
        session_index.build_index(paths=paths, rebuild=bool(options))
    assert _digest() == before


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("failed", 0),
        ("failed", 127),
        ("ok", None),
        ("nonzero", None),
        ("signaled", None),
        ("interrupted", None),
        ("ok", 3),
        ("nonzero", 0),
    ],
)
def test_contradictory_end_status_and_exit_code_are_skipped(
    home: Path, status: str, code: int | None
) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    _write(ledger, start, {**end, "status": status, "exit_code": code})
    _launch(home, str(home / "bin" / "claude"), "-p", "x", "--session-id", OTHER)
    for options in ((), (), ("--rebuild",)):
        stats = _index(home, *options)
        assert (stats["launches"], stats["launches_skipped"]) == (2, 1)
        assert {r["child_session_id"]: (r["state"], r["status"]) for r in _launches(home)} == {
            CHILD: ("running", None),
            OTHER: ("unmatched", "ok"),
        }


@pytest.mark.parametrize(
    "extra",
    [None, "9" * 5000, "[" * 20000 + "0" + "]" * 20000],
    ids=["ordinary", "integer-limit", "nesting-limit"],
)
def test_index_counts_malformed_json_and_non_object_rows(home: Path, extra: str | None) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    with ledger.open("a") as stream:
        stream.write('\n{"event":\n[]\nnull\n42\n')
        if extra is not None:
            stream.write(extra + "\n")
    _launch(home, str(home / "bin" / "claude"), "-p", "x", "--session-id", OTHER)
    assert len(read_launch_events(ledger)) == 4  # existing reader API still skips junk
    for options in ((), (), ("--rebuild",)):
        stats = _index(home, *options)
        assert (stats["launches"], stats["launches_skipped"]) == (2, 4 + int(extra is not None))
        assert {r["child_session_id"] for r in _launches(home)} == {CHILD, OTHER}


@pytest.mark.parametrize("options", [(), ("--rebuild",)])
def test_configured_ledger_that_has_not_synced_is_skipped_with_a_warning(
    home: Path, caplog: pytest.LogCaptureFixture, options: tuple[str, ...]
) -> None:
    """One host that has not synced must not stop the index for all the others."""
    from gptme_sessions import config as config_module

    early = home / "not-synced-yet" / "far.jsonl"
    (home / "no-config.toml").write_text(f'launch_ledgers = ["{early}"]\n')
    assert config_module.load_config().launch_ledgers == [early]
    _claude(home / "claude" / "projects", CHILD)
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    stats = _index(home, *options)
    assert (stats["indexed"], stats["launches"], stats["launches_skipped"]) == (1, 1, 1)
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        f"Configured launch ledger does not exist, skipped: {early}"
    ]
    assert [row["state"] for row in _launches(home)] == ["linked"]


@pytest.mark.parametrize("options", [(), ("--rebuild",)])
@pytest.mark.parametrize("kind", ["directory", "symlink-loop", "below-a-file"])
def test_configured_ledger_that_is_not_a_file_still_stops_the_build(
    home: Path, kind: str, options: tuple[str, ...]
) -> None:
    """Only absence is skipped; a wrong path is a mistake to report."""
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _index(home)
    before = _digest()
    ledger = home / "far.jsonl"
    if kind == "directory":
        ledger.mkdir()
    elif kind == "symlink-loop":
        ledger.symlink_to(ledger)
    else:
        ledger = home / "launches.jsonl" / "far.jsonl"
    (home / "no-config.toml").write_text(f'launch_ledgers = ["{ledger}"]\n')
    result = _cli(home, "index", *options)
    assert result.exit_code == 1, result.output
    assert "launch ledger" in result.output and str(ledger) in result.output
    assert _digest() == before


def test_linking_work_scales_with_sessions_plus_launches(home: Path) -> None:
    """Count Python calls, not elapsed time, through a real incremental index run."""
    import cProfile
    import pstats

    claude = _stub(home / "bin", "claude")
    count = 128
    for i in range(count):
        sid = f"{i:08x}-2222-4222-8222-222222222222"
        _claude(home / "claude" / "projects", sid)
        _launch(home, claude, "-p", "x", "--session-id", sid)
    _index(home)
    profiler = cProfile.Profile()
    with profiler:
        stats = _index(home)
        states = {r["state"] for r in _launches(home, "--limit", str(count))}
    assert stats["indexed"] == 0 and stats["launches"] == count
    assert states == {"linked"}
    # Include comprehensions as well as helpers: each launch must not visit every session.
    calls = sum(
        values[1]
        for (filename, _, _), values in pstats.Stats(profiler).stats.items()
        if filename == launch_index.__file__
    )
    assert calls < 50 * count, f"{calls} launch-index calls for {count} sessions and launches"


@pytest.mark.parametrize(
    "names",
    [("named-child",), ("2026-03-01-named-child",), ("named-child", "2026-03-01-named-child")],
)
def test_gptme_lookup_keeps_exact_and_date_stripped_matches(
    home: Path, names: tuple[str, ...]
) -> None:
    _launch(home, _stub(home / "bin", "gptme"), "--name", "named-child")
    for name in names:
        _write(
            home / "gptme" / name / "conversation.jsonl",
            {"role": "user", "content": "child text", "timestamp": STAMP},
        )
    for options in ((), (), ("--rebuild",)):
        _index(home, *options)
        [launch] = _launches(home)
        if len(names) == 1:
            assert (launch["state"], launch["transcript_session_id"]) == ("linked", names[0])
            assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(None, None)]
        else:
            assert (launch["state"], launch["transcript_session_id"]) == ("ambiguous", None)
            assert _rows("SELECT count(*) FROM sessions WHERE parent_reason = 'launch'") == [(0,)]


def test_running_launch_keeps_its_state_when_transcript_arrives(home: Path) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    _write(ledger, read_launch_events(ledger)[0])
    _claude(home / "claude" / "projects", CHILD)
    for options in ((), (), ("--rebuild",)):
        _index(home, *options)
        [row] = _launches(home, "--state", "running")
        assert row["transcript_session_id"] == CHILD
        assert row["ended_at"] is None
        assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(None, None)]


@pytest.mark.parametrize("options", [(), ("--rebuild",)])
@pytest.mark.parametrize("source", ["explicit", "config", "default"])
def test_unreadable_ledger_leaves_the_index_unchanged(
    home: Path, options: tuple[str, ...], source: str
) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    before = _digest()
    ledger = home / "launches.jsonl"
    ledger.write_bytes(b"\xff\xfe\n")
    args = ("--launch-ledger", str(ledger)) if source == "explicit" else ()
    if source == "config":
        (home / "no-config.toml").write_text(f'launch_ledgers = ["{ledger}"]\n')
    result = _cli(home, "index", *args, *options)
    assert result.exit_code != 0, result.output
    assert "cannot read launch ledger" in result.output
    assert _digest() == before
    assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(None, None)]


def test_interrupted_upgrade_does_not_report_no_launches(home: Path) -> None:
    from gptme_sessions import index_upgrade

    _claude(home / "claude" / "projects", CHILD)
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _index(home)
    with closing(sqlite3.connect(session_index.default_index_path())) as conn:
        conn.execute("DROP TABLE launches")
        conn.execute("UPDATE meta SET value = '22' WHERE key = 'version'")
        conn.commit()
        index_upgrade.begin(conn)
        assert launch_index.has_table(conn)
        assert session_index._stored_version(conn) == 22
    result = _cli(home, "launches")
    assert result.exit_code != 0 and "run 'gptme-sessions index'" in result.output
    # Schema is physical SQL introspection, not a promise of completed CLI migration.
    schema = _cli(home, "schema")
    assert schema.exit_code == 0 and "version 22" in schema.output
    assert "launches" in [table["table"] for table in session_index.describe(allow_older=True)]
    _index(home)
    assert [row["state"] for row in _launches(home)] == ["linked"]


@pytest.mark.parametrize("caller_harness", ["claude-code", "codex"])
def test_ledger_lifecycle_does_not_write_or_clear_session_parents(
    home: Path, caller_harness: str
) -> None:
    """Launch evidence stays separate even when existing ancestry uses the same reason."""
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    with closing(sqlite3.connect(session_index.default_index_path())) as conn:
        conn.execute(
            "UPDATE sessions SET parent_session_id = ?, parent_reason = 'launch'",
            (OTHER,),
        )
        conn.commit()
    _launch(
        home,
        _stub(home / "bin", "claude"),
        "-p",
        "x",
        "--session-id",
        CHILD,
        caller_harness=caller_harness,
    )
    for present in (True, False):
        if not present:
            (home / "launches.jsonl").unlink()
        _index(home)
        assert _rows("SELECT parent_session_id, parent_reason FROM sessions") == [(OTHER, "launch")]
        if present:
            [row] = _launches(home)
            assert (row["caller_harness"], row["caller_session_id"]) == (caller_harness, PARENT)
            assert row["transcript_session_id"] == CHILD
        else:
            assert _launches(home) == []


@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_end_rows_keep_latest_timestamp_independent_of_order(
    home: Path, reverse: bool
) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    earlier = {**end, "ts": "2026-03-01T10:01:00Z"}
    later = {**end, "ts": "2026-03-01T10:02:00Z"}
    ends = [later, earlier] if reverse else [earlier, later]
    _write(ledger, {**start, "ts": STAMP}, *ends)
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    before = _digest()
    for options in ((), ("--rebuild",)):
        stats = _index(home, *options)
        assert (stats["launches"], stats["launches_skipped"]) == (1, 0)
        [row] = _launches(home)
        assert row["ended_at"] == "2026-03-01T10:02:00+00:00"
        assert (row["exit_code"], row["status"], row["error"]) == (0, "ok", None)
        assert row["transcript_session_id"] == CHILD
        assert _digest() == before


def test_wrapper_persistence_identity_is_explicit_and_contradictions_are_rejected(
    home: Path,
) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    assert start["persistence_off"] is False and end["persistence_off"] is False
    del start["persistence_off"]
    _write(ledger, start, end)
    for options in ((), ("--rebuild",)):
        stats = _index(home, *options)
        assert (stats["launches"], stats["launches_skipped"]) == (0, 1)
        assert _launches(home) == []


def test_failed_launch_sync_rolls_back_derived_rows(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    before = _digest()
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    _write(ledger, start, {**end, "exit_code": 3, "status": "nonzero"})
    original = launch_index.sync

    def fail_after(*args):
        original(*args)
        raise sqlite3.OperationalError("injected sync interruption")

    with monkeypatch.context() as patch:
        patch.setattr(launch_index, "sync", fail_after)
        result = _cli(home, "index")
        assert result.exit_code != 0
    # Reopen through the actual reader: the DELETE was not committed.
    assert _digest() == before
    [row] = _launches(home)
    assert (row["status"], row["exit_code"], row["transcript_session_id"]) == ("ok", 0, CHILD)
    _index(home)
    assert _launches(home)[0]["exit_code"] == 3


def test_interrupted_launch_table_creation_rolls_back_upgrade(home: Path) -> None:
    from gptme_sessions import index_upgrade

    _claude(home / "claude" / "projects", CHILD)
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _index(home)
    path = session_index.default_index_path()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TABLE launches")
        conn.execute("UPDATE meta SET value = '22' WHERE key = 'version'")
        conn.commit()

        def deny_table(action, name, *_):
            if action == sqlite3.SQLITE_CREATE_TABLE and name == "launches":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(deny_table)
        with pytest.raises(sqlite3.DatabaseError):
            index_upgrade.begin(conn)
    with closing(sqlite3.connect(path)) as conn:
        assert not launch_index.has_table(conn)
        assert session_index._stored_version(conn) == 22
    stats = _index(home)
    assert stats["indexed"] == 0 and stats["launches"] == 1
    assert _launches(home)[0]["transcript_session_id"] == CHILD


@pytest.mark.parametrize("command", ["schema", "launches"])
def test_current_index_with_missing_launch_table_has_recovery_hint(
    home: Path, command: str
) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    with closing(sqlite3.connect(session_index.default_index_path())) as conn:
        conn.execute("DROP TABLE launches")
        conn.commit()
    result = _cli(home, command)
    assert result.exit_code != 0 and "run 'gptme-sessions index'" in result.output
    stats = _index(home)
    assert (stats["indexed"], stats["launches"]) == (0, 1)
    assert _launches(home)[0]["transcript_session_id"] == CHILD


def test_fresh_launch_ddl_failure_does_not_commit_partial_schema(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_connect = sqlite3.connect

    def connect_with_failure(*args, **kwargs):
        conn = original_connect(*args, **kwargs)

        def deny_table(action, name, *_):
            if action == sqlite3.SQLITE_CREATE_TABLE and name == "launches":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(deny_table)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", connect_with_failure)
        result = _cli(home, "index")
        assert result.exit_code != 0 and "could not initialize" in result.output
    with closing(original_connect(session_index.default_index_path())) as conn:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == []


@pytest.mark.parametrize("start_present", [False, True])
def test_partial_ledger_retains_only_observed_times(home: Path, start_present: bool) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    _write(ledger, {**(start if start_present else end), "ts": STAMP})
    _claude(home / "claude" / "projects", CHILD)
    _index(home)
    digest = _digest()
    for options in ((), ("--rebuild",)):
        _index(home, *options)
        [row] = _launches(home)
        assert row["transcript_session_id"] == CHILD
        assert row["state"] == ("running" if start_present else "linked")
        observed, missing = (
            ("started_at", "ended_at") if start_present else ("ended_at", "started_at")
        )
        assert row[observed] == "2026-03-01T10:00:00+00:00" and row[missing] is None
        assert len(_launches(home, "--since", STAMP)) == int(start_present)
        text = _cli(home, "launches").output
        assert ("2026-03-01T10:00:00+00:00" if start_present else "?") in text
        assert _digest() == digest


def test_remote_launch_without_child_id_stays_unresolved(home: Path) -> None:
    remote = home / "remote-projects"
    _claude(remote, OTHER)
    (home / "no-config.toml").write_text(
        f'[[roots]]\nharness = "claude-code"\npath = "{remote}"\nhost = "far"\n'
    )
    _launch(home, _stub(home / "bin", "ssh"), "far", "cmd", host="far", child_harness="claude-code")
    _index(home)
    [row] = _launches(home)
    assert (row["state"], row["child_session_id"], row["transcript_session_id"]) == (
        "unresolved",
        None,
        None,
    )


@pytest.mark.parametrize("value", ["   ", "yesterdayy", ""])
def test_launches_rejects_an_invalid_since_filter(home: Path, value: str) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _index(home)
    result = _cli(home, "launches", "--since", value, "--json")
    assert result.exit_code != 0 and "--since" in result.output
    assert CHILD not in result.output


def test_launches_preserves_bare_numeric_day_filters(home: Path) -> None:
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    _index(home)
    assert _launches(home, "--since", "70")[0]["child_session_id"] == CHILD


def test_explicit_transcript_outside_known_roots_needs_host_evidence(home: Path) -> None:
    transcript = _claude(home / "copied-projects", CHILD)
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    session_index.build_index(paths=[transcript])
    assert _rows("SELECT host FROM sessions") == [(None,)]
    assert _launches(home)[0]["state"] == "unmatched"
    # A configured host, not the mere presence of copied bytes, supplies provenance.
    (home / "no-config.toml").write_text(
        f'[[roots]]\nharness = "claude-code"\npath = "{home / "copied-projects"}"\nhost = "{HOST}"\n'
    )
    session_index.build_index(paths=[transcript])
    assert _launches(home)[0]["transcript_session_id"] == CHILD


def test_interrupted_build_never_names_another_transcript(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build commits in batches, and SQLite reuses the key of a deleted session."""
    projects = home / "claude" / "projects"
    _launch(home, _stub(home / "bin", "claude"), "-p", "x", "--session-id", CHILD)
    linked = _claude(projects, CHILD)
    _index(home)
    assert _launches(home)[0]["transcript_session_id"] == CHILD
    linked.unlink()
    _claude(projects, OTHER)
    _claude(projects, PARENT)

    def interrupted(conn: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("injected interruption")

    with monkeypatch.context() as patch:
        patch.setattr(session_index, "COMMIT_EVERY", 1)
        patch.setattr(session_index.index_stage, "commit_every", lambda conn: 1)
        patch.setattr(lineage, "label_sessions", interrupted)
        assert _cli(home, "index").exit_code != 0
    # The batches are published: the old child is gone and other sessions are there.
    assert set(_rows("SELECT session_id FROM sessions")) == {(OTHER,), (PARENT,)}
    [row] = _launches(home)
    assert (row["state"], row["transcript_session_id"]) == ("unmatched", None)
    _index(home)
    assert _launches(home) == [row]
    after = _digest()
    _index(home, "--rebuild")
    assert _launches(home) == [row] and _digest() == after


@pytest.mark.parametrize("error", ["\ud800", "Error\x1b[31m"])
def test_unprintable_error_text_is_skipped_without_aborting_index(home: Path, error: str) -> None:
    claude = _stub(home / "bin", "claude")
    _launch(home, claude, "-p", "x", "--session-id", CHILD)
    ledger = home / "launches.jsonl"
    start, end = read_launch_events(ledger)
    _write(ledger, start, {**end, "error": error})
    _launch(home, claude, "-p", "x", "--session-id", OTHER)
    stats = _index(home)
    assert (stats["launches"], stats["launches_skipped"]) == (2, 1)
    assert {r["child_session_id"]: r["status"] for r in _launches(home)} == {
        CHILD: None,
        OTHER: "ok",
    }


def test_codex_thread_id_matches_only_its_own_harness(home: Path) -> None:
    _launch(
        home,
        _stub(home / "bin", "codex"),
        "exec",
        child_harness="codex",
        child_session_id=OTHER,
    )
    _claude(home / "claude" / "projects", OTHER)
    _index(home)
    assert [r["state"] for r in _launches(home)] == ["unmatched"]
    transcript = _codex(home / "codex", OTHER)
    _index(home)
    [row] = _launches(home)
    assert (row["state"], row["transcript_path"]) == ("linked", str(transcript))


def test_listing_reads_one_snapshot_while_a_build_commits(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sessions match before and after the other commit, so "linked" is never true."""
    _launch(home, _stub(home / "bin", "gptme"), "--name", "named-child")
    for name in ("2026-03-01-named-child", "2026-03-02-named-child"):
        _write(
            home / "gptme" / name / "conversation.jsonl",
            {"role": "user", "content": "child text", "timestamp": STAMP},
        )
    _index(home)
    original = launch_index._names
    renamed = []

    def rename_then_names(session_id: str) -> set[str]:
        if not renamed:
            with closing(sqlite3.connect(session_index.default_index_path())) as other, other:
                done = other.execute(
                    "UPDATE sessions SET session_id = '2026-03-03-named-child'"
                    " WHERE session_id = '2026-03-02-named-child'"
                )
                renamed.append(done.rowcount)
        return original(session_id)

    with monkeypatch.context() as patch:
        patch.setattr(launch_index, "_names", rename_then_names)
        states = [r["state"] for r in _launches(home)]
    assert renamed == [1] and states == ["ambiguous"]
    assert [r["state"] for r in _launches(home)] == ["ambiguous"]


def test_ledgers_are_read_under_the_writer_lock(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that got the lock second must not put back the ledger it read before."""
    claude = _stub(home / "bin", "claude")
    original = session_index._writer_lock

    def launch_then_lock(path: Path):
        _launch(home, claude, "-p", "x", "--session-id", CHILD)
        return original(path)

    monkeypatch.setattr(session_index, "_writer_lock", launch_then_lock)
    assert _index(home)["launches"] == 1


def test_launch_from_a_dated_gptme_name_of_full_length_is_kept(home: Path) -> None:
    caller = "2026-03-01-" + "a" * 128
    _launch(
        home,
        _stub(home / "bin", "claude"),
        "-p",
        "x",
        "--session-id",
        CHILD,
        caller=None,
        caller_harness="gptme",
        caller_session_id=caller,
    )
    stats = _index(home)
    assert (stats["launches"], stats["launches_skipped"]) == (1, 0)
    assert _launches(home)[0]["caller_session_id"] == caller
