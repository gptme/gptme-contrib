"""Tests for the executor abstraction."""

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from gptme_runloops.utils import execution as execution_mod
from gptme_runloops.utils.execution import ExecutionResult
from gptme_runloops.utils.executor import (
    ClaudeCodeExecutor,
    Executor,
    GptmeExecutor,
    GrokBuildExecutor,
    get_executor,
    list_backends,
)

# --- Executor ABC tests ---


def test_executor_is_abstract():
    """Test that Executor cannot be instantiated directly."""
    with pytest.raises(TypeError):
        Executor()  # type: ignore[abstract]


class MockExecutor(Executor):
    """Concrete executor for testing."""

    name = "mock"

    def execute(self, prompt, workspace, timeout, **kwargs):
        return ExecutionResult(exit_code=0)


def test_mock_executor_instantiation():
    """Test that a concrete executor can be instantiated."""
    executor = MockExecutor()
    assert executor.name == "mock"


def test_mock_executor_execute():
    """Test basic execute on a mock executor."""
    executor = MockExecutor()
    result = executor.execute("test", Path("/tmp"), 60)
    assert result.success
    assert result.exit_code == 0


# --- GptmeExecutor tests ---


def test_gptme_executor_name():
    """Test GptmeExecutor has correct name."""
    executor = GptmeExecutor()
    assert executor.name == "gptme"


def test_gptme_executor_delegates_to_execute_gptme():
    """Test that GptmeExecutor delegates to execute_gptme function."""
    executor = GptmeExecutor()

    with patch("gptme_runloops.utils.executor.execute_gptme") as mock:
        mock.return_value = ExecutionResult(exit_code=0)

        result = executor.execute(
            prompt="test prompt",
            workspace=Path("/tmp"),
            timeout=300,
            model="test-model",
            tool_format="xml",
            tools="save,read",
        )

        assert result.success
        mock.assert_called_once_with(
            prompt="test prompt",
            workspace=Path("/tmp"),
            timeout=300,
            non_interactive=True,
            run_type="run",
            model="test-model",
            tool_format="xml",
            tools="save,read",
            env=None,
        )


def test_gptme_executor_passes_run_type():
    """Test that run_type is passed through to execute_gptme."""
    executor = GptmeExecutor()

    with patch("gptme_runloops.utils.executor.execute_gptme") as mock:
        mock.return_value = ExecutionResult(exit_code=0)

        executor.execute(
            prompt="test",
            workspace=Path("/tmp"),
            timeout=60,
            run_type="autonomous",
        )

        call_kwargs = mock.call_args
        assert call_kwargs[1]["run_type"] == "autonomous"


class _FinishedPopen:
    """Stand-in for a pipeline that already exited 0."""

    pid = -1

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def gptme_child_env(tmp_path, monkeypatch):
    """Capture what a real child process receives through the gptme route."""
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    binary = binary_dir / "gptme"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "from pathlib import Path\n"
        "Path('child-env.json').write_text(json.dumps(dict(os.environ)))\n"
    )
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GPTME_SHELL_AUTO_BACKGROUND", "true")
    monkeypatch.setenv("GPTME_SHELL_FOREGROUND_TIMEOUT", "120")
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(execution_mod, "GLOBAL_LOG_DIR", logs)
    return tmp_path / "child-env.json"


