"""Tests for gptodo waiting module."""

from unittest.mock import MagicMock, patch

import pytest

from gptodo.waiting import (
    WaitCondition,
    WaitType,
    check_condition,
    check_pr_ci,
    check_pr_merged,
    parse_github_ref,
    parse_waiting_for,
)


class TestWaitCondition:
    """Test WaitCondition parsing."""

    def test_from_string_simple(self):
        """Test parsing simple task dependency."""
        cond = WaitCondition.from_string("other-task")
        assert cond.type == WaitType.TASK
        assert cond.ref == "other-task"

    def test_from_string_github_url(self):
        """Test parsing GitHub URL as task dependency."""
        cond = WaitCondition.from_string("https://github.com/owner/repo/pull/123")
        assert cond.type == WaitType.TASK
        assert "github.com" in cond.ref

    def test_from_dict_pr_ci(self):
        """Test parsing structured pr_ci condition."""
        data = {"type": "pr_ci", "ref": "gptme/gptme#1217"}
        cond = WaitCondition.from_dict(data)
        assert cond.type == WaitType.PR_CI
        assert cond.ref == "gptme/gptme#1217"

    def test_from_dict_comment_with_pattern(self):
        """Test parsing comment condition with pattern."""
        data = {"type": "comment", "ref": "owner/repo#123", "pattern": "LGTM"}
        cond = WaitCondition.from_dict(data)
        assert cond.type == WaitType.COMMENT
        assert cond.pattern == "LGTM"


class TestParseWaitingFor:
    """Test parse_waiting_for function."""

    def test_empty_metadata(self):
        """Test empty waiting_for."""
        assert parse_waiting_for({}) == []
        assert parse_waiting_for({"waiting_for": None}) == []

    def test_string_format(self):
        """Test legacy string format."""
        conditions = parse_waiting_for({"waiting_for": "other-task"})
        assert len(conditions) == 1
        assert conditions[0].type == WaitType.TASK

    def test_dict_format(self):
        """Test single structured condition."""
        metadata = {"waiting_for": {"type": "pr_ci", "ref": "gptme/gptme#1217"}}
        conditions = parse_waiting_for(metadata)
        assert len(conditions) == 1
        assert conditions[0].type == WaitType.PR_CI

    def test_list_format(self):
        """Test list of conditions."""
        metadata = {
            "waiting_for": [
                {"type": "pr_ci", "ref": "gptme/gptme#1217"},
                {"type": "pr_merged", "ref": "gptme/gptme#1216"},
            ]
        }
        conditions = parse_waiting_for(metadata)
        assert len(conditions) == 2
        assert conditions[0].type == WaitType.PR_CI
        assert conditions[1].type == WaitType.PR_MERGED


class TestParseGitHubRef:
    """Test GitHub reference parsing."""

    def test_full_url_pr(self):
        """Test full PR URL."""
        owner, repo, num = parse_github_ref("https://github.com/gptme/gptme/pull/1217")
        assert owner == "gptme"
        assert repo == "gptme"
        assert num == 1217

    def test_full_url_issue(self):
        """Test full issue URL."""
        owner, repo, num = parse_github_ref("https://github.com/owner/repo/issues/123")
        assert owner == "owner"
        assert repo == "repo"
        assert num == 123

    def test_short_form(self):
        """Test short form owner/repo#123."""
        owner, repo, num = parse_github_ref("gptme/gptme#1217")
        assert owner == "gptme"
        assert repo == "gptme"
        assert num == 1217

    def test_invalid_format(self):
        """Test invalid format raises ValueError."""
        with pytest.raises(ValueError):
            parse_github_ref("just-a-task-name")


# Shapes below are real gh 2.100 output: `gh pr checks --json` reports
# `state` as SUCCESS/FAILURE/... and the pass/fail category in `bucket`;
# `gh pr view --json` has no `merged` field (it is `state`/`mergedAt`).
GH_CHECKS_GREEN = (
    '[{"bucket": "pass", "name": "test", "state": "SUCCESS"},'
    ' {"bucket": "skipping", "name": "deploy", "state": "SKIPPED"}]'
)


def _json_fields(mock_run) -> list[str]:
    argv = mock_run.call_args.args[0]
    return argv[argv.index("--json") + 1].split(",")


