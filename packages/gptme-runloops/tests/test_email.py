"""Tests for EmailRun class."""

import subprocess
from unittest.mock import MagicMock, patch

import pytest
from gptme_runloops.email import EmailRun
from gptme_runloops.utils.execution import ExecutionResult

LISTING = f"""Found 1 unreplied emails:
{"Sender":<30} | {"Subject":<40} | Message ID
{"-" * 90}
{"ann@example.com":<30} | {"Hello":<40} | <1@example.com>
"""


@pytest.fixture
def workspace(tmp_path):
    """Create a temporary workspace."""
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    # Create email directory structure (gptmail uses workspace/email/)
    email_dir = workspace_dir / "email"
    email_dir.mkdir(parents=True)
    (email_dir / "inbox").mkdir()
    (email_dir / "sent").mkdir()

    return workspace_dir


def test_email_run_init(workspace):
    """Test EmailRun initialization."""
    run = EmailRun(workspace)

    assert run.workspace == workspace
    assert run.run_type == "email"
    assert run.timeout == 1200  # 20 minutes
    assert run.lock_wait is False


@patch("gptme_runloops.base.git_pull_with_retry")
def test_pre_run_success(mock_git_pull, workspace):
    """Test pre_run performs git pull (email sync moved to has_work)."""
    mock_git_pull.return_value = True

    run = EmailRun(workspace)
    result = run.pre_run()

    # pre_run just does git pull now (email sync is in has_work)
    assert result is True
    mock_git_pull.assert_called_once()


@patch("gptme_runloops.email.subprocess.run")
def test_has_work_no_emails(mock_run, workspace):
    """Test has_work returns False when no unreplied emails."""
    # Mock responses: mbsync success, gptmail sync success, check-unreplied returns 0 (no emails)
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    run = EmailRun(workspace)
    result = run.has_work()

    assert result is False
    # Should have called mbsync, gptmail sync, and check-unreplied
    assert mock_run.call_count >= 3


@patch("gptme_runloops.email.subprocess.run")
def test_has_work_with_emails(mock_run, workspace):
    """Test has_work returns True when unreplied emails exist."""

    # Mock responses: mbsync success, gptmail sync success, check-unreplied returns 1 (has emails)
    def side_effect(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args", [])
        if "check-unreplied" in str(cmd):
            return MagicMock(returncode=1, stdout=LISTING, stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = side_effect

    run = EmailRun(workspace)
    result = run.has_work()

    assert result is True
    assert (
        run._work_description == "Found 1 unreplied emails: - ann@example.com: Hello..."
    )


@patch("gptme_runloops.email.subprocess.run")
def test_has_work_mbsync_failure(mock_run, workspace):
    """Test has_work continues checking even if mbsync fails."""

    # Mock mbsync failure but check-unreplied returns 0 (no emails)
    def side_effect(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args", [])
        if "mbsync" in str(cmd):
            return MagicMock(returncode=1, stderr="Connection failed")
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = side_effect

    run = EmailRun(workspace)
    result = run.has_work()

    # Should still complete check (returns False since no emails)
    assert result is False


@patch("gptme_runloops.utils.executor.execute_gptme")
def test_execute_runs_gptme(mock_execute, workspace):
    """Test execute calls gptme (has_work already confirmed emails exist)."""
    mock_execute.return_value = ExecutionResult(exit_code=0, timed_out=False)

    run = EmailRun(workspace)
    prompt = "Test prompt"
    result = run.execute(prompt)

    # execute just runs gptme (has_work already confirmed there's work)
    mock_execute.assert_called_once()
    assert result.exit_code == 0
    assert result.success is True


def test_generate_prompt(workspace):
    """Test prompt generation."""
    run = EmailRun(workspace)
    prompt = run.generate_prompt()

    assert "email" in prompt.lower()
    assert "check-unreplied" in prompt
    assert "gptmail" in prompt


def _run_with_checks(workspace, *checks):
    """Run the whole loop; each mail check returns (or raises) the next result.

    Returns the exit code, the number of sessions started and the run.
    """
    results = iter(checks)

    def fake_run(cmd, **kwargs):
        if "check-unreplied" not in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return subprocess.CompletedProcess(cmd, *result)

    executor = MagicMock()
    executor.execute.return_value = ExecutionResult(exit_code=0)
    run = EmailRun(workspace, executor=executor)
    with (
        patch("gptme_runloops.email.subprocess.run", fake_run),
        patch.object(run, "pre_run", return_value=True),
        patch.object(run, "_record_session"),
    ):
        code = run.run()
    return code, executor.execute.call_count, run


@pytest.mark.parametrize(
    ("check", "reason"),
    [
        ((1, "", "No module named gptmail"), "No module named gptmail"),
        ((2, "", "Error: cannot read reply state"), "cannot read reply state"),
        (subprocess.TimeoutExpired("uv", 30), "timed out"),
        (FileNotFoundError("uv"), "uv"),
    ],
)
def test_failed_mail_check_fails_the_run(workspace, caplog, check, reason):
    """A check that failed is neither "has emails" nor "no emails"."""
    code, sessions, _ = _run_with_checks(workspace, check)

    assert sessions == 0
    assert code != 0
    assert reason in caplog.text
    assert "No work found" not in caplog.text


def test_failed_check_after_the_session_keeps_the_backoff(workspace):
    """A crashed re-check must not look like a changed set of emails."""
    found = (1, LISTING, "")
    _, _, run = _run_with_checks(workspace, found, found)
    before = run._load_backoff_state()
    assert before

    code, sessions, run = _run_with_checks(workspace, found, (1, "", "Traceback"))

    assert (code, sessions) == (0, 1)
    assert run._load_backoff_state() == before


def test_failed_backoff_write_still_records_the_session(workspace):
    run = EmailRun(workspace)
    with (
        patch.object(run, "_list_unreplied", return_value=""),
        patch.object(run, "_save_backoff_state", side_effect=OSError("disk full")),
        patch.object(run, "_record_session") as record,
    ):
        run.post_run(ExecutionResult(exit_code=0))
    record.assert_called_once()