@pytest.mark.parametrize(
    ("inherited", "override", "expected"),
    [
        (None, None, "600"),
        ("", None, "600"),
        ("120", None, "600"),
        ("1260", None, "1260"),
        ("3", None, "3"),
        ("120", "120", "120"),
        ("1260", "5", "5"),
    ],
)
def test_gptme_executor_child_shell_timeout(
    tmp_path, monkeypatch, gptme_child_env, inherited, override, expected
):
    """Default leaves time to promote; explicit and longer timeouts survive."""
    if inherited is None:
        monkeypatch.delenv("GPTME_SHELL_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("GPTME_SHELL_TIMEOUT", inherited)
    env = {"GPTME_SHELL_TIMEOUT": override} if override is not None else None

    result = GptmeExecutor().execute("Test", tmp_path, timeout=10, env=env)

    assert result.success
    child_env = json.loads(gptme_child_env.read_text())
    assert child_env["GPTME_SHELL_TIMEOUT"] == expected
    assert child_env["GPTME_SHELL_FOREGROUND_TIMEOUT"] == "120"
    assert child_env["GPTME_SHELL_AUTO_BACKGROUND"] == "true"


@pytest.mark.parametrize(("override", "expected"), [(None, "120"), ("5", "5")])
def test_execute_gptme_explicit_shell_timeout(
    tmp_path, monkeypatch, gptme_child_env, override, expected
):
    """Explicit arguments win over inherited env, caller env wins over both."""
    monkeypatch.setenv("GPTME_SHELL_TIMEOUT", "1260")
    env = {"GPTME_SHELL_TIMEOUT": override} if override is not None else None
    result = execution_mod.execute_gptme(
        "Test", tmp_path, timeout=10, shell_timeout=120, env=env
    )
    assert result.success
    assert json.loads(gptme_child_env.read_text())["GPTME_SHELL_TIMEOUT"] == expected


def test_execute_gptme_persists_trajectory_and_removes_isolated_logs(
    tmp_path, monkeypatch
):
    """execute_gptme copies conversation.jsonl durably and removes GPTME_LOGS_HOME."""
    global_log_dir = tmp_path / "global-logs"
    global_log_dir.mkdir()
    monkeypatch.setattr(execution_mod, "GLOBAL_LOG_DIR", global_log_dir)
    monkeypatch.setattr(execution_mod.shutil, "which", lambda _: "/usr/bin/gptme")

    isolated_log_dirs: list[Path] = []

    def fake_run(cmd, *, env, **kwargs):
        isolated_logs = Path(env["GPTME_LOGS_HOME"])
        isolated_log_dirs.append(isolated_logs)
        session_dir = isolated_logs / "2026-07-02-test-session"
        session_dir.mkdir(parents=True)
        (session_dir / "conversation.jsonl").write_text('{"role": "user"}\n')
        return _FinishedPopen()

    monkeypatch.setattr(execution_mod.subprocess, "Popen", fake_run)

    result = execution_mod.execute_gptme(
        "Test prompt",
        workspace=tmp_path,
        timeout=60,
        run_type="test",
    )

    assert result.success
    assert result.trajectory_path is not None
    assert result.trajectory_path.exists()
    assert result.trajectory_path.parent.parent == global_log_dir
    assert isolated_log_dirs
    assert isolated_log_dirs[0] not in result.trajectory_path.parents
    assert not isolated_log_dirs[0].exists()
    assert not list(tmp_path.glob(".gptme-prompt-*.txt"))


def test_execute_gptme_sends_the_prompt_text(tmp_path, monkeypatch):
    """gptme includes a file only when it is written as @path."""
    monkeypatch.setattr(execution_mod, "GLOBAL_LOG_DIR", tmp_path)
    monkeypatch.setattr(execution_mod.shutil, "which", lambda _: "/usr/bin/gptme")
    included: list[str] = []

    def fake_run(cmd, **kwargs):
        words = shlex.split(cmd[-1])  # the line that bash runs
        included.extend(
            Path(w[1:]).read_text(encoding="utf-8") for w in words if w.startswith("@")
        )
        return _FinishedPopen()

    monkeypatch.setattr(execution_mod.subprocess, "Popen", fake_run)
    execution_mod.execute_gptme("Test prompt", workspace=tmp_path, timeout=60)
    assert included == ["Test prompt"]


def test_execute_gptme_logs_duplicate_conversation_files(tmp_path, monkeypatch):
    """Unexpected duplicate conversation.jsonl files are visible in the run log."""
    global_log_dir = tmp_path / "global-logs"
    global_log_dir.mkdir()
    monkeypatch.setattr(execution_mod, "GLOBAL_LOG_DIR", global_log_dir)
    monkeypatch.setattr(execution_mod.shutil, "which", lambda _: "/usr/bin/gptme")

    def fake_run(cmd, *, env, **kwargs):
        isolated_logs = Path(env["GPTME_LOGS_HOME"])
        session_a = isolated_logs / "a-session"
        session_b = isolated_logs / "b-session"
        session_a.mkdir(parents=True)
        session_b.mkdir(parents=True)
        (session_a / "conversation.jsonl").write_text('{"session": "a"}\n')
        (session_b / "conversation.jsonl").write_text('{"session": "b"}\n')
        return _FinishedPopen()

    monkeypatch.setattr(execution_mod.subprocess, "Popen", fake_run)

    result = execution_mod.execute_gptme(
        "Test prompt",
        workspace=tmp_path,
        timeout=60,
        run_type="duplicate",
    )

    assert result.trajectory_path is not None
    assert result.trajectory_path.read_text() == '{"session": "a"}\n'
    log_text = "\n".join(path.read_text() for path in global_log_dir.glob("*.log"))
    assert "Multiple conversation.jsonl files found" in log_text
    assert "a-session/conversation.jsonl" in log_text
    assert "b-session/conversation.jsonl" in log_text


@pytest.mark.parametrize("child_exit", [0, 1, 75, 3])
def test_execute_gptme_preserves_child_exit_status_through_tee(
    tmp_path, monkeypatch, child_exit
):
    """A child exit status must survive the `... | tee` pipeline.

    The wrapper streams output through `tee`, and without `pipefail` the
    pipeline reports tee's status (0), so a failed or rate-limited gptme run
    was recorded as a success. Exit 75 is core's rate-limit class, which the
    retry/rearm logic keys on.
    """
    global_log_dir = tmp_path / "global-logs"
    global_log_dir.mkdir()
    monkeypatch.setattr(execution_mod, "GLOBAL_LOG_DIR", global_log_dir)

    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    binary = binary_dir / "gptme"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "print('child ran', flush=True)\n"
        f"sys.exit({child_exit})\n"
    )
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")

    result = execution_mod.execute_gptme(
        "Test prompt", workspace=tmp_path, timeout=60, run_type="exit-status"
    )

    assert result.exit_code == child_exit
    assert result.success is (child_exit == 0)
    log_text = "\n".join(path.read_text() for path in global_log_dir.glob("*.log"))
    assert f"Exit code: {child_exit}" in log_text
    # Streaming is preserved: tee still writes the child's stdout to the log.
    assert "child ran" in log_text
    # The run header survives tee (gptme/gptme-contrib#3060): tee must append,
    # not truncate, and the header stays ahead of the child's output.
    assert "Command:" in log_text
    assert "Shell timeout:" in log_text
    assert log_text.index("=== Output ===") < log_text.index("child ran")