class TestCheckPrCi:
    """Test PR CI checking."""

    @patch("subprocess.run")
    def test_all_checks_pass(self, mock_run):
        """A green PR (bucket pass/skipping) resolves."""
        mock_run.return_value = MagicMock(returncode=0, stdout=GH_CHECKS_GREEN)
        resolved, error = check_pr_ci("gptme/gptme#1217")
        assert resolved is True
        assert error is None
        assert "bucket" in _json_fields(mock_run)

    @patch("subprocess.run")
    def test_some_checks_fail(self, mock_run):
        """Test when some CI checks fail."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='[{"bucket": "pass", "name": "test", "state": "SUCCESS"},'
            ' {"bucket": "fail", "name": "lint", "state": "FAILURE"}]',
        )
        resolved, error = check_pr_ci("gptme/gptme#1217")
        assert resolved is False
        assert "lint" in error
        assert "test" not in error

    @patch("subprocess.run")
    def test_pending_check_does_not_resolve(self, mock_run):
        """A pending check keeps the wait open."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='[{"bucket": "pending", "name": "test", "state": "IN_PROGRESS"}]',
        )
        resolved, error = check_pr_ci("gptme/gptme#1217")
        assert resolved is False
        assert "test" in error

    @patch("subprocess.run")
    def test_no_checks(self, mock_run):
        """Test when no CI checks found."""
        mock_run.return_value = MagicMock(returncode=0, stdout="[]")
        resolved, error = check_pr_ci("gptme/gptme#1217")
        assert resolved is False
        assert "No CI checks" in error


class TestCheckPrMerged:
    """Test PR merged checking."""

    @patch("subprocess.run")
    def test_requests_only_real_gh_fields(self, mock_run):
        """gh rejects unknown --json fields, so `merged` must not be requested."""
        mock_run.return_value = MagicMock(
            returncode=0, stdout='{"state": "OPEN", "mergedAt": null}'
        )
        check_pr_merged("gptme/gptme#1217")
        assert "merged" not in _json_fields(mock_run)

    @patch("subprocess.run")
    def test_pr_merged(self, mock_run):
        """Test when PR is merged."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"mergedAt": "2026-12-10T12:00:00Z", "state": "MERGED"}',
        )
        resolved, error = check_pr_merged("gptme/gptme#1217")
        assert resolved is True
        assert error is None

    @patch("subprocess.run")
    def test_pr_not_merged(self, mock_run):
        """Test when PR is not merged."""
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"mergedAt": null, "state": "OPEN"}',
        )
        resolved, error = check_pr_merged("gptme/gptme#1217")
        assert resolved is False
        assert "not yet merged" in error

    @patch("subprocess.run")
    def test_pr_closed(self, mock_run):
        """A PR closed without merging does not resolve."""
        mock_run.return_value = MagicMock(
            returncode=0, stdout='{"mergedAt": null, "state": "CLOSED"}'
        )
        resolved, error = check_pr_merged("gptme/gptme#1217")
        assert resolved is False
        assert "closed without merge" in error


class TestCheckCondition:
    """Test the unified check_condition function."""

    def test_task_type_skipped(self):
        """Test that TASK type doesn't change state."""
        cond = WaitCondition(type=WaitType.TASK, ref="other-task")
        result = check_condition(cond)
        assert result.resolved is False  # Not checked, left for unblock.py

    @patch("gptodo.waiting.check_pr_ci")
    def test_pr_ci_resolved(self, mock_check):
        """Test PR CI condition resolution."""
        mock_check.return_value = (True, None)
        cond = WaitCondition(type=WaitType.PR_CI, ref="gptme/gptme#1217")
        result = check_condition(cond)
        assert result.resolved is True
        assert result.resolution_time is not None


