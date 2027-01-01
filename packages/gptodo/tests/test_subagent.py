"""Tests for subagent session management."""

import importlib
import json
import os
import re
import shlex
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

import gptodo.subagent as subagent_module
from gptodo._auth import DEFAULT_MAX_BYTES
from gptodo.cli import cli
from gptodo.subagent import (
    TERMINAL_SESSION_STATUSES,
    AgentSession,
    _setup_coordination,
    check_session,
    get_session_output,
    get_sessions_dir,
    cleanup_sessions,
    kill_session,
    list_sessions,
    load_session,
    save_session,
    spawn_agent,
)


@pytest.fixture
def sessions_dir(tmp_path):
    """Create a temporary sessions directory."""
    sd = tmp_path / "state" / "sessions"
    sd.mkdir(parents=True)
    return tmp_path


def _make_session(
    session_id: str = "test-abc123",
    task_id: str = "my-task",
    status: str = "running",
    **kwargs,
) -> AgentSession:
    return AgentSession(
        session_id=session_id,
        task_id=task_id,
        agent_type=kwargs.get("agent_type", "general"),
        backend=kwargs.get("backend", "gptme"),
        started=kwargs.get("started", datetime.now(timezone.utc).isoformat()),
        status=status,
        tmux_session=kwargs.get("tmux_session"),
        output_file=kwargs.get("output_file"),
    )


def test_save_and_load_session(sessions_dir):
    session = _make_session()
    save_session(session, sessions_dir)
    loaded = load_session("test-abc123", sessions_dir)
    assert loaded is not None
    assert loaded.session_id == "test-abc123"
    assert loaded.task_id == "my-task"
    assert loaded.status == "running"


def test_list_sessions_all(sessions_dir):
    save_session(_make_session("s1", status="running"), sessions_dir)
    save_session(_make_session("s2", status="completed"), sessions_dir)
    save_session(_make_session("s3", status="running"), sessions_dir)

    all_sessions = list_sessions(sessions_dir)
    assert len(all_sessions) == 3


def test_list_sessions_by_status(sessions_dir):
    save_session(_make_session("s1", status="running"), sessions_dir)
    save_session(_make_session("s2", status="completed"), sessions_dir)
    save_session(_make_session("s3", status="running"), sessions_dir)
    save_session(_make_session("s4", status="auth_failed"), sessions_dir)

    running = list_sessions(sessions_dir, status="running")
    assert len(running) == 2

    completed = list_sessions(sessions_dir, status="completed")
    assert len(completed) == 1

    auth_failed = list_sessions(sessions_dir, status="auth_failed")
    assert len(auth_failed) == 1
    assert auth_failed[0].session_id == "s4"


def test_load_nonexistent_session(sessions_dir):
    loaded = load_session("nonexistent", sessions_dir)
    assert loaded is None


def test_load_corrupted_session(sessions_dir):
    sd = sessions_dir / "state" / "sessions"
    (sd / "corrupt.json").write_text("not valid json")
    loaded = load_session("corrupt", sessions_dir)
    assert loaded is None


# --- Coordination tests ---


@pytest.fixture
def coord_workspace(tmp_path):
    """Create a workspace with coordination system prompt."""
    prompt_dir = tmp_path / "packages" / "coordination"
    prompt_dir.mkdir(parents=True)
    (prompt_dir / "agent-system-prompt.md").write_text(
        "# Coordination Protocol\nFollow this protocol.\n"
    )
    return tmp_path


def test_setup_coordination_auto_detect_db(coord_workspace):
    """Test coordination setup auto-detects DB path."""
    with patch("gptodo.subagent.subprocess.run"):
        agent_id, db_path, prompt_path, _ = _setup_coordination(coord_workspace)

    assert agent_id.startswith("agent_")
    assert "state/coordination/coord.db" in db_path
    assert "agent-system-prompt.md" in prompt_path
    # DB dir should be created
    assert (coord_workspace / "state" / "coordination").exists()


def test_setup_coordination_explicit_db(coord_workspace):
    """Test coordination with explicit DB path."""
    custom_db = str(coord_workspace / "custom" / "my.db")
    with patch("gptodo.subagent.subprocess.run"):
        agent_id, db_path, prompt_path, _ = _setup_coordination(
            coord_workspace, coordination_db=custom_db
        )

    assert db_path == custom_db
    assert (coord_workspace / "custom").exists()


def test_setup_coordination_brings_its_own_prompt(tmp_path):
    """A workspace without a protocol of its own gets the one in this package."""
    with (
        patch("gptodo.subagent.shutil.which", return_value="/bin/gptme-coordination"),
        patch("gptodo.subagent.subprocess.run") as run,
    ):
        agent_id, _, prompt_path, command = _setup_coordination(tmp_path)

    assert command == "gptme-coordination"
    assert run.call_args.args[0] == [command, "announce", agent_id]
    assert f"{command} work-claim" in Path(prompt_path).read_text(encoding="utf-8")


def test_bundled_coordination_prompt_names_real_commands(monkeypatch):
    """Every command in the protocol must parse in the gptme-coordination CLI."""
    # From the repository: gptodo doesn't depend on it, so it may not be installed.
    packages = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(packages / "gptme-coordination" / "src")
    cli_module = importlib.import_module("gptme_coordination.cli")
    prompt = (Path(subagent_module.__file__).parent / "coordination-prompt.md").read_text()
    commands = re.findall(r"^gptme-coordination (.*)$", prompt, re.MULTILINE)
    assert len(commands) >= 6
    for command in commands:
        cli_module.build_parser().parse_args(shlex.split(command, comments=True))