def test_gptme_executor_is_available():
    """Test is_available checks for gptme binary."""
    executor = GptmeExecutor()

    with patch("shutil.which", return_value="/usr/bin/gptme"):
        assert executor.is_available()

    with patch("shutil.which", return_value=None):
        assert not executor.is_available()


# --- ClaudeCodeExecutor tests ---


def test_claude_code_executor_name():
    """Test ClaudeCodeExecutor has correct name."""
    executor = ClaudeCodeExecutor()
    assert executor.name == "claude-code"


def test_claude_code_executor_binary_name():
    """Test ClaudeCodeExecutor checks for 'claude' binary."""
    executor = ClaudeCodeExecutor()
    assert executor._binary_name == "claude"


def test_claude_code_executor_is_available():
    """Test is_available checks for claude binary."""
    executor = ClaudeCodeExecutor()

    with patch("shutil.which", return_value="/usr/bin/claude"):
        assert executor.is_available()

    with patch("shutil.which", return_value=None):
        assert not executor.is_available()


def test_claude_code_executor_basic_execution():
    """Test basic Claude Code execution."""
    executor = ClaudeCodeExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        result = executor.execute(
            prompt="test prompt",
            workspace=Path("/tmp"),
            timeout=300,
        )

        assert result.success
        assert result.exit_code == 0

        # Verify basic command structure
        call_args = mock_run.call_args
        cmd = call_args[0][0]
        assert cmd[0] == "claude"
        assert cmd[1] == "-p"
        assert cmd[2] == "test prompt"
        assert "--dangerously-skip-permissions" in cmd


def test_claude_code_executor_strips_claudecode_env():
    """Test that CLAUDECODE env vars are removed for nesting."""
    executor = ClaudeCodeExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch.dict(
            "os.environ",
            {"CLAUDECODE": "true", "CLAUDE_CODE_ENTRYPOINT": "/usr/bin/claude"},
        ):
            executor.execute(
                prompt="test",
                workspace=Path("/tmp"),
                timeout=60,
            )

            call_kwargs = mock_run.call_args[1]
            env = call_kwargs["env"]
            assert "CLAUDECODE" not in env
            assert "CLAUDE_CODE_ENTRYPOINT" not in env


