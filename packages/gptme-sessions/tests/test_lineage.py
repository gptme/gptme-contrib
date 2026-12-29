"""Parent, kind of run and host of indexed sessions."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import lineage, session_index
from gptme_sessions.reader_cli import cli

STAMP = "2026-03-01T10:00:00Z"
PARENT = "11111111-1111-4111-8111-111111111111"
CHILD = "22222222-2222-4222-8222-222222222222"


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
    monkeypatch.setattr(lineage, "host_name", lambda: "here")
    return tmp_path


def _write(path: Path, *rows: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def _claude(projects: Path, text: str = "main work") -> Path:
    row = {"type": "user", "sessionId": PARENT, "timestamp": STAMP, "cwd": "/home/me/repo"}
    message = {"role": "user", "content": f"{text} " * 600}
    return _write(projects / "-repo" / f"{PARENT}.jsonl", {**row, "message": message})


def _agent(projects: Path, agent: str, text: str, below: str = "") -> Path:
    row = {"type": "user", "sessionId": PARENT, "agentId": agent, "isSidechain": True}
    row |= {"timestamp": STAMP, "cwd": "/home/me/repo"}
    path = projects / "-repo" / PARENT / "subagents" / below / f"agent-{agent}.jsonl"
    return _write(path, {**row, "message": {"role": "user", "content": text}})


def _gptme(logs: Path, name: str, text: str, workspace: str | None = None) -> Path:
    path = _write(
        logs / name / "conversation.jsonl", {"role": "user", "content": text, "timestamp": STAMP}
    )
    if workspace:
        (path.parent / "config.toml").write_text(f'[chat]\nworkspace = "{workspace}"\n')
    return path


def _codex(root: Path, thread: str, source: object) -> Path:
    meta = {"id": thread, "originator": "codex_cli_rs", "source": source, "cwd": "/home/me/repo"}
    text = [{"type": "input_text", "text": "codex text"}]
    message = {"type": "message", "role": "user", "content": text}
    return _write(
        root / "sessions/2026/03/01" / f"rollout-2026-03-01T10-00-00-{thread}.jsonl",
        {"type": "session_meta", "timestamp": STAMP, "payload": meta},
        {"type": "response_item", "timestamp": STAMP, "payload": message},
    )


def _rows(columns: str) -> set[tuple]:
    return set(session_index.run_sql(f"SELECT {columns} FROM sessions", limit=1000)[1])


def _run(*args: str):
    result = CliRunner().invoke(cli, list(args))
    assert result.exit_code == 0, result.output
    return result


def test_claude_subagents_are_sessions_with_a_parent(home: Path) -> None:
    projects = home / "claude" / "projects"
    _claude(projects)
    _agent(projects, "a1", "only the quokka child wrote this")
    _agent(projects, "w1", "workflow child", below="workflows/wf_1")
    _write(projects / "-repo" / PARENT / "subagents/workflows/wf_1/journal.jsonl", {"x": 1})
    session_index.build_index()
    assert _rows("session_id, parent_session_id, parent_reason") == {
        (PARENT, None, None),
        ("agent-a1", PARENT, "subagent"),
        ("agent-w1", PARENT, "subagent"),
    }
    found = json.loads(_run("search", "quokka", "--json").stdout)
    assert [(r["session_id"], r["parent_session_id"]) for r in found] == [("agent-a1", PARENT)]
    shown = _run("search", "quokka")
    assert f"parent: {PARENT}" in shown.stdout
    assert "3 work (2 of them subagents)" in shown.stderr
    without = _run("search", "quokka", "--no-subagents")
    assert "No sessions found" in without.stdout
    assert "left out: 2 subagent" in without.stderr


def test_subagent_without_its_parents_transcript(home: Path) -> None:
    projects = home / "claude" / "projects"
    child = _agent(projects, "a1", "no transcript of the parent is left")
    assert session_index.build_index().indexed == 1
    assert _rows("session_id, parent_session_id") == {("agent-a1", PARENT)}
    child.unlink()
    assert session_index.build_index().removed == 1


def test_subagents_follow_days_and_roots(home: Path, tmp_path: Path) -> None:
    old = _agent(home / "claude" / "projects", "old", "x")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    new = _agent(home / "claude" / "projects", "new", "x")
    assert lineage.discover_cc_subagents(date(2025, 1, 1)) == [new]
    copy = _agent(tmp_path / "copy" / "projects", "copied", "x")
    assert session_index.discover_paths(None, {"claude-code": [tmp_path / "copy"]}) == [copy]
    assert lineage.discover_cc_subagents(date.min, []) == []


def test_codex_child_points_at_its_parents_session_id(home: Path) -> None:
    spawn = {"subagent": {"thread_spawn": {"parent_thread_id": PARENT}}}
    child = _codex(home / "codex", CHILD, spawn)
    session_index.build_index()
    assert _rows("session_id, parent_session_id") == {(child.stem, PARENT)}
    # The parent turns up in a later run, which does not read the child again.
    parent = _codex(home / "codex", PARENT, "cli")
    assert session_index.build_index().unchanged == 1
    expected = {(parent.stem, None), (child.stem, parent.stem)}
    assert _rows("session_id, parent_session_id") == expected
    session_index.build_index()
    assert _rows("session_id, parent_session_id") == expected
    parent.unlink()
    session_index.build_index()
    assert _rows("session_id, parent_session_id") == {(child.stem, PARENT)}


@pytest.mark.parametrize(
    ("harness", "session_id", "project", "kind"),
    [
        ("gptme", "2026-03-01-gptme-evals-x", "/tmp/w", "eval"),
        ("gptme", "gptme-evals-x", None, "eval"),
        ("codex", "gptme-evals-x", "/home/me/repo", "work"),
        ("gptme", "talk", "/tmp/pytest-of-me/pytest-12/test_a0", "test"),
        ("claude-code", "s1", "/private/var/x/pytest-of-me/pytest-0", "test"),
        ("gptme", "test-acp-1", "/home/me/repo", "unknown"),
        ("gptme", "testing-ideas", "/home/me/repo", "work"),
        ("gptme", "talk", "/home/me/repo", "work"),
        ("gptme", "talk", None, "unknown"),
    ],
)
def test_inferred_kind(harness: str, session_id: str, project: str | None, kind: str) -> None:
    assert lineage.infer_kind(harness, session_id, project) == kind


def test_evals_are_indexed_but_searched_only_on_request(home: Path) -> None:
    logs = home / "gptme"
    _gptme(logs, "2026-03-01-gptme-evals-hello", "wombat task", "/home/me/repo")
    _gptme(logs, "2026-03-01-talk", "wombat talk", "/home/me/repo")
    session_index.build_index()
    assert _rows("session_id, kind, kind_source") == {
        ("2026-03-01-gptme-evals-hello", "eval", "inferred"),
        ("2026-03-01-talk", "work", "inferred"),
    }

    def names(*args: str) -> set[str]:
        out = _run("search", "wombat", "--json", *args).stdout
        return {r["session_id"][11:] for r in json.loads(out)}

    assert names() == {"talk"}
    assert names("--kind", "eval") == {"gptme-evals-hello"}
    assert names("--kind", "all") == {"talk", "gptme-evals-hello"}
    assert "1 work; left out: 1 eval" in _run("search", "wombat").stderr
    # Only what --harness and --days let through counts.
    assert "covered: none\n" in _run("search", "wombat", "--harness", "codex").stderr
    assert "covered: none\n" in _run("search", "wombat", "--days", "1").stderr


def test_a_subagent_of_an_eval_is_an_eval(home: Path) -> None:
    logs = home / "gptme"
    _gptme(logs, "gptme-evals-x", "eval", "/home/me/repo")
    for name, parent in (("child", "gptme-evals-x"), ("grandchild", "child"), ("other", "gone")):
        path = _gptme(logs, name, "sub", "/home/me/repo")
        meta = {"parent_logdir": str(logs / parent)}
        (path.parent / "subagent-meta.json").write_text(json.dumps(meta))
    session_index.build_index()
    assert _rows("session_id, kind") == {
        ("gptme-evals-x", "eval"),
        ("child", "eval"),
        ("grandchild", "eval"),
        ("other", "work"),
    }
    # Without the eval, an update gives what a rebuild gives.
    (logs / "gptme-evals-x" / "conversation.jsonl").unlink()
    assert session_index.build_index().unchanged == 3
    updated = _rows("session_id, kind, parent_session_id")
    session_index.build_index(rebuild=True)
    assert updated == _rows("session_id, kind, parent_session_id")
    assert {kind for _, kind, _ in updated} == {"work"}


def test_the_kind_gptme_recorded_wins_over_the_guess(home: Path) -> None:
    logs = home / "gptme"
    for name, kind in {"docker-run": "eval", "gptme-evals-x": "work", "odd": "nope"}.items():
        path = _gptme(logs, name, "x", "/home/me/repo")
        config = f'[chat]\nworkspace = "/home/me/repo"\nrun_kind = "{kind}"\n'
        (path.parent / "config.toml").write_text(config)
    # "sub" says work although an eval started it, and that holds for its own subagent.
    for name, parent in (("child", "docker-run"), ("sub", "docker-run"), ("below", "sub")):
        path = _gptme(logs, name, "sub", "/home/me/repo")
        meta = {"parent_logdir": str(logs / parent)}
        (path.parent / "subagent-meta.json").write_text(json.dumps(meta))
    with (logs / "sub" / "config.toml").open("a") as f:
        f.write('run_kind = "work"\n')
    session_index.build_index()
    expected = {
        ("docker-run", "eval", "recorded"),
        ("gptme-evals-x", "work", "recorded"),
        ("odd", "work", "inferred"),
        ("child", "eval", "inferred"),
        ("sub", "work", "recorded"),
        ("below", "work", "inferred"),
    }
    assert _rows("session_id, kind, kind_source") == expected
    # An archived session keeps it after its directory is gone.
    conn = sqlite3.connect(session_index.default_index_path())
    conn.execute("UPDATE sessions SET archived_at = '2026-01-01T00:00:00+00:00'")
    (logs / "docker-run" / "config.toml").unlink()
    lineage.label_sessions(conn)
    assert set(conn.execute("SELECT session_id, kind, kind_source FROM sessions")) == expected
    conn.close()


def test_host_is_known_only_for_own_directories(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claude(home / "claude" / "projects")
    copies = tmp_path / "laptop"
    _agent(copies, "far", "x")
    monkeypatch.setenv("GPTME_CC_EXTRA_PROJECTS_DIRS", str(copies))
    session_index.build_index()
    assert _rows("session_id, host") == {(PARENT, "here"), ("agent-far", None)}


def test_a_configured_root_can_name_its_host(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claude(home / "claude" / "projects")
    entries = ""
    for name, host in (("laptop", 'host = "laptop"\n'), ("somewhere", "")):
        _agent(tmp_path / name, name, "x")
        entries += f'[[roots]]\nharness = "claude-code"\npath = "{tmp_path / name}"\n{host}'
    config = tmp_path / "sessions.toml"
    config.write_text(entries)
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(config))
    session_index.build_index()
    assert _rows("session_id, host") == {
        (PARENT, "here"),
        ("agent-laptop", "laptop"),
        ("agent-somewhere", None),
    }
    # Naming it later is enough; the transcripts need not change.
    config.write_text(entries + 'host = "nas"\n')
    assert session_index.build_index().indexed == 0
    assert ("agent-somewhere", "nas") in _rows("session_id, host")


def test_archived_row_without_a_host_gets_it_from_its_path(home: Path) -> None:
    """A row carried from an older index, or re-read from a bundle, has no host stored."""
    _claude(home / "claude" / "projects")
    session_index.build_index()
    conn = sqlite3.connect(session_index.default_index_path())
    conn.execute("UPDATE sessions SET host = NULL, archived_at = '2026-01-01T00:00:00+00:00'")
    lineage.label_sessions(conn)
    assert conn.execute("SELECT host FROM sessions").fetchall() == [("here",)]
    conn.close()


def test_refs_name_the_parent_and_can_leave_subagents_out(home: Path) -> None:
    projects = home / "claude" / "projects"
    _claude(projects)
    call = {"type": "tool_use", "id": "t1", "name": "Bash"}
    call["input"] = {"command": "gh pr view 7 --repo gptme/gptme"}
    row = {"type": "assistant", "sessionId": PARENT, "agentId": "a1", "isSidechain": True}
    row |= {"timestamp": STAMP, "cwd": "/home/me/repo"}
    row["message"] = {"role": "assistant", "content": [call]}
    _write(projects / "-repo" / PARENT / "subagents" / "agent-a1.jsonl", row)
    session_index.build_index()
    hit = session_index.refs_for("gptme/gptme#7").sessions[0]
    assert (hit.session_id, hit.parent_session_id, hit.kind) == ("agent-a1", PARENT, "work")
    assert hit.resume and hit.resume.endswith(f"claude --resume {PARENT}")
    assert f"parent={PARENT}" in _run("refs", "gptme/gptme#7").stdout
    assert session_index.refs_for("gptme/gptme#7", subagents=False).sessions == []
    assert "No indexed sessions" in _run("refs", "gptme/gptme#7", "--kind", "eval").stdout


@pytest.mark.parametrize("option", [("--kind", "eval"), ("--no-subagents",)])
def test_choosing_runs_needs_the_index(home: Path, option: tuple[str, ...]) -> None:
    result = CliRunner().invoke(cli, ["search", "x", "--scan", *option])
    assert result.exit_code == 2
    assert f"{option[0]} needs the index" in result.output