@pytest.mark.parametrize("action", ["run", "spawn"])
def test_coordination_without_its_command_is_a_short_error(tmp_path, monkeypatch, action):
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "a.md").write_text("---\nstate: todo\ncreated: 2026-12-31\n---\n# a\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("gptodo.subagent.shutil.which", lambda _: None)
    result = CliRunner().invoke(cli, [action, "a", "--coordination", "--backend", "claude"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # no traceback
    assert "needs the gptme-coordination command" in " ".join(result.output.split())
    assert not (tmp_path / "state" / "coordination").exists()


@pytest.mark.parametrize(
    ("backend", "own_file"), [("gptme", False), ("claude", True), ("claude", False)]
)
def test_the_coordination_protocol_reaches_the_agent(coord_workspace, backend, own_file):
    """In the prompt where the backend or the caller leaves no system prompt for it."""
    own = coord_workspace / "own.md"
    own.write_text("mine")
    calls: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        spawn_agent(
            task_id="t",
            prompt="do it",
            backend=backend,
            workspace=coord_workspace,
            system_prompt_file=str(own) if own_file else None,
            coordination=True,
        )
    cmd = next(c for c in calls if c and c[0] == backend)
    in_prompt = backend == "gptme" or own_file
    assert ("Follow this protocol." in cmd[-1]) is in_prompt
    if backend == "claude":
        file = Path(cmd[cmd.index("--append-system-prompt-file") + 1])
        assert file.name == ("own.md" if own_file else "agent-system-prompt.md")


def test_setup_coordination_announce_failure(coord_workspace):
    """Test coordination continues when announce subprocess fails."""
    with patch(
        "gptodo.subagent.subprocess.run",
        side_effect=FileNotFoundError("coordination not found"),
    ):
        agent_id, db_path, prompt_path, _ = _setup_coordination(coord_workspace)

    # Should still return valid results despite announce failure
    assert agent_id.startswith("agent_")
    assert db_path.endswith("coord.db")


# ── 401 retry tests ───────────────────────────────────────────────────────────


def _make_proc(returncode: int, stdout: str = "", stderr: str = "") -> MagicMock:
    m = MagicMock()
    m.returncode = returncode
    m.stdout = stdout
    m.stderr = stderr
    return m


def test_spawn_agent_401_retries_and_succeeds(sessions_dir):
    """Tiny 401 output → one retry → succeeds on second attempt."""
    auth_death = MagicMock(
        returncode=1,
        stdout="Error: 401 unauthorized\n",
        stderr="",
    )
    success = MagicMock(returncode=0, stdout="Task complete\n", stderr="")

    with (
        patch("gptodo.subagent.subprocess.run", side_effect=[auth_death, success]),
        patch("gptodo.subagent.time.sleep") as mock_sleep,
    ):
        session = spawn_agent(
            task_id="t1",
            prompt="do something",
            backend="claude",
            background=False,
            workspace=sessions_dir,
        )

    assert session.status == "completed"
    assert mock_sleep.called
    assert mock_sleep.call_args[0][0] >= 1  # backoff > 0s


def test_spawn_agent_401_retries_still_fails(sessions_dir):
    """Two consecutive 401s → one retry → status auth_failed."""
    auth_death = MagicMock(
        returncode=1,
        stdout="authentication_error\n",
        stderr="",
    )

    with (
        patch("gptodo.subagent.subprocess.run", side_effect=[auth_death, auth_death]),
        patch("gptodo.subagent.time.sleep"),
    ):
        session = spawn_agent(
            task_id="t2",
            prompt="do something",
            backend="claude",
            background=False,
            workspace=sessions_dir,
        )

    assert session.status == "auth_failed"
    assert "retried" in (session.error or "")


def test_spawn_agent_large_401_prose_no_retry(sessions_dir):
    """Large output with '401' in prose must NOT trigger a retry."""
    large_output = "I handled the 401 case in PR #401.\n" + "x" * DEFAULT_MAX_BYTES
    big_fail = MagicMock(returncode=1, stdout=large_output, stderr="")

    with (
        patch("gptodo.subagent.subprocess.run", return_value=big_fail) as mock_run,
        patch("gptodo.subagent.time.sleep") as mock_sleep,
    ):
        session = spawn_agent(
            task_id="t3",
            prompt="do something",
            backend="claude",
            background=False,
            workspace=sessions_dir,
        )

    # Only one subprocess call (no retry)
    assert mock_run.call_count == 1
    assert not mock_sleep.called
    assert session.status == "failed"


def test_spawn_agent_gptme_backend_no_401_retry(sessions_dir):
    """gptme backend does NOT get the 401 retry (it has its own auth layer)."""
    auth_death = MagicMock(returncode=1, stdout="401 unauthorized\n", stderr="")

    with (
        patch("gptodo.subagent.subprocess.run", return_value=auth_death) as mock_run,
        patch("gptodo.subagent.time.sleep") as mock_sleep,
    ):
        session = spawn_agent(
            task_id="t4",
            prompt="do something",
            backend="gptme",
            background=False,
            workspace=sessions_dir,
        )

    assert mock_run.call_count == 1
    assert not mock_sleep.called
    assert session.status == "failed"


def test_spawn_agent_codex_backend_no_401_retry(sessions_dir):
    """codex backend does NOT get the 401 retry (claude-only policy)."""
    auth_death = MagicMock(returncode=1, stdout="401 unauthorized\n", stderr="")

    with (
        patch("gptodo.subagent.subprocess.run", return_value=auth_death) as mock_run,
        patch("gptodo.subagent.time.sleep") as mock_sleep,
    ):
        session = spawn_agent(
            task_id="t4c",
            prompt="do something",
            backend="codex",
            background=False,
            workspace=sessions_dir,
        )

    assert mock_run.call_count == 1
    assert not mock_sleep.called
    assert session.status == "failed"


@pytest.mark.parametrize(
    "stderr",
    ["403 Forbidden\n", "credit balance is too low\n", "disabled subscription\n"],
)
def test_spawn_agent_persistent_403_billing_no_retry(sessions_dir, stderr):
    """Persistent 403 / billing failures must not retry or stamp auth_failed."""
    persistent = MagicMock(returncode=1, stdout="", stderr=stderr)

    with (
        patch("gptodo.subagent.subprocess.run", return_value=persistent) as mock_run,
        patch("gptodo.subagent.time.sleep") as mock_sleep,
    ):
        session = spawn_agent(
            task_id="t4p",
            prompt="do something",
            backend="claude",
            background=False,
            workspace=sessions_dir,
        )

    assert mock_run.call_count == 1
    assert not mock_sleep.called
    assert session.status == "failed"


def test_spawn_agent_401_retry_timeout_persists_first_output(sessions_dir):
    """First-attempt output is persisted even if the retry times out."""
    auth_death = MagicMock(
        returncode=1,
        stdout="Error: 401 unauthorized\n",
        stderr="",
    )

    with (
        patch(
            "gptodo.subagent.subprocess.run",
            side_effect=[
                auth_death,
                subprocess.TimeoutExpired(cmd="claude", timeout=1),
            ],
        ),
        patch("gptodo.subagent.time.sleep"),
    ):
        session = spawn_agent(
            task_id="t4t",
            prompt="do something",
            backend="claude",
            background=False,
            workspace=sessions_dir,
        )

    assert session.status == "failed"
    assert "Timeout" in (session.error or "")
    output_path = sessions_dir / "state" / "sessions" / f"{session.session_id}.output"
    assert output_path.exists()
    assert "401 unauthorized" in output_path.read_text()


def test_check_session_background_auth_death_classified(sessions_dir):
    """Background claude session: EXIT_CODE non-zero + tiny auth output → auth_failed."""
    output_file = sessions_dir / "state" / "sessions" / "agent_authtest.output"
    output_file.write_text("authentication_error: 401 unauthorized\nEXIT_CODE=1\n")

    session = _make_session(
        session_id="agent_authtest",
        status="running",
        backend="claude",
        tmux_session="gptodo_agent_authtest",
        output_file=str(output_file),
    )
    save_session(session, sessions_dir)

    # tmux has-session returns 1 → session ended
    with patch("gptodo.subagent.subprocess.run", return_value=MagicMock(returncode=1)):
        updated = check_session("agent_authtest", sessions_dir)

    assert updated is not None
    assert updated.status == "auth_failed", f"expected auth_failed, got {updated.status!r}"
    assert "auth-death" in (updated.error or "")


def test_check_session_background_normal_failure_not_auth(sessions_dir):
    """Background session: EXIT_CODE non-zero, large output → status failed (not auth_failed)."""
    big_output = (
        "Task ran, hit some issue. Exiting.\n" + "x" * DEFAULT_MAX_BYTES + "\nEXIT_CODE=1\n"
    )
    output_file = sessions_dir / "state" / "sessions" / "agent_bigfail.output"
    output_file.write_text(big_output)

    session = _make_session(
        session_id="agent_bigfail",
        status="running",
        tmux_session="gptodo_agent_bigfail",
        output_file=str(output_file),
    )
    save_session(session, sessions_dir)

    with patch("gptodo.subagent.subprocess.run", return_value=MagicMock(returncode=1)):
        updated = check_session("agent_bigfail", sessions_dir)

    assert updated is not None
    assert updated.status == "failed"


@pytest.mark.parametrize("backend", ["gptme", "codex"])
def test_check_session_non_claude_backend_not_auth_failed(sessions_dir, backend):
    """Background gptme/codex sessions stay failed even on tiny 401 output."""
    output_file = sessions_dir / "state" / "sessions" / f"agent_{backend}.output"
    output_file.write_text("authentication_error: 401 unauthorized\nEXIT_CODE=1\n")

    session = _make_session(
        session_id=f"agent_{backend}",
        status="running",
        backend=backend,
        tmux_session=f"gptodo_agent_{backend}",
        output_file=str(output_file),
    )
    save_session(session, sessions_dir)

    with patch("gptodo.subagent.subprocess.run", return_value=MagicMock(returncode=1)):
        updated = check_session(f"agent_{backend}", sessions_dir)

    assert updated is not None
    assert updated.status == "failed"


def test_cleanup_sessions_removes_old_auth_failed(sessions_dir):
    """auth_failed is terminal: expired session JSON/output/prompt are removed."""
    old_started = "2020-01-01T00:00:00+00:00"
    sessions = sessions_dir / "state" / "sessions"
    output_file = sessions / "oldauth.output"
    prompt_file = sessions / "oldauth.prompt"
    output_file.write_text("authentication_error: 401 unauthorized\n")
    prompt_file.write_text("do the thing\n")

    save_session(
        _make_session(
            "oldauth",
            status="auth_failed",
            started=old_started,
            output_file=str(output_file),
        ),
        sessions_dir,
    )
    save_session(
        _make_session("stillrunning", status="running", started=old_started),
        sessions_dir,
    )

    with (
        patch("gptodo.subagent.check_session"),
        patch("gptodo.subagent.subprocess.run", side_effect=FileNotFoundError),
    ):
        count = cleanup_sessions(sessions_dir, older_than_hours=24)

    assert count == 1
    assert not (sessions / "oldauth.json").exists()
    assert not output_file.exists()
    assert not prompt_file.exists()
    assert (sessions / "stillrunning.json").exists()


def test_cleanup_sessions_keeps_recent_auth_failed(sessions_dir):
    """auth_failed sessions younger than the cutoff stay on disk."""
    save_session(_make_session("freshauth", status="auth_failed"), sessions_dir)

    with (
        patch("gptodo.subagent.check_session"),
        patch("gptodo.subagent.subprocess.run", side_effect=FileNotFoundError),
    ):
        count = cleanup_sessions(sessions_dir, older_than_hours=24)

    assert count == 0
    loaded = load_session("freshauth", sessions_dir)
    assert loaded is not None
    assert loaded.status == "auth_failed"


def test_terminal_statuses_include_auth_failed():
    assert "auth_failed" in TERMINAL_SESSION_STATUSES
    assert "running" not in TERMINAL_SESSION_STATUSES


def test_sessions_cli_accepts_auth_failed_status():
    """gptodo sessions --status auth_failed is a valid Choice, not rejected."""
    from click.testing import CliRunner

    status_opt = next(p for p in cli.commands["sessions"].params if p.name == "status")
    assert "auth_failed" in status_opt.type.choices

    runner = CliRunner()
    result = runner.invoke(cli, ["sessions", "--help"])
    assert result.exit_code == 0
    assert "auth_failed" in result.output


def _write_task(tasks_dir, name, **metadata):
    lines = ["---"]
    for key, value in metadata.items():
        lines.append(f"{key}: {value}")
    lines.extend(["---", f"# {name}"])
    (tasks_dir / f"{name}.md").write_text("\n".join(lines))


@pytest.mark.parametrize("status", ["auth_failed", "failed"])
def test_execute_task_agent_returns_false_on_terminal_failure(sessions_dir, monkeypatch, status):
    """_execute_task_agent must return False on failed/auth_failed (not None)."""
    from gptodo.cli import _execute_task_agent

    tasks_dir = sessions_dir / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir, "my-task", state="todo", created="2026-08-30T00:00:00")
    (sessions_dir / ".git").mkdir()
    monkeypatch.chdir(sessions_dir)

    fake = _make_session(status=status, error="auth-death: transient 401", backend="claude")
    monkeypatch.setattr("gptodo.cli.spawn_agent", lambda **kwargs: fake)

    ok = _execute_task_agent(
        task_id="my-task",
        prompt=None,
        agent_type="general",
        backend="claude",
        background=False,
        model=None,
        timeout=60,
    )
    assert ok is False


def test_execute_task_agent_returns_true_on_completed(sessions_dir, monkeypatch):
    from gptodo.cli import _execute_task_agent

    tasks_dir = sessions_dir / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir, "my-task", state="todo", created="2026-08-30T00:00:00")
    (sessions_dir / ".git").mkdir()
    monkeypatch.chdir(sessions_dir)

    fake = _make_session(status="completed", backend="claude")
    monkeypatch.setattr("gptodo.cli.spawn_agent", lambda **kwargs: fake)

    ok = _execute_task_agent(
        task_id="my-task",
        prompt=None,
        agent_type="general",
        backend="claude",
        background=False,
        model=None,
        timeout=60,
    )
    assert ok is True


def test_loop_counts_auth_failed_as_failure(sessions_dir, monkeypatch):
    """Sequential gptodo loop must not count an auth_failed spawn as success."""
    from click.testing import CliRunner

    tasks_dir = sessions_dir / "tasks"
    tasks_dir.mkdir()
    _write_task(tasks_dir, "fail-task", state="todo", created="2026-08-30T00:00:00")
    _write_task(tasks_dir, "ok-task", state="todo", created="2026-08-30T00:01:00")
    (sessions_dir / ".git").mkdir()
    monkeypatch.chdir(sessions_dir)

    outcomes = {"fail-task": False, "ok-task": True}

    def fake_execute(task_id, **kwargs):
        return outcomes[task_id]

    monkeypatch.setattr("gptodo.cli._execute_task_agent", fake_execute)

    result = CliRunner().invoke(cli, ["loop", "-n", "2"])
    assert result.exit_code == 0, result.output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "1 succeeded, 1 failed" in plain


@pytest.mark.parametrize("extra", [[], ["--parallel", "2"]], ids=["sequential", "parallel"])
def test_loop_only_dispatches_selectable_states(sessions_dir, monkeypatch, extra):
    """One task per canonical state: only backlog, todo and active reach an agent."""
    from click.testing import CliRunner

    from gptodo.utils import get_canonical_states

    tasks_dir = sessions_dir / "tasks"
    tasks_dir.mkdir()
    states = get_canonical_states()
    assert {"draft", "someday", "waiting", "done", "cancelled", "expired"} <= set(states)
    for state in states:
        _write_task(tasks_dir, f"{state}-task", state=state, created="2026-08-30T00:00:00")
    (sessions_dir / ".git").mkdir()
    monkeypatch.chdir(sessions_dir)

    dispatched = []

    def fake_execute(task_id, **kwargs):
        dispatched.append(task_id)
        return True

    monkeypatch.setattr("gptodo.cli._execute_task_agent", fake_execute)

    result = CliRunner().invoke(cli, ["loop", "-n", "50", *extra])
    assert result.exit_code == 0, result.output
    assert sorted(dispatched) == ["active-task", "backlog-task", "todo-task"]


# ── Dispatch lineage tests (BOB_PARENT_SESSION_ID / BOB_DISPATCH_KIND) ────────


def test_spawn_agent_background_sets_dispatch_lineage(sessions_dir, monkeypatch):
    """Background tmux commands export dispatch kind and parent session ID."""
    monkeypatch.setenv("CC_SESSION_ID", "cc-parent-abc123")
    monkeypatch.delenv("AGENT_SESSION_ID", raising=False)
    monkeypatch.delenv("BOB_SESSION_ID", raising=False)

    with patch("gptodo.subagent.subprocess.run", return_value=_make_proc(returncode=0)) as mock_run:
        spawn_agent(
            task_id="t-bg-lineage",
            prompt="work",
            backend="claude",
            background=True,
            workspace=sessions_dir,
        )

    tmux_cmd = mock_run.call_args.args[0]
    assert tmux_cmd[:4] == ["tmux", "new-session", "-d", "-s"]
    assert tmux_cmd[4].startswith("gptodo_agent_")
    assert tmux_cmd[5:7] == ["-c", str(sessions_dir)]
    assert "export AGENT_SESSION_ID=agent_" in tmux_cmd[7]
    assert "export AGENT_DISPATCH_KIND=gptodo-spawn" in tmux_cmd[7]
    assert "export AGENT_PARENT_SESSION_ID=cc-parent-abc123" in tmux_cmd[7]
    # Legacy spellings stay written alongside the neutral ones.
    assert "export BOB_SESSION_ID=agent_" in tmux_cmd[7]
    assert "export BOB_DISPATCH_KIND=gptodo-spawn" in tmux_cmd[7]
    assert "export BOB_PARENT_SESSION_ID=cc-parent-abc123" in tmux_cmd[7]


def test_spawn_agent_background_clears_inherited_parent_session_id(sessions_dir, monkeypatch):
    """Background tmux commands do not inherit a stale grandparent ID."""
    monkeypatch.delenv("CC_SESSION_ID", raising=False)
    monkeypatch.delenv("AGENT_SESSION_ID", raising=False)
    monkeypatch.delenv("BOB_SESSION_ID", raising=False)
    monkeypatch.setenv("AGENT_PARENT_SESSION_ID", "stale-grandparent")
    monkeypatch.setenv("BOB_PARENT_SESSION_ID", "stale-grandparent")

    with patch("gptodo.subagent.subprocess.run", return_value=_make_proc(returncode=0)) as mock_run:
        spawn_agent(
            task_id="t-bg-no-parent",
            prompt="work",
            backend="claude",
            background=True,
            workspace=sessions_dir,
        )

    tmux_cmd = mock_run.call_args.args[0]
    assert "AGENT_PARENT_SESSION_ID" in tmux_cmd[7]
    assert "export AGENT_PARENT_SESSION_ID=" not in tmux_cmd[7]
    assert "BOB_PARENT_SESSION_ID" in tmux_cmd[7]
    assert "export BOB_PARENT_SESSION_ID=" not in tmux_cmd[7]


@pytest.mark.parametrize("backend", ["gptme", "claude", "codex"])
def test_spawn_agent_foreground_sets_child_session_lineage(sessions_dir, backend):
    """Every foreground backend receives its own ID and gptodo-spawn kind."""
    captured_env: dict = {}

    def _fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        session = spawn_agent(
            task_id="t-dk",
            prompt="work",
            backend=backend,
            background=False,
            workspace=sessions_dir,
        )

    assert captured_env.get("AGENT_SESSION_ID") == session.session_id
    assert captured_env.get("AGENT_DISPATCH_KIND") == "gptodo-spawn"
    assert captured_env.get("BOB_SESSION_ID") == session.session_id
    assert captured_env.get("BOB_DISPATCH_KIND") == "gptodo-spawn"


@pytest.mark.parametrize("backend", ["gptme", "claude", "codex"])
def test_spawn_agent_foreground_sets_parent_session_id_from_cc_session_id(
    sessions_dir, backend, monkeypatch
):
    """Lineage is set from CC_SESSION_ID when available (both spellings)."""
    monkeypatch.setenv("CC_SESSION_ID", "cc-parent-abc123")
    monkeypatch.delenv("AGENT_SESSION_ID", raising=False)
    monkeypatch.delenv("BOB_SESSION_ID", raising=False)

    captured_env: dict = {}

    def _fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        session = spawn_agent(
            task_id="t-pid-cc",
            prompt="work",
            backend=backend,
            background=False,
            workspace=sessions_dir,
        )

    assert captured_env.get("AGENT_SESSION_ID") == session.session_id
    assert captured_env.get("AGENT_PARENT_SESSION_ID") == "cc-parent-abc123"
    assert captured_env.get("BOB_SESSION_ID") == session.session_id
    assert captured_env.get("BOB_PARENT_SESSION_ID") == "cc-parent-abc123"


@pytest.mark.parametrize("backend", ["gptme", "claude"])
def test_spawn_agent_foreground_sets_parent_session_id_from_bob_session_id(
    sessions_dir, backend, monkeypatch
):
    """The legacy BOB_SESSION_ID still feeds the parent when CC_SESSION_ID is absent."""
    monkeypatch.delenv("CC_SESSION_ID", raising=False)
    monkeypatch.delenv("AGENT_SESSION_ID", raising=False)
    monkeypatch.setenv("BOB_SESSION_ID", "bob-parent-xyz789")

    captured_env: dict = {}

    def _fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        session = spawn_agent(
            task_id="t-pid-bob",
            prompt="work",
            backend=backend,
            background=False,
            workspace=sessions_dir,
        )

    assert captured_env.get("AGENT_PARENT_SESSION_ID") == "bob-parent-xyz789"
    assert captured_env.get("BOB_SESSION_ID") == session.session_id
    assert captured_env.get("BOB_PARENT_SESSION_ID") == "bob-parent-xyz789"


@pytest.mark.parametrize("backend", ["gptme", "claude"])
def test_spawn_agent_foreground_parent_prefers_neutral_agent_session_id(
    sessions_dir, backend, monkeypatch
):
    """AGENT_SESSION_ID wins over an inherited legacy BOB_SESSION_ID."""
    monkeypatch.delenv("CC_SESSION_ID", raising=False)
    monkeypatch.setenv("AGENT_SESSION_ID", "neutral-parent-abc")
    monkeypatch.setenv("BOB_SESSION_ID", "legacy-parent-xyz")

    captured_env: dict = {}

    def _fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        spawn_agent(
            task_id="t-pid-neutral",
            prompt="work",
            backend=backend,
            background=False,
            workspace=sessions_dir,
        )

    assert captured_env.get("AGENT_PARENT_SESSION_ID") == "neutral-parent-abc"
    assert captured_env.get("BOB_PARENT_SESSION_ID") == "neutral-parent-abc"


def test_spawn_agent_foreground_no_parent_session_id_when_env_absent(sessions_dir, monkeypatch):
    """No parent key when neither CC_SESSION_ID nor AGENT_/BOB_SESSION_ID is set."""
    monkeypatch.delenv("CC_SESSION_ID", raising=False)
    monkeypatch.delenv("AGENT_SESSION_ID", raising=False)
    monkeypatch.delenv("BOB_SESSION_ID", raising=False)
    monkeypatch.setenv("AGENT_PARENT_SESSION_ID", "stale-grandparent")
    monkeypatch.setenv("BOB_PARENT_SESSION_ID", "stale-grandparent")

    captured_env: dict = {}

    def _fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        session = spawn_agent(
            task_id="t-nopid",
            prompt="work",
            backend="claude",
            background=False,
            workspace=sessions_dir,
        )

    assert captured_env.get("AGENT_SESSION_ID") == session.session_id
    assert "AGENT_PARENT_SESSION_ID" not in captured_env
    assert "BOB_PARENT_SESSION_ID" not in captured_env
    assert captured_env.get("AGENT_DISPATCH_KIND") == "gptodo-spawn"
    assert captured_env.get("BOB_DISPATCH_KIND") == "gptodo-spawn"


def test_spawn_agent_foreground_dispatch_kind_overrides_inherited(sessions_dir, monkeypatch):
    """gptodo-spawn overrides any inherited dispatch kind (either spelling)."""
    monkeypatch.setenv("AGENT_DISPATCH_KIND", "worker")
    monkeypatch.setenv("BOB_DISPATCH_KIND", "worker")

    captured_env: dict = {}

    def _fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        spawn_agent(
            task_id="t-override",
            prompt="work",
            backend="gptme",
            background=False,
            workspace=sessions_dir,
        )

    assert captured_env.get("AGENT_DISPATCH_KIND") == "gptodo-spawn"
    assert captured_env.get("BOB_DISPATCH_KIND") == "gptodo-spawn"


def test_check_session_reads_output_cut_inside_a_character(sessions_dir):
    """A timeout can kill the child halfway through a multi-byte character."""
    output_file = sessions_dir / "state" / "sessions" / "agent_cut.output"
    output_file.write_bytes("done —".encode()[:-1] + b"\nEXIT_CODE=124\n")
    save_session(
        _make_session(
            session_id="agent_cut",
            tmux_session="gptodo_agent_cut",
            output_file=str(output_file),
        ),
        sessions_dir,
    )

    with patch("gptodo.subagent.subprocess.run", return_value=MagicMock(returncode=1)):
        updated = check_session("agent_cut", sessions_dir)
        output = get_session_output("agent_cut", sessions_dir)

    assert updated is not None
    assert updated.status == "failed"
    assert "EXIT_CODE=124" in output


def test_cleanup_sessions_kills_only_orphans_of_this_workspace(sessions_dir, tmp_path):
    """The tmux server is shared: other repositories' agents must survive."""
    other = tmp_path / "other repo"
    now = int(datetime.now(timezone.utc).timestamp())
    old = now - 3600
    listing = (
        f"gptodo_agent_orphan {old} {sessions_dir}\n"
        f"gptodo_agent_starting {now} {sessions_dir}\n"
        f"gptodo_agent_other {old} {other}\n"
        f"gptodo_agent_nested {old} {sessions_dir}/.worktrees/x\n"
        f"gptodo_agent_unknown {old} \n"
        f"editor {old} {sessions_dir}\n"
    )
    killed = []

    def fake_run(cmd, **kwargs):
        if cmd[1] == "kill-session":
            killed.append(cmd[-1])
        return MagicMock(returncode=0, stdout=listing if cmd[1] == "list-sessions" else "")

    with patch("gptodo.subagent.subprocess.run", side_effect=fake_run):
        count = cleanup_sessions(sessions_dir, older_than_hours=24)

    assert killed == ["gptodo_agent_orphan"]
    assert count == 1


def test_spawn_records_the_workspace_on_the_tmux_session(sessions_dir):
    with patch("gptodo.subagent.subprocess.run", return_value=MagicMock(returncode=0)) as run:
        spawn_agent(task_id="t", prompt="hi", background=True, workspace=sessions_dir)

    cmd = run.call_args_list[-1].args[0]
    assert cmd[cmd.index("-c") + 1] == str(sessions_dir)


_KEYS = {
    "OPENAI_API_KEY": "sk-openai-secret",
    "ANTHROPIC_API_KEY": "sk-ant-secret",
    "OPENROUTER_API_KEY": "sk-or-'quoted' $(secret)\nsecond line",
}


def _spawn_with_keys(workspace, monkeypatch, backend="gptme", tmux=None):
    for key, value in _KEYS.items():
        monkeypatch.setenv(key, value)
    with patch(
        "gptodo.subagent.subprocess.run", side_effect=tmux, return_value=MagicMock(returncode=0)
    ) as run:
        session = spawn_agent(
            task_id="t", prompt="hi", backend=backend, background=True, workspace=workspace
        )
    return session, [str(arg) for call in run.call_args_list for arg in call.args[0]]


def test_spawn_keeps_keys_off_the_command_line(sessions_dir, monkeypatch):
    session, args = _spawn_with_keys(sessions_dir, monkeypatch)

    assert args
    assert not [arg for arg in args if "secret" in arg]
    key_file = get_sessions_dir(sessions_dir) / f"{session.session_id}.env"
    assert key_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("close_profile_fd", [False, True])
def test_spawned_agent_gets_the_keys_and_the_file_is_gone(tmp_path, monkeypatch, close_profile_fd):
    """Runs the command tmux would run, with an agent that reports what it sees."""
    workspace = tmp_path / "it's a repo"
    workspace.mkdir()
    stub = tmp_path / "bin" / "gptme"
    stub.parent.mkdir()
    stub.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$OPENAI_API_KEY" "$ANTHROPIC_API_KEY" "$OPENROUTER_API_KEY"\n'
        'if [ "${GPTODO_AGENT_KEY_EXPORTS+x}" ]; then echo unexpected-handoff-variable; fi\n'
        "ls state/sessions/*.env 2>/dev/null; exit 0\n"
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}:{os.environ['PATH']}")
    session, args = _spawn_with_keys(workspace, monkeypatch)
    for key in _KEYS:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    # Restore the stub path after /etc/profile, which may replace PATH.
    (tmp_path / ".bash_profile").write_text(
        f"export PATH={shlex.quote(os.environ['PATH'])}\n"
        + ("exec 3<&-\n" if close_profile_fd else "")
    )

    subprocess.run(
        args[args.index(";") - 1], shell=True, check=False, capture_output=True, timeout=20
    )

    output = Path(session.output_file).read_text(encoding="utf-8")
    assert output == "\n".join([*_KEYS.values(), "EXIT_CODE=0", ""])