def test_claude_code_executor_model_override():
    """Test model override is passed to claude CLI."""
    executor = ClaudeCodeExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        executor.execute(
            prompt="test",
            workspace=Path("/tmp"),
            timeout=60,
            model="sonnet",
        )

        cmd = mock_run.call_args[0][0]
        assert "--model" in cmd
        model_idx = cmd.index("--model")
        assert cmd[model_idx + 1] == "sonnet"


def test_claude_code_executor_system_prompt():
    """Test system prompt file is passed to claude CLI."""
    executor = ClaudeCodeExecutor()

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".md", delete=False, encoding="utf-8"
    ) as f:
        f.write("You are a helpful assistant.")
        f.flush()
        tmp_path = f.name

    try:
        with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

            executor.execute(
                prompt="test",
                workspace=Path("/tmp"),
                timeout=60,
                system_prompt_file=Path(tmp_path),
            )

            cmd = mock_run.call_args[0][0]
            assert "--append-system-prompt" in cmd
    finally:
        os.unlink(tmp_path)


def test_claude_code_executor_timeout():
    """Test timeout handling in Claude Code executor."""
    executor = ClaudeCodeExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="claude", timeout=60)

        result = executor.execute(
            prompt="test",
            workspace=Path("/tmp"),
            timeout=60,
        )

        assert not result.success
        assert result.exit_code == 124
        assert result.timed_out


def test_claude_code_executor_failure():
    """Test non-zero exit code handling."""
    executor = ClaudeCodeExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=1, stdout="error output", stderr=""
        )

        result = executor.execute(
            prompt="test",
            workspace=Path("/tmp"),
            timeout=60,
        )

        assert not result.success
        assert result.exit_code == 1


# --- Registry tests ---


def test_list_backends():
    """Test listing available backends."""
    backends = list_backends()
    assert "gptme" in backends
    assert "claude-code" in backends
    assert "grok-build" in backends
    assert backends == sorted(backends)  # Should be sorted


def test_get_executor_gptme():
    """Test getting gptme executor by name."""
    with patch("shutil.which", return_value="/usr/bin/gptme"):
        executor = get_executor("gptme")
        assert isinstance(executor, GptmeExecutor)


def test_get_executor_claude_code():
    """Test getting claude-code executor by name."""
    with patch("shutil.which", return_value="/usr/bin/claude"):
        executor = get_executor("claude-code")
        assert isinstance(executor, ClaudeCodeExecutor)


def test_get_executor_grok_build():
    """Test getting grok-build executor by name."""
    with patch("gptme_runloops.utils.executor._resolve_grok_build_binary") as mock_bin:
        mock_bin.return_value = "/usr/bin/grok"
        executor = get_executor("grok-build")
        assert isinstance(executor, GrokBuildExecutor)


def test_get_executor_unknown():
    """Test that unknown backend raises ValueError."""
    with pytest.raises(ValueError, match="Unknown backend"):
        get_executor("nonexistent")


def test_get_executor_unavailable():
    """Test that unavailable backend raises RuntimeError."""
    with patch("shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="not available"):
            get_executor("gptme")


# --- Integration with BaseRunLoop ---


def test_base_run_loop_default_executor():
    """Test that BaseRunLoop defaults to GptmeExecutor."""
    from gptme_runloops.base import BaseRunLoop

    class TestLoop(BaseRunLoop):
        def generate_prompt(self):
            return "test"

    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir)
        (workspace / "logs").mkdir()
        loop = TestLoop(workspace, "test")
        assert isinstance(loop.executor, GptmeExecutor)


def test_base_run_loop_custom_executor():
    """Test that BaseRunLoop accepts a custom executor."""
    from gptme_runloops.base import BaseRunLoop

    class TestLoop(BaseRunLoop):
        def generate_prompt(self):
            return "test"

    mock_executor = MockExecutor()

    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir)
        (workspace / "logs").mkdir()
        loop = TestLoop(workspace, "test", executor=mock_executor)
        assert loop.executor is mock_executor
        assert loop.executor.name == "mock"