class TestCheckTime:
    """Test time-based waiting conditions."""

    def test_time_in_past(self):
        """Test time that has already passed."""
        from datetime import datetime, timedelta

        from gptodo.waiting import check_time

        # Use a time clearly in the past
        past_time = (datetime.now() - timedelta(hours=1)).isoformat()
        resolved, error = check_time(past_time)
        assert resolved is True
        assert error is None

    def test_time_in_future(self):
        """Test time that hasn't passed yet."""
        from datetime import datetime, timedelta

        from gptodo.waiting import check_time

        # Use a time clearly in the future
        future_time = (datetime.now() + timedelta(hours=1)).isoformat()
        resolved, error = check_time(future_time)
        assert resolved is False
        assert "Waiting until" in error

    def test_time_with_utc_suffix(self):
        """Test time with Z suffix (UTC)."""
        from datetime import datetime, timedelta, timezone

        from gptodo.waiting import check_time

        # Past time in UTC
        past_utc = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        resolved, error = check_time(past_utc)
        assert resolved is True
        assert error is None

    def test_time_with_timezone_offset(self):
        """Test time with explicit timezone offset."""
        from datetime import datetime, timedelta, timezone

        from gptodo.waiting import check_time

        # Past time with explicit timezone
        past_with_tz = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime(
            "%Y-%m-%dT%H:%M:%S+00:00"
        )
        resolved, error = check_time(past_with_tz)
        assert resolved is True
        assert error is None

    def test_time_naive_timestamp(self):
        """Test timezone-naive timestamp (no crash)."""
        from datetime import datetime, timedelta

        from gptodo.waiting import check_time

        # Naive timestamp in the past - should not crash
        naive_past = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
        resolved, error = check_time(naive_past)
        assert resolved is True
        assert error is None

        # Naive timestamp in the future
        naive_future = (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
        resolved, error = check_time(naive_future)
        assert resolved is False
        assert "Waiting until" in error

    def test_time_invalid_format(self):
        """Test invalid time format returns error."""
        from gptodo.waiting import check_time

        resolved, error = check_time("not-a-valid-time")
        assert resolved is False
        assert "Invalid time format" in error


class TestCheckComment:
    """Test comment-based waiting conditions."""

    @patch("subprocess.run")
    def test_comment_found(self, mock_run):
        """Test when matching comment is found."""
        from gptodo.waiting import check_comment

        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="Thank you for the contribution!\nLGTM - looks good to me\nMerging now.",
        )
        resolved, error = check_comment("owner/repo#123", "LGTM")
        assert resolved is True
        assert error is None

    @patch("subprocess.run")
    def test_comment_reads_every_page(self, mock_run):
        """All comment pages are requested, not only the first 30 (#3084)."""
        from gptodo.waiting import check_comment

        mock_run.return_value = MagicMock(returncode=0, stdout="LGTM")
        check_comment("owner/repo#123", "LGTM")
        assert "--paginate" in mock_run.call_args.args[0]

    @patch("subprocess.run")
    def test_comment_not_found(self, mock_run):
        """Test when no matching comment exists."""
        from gptodo.waiting import check_comment

        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="Please fix the tests\nNeeds more work",
        )
        resolved, error = check_comment("owner/repo#123", "LGTM")
        assert resolved is False
        assert "No comment matching" in error

    @patch("subprocess.run")
    def test_comment_case_insensitive(self, mock_run):
        """Test case-insensitive pattern matching."""
        from gptodo.waiting import check_comment

        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="lgtm, ready to merge",
        )
        resolved, error = check_comment("owner/repo#123", "LGTM")
        assert resolved is True
        assert error is None

    @patch("subprocess.run")
    def test_comment_api_error(self, mock_run):
        """Test handling of API errors."""
        from gptodo.waiting import check_comment

        mock_run.return_value = MagicMock(
            returncode=1,
            stderr="API error: rate limit exceeded",
        )
        resolved, error = check_comment("owner/repo#123", "LGTM")
        assert resolved is False
        assert "gh api failed" in error

    @patch("subprocess.run")
    def test_comment_empty_result(self, mock_run):
        """Test when no comments exist."""
        from gptodo.waiting import check_comment

        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="",
        )
        resolved, error = check_comment("owner/repo#123", "LGTM")
        assert resolved is False
        assert "No comment matching" in error


class TestWatchCommand:
    """Tests for the gptodo watch CLI command."""

    def test_watch_once(self, tmp_path, monkeypatch):
        """Test watch command with --once flag."""
        from click.testing import CliRunner

        from gptodo.cli import cli

        # Create minimal tasks directory
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()

        # Create a task with no waiting_for
        task_file = tasks_dir / "test-task.md"
        task_file.write_text("""---
state: active
created: 2026-01-01T10:00:00
---
# Test Task
Test content
""")

        runner = CliRunner()
        with runner.isolated_filesystem(temp_dir=tmp_path):
            # Create tasks dir in isolated filesystem
            (tmp_path / "tasks").mkdir(exist_ok=True)
            monkeypatch.chdir(tmp_path)

            result = runner.invoke(cli, ["watch", "--once"])
            assert result.exit_code == 0
            assert "Final:" in result.output

    def test_watch_help(self):
        """Test watch command help text."""
        from click.testing import CliRunner

        from gptodo.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["watch", "--help"])
        assert result.exit_code == 0
        assert "Daemon mode" in result.output
        assert "--interval" in result.output
        assert "--once" in result.output