def test_failed_spawn_leaves_no_key_file(sessions_dir, monkeypatch):
    session, _ = _spawn_with_keys(
        sessions_dir, monkeypatch, tmux=lambda *a, **k: MagicMock(returncode=1, stderr="no server")
    )
    assert session.status == "failed"
    with pytest.raises(FileNotFoundError):
        _spawn_with_keys(sessions_dir, monkeypatch, tmux=FileNotFoundError("tmux"))

    assert not list(get_sessions_dir(sessions_dir).glob("*.env"))


def test_spawn_without_keys_writes_no_key_file(sessions_dir, monkeypatch):
    _spawn_with_keys(sessions_dir, monkeypatch, backend="claude")

    assert not list(get_sessions_dir(sessions_dir).glob("*.env"))


def test_check_session_removes_keys_after_shell_startup_failure(tmp_path, monkeypatch):
    """tmux started, but login-shell initialization exited before sourcing keys."""
    session, _ = _spawn_with_keys(tmp_path, monkeypatch)
    key_file = get_sessions_dir(tmp_path) / f"{session.session_id}.env"
    assert key_file.exists()
    with patch("gptodo.subagent.subprocess.run", return_value=MagicMock(returncode=1)):
        checked = check_session(session.session_id, tmp_path)
    assert checked.status != "running"
    assert not key_file.exists()
    assert load_session(session.session_id, tmp_path) is not None