def test_base_run_loop_execute_uses_executor():
    """Test that BaseRunLoop.execute() delegates to executor."""
    from gptme_runloops.base import BaseRunLoop

    class TestLoop(BaseRunLoop):
        def generate_prompt(self):
            return "test"

    mock_executor = MockExecutor()

    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir)
        (workspace / "logs").mkdir()
        loop = TestLoop(workspace, "test", executor=mock_executor)

        result = loop.execute("test prompt")
        assert result.success


def test_full_cycle_with_custom_executor():
    """Test full run cycle with a custom executor."""
    from gptme_runloops.base import BaseRunLoop

    class TestLoop(BaseRunLoop):
        def generate_prompt(self):
            return "test prompt"

    mock_executor = MockExecutor()

    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir)
        (workspace / "logs").mkdir()
        loop = TestLoop(workspace, "test", executor=mock_executor)

        with (
            patch("gptme_runloops.base.git_pull_with_retry", return_value=True),
            patch.object(loop, "_record_session"),
        ):
            exit_code = loop.run()
            assert exit_code == 0


def test_subclass_executor_passthrough():
    """Test that subclasses pass executor through to BaseRunLoop."""
    with tempfile.TemporaryDirectory() as tmpdir:
        workspace = Path(tmpdir)
        (workspace / "logs").mkdir()

        mock_executor = MockExecutor()

        # Test AutonomousRun
        from gptme_runloops.autonomous import AutonomousRun

        auto = AutonomousRun(workspace, executor=mock_executor)
        assert auto.executor is mock_executor

        # Test EmailRun
        from gptme_runloops.email import EmailRun

        email_run = EmailRun(workspace, executor=mock_executor)
        assert email_run.executor is mock_executor

        # Test TeamRun
        from gptme_runloops.team import TeamRun

        team = TeamRun(workspace, executor=mock_executor)
        assert team.executor is mock_executor

        # Test ProjectMonitoringRun
        from gptme_runloops.project_monitoring import ProjectMonitoringRun

        ProjectMonitoringRun(workspace, executor=mock_executor)


# --- ClaudeCodeExecutor unsupported parameter warnings ---


def test_claude_code_executor_warns_on_tools():
    """Test that ClaudeCodeExecutor logs a warning when 'tools' is passed."""
    executor = ClaudeCodeExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch("gptme_runloops.utils.executor.logger") as mock_logger:
            executor.execute(
                prompt="test",
                workspace=Path("/tmp"),
                timeout=60,
                tools="gptodo,save",
            )
            # Should warn that tools param is not supported
            mock_logger.warning.assert_called()
            warning_msg = mock_logger.warning.call_args_list[0][0][0]
            assert "tools" in warning_msg
            assert "not supported" in warning_msg


def test_claude_code_executor_warns_on_tool_format():
    """Test that ClaudeCodeExecutor logs a warning when 'tool_format' is passed."""
    executor = ClaudeCodeExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch("gptme_runloops.utils.executor.logger") as mock_logger:
            executor.execute(
                prompt="test",
                workspace=Path("/tmp"),
                timeout=60,
                tool_format="xml",
            )
            mock_logger.warning.assert_called()
            warning_msg = mock_logger.warning.call_args_list[0][0][0]
            assert "tool_format" in warning_msg
            assert "not supported" in warning_msg


def test_claude_code_executor_no_warn_without_tools():
    """Test that ClaudeCodeExecutor does NOT warn when tools/tool_format not passed."""
    executor = ClaudeCodeExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch("gptme_runloops.utils.executor.logger") as mock_logger:
            executor.execute(
                prompt="test",
                workspace=Path("/tmp"),
                timeout=60,
            )
            mock_logger.warning.assert_not_called()


# --- GrokBuildExecutor tests ---


def test_grok_build_executor_name():
    executor = GrokBuildExecutor()
    assert executor.name == "grok-build"


def test_grok_build_executor_binary_name():
    executor = GrokBuildExecutor()
    assert executor._binary_name == "grok"


def test_grok_build_executor_is_available_from_path():
    executor = GrokBuildExecutor()

    with patch("shutil.which", return_value="/usr/bin/grok"):
        assert executor.is_available()


def test_grok_build_executor_is_available_from_home_fallback(monkeypatch, tmp_path):
    executor = GrokBuildExecutor()
    grok_home = tmp_path / ".grok" / "bin"
    grok_home.mkdir(parents=True)
    grok_bin = grok_home / "grok"
    grok_bin.write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    monkeypatch.setattr("shutil.which", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert executor.is_available()


def test_grok_build_executor_basic_execution():
    executor = GrokBuildExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

        with patch(
            "gptme_runloops.utils.executor._resolve_grok_build_binary"
        ) as mock_bin:
            mock_bin.return_value = "/usr/bin/grok"

            result = executor.execute(
                prompt="test prompt",
                workspace=Path("/tmp"),
                timeout=300,
            )

        assert result.success
        assert result.exit_code == 0

        cmd = mock_run.call_args[0][0]
        # stdbuf is optional (unavailable on stock macOS); check by basename
        if shutil.which("stdbuf"):
            assert os.path.basename(cmd[0]) == "stdbuf"
            assert cmd[1:4] == ["-oL", "-eL", "/usr/bin/grok"]
        else:
            assert cmd[0] == "/usr/bin/grok"
        assert "--single" in cmd
        assert "--output-format" in cmd
        assert "streaming-json" in cmd
        assert "--permission-mode" in cmd
        assert "bypassPermissions" in cmd


def test_grok_build_executor_system_prompt():
    executor = GrokBuildExecutor()

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".md", delete=False, encoding="utf-8"
    ) as f:
        f.write("You are a helpful assistant.")
        f.flush()
        tmp_path = f.name

    try:
        with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

            with patch(
                "gptme_runloops.utils.executor._resolve_grok_build_binary"
            ) as mock_bin:
                mock_bin.return_value = "/usr/bin/grok"
                executor.execute(
                    prompt="test",
                    workspace=Path("/tmp"),
                    timeout=60,
                    system_prompt_file=Path(tmp_path),
                )

            cmd = mock_run.call_args[0][0]
            assert "--system-prompt-override" in cmd
    finally:
        os.unlink(tmp_path)


def test_grok_build_executor_timeout():
    executor = GrokBuildExecutor()

    with patch("gptme_runloops.utils.executor.run_captured") as mock_run:
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="grok", timeout=60)

        with patch(
            "gptme_runloops.utils.executor._resolve_grok_build_binary"
        ) as mock_bin:
            mock_bin.return_value = "/usr/bin/grok"
            result = executor.execute(
                prompt="test",
                workspace=Path("/tmp"),
                timeout=60,
            )

        assert not result.success
        assert result.exit_code == 124
        assert result.timed_out


def test_execute_gptme_timeout_kills_gptme_not_just_the_wrapper(tmp_path, monkeypatch):
    """A timed-out run must stop gptme itself, not only the bash/tee wrapper."""
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    marker = tmp_path / "still-running"
    binary = binary_dir / "gptme"
    binary.write_text(f"#!/bin/bash\nsleep 3\ntouch {marker}\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(execution_mod, "GLOBAL_LOG_DIR", logs)

    result = execution_mod.execute_gptme("Test", tmp_path, timeout=1)

    assert result.timed_out and result.exit_code == 124
    time.sleep(3.5)
    assert not marker.exists(), "gptme kept running after the timeout was reported"


def test_kill_process_group_escalates_after_wrapper_exits(tmp_path):
    """Reaping bash does not mean its SIGTERM-ignoring child has stopped."""
    ready = tmp_path / "ready"
    marker = tmp_path / "still-running"
    child = tmp_path / "child.py"
    child.write_text(
        "import signal, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"Path({str(ready)!r}).touch()\n"
        "time.sleep(1)\n"
        f"Path({str(marker)!r}).touch()\n"
    )
    proc = subprocess.Popen(
        ["bash", "-c", '"$1" "$2" & wait', "bash", sys.executable, str(child)],
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5
        while not ready.exists():
            assert time.monotonic() < deadline, "child did not become ready"
            time.sleep(0.01)

        execution_mod._kill_process_group(proc, grace=0.1)

        assert proc.returncode is not None, "wrapper was not reaped"
        time.sleep(1.1)
        assert not marker.exists(), "SIGTERM-ignoring child survived cleanup"
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