def test_kill_session_removes_unconsumed_keys(tmp_path, monkeypatch):
    session, _ = _spawn_with_keys(tmp_path, monkeypatch)
    key_file = get_sessions_dir(tmp_path) / f"{session.session_id}.env"
    with patch("gptodo.subagent.subprocess.run", return_value=MagicMock(returncode=0)):
        assert kill_session(session.session_id, tmp_path)
    assert not key_file.exists()


def test_cleanup_removes_orphaned_keys_but_preserves_new_spawns(tmp_path):
    """A parent crash before save_session leaves no JSON to discover the file."""
    sessions = get_sessions_dir(tmp_path)
    old = sessions / "agent_old.env"
    fresh = sessions / "agent_fresh.env"
    old.write_text("export OPENAI_API_KEY=test\n")
    fresh.write_text("export OPENAI_API_KEY=test\n")
    os.utime(old, (1, 1))
    with patch("gptodo.subagent.subprocess.run", side_effect=FileNotFoundError):
        cleanup_sessions(tmp_path)
    assert not old.exists()
    assert fresh.exists()


@pytest.mark.parametrize("status", ["failed", "killed", "completed", "auth_failed"])
def test_cleanup_removes_keys_for_recent_terminal_session(tmp_path, status):
    sessions = get_sessions_dir(tmp_path)
    save_session(_make_session("agent_recent", status=status), tmp_path)
    key_file = sessions / "agent_recent.env"
    key_file.write_text("export OPENAI_API_KEY=test\n")
    with patch("gptodo.subagent.subprocess.run", side_effect=FileNotFoundError):
        assert cleanup_sessions(tmp_path) == 0
    assert not key_file.exists()
    assert (sessions / "agent_recent.json").exists()


def test_login_shell_failure_unlinks_keys_before_initialization(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".bash_profile").write_text("exit 9\n")
    session, args = _spawn_with_keys(tmp_path, monkeypatch)
    result = subprocess.run(args[args.index(";") - 1], shell=True, capture_output=True, timeout=20)
    assert result.returncode == 9
    assert not list(get_sessions_dir(tmp_path).glob("*.env"))
    assert not Path(session.output_file).exists()


def test_failed_kill_preserves_running_session_and_unconsumed_keys(tmp_path, monkeypatch):
    session, _ = _spawn_with_keys(tmp_path, monkeypatch)
    key_file = get_sessions_dir(tmp_path) / f"{session.session_id}.env"
    with patch("gptodo.subagent.subprocess.run", return_value=MagicMock(returncode=1)):
        assert not kill_session(session.session_id, tmp_path)
    assert key_file.exists()
    saved = load_session(session.session_id, tmp_path)
    assert saved is not None
    assert saved.status == "running"


def test_spawn_agent_type_instructions_differ_between_plan_and_execute(sessions_dir):
    """plan, explore, and execute each prepend distinct mode instructions."""
    prompts: dict[str, str] = {}

    for agent_type in ("general", "explore", "plan", "execute"):
        captured_cmd: list[str] = []

        def _fake_run(cmd, **kwargs):
            captured_cmd.extend(cmd)
            return _make_proc(returncode=0, stdout="done")

        with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
            spawn_agent(
                task_id=f"t-{agent_type}",
                prompt="base task prompt",
                agent_type=agent_type,
                backend="gptme",
                background=False,
                workspace=sessions_dir,
            )

        prompts[agent_type] = captured_cmd[-1]

    assert prompts["plan"] != prompts["execute"]
    assert prompts["explore"] != prompts["execute"]
    assert "without modifying files" in prompts["plan"]
    assert "without modifying files" in prompts["explore"]
    assert "Mode: execute" in prompts["execute"]
    assert prompts["general"] == "base task prompt"
    for p in prompts.values():
        assert "base task prompt" in p


@pytest.mark.parametrize("agent_type", ["plan", "explore"])
def test_spawn_agent_claude_readonly_types_use_plan_permission_mode(sessions_dir, agent_type):
    """plan and explore on claude backend use --permission-mode plan, not --dangerously-skip-permissions."""
    captured_fg: list[str] = []
    captured_bg: list[str] = []

    def _fake_fg(cmd, **kwargs):
        captured_fg.extend(cmd)
        return _make_proc(returncode=0, stdout="done")

    def _fake_bg(cmd, **kwargs):
        captured_bg.extend(cmd)
        return _make_proc(returncode=0, stdout="")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_fg):
        spawn_agent(
            task_id="t-ro-fg",
            prompt="analyze",
            agent_type=agent_type,
            backend="claude",
            background=False,
            workspace=sessions_dir,
        )

    assert "--dangerously-skip-permissions" not in captured_fg
    assert "--permission-mode" in captured_fg
    idx = captured_fg.index("--permission-mode")
    assert captured_fg[idx + 1] == "plan"

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_bg):
        spawn_agent(
            task_id="t-ro-bg",
            prompt="analyze",
            agent_type=agent_type,
            backend="claude",
            background=True,
            workspace=sessions_dir,
        )

    tmux_cmd = " ".join(captured_bg)
    assert "--dangerously-skip-permissions" not in tmux_cmd
    assert "--permission-mode plan" in tmux_cmd


@pytest.mark.parametrize("agent_type", ["general", "execute"])
def test_spawn_agent_claude_write_types_keep_skip_permissions(sessions_dir, agent_type):
    """general and execute on claude backend keep --dangerously-skip-permissions."""
    captured_fg: list[str] = []

    def _fake_fg(cmd, **kwargs):
        captured_fg.extend(cmd)
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_fg):
        spawn_agent(
            task_id="t-rw-fg",
            prompt="implement",
            agent_type=agent_type,
            backend="claude",
            background=False,
            workspace=sessions_dir,
        )

    assert "--dangerously-skip-permissions" in captured_fg
    assert "--permission-mode" not in captured_fg


def _coordination_workspace(sessions_dir):
    """Create the coordination system prompt a coordinated spawn requires."""
    coord_prompt = sessions_dir / "packages" / "coordination" / "agent-system-prompt.md"
    coord_prompt.parent.mkdir(parents=True, exist_ok=True)
    coord_prompt.write_text("coordination protocol")
    return sessions_dir


def test_spawn_agent_claude_readonly_coordination_allows_coordination_cli(sessions_dir):
    """plan/explore under plan mode keep the coordination CLI: announce/claim/complete
    are the agent bus, and plan mode otherwise makes the agent decline them."""
    workspace = _coordination_workspace(sessions_dir)
    calls: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        spawn_agent(
            task_id="t-coord",
            prompt="analyze",
            agent_type="plan",
            backend="claude",
            background=False,
            workspace=workspace,
            coordination=True,
        )

    claude_cmd = next(c for c in calls if c and c[0] == "claude")
    assert "--permission-mode" in claude_cmd
    assert claude_cmd[claude_cmd.index("--permission-mode") + 1] == "plan"
    assert "--allowedTools" in claude_cmd
    assert claude_cmd[claude_cmd.index("--allowedTools") + 1] == "Bash(coordination *)"

    prompt = claude_cmd[-1]
    assert "coordination protocol" in prompt
    assert "Read-only mode note" in prompt


def test_spawn_agent_claude_readonly_coordination_background_allows_coordination_cli(
    sessions_dir,
):
    """The tmux background launch carries the same coordination allowance."""
    workspace = _coordination_workspace(sessions_dir)
    calls: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _make_proc(returncode=0, stdout="")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        spawn_agent(
            task_id="t-coord-bg",
            prompt="analyze",
            agent_type="explore",
            backend="claude",
            background=True,
            workspace=workspace,
            coordination=True,
        )

    tmux_cmd = next(c for c in calls if c and c[0] == "tmux")
    shell_cmd = " ".join(tmux_cmd)
    assert "--permission-mode plan" in shell_cmd
    assert "Bash(coordination *)" in shell_cmd


def test_spawn_agent_claude_readonly_without_coordination_has_no_allowed_tools(sessions_dir):
    """Read-only without coordination stays strictly plan mode."""
    calls: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _make_proc(returncode=0, stdout="done")

    with patch("gptodo.subagent.subprocess.run", side_effect=_fake_run):
        spawn_agent(
            task_id="t-ro-only",
            prompt="analyze",
            agent_type="plan",
            backend="claude",
            background=False,
            workspace=sessions_dir,
        )

    claude_cmd = next(c for c in calls if c and c[0] == "claude")
    assert "--allowedTools" not in claude_cmd
    assert "Read-only mode note" not in claude_cmd[-1]


@pytest.mark.parametrize("agent_type", ["plan", "explore"])
@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("explicit_db", [False, True])
def test_readonly_coordination_prompt_permits_claim_and_complete(
    sessions_dir, agent_type, background, explicit_db
):
    """Both launch paths must exempt the full bus lifecycle from read-only work."""
    workspace = _coordination_workspace(sessions_dir)
    with patch(
        "gptodo.subagent.subprocess.run", return_value=_make_proc(returncode=0, stdout="done")
    ) as run:
        session = spawn_agent(
            task_id="t-coord-lifecycle",
            prompt="Investigate the task without editing project files.",
            agent_type=agent_type,
            backend="claude",
            background=background,
            workspace=workspace,
            coordination=not explicit_db,
            coordination_db=str(workspace / "explicit.db") if explicit_db else None,
        )

    if background:
        prompt = (workspace / "state" / "sessions" / f"{session.session_id}.prompt").read_text()
    else:
        claude_cmd = next(
            call.args[0] for call in run.call_args_list if call.args[0][0] == "claude"
        )
        prompt = claude_cmd[-1]

    note = prompt.split("\n\n", 1)[0]
    assert "claim" in note
    assert "complete" in note
    assert "is allowed" in note
    assert "read-only" in note
    assert "without modifying files or committing changes" in prompt


def test_sessions_command_notices_that_an_agent_ended(sessions_dir, monkeypatch):
    """`gptodo sessions` kept showing "running" until `output` was called."""
    output = sessions_dir / "agent.output"
    output.write_text("done\nEXIT_CODE=0\n")
    save_session(
        _make_session(tmux_session="gptodo_no_such_session", output_file=str(output)),
        sessions_dir,
    )
    monkeypatch.setattr("gptodo.cli.find_repo_root", lambda _: sessions_dir)
    monkeypatch.setattr("gptodo.subagent.subprocess.run", lambda *a, **k: MagicMock(returncode=1))

    def listed(*args: str) -> list[str]:
        result = CliRunner().invoke(cli, ["sessions", "--json", *args])
        assert result.exit_code == 0, result.output
        return [s["status"] for s in json.loads(result.output)]

    assert listed("--status", "running") == []
    assert listed("--status", "completed") == ["completed"]
    assert listed() == ["completed"]
