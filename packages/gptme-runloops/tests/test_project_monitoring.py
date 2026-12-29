"""Tests for ProjectMonitoringRun class."""

import json
from unittest.mock import MagicMock, patch

import pytest
from gptme_runloops.project_monitoring import ProjectMonitoringRun, WorkItem


@pytest.fixture
def workspace(tmp_path):
    """Create a temporary workspace."""
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    # Create logs directory for state tracking
    logs_dir = workspace_dir / "logs"
    logs_dir.mkdir()

    return workspace_dir


def test_project_monitoring_init(workspace):
    """Test ProjectMonitoringRun initialization."""
    run = ProjectMonitoringRun(workspace)

    assert run.workspace == workspace
    assert run.run_type == "project-monitoring"
    assert run.timeout == 1800  # 30 minutes default (overridden by has_work())
    assert run.lock_wait is False
    assert run.target_orgs == []  # Default is empty list
    assert run.target_repos == []  # Default is empty list
    assert run.author == ""  # No default author
    assert run.agent_name == "Agent"  # Default agent name
    assert run.state_dir.exists()


def test_compute_timeout_single_assigned_issue(workspace):
    """Assigned issues use the longest per-item budget."""
    run = ProjectMonitoringRun(workspace)
    items = [
        WorkItem(
            repo="r/r",
            item_type="assigned_issue",
            number=1,
            title="t",
            url="u",
            details="d",
        )
    ]
    assert run._compute_timeout(items) == 1500


def test_compute_timeout_single_pr_update(workspace):
    """PR updates use the medium-tier budget."""
    run = ProjectMonitoringRun(workspace)
    items = [
        WorkItem(
            repo="r/r",
            item_type="pr_update",
            number=1,
            title="t",
            url="u",
            details="d",
        )
    ]
    assert run._compute_timeout(items) == 1200


def test_compute_timeout_linear_notification_retry(workspace):
    """Linear retries emitted by discovery use the simple-work tier."""
    run = ProjectMonitoringRun(workspace)
    items = [
        WorkItem(
            repo="r/r",
            item_type="linear_notification_retry",
            number=1,
            title="t",
            url="u",
            details="d",
        )
    ]
    assert run._compute_timeout(items) == 600


def test_compute_timeout_single_notification(workspace):
    """Notifications use the shortest budget."""
    run = ProjectMonitoringRun(workspace)
    items = [
        WorkItem(
            repo="r/r",
            item_type="notification",
            number=1,
            title="t",
            url="u",
            details="d",
        )
    ]
    assert run._compute_timeout(items) == 600


def test_compute_timeout_multiple_items_summed(workspace):
    """Multiple items sum their budgets."""
    run = ProjectMonitoringRun(workspace)
    items = [
        WorkItem(
            repo="r/r",
            item_type="assigned_issue",
            number=1,
            title="t",
            url="u",
            details="d",
        ),
        WorkItem(
            repo="r/r", item_type="pr_update", number=2, title="t", url="u", details="d"
        ),
        WorkItem(
            repo="r/r",
            item_type="notification",
            number=3,
            title="t",
            url="u",
            details="d",
        ),
    ]
    # 1500 + 1200 + 600 = 3300, within cap
    assert run._compute_timeout(items) == 3300


def test_compute_timeout_capped_at_max(workspace):
    """Many items are capped at _MAX_TIMEOUT."""
    run = ProjectMonitoringRun(workspace)
    items = [
        WorkItem(
            repo="r/r",
            item_type="assigned_issue",
            number=i,
            title="t",
            url="u",
            details="d",
        )
        for i in range(10)  # 10 × 1500 = 15000 → capped at 3600
    ]
    assert run._compute_timeout(items) == run._MAX_TIMEOUT


def test_compute_timeout_unknown_type_uses_default(workspace):
    """Unknown item types fall back to _DEFAULT_ITEM_TIMEOUT."""
    run = ProjectMonitoringRun(workspace)
    items = [
        WorkItem(
            repo="r/r",
            item_type="unknown_future_type",
            number=1,
            title="t",
            url="u",
            details="d",
        )
    ]
    assert run._compute_timeout(items) == run._DEFAULT_ITEM_TIMEOUT


def test_has_work_sets_timeout_dynamically(workspace):
    """has_work() updates self.timeout based on discovered item complexity."""
    run = ProjectMonitoringRun(workspace)
    assert run.timeout == 1800  # initial default

    item = WorkItem(
        repo="r/r",
        item_type="assigned_issue",
        number=1,
        title="t",
        url="u",
        details="d",
    )
    with patch.object(run, "discover_work", return_value=[item]):
        result = run.has_work()

    assert result is True
    assert run.timeout == 1500  # adjusted for assigned_issue


def test_project_monitoring_custom_org(workspace):
    """Test ProjectMonitoringRun with custom organization."""
    run = ProjectMonitoringRun(
        workspace, target_orgs=["custom-org"], author="custom-author"
    )

    assert run.target_orgs == ["custom-org"]
    assert run.author == "custom-author"


@patch("gptme_runloops.project_monitoring.subprocess.run")
def test_discover_repositories_success(mock_run, workspace):
    """Test successful repository discovery."""
    # Mock gh repo list response
    mock_run.return_value = MagicMock(
        returncode=0,
        stdout="gptme/gptme\ngptme/gptme-webui\ngptme/gptme-contrib\n",
        stderr="",
    )

    # Must specify target_orgs since default is empty
    run = ProjectMonitoringRun(workspace, target_orgs=["gptme"])
    repos = run.discover_repositories()

    assert len(repos) == 3
    assert "gptme/gptme" in repos
    assert "gptme/gptme-webui" in repos


@patch("gptme_runloops.project_monitoring.subprocess.run")
def test_discover_repositories_failure(mock_run, workspace):
    """Test repository discovery failure."""
    # Mock gh command failure
    mock_run.return_value = MagicMock(
        returncode=1,
        stdout="",
        stderr="gh: not authenticated",
    )

    run = ProjectMonitoringRun(workspace)
    repos = run.discover_repositories()

    assert repos == []


def test_should_post_comment_first_time(workspace):
    """Test posting comment for first time."""
    run = ProjectMonitoringRun(workspace)

    # Mock gh pr view to return updated time and last comment author
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"updatedAt": "2025-11-25T10:00:00Z", "lastCommentAuthor": ""}',
            stderr="",
        )

        # First time: should post
        should_post = run.should_post_comment("gptme/gptme", 123, "update")
        assert should_post is True

        # State file should be created
        state_file = run.state_dir / "gptme-gptme-pr-123-comment.state"
        assert state_file.exists()


def test_should_post_comment_duplicate(workspace):
    """Test spam prevention for duplicate comments."""
    run = ProjectMonitoringRun(workspace)

    # Create existing state file (comment posted 1 hour ago)
    from datetime import datetime, timedelta

    prev_time = (datetime.now() - timedelta(hours=1)).isoformat()
    state_file = run.state_dir / "gptme-gptme-pr-123-comment.state"
    state_file.write_text(f"update {prev_time} 2025-11-25T09:00:00Z")

    # Mock gh pr view to return same updated time (no changes)
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"updatedAt": "2025-11-25T09:00:00Z", "lastCommentAuthor": ""}',
            stderr="",
        )

        # Should NOT post (duplicate)
        should_post = run.should_post_comment("gptme/gptme", 123, "update")
        assert should_post is False


def test_should_post_comment_pr_updated(workspace):
    """Test posting comment when PR is updated."""
    run = ProjectMonitoringRun(workspace)

    # Create existing state file
    from datetime import datetime, timedelta

    prev_time = (datetime.now() - timedelta(hours=1)).isoformat()
    state_file = run.state_dir / "gptme-gptme-pr-123-comment.state"
    state_file.write_text(f"update {prev_time} 2025-11-25T09:00:00Z")

    # Mock gh pr view to return newer updated time (PR has changes)
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"updatedAt": "2025-11-25T11:00:00Z", "lastComment": {"login": "other-user", "body": "please fix", "createdAt": "2025-11-25T10:59:00Z"}}',  # Newer than state file, not by self
            stderr="",
        )

        # Should post (PR updated)
        should_post = run.should_post_comment("gptme/gptme", 123, "update")
        assert should_post is True


def test_should_post_comment_type_changed(workspace):
    """Test posting comment when comment type changes."""
    run = ProjectMonitoringRun(workspace)

    # Create existing state file with "update" type
    from datetime import datetime, timedelta

    prev_time = (datetime.now() - timedelta(hours=1)).isoformat()
    state_file = run.state_dir / "gptme-gptme-pr-123-comment.state"
    state_file.write_text(f"update {prev_time} 2025-11-25T10:00:00Z")

    # Mock gh pr view
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"updatedAt": "2025-11-25T10:00:00Z", "lastCommentAuthor": ""}',
            stderr="",
        )

        # Should post (type changed from "update" to "ci_failure")
        should_post = run.should_post_comment("gptme/gptme", 123, "ci_failure")
        assert should_post is True


def test_should_post_comment_stale(workspace):
    """Test posting comment when previous comment is stale (24+ hours)."""
    run = ProjectMonitoringRun(workspace)

    # Create existing state file (comment posted 25 hours ago)
    from datetime import datetime, timedelta

    prev_time = (datetime.now() - timedelta(hours=25)).isoformat()
    state_file = run.state_dir / "gptme-gptme-pr-123-comment.state"
    state_file.write_text(f"update {prev_time} 2025-11-25T10:00:00Z")

    # Mock gh pr view
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout='{"updatedAt": "2025-11-25T10:00:00Z", "lastCommentAuthor": ""}',
            stderr="",
        )

        # Should post (stale comment)
        should_post = run.should_post_comment("gptme/gptme", 123, "update")
        assert should_post is True


# --- last-activity-by-self classification (AI reviewer posts as self) ------
#
# The AI reviewer posts under the agent's own login; its output (bob-ai-review
# markers) is inbound work, never a self-response. Regression: gptme/gptme#3669
# — a fresh inline finding sat undispatched because PM read "own activity".

SELF = "TimeToBuildBob"


def _last_comment_json(
    login, body, created_at="2026-08-29T14:00:00Z", marker="", head_sha=""
):
    """Mock stdout for the _is_last_activity_by_self gh pr view call."""
    return json.dumps(
        {
            "headSha": head_sha,
            "lastComment": {"login": login, "body": body, "createdAt": created_at},
            "aiReviewMarker": marker,
        }
    )


def test_is_last_activity_by_self_plain_self_comment(workspace):
    """Plain self comment last, no newer inline review comment -> True."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            # gh pr view --json comments (last issue comment)
            MagicMock(
                returncode=0,
                stdout=_last_comment_json(SELF, "Fixed in abc123."),
                stderr="",
            ),
            # gh api pulls/N/comments (no inline review comments)
            MagicMock(returncode=0, stdout="null", stderr=""),
        ]
        assert run._is_last_activity_by_self("gptme/gptme", 123) is True


def test_is_last_activity_by_self_ai_review_marker(workspace):
    """Self-authored comment carrying a bob-ai-review marker is inbound work."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    body = 'Review summary\n\n<!-- bob-ai-review {"head_sha": "abc"} -->'
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0, stdout=_last_comment_json(SELF, body), stderr=""
        )
        assert run._is_last_activity_by_self("gptme/gptme", 123) is False
        # Marker short-circuits before the inline review comment lookup.
        assert mock_run.call_count == 1


def test_is_ai_reviewer_output_quoted_marker_is_self_chatter(workspace):
    """Quoting a finding marker must not classify Bob's reply as inbound review.

    The reviewer emits the HTML comment as a standalone line. A reply that
    blockquotes that line, or mentions the token in prose, is still Bob
    talking — substring matching used to self-dispatch those (P1 on #1549).
    """
    run = ProjectMonitoringRun(workspace, author=SELF)
    quoted = (
        "Fixed the matcher.\n"
        "> <!-- bob-ai-review-finding -->\n"
        "> quoted P1 text\n"
        "Also mentioning bob-ai-review in prose."
    )
    assert run._is_ai_reviewer_output(quoted) is False
    finding = "<!-- bob-ai-review-finding -->\nPossible bug here"
    assert run._is_ai_reviewer_output(finding) is True
    summary = 'Review summary\n\n<!-- bob-ai-review {"head_sha": "abc"} -->'
    assert run._is_ai_reviewer_output(summary) is True

    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stdout=_last_comment_json(SELF, quoted),
                stderr="",
            ),
            MagicMock(returncode=0, stdout="null", stderr=""),
        ]
        assert run._is_last_activity_by_self("gptme/gptme", 1549) is True


def test_is_last_activity_by_self_other_author(workspace):
    """Last comment by someone else -> False (inbound)."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=_last_comment_json("erikbjare", "Looks good"),
            stderr="",
        )
        assert run._is_last_activity_by_self("gptme/gptme", 123) is False
        assert mock_run.call_count == 1


def test_is_last_activity_by_self_newer_inline_finding(workspace):
    """The gptme#3669 shape: plain self issue comment, but a NEWER inline
    review comment carries an AI-review finding -> inbound, False."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    inline = json.dumps(
        {
            "login": SELF,
            "body": "<!-- bob-ai-review-finding -->\nPossible bug here",
            "createdAt": "2026-08-29T15:58:39Z",
        }
    )
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stdout=_last_comment_json(
                    SELF, "@greptileai review", "2026-08-29T14:37:34Z"
                ),
                stderr="",
            ),
            MagicMock(returncode=0, stdout=inline, stderr=""),
        ]
        assert run._is_last_activity_by_self("gptme/gptme", 3669) is False


def test_is_last_activity_by_self_older_inline_finding(workspace):
    """An inline finding OLDER than the self reply does not flip the verdict:
    the agent already responded after the finding."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    inline = json.dumps(
        {
            "login": SELF,
            "body": "<!-- bob-ai-review-finding -->\nPossible bug here",
            "createdAt": "2026-08-29T10:00:00Z",
        }
    )
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stdout=_last_comment_json(
                    SELF, "Addressed the finding in abc123.", "2026-08-29T14:00:00Z"
                ),
                stderr="",
            ),
            MagicMock(returncode=0, stdout=inline, stderr=""),
        ]
        assert run._is_last_activity_by_self("gptme/gptme", 123) is True


_MARKER_3638 = (
    "## AI code review\n\nreview body...\n\n"
    '<!-- bob-ai-review {"sha": "7bb89e6c544c", "score": 3, "engine": "agent", '
    '"findings": [{"fp": "071a049d9d84", "severity": "P1"}], '
    '"suppressed": [], "auto_resolved": []} -->'
)
_HEAD_3638 = "7bb89e6c544c12c15fbfd224ab40f690e7a11401"


def test_is_last_activity_by_self_standing_marker_findings(workspace):
    """The gptme#3638 shape: reviewer EDITED its summary in place (createdAt
    never moves), so the last-created comments are all plain self replies —
    but the marker records a standing finding at head. Inbound -> False."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=_last_comment_json(
                SELF,
                "## Greptile Convergence Adjudication\n\nAll threads resolved.",
                "2026-08-26T19:56:40Z",
                marker=_MARKER_3638,
                head_sha=_HEAD_3638,
            ),
            stderr="",
        )
        assert run._is_last_activity_by_self("gptme/gptme", 3638) is False
        # Standing findings short-circuit before the inline lookup.
        assert mock_run.call_count == 1


def test_quoted_standing_marker_is_not_standing_findings(workspace):
    """A self-reply that blockquotes a standing marker must not be parsed
    as the reviewer's outstanding state (P2 on gptme-contrib#1549).

    The old substring/DOTALL search treated a quoted
    `<!-- bob-ai-review {...} -->` as live findings at head, which flipped
    `_last_activity_is_self_response` to inbound and re-dispatched.
    """
    run = ProjectMonitoringRun(workspace, author=SELF)
    quoted = (
        "Looked at this.\n"
        '> <!-- bob-ai-review {"sha": "7bb89e6c544c", "score": 3, '
        '"engine": "agent", "findings": [{"fp": "071a049d9d84", '
        '"severity": "P1"}], "suppressed": [], "auto_resolved": []} -->\n'
        "Waiting on the next pass."
    )
    assert run._marker_has_standing_findings(quoted, _HEAD_3638) is False
    assert run._marker_has_standing_findings(_MARKER_3638, _HEAD_3638) is True
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stdout=_last_comment_json(
                    SELF,
                    quoted,
                    "2026-08-30T10:00:00Z",
                    marker=quoted,
                    head_sha=_HEAD_3638,
                ),
                stderr="",
            ),
            MagicMock(returncode=0, stdout="null", stderr=""),
        ]
        assert run._is_last_activity_by_self("gptme/gptme", 1549) is True


def test_disposed_findings_are_not_standing(workspace):
    """gptme#3755: rejected findings must not keep last-activity inbound."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    marker = (
        "## AI code review\n\nreview body...\n\n"
        '<!-- bob-ai-review {"sha": "7bb89e6c544c", "score": 4, '
        '"findings": [{"fp": "543152f97269", "severity": "P2"}], '
        '"dispositions": {"543152f97269": {"fp": "543152f97269", '
        '"reason": "rejected"}}} -->'
    )
    assert run._marker_has_standing_findings(marker, _HEAD_3638) is False
    mixed = (
        "## AI code review\n\nreview body...\n\n"
        '<!-- bob-ai-review {"sha": "7bb89e6c544c", "score": 3, '
        '"findings": [{"fp": "aaaa", "severity": "P1"}, '
        '{"fp": "bbbb", "severity": "P2"}], '
        '"dispositions": {"bbbb": {"fp": "bbbb", "reason": "rejected"}}} -->'
    )
    assert run._marker_has_standing_findings(mixed, _HEAD_3638) is True
    no_fp = (
        "## AI code review\n\nreview body...\n\n"
        '<!-- bob-ai-review {"sha": "7bb89e6c544c", "score": 4, '
        '"findings": [{"severity": "P2"}], '
        '"dispositions": {}} -->'
    )
    assert run._marker_has_standing_findings(no_fp, _HEAD_3638) is True
    malformed = (
        "## AI code review\n\nreview body...\n\n"
        '<!-- bob-ai-review {"sha": "7bb89e6c544c", "score": 4, '
        '"findings": ["not-an-object"], "dispositions": {}} -->'
    )
    assert run._marker_has_standing_findings(malformed, _HEAD_3638) is True
    null_disp = (
        "## AI code review\n\nreview body...\n\n"
        '<!-- bob-ai-review {"sha": "7bb89e6c544c", "score": 4, '
        '"findings": [{"fp": "aaaa", "severity": "P2"}], '
        '"dispositions": {"aaaa": null}} -->'
    )
    assert run._marker_has_standing_findings(null_disp, _HEAD_3638) is True


def test_is_last_activity_by_self_stale_marker_findings(workspace):
    """Marker findings recorded against an OLDER head do not count: the push
    since the review is fresh activity and the sweep will re-review it."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stdout=_last_comment_json(
                    SELF,
                    "Fixed the finding in deadbeef.",
                    "2026-08-27T10:00:00Z",
                    marker=_MARKER_3638,
                    head_sha="deadbeef00001111222233334444555566667777",
                ),
                stderr="",
            ),
            # No newer inline review comments
            MagicMock(returncode=0, stdout="null", stderr=""),
        ]
        assert run._is_last_activity_by_self("gptme/gptme", 3638) is True


def test_should_post_comment_standing_marker_findings_posts(workspace):
    """The live gptme#3638 gate path: PR updated, last three actors all self,
    standing P1 only in the in-place-edited marker JSON -> should POST."""
    from datetime import datetime, timedelta

    run = ProjectMonitoringRun(workspace, author=SELF)
    prev_time = (datetime.now() - timedelta(hours=1)).isoformat()
    state_file = run.state_dir / "gptme-gptme-pr-3638-comment.state"
    state_file.write_text(f"update {prev_time} 2026-08-26T15:00:00Z")

    payload = json.dumps(
        {
            "updatedAt": "2026-08-26T20:21:00Z",
            "headSha": _HEAD_3638,
            "lastComment": {
                "login": SELF,
                "body": "## Greptile Convergence Adjudication\n\nAll resolved.",
                "createdAt": "2026-08-26T19:56:40Z",
            },
            "aiReviewMarker": _MARKER_3638,
        }
    )
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout=payload, stderr="")
        assert run.should_post_comment("gptme/gptme", 3638, "update") is True


def test_should_post_comment_pr_updated_ai_review_summary(workspace):
    """PR updated + last comment is the self-authored AI-review summary ->
    inbound work, should POST (dispatch), not skip."""
    from datetime import datetime, timedelta

    run = ProjectMonitoringRun(workspace, author=SELF)
    prev_time = (datetime.now() - timedelta(hours=1)).isoformat()
    state_file = run.state_dir / "gptme-gptme-pr-123-comment.state"
    state_file.write_text(f"update {prev_time} 2026-08-29T09:00:00Z")

    payload = json.dumps(
        {
            "updatedAt": "2026-08-29T11:00:00Z",
            "lastComment": {
                "login": SELF,
                "body": 'Findings...\n\n<!-- bob-ai-review {"score": 3} -->',
                "createdAt": "2026-08-29T10:59:00Z",
            },
        }
    )
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout=payload, stderr="")
        assert run.should_post_comment("gptme/gptme", 123, "update") is True


def test_should_post_comment_pr_updated_plain_self_skips(workspace):
    """PR updated + last comment is a plain self response (and no newer inline
    review comment) -> still skips and records state."""
    from datetime import datetime, timedelta

    run = ProjectMonitoringRun(workspace, author=SELF)
    prev_time = (datetime.now() - timedelta(hours=1)).isoformat()
    state_file = run.state_dir / "gptme-gptme-pr-123-comment.state"
    state_file.write_text(f"update {prev_time} 2026-08-29T09:00:00Z")

    payload = json.dumps(
        {
            "updatedAt": "2026-08-29T11:00:00Z",
            "lastComment": {
                "login": SELF,
                "body": "Rebased and fixed.",
                "createdAt": "2026-08-29T10:59:00Z",
            },
        }
    )
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=payload, stderr=""),
            # No inline review comments
            MagicMock(returncode=0, stdout="null", stderr=""),
        ]
        assert run.should_post_comment("gptme/gptme", 123, "update") is False
    # State advanced so the same self-update isn't re-checked
    assert "2026-08-29T11:00:00Z" in state_file.read_text()


def test_should_post_comment_pr_updated_newer_inline_finding_posts(workspace):
    """The live gptme#3669 gate path: plain self issue comment last, fresh
    inline AI-review finding -> should POST (dispatch)."""
    from datetime import datetime, timedelta

    run = ProjectMonitoringRun(workspace, author=SELF)
    prev_time = (datetime.now() - timedelta(hours=1)).isoformat()
    state_file = run.state_dir / "gptme-gptme-pr-3669-comment.state"
    state_file.write_text(f"update {prev_time} 2026-08-29T09:00:00Z")

    payload = json.dumps(
        {
            "updatedAt": "2026-08-29T15:58:39Z",
            "lastComment": {
                "login": SELF,
                "body": "@greptileai review",
                "createdAt": "2026-08-29T14:37:34Z",
            },
        }
    )
    inline = json.dumps(
        {
            "login": SELF,
            "body": "<!-- bob-ai-review-finding -->\nPossible bug",
            "createdAt": "2026-08-29T15:58:39Z",
        }
    )
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=payload, stderr=""),
            MagicMock(returncode=0, stdout=inline, stderr=""),
        ]
        assert run.should_post_comment("gptme/gptme", 3669, "update") is True


def _mention_view_json(body, created_at="2026-08-29T14:37:34Z", marker="", head_sha=""):
    """Mock stdout for the _is_mention_of_someone_else gh pr view call."""
    return json.dumps(
        {
            "headSha": head_sha,
            "lastComment": {"body": body, "createdAt": created_at},
            "aiReviewMarker": marker,
        }
    )


def test_is_mention_of_someone_else_plain(workspace):
    """Bot invocation with no newer inline review comment -> True (skip)."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(
                returncode=0, stdout=_mention_view_json("@greptileai review"), stderr=""
            ),
            # No inline review comments
            MagicMock(returncode=0, stdout="null", stderr=""),
        ]
        assert run._is_mention_of_someone_else("gptme/gptme", 123) is True


def test_is_mention_of_someone_else_newer_inline_finding(workspace):
    """The other half of the gptme#3669 blindness: last issue comment is a bot
    invocation, but a NEWER inline AI-review finding is inbound work -> False
    (do not skip)."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    inline = json.dumps(
        {
            "login": SELF,
            "body": "<!-- bob-ai-review-finding -->\nPossible bug",
            "createdAt": "2026-08-29T15:58:39Z",
        }
    )
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(
                returncode=0, stdout=_mention_view_json("@greptileai review"), stderr=""
            ),
            MagicMock(returncode=0, stdout=inline, stderr=""),
        ]
        assert run._is_mention_of_someone_else("gptme/gptme", 3669) is False


def test_is_mention_of_someone_else_standing_marker_findings(workspace):
    """Bot invocation last, but the (in-place-edited) AI-review summary marker
    carries standing findings at head -> inbound work, False (gptme#3638
    class)."""
    run = ProjectMonitoringRun(workspace, author=SELF)
    marker = (
        "## AI code review\n\n"
        '<!-- bob-ai-review {"sha": "7bb89e6c544c", "score": 3, '
        '"findings": [{"fp": "071a049d9d84", "severity": "P1"}]} -->'
    )
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=_mention_view_json(
                "@greptileai review",
                marker=marker,
                head_sha="7bb89e6c544c12c15fbfd224ab40f690e7a11401",
            ),
            stderr="",
        )
        assert run._is_mention_of_someone_else("gptme/gptme", 3638) is False
        assert mock_run.call_count == 1


def test_should_post_comment_concurrent_first_time(workspace):
    """Race condition: two sessions on the same PR with no prior state.

    Only one should return True (post). Without flock the check-then-write
    window lets both sessions see state_file.exists()==False and both post.
    """
    import threading
    from unittest.mock import MagicMock, patch

    results = []
    barrier = threading.Barrier(2)

    def call_should_post():
        run = ProjectMonitoringRun(workspace)
        # Sync both threads at the gate so they enter should_post_comment
        # at the same time, maximising the chance of hitting the race.
        barrier.wait()
        result = run.should_post_comment("gptme/gptme", 456, "update")
        results.append(result)

    # Patch once in the parent: overlapping patches in child threads can
    # restore another thread's mock instead of the real subprocess.run.
    import subprocess

    original_run = subprocess.run
    with patch(
        "gptme_runloops.project_monitoring.subprocess.run",
        return_value=MagicMock(
            returncode=0,
            stdout='{"updatedAt": "2025-11-25T10:00:00Z", "lastCommentAuthor": ""}',
            stderr="",
        ),
    ):
        t1 = threading.Thread(target=call_should_post)
        t2 = threading.Thread(target=call_should_post)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    assert subprocess.run is original_run

    # Exactly one session should have won the race and posted.
    assert (
        results.count(True) == 1
    ), f"Expected exactly 1 True (one poster), got {results}"


@patch("gptme_runloops.project_monitoring.subprocess.run")
def test_check_pr_updates_new_pr(mock_run, workspace):
    """Test detecting new PR updates."""
    # Mock gh pr list response
    pr_data = json.dumps(
        [
            {
                "number": 123,
                "title": "Add new feature",
                "updatedAt": "2025-11-25T10:00:00Z",
                "url": "https://github.com/gptme/gptme/pull/123",
            }
        ]
    )
    comment_state = '{"updatedAt": "2025-11-25T10:00:00Z", "lastCommentAuthor": ""}'

    def side_effect(args, **kwargs):
        if "updatedAt,comments,headRefOid" in args or "comments,headRefOid" in args:
            return MagicMock(returncode=0, stdout=comment_state, stderr="")
        return MagicMock(returncode=0, stdout=pr_data, stderr="")

    mock_run.side_effect = side_effect

    run = ProjectMonitoringRun(workspace)
    work_items = run.check_pr_updates("gptme/gptme")

    assert len(work_items) == 1
    assert work_items[0].item_type == "pr_update"
    assert work_items[0].number == 123
    assert work_items[0].repo == "gptme/gptme"


@patch("gptme_runloops.project_monitoring.subprocess.run")
def test_check_pr_updates_no_change(mock_run, workspace):
    """Test PR with no updates."""
    # Mock gh pr list response
    pr_data = json.dumps(
        [
            {
                "number": 123,
                "title": "Add new feature",
                "updatedAt": "2025-11-25T10:00:00Z",
                "url": "https://github.com/gptme/gptme/pull/123",
            }
        ]
    )
    comment_state = '{"updatedAt": "2025-11-25T10:00:00Z", "lastCommentAuthor": ""}'

    def side_effect(args, **kwargs):
        if "updatedAt,comments,headRefOid" in args or "comments,headRefOid" in args:
            return MagicMock(returncode=0, stdout=comment_state, stderr="")
        return MagicMock(returncode=0, stdout=pr_data, stderr="")

    mock_run.side_effect = side_effect

    run = ProjectMonitoringRun(workspace)

    # First check: should find work
    work_items = run.check_pr_updates("gptme/gptme")
    assert len(work_items) == 1

    # Second check with same timestamp: should find nothing
    work_items = run.check_pr_updates("gptme/gptme")
    assert len(work_items) == 0


@patch("gptme_runloops.project_monitoring.subprocess.run")
def test_check_pr_updates_surfaces_draft(mock_run, workspace):
    """Draft PRs authored by self should still surface as pr_update items.

    Regression: prior behavior skipped drafts entirely, so a Bob-authored draft
    PR was invisible to monitoring until manually promoted. Erik flagged this
    on gptme/gptme#2390.
    """
    pr_data = json.dumps(
        [
            {
                "number": 999,
                "title": "WIP: thing",
                "updatedAt": "2026-05-12T20:17:24Z",
                "url": "https://github.com/gptme/gptme/pull/999",
                "headRefName": "wip-thing",
                "isDraft": True,
            }
        ]
    )
    comment_state = '{"updatedAt": "2026-05-12T20:17:24Z", "lastCommentAuthor": ""}'

    def side_effect(args, **kwargs):
        if "updatedAt,comments,headRefOid" in args or "comments,headRefOid" in args:
            return MagicMock(returncode=0, stdout=comment_state, stderr="")
        return MagicMock(returncode=0, stdout=pr_data, stderr="")

    mock_run.side_effect = side_effect

    run = ProjectMonitoringRun(workspace)
    work_items = run.check_pr_updates("gptme/gptme")

    assert len(work_items) == 1
    item = work_items[0]
    assert item.item_type == "pr_update"
    assert item.number == 999
    assert item.title.startswith("[DRAFT] ")
    assert "Draft" in item.details

    # Second call with same timestamp: state written, no duplicate surfaced
    work_items = run.check_pr_updates("gptme/gptme")
    assert len(work_items) == 0


@patch("gptme_runloops.project_monitoring.subprocess.run")
def test_check_ci_failures_still_skips_drafts(mock_run, workspace):
    """CI-failure path should keep skipping drafts.

    Drafts often have intentionally-broken CI during early development;
    chasing CI fixes on parked work is the failure mode that the original
    skip (commit 91a8ca5) addressed. Only the pr_update path changed.
    """
    pr_data = json.dumps(
        [
            {
                "number": 999,
                "title": "WIP: thing",
                "url": "https://github.com/gptme/gptme/pull/999",
                "statusCheckRollup": [{"conclusion": "FAILURE"}],
                "isDraft": True,
            }
        ]
    )
    mock_run.return_value = MagicMock(returncode=0, stdout=pr_data, stderr="")

    run = ProjectMonitoringRun(workspace)
    work_items = run.check_ci_failures("gptme/gptme")

    assert work_items == []


@patch("gptme_runloops.project_monitoring.subprocess.run")
def test_check_ci_failures(mock_run, workspace):
    """Test detecting CI failures."""
    # Mock gh pr list response with failing checks
    pr_data = json.dumps(
        [
            {
                "number": 123,
                "title": "Add new feature",
                "url": "https://github.com/gptme/gptme/pull/123",
                "statusCheckRollup": [
                    {"conclusion": "SUCCESS"},
                    {"conclusion": "FAILURE"},
                ],
            }
        ]
    )
    comment_state = '{"updatedAt": "2025-11-25T10:00:00Z", "lastCommentAuthor": ""}'

    def side_effect(args, **kwargs):
        if "updatedAt,comments,headRefOid" in args or "comments,headRefOid" in args:
            return MagicMock(returncode=0, stdout=comment_state, stderr="")
        return MagicMock(returncode=0, stdout=pr_data, stderr="")

    mock_run.side_effect = side_effect

    run = ProjectMonitoringRun(workspace)
    work_items = run.check_ci_failures("gptme/gptme")

    assert len(work_items) == 1
    assert work_items[0].item_type == "ci_failure"
    assert work_items[0].number == 123


@patch("gptme_runloops.project_monitoring.subprocess.run")
def test_check_assigned_issues(mock_run, workspace):
    """Test detecting assigned issues."""
    # Mock gh issue list response
    issue_data = json.dumps(
        [
            {
                "number": 456,
                "title": "Fix bug",
                "url": "https://github.com/gptme/gptme/issues/456",
            }
        ]
    )
    mock_run.return_value = MagicMock(
        returncode=0,
        stdout=issue_data,
        stderr="",
    )

    run = ProjectMonitoringRun(workspace)
    work_items = run.check_assigned_issues("gptme/gptme")

    assert len(work_items) == 1
    assert work_items[0].item_type == "assigned_issue"
    assert work_items[0].number == 456


def test_generate_prompt_no_work(workspace):
    """Test prompt generation when no work found."""
    run = ProjectMonitoringRun(workspace)

    with patch.object(run, "discover_work", return_value=[]):
        prompt = run.generate_prompt()
        assert prompt == ""


def test_generate_prompt_with_work(workspace):
    """Test prompt generation with cached work items."""
    run = ProjectMonitoringRun(workspace)

    work_items = [
        WorkItem(
            repo="gptme/gptme",
            item_type="pr_update",
            number=123,
            title="Add feature",
            url="https://github.com/gptme/gptme/pull/123",
            details="PR #123 updated",
        )
    ]

    # Set cached work directly (simulates has_work() having been called)
    run._discovered_work = work_items
    prompt = run.generate_prompt()

    assert "gptme/gptme" in prompt
    assert "PR #123" in prompt
    assert "GREEN" in prompt
    assert "RED" in prompt


@patch("gptme_runloops.utils.executor.execute_gptme")
def test_execute_with_work(mock_execute, workspace):
    """Test execute when work is found."""
    # Mock gptme execution - use ExecutionResult
    from gptme_runloops.utils.execution import ExecutionResult

    mock_execute.return_value = ExecutionResult(exit_code=0, timed_out=False)

    # Create work items (simulates has_work() having been called)
    work_items = [
        WorkItem(
            repo="gptme/gptme",
            item_type="pr_update",
            number=123,
            title="Add feature",
            url="https://github.com/gptme/gptme/pull/123",
            details="PR #123 updated",
        )
    ]

    run = ProjectMonitoringRun(workspace)
    # Set cached work directly (simulates has_work() having been called)
    run._discovered_work = work_items

    prompt = run.generate_prompt()
    result = run.execute(prompt)

    assert result.exit_code == 0
    mock_execute.assert_called_once()


def test_execute_no_work(workspace):
    """Test execute when no work found."""
    run = ProjectMonitoringRun(workspace)

    with patch.object(run, "discover_work", return_value=[]):
        prompt = run.generate_prompt()
        result = run.execute(prompt)

        assert result.exit_code == 0
        assert result.success is True


def _notification(
    notif_id: str,
    subject_type: str,
    subject_url: str,
    latest_comment_url: str = "",
    reason: str = "mention",
    repo: str = "owner/repo",
    title: str = "Test notification",
    updated_at: str = "",
) -> dict:
    """Build a GitHub notification payload as returned by `gh api notifications`."""
    return {
        "id": notif_id,
        "reason": reason,
        "unread": True,
        "updated_at": updated_at,
        "repository": {"full_name": repo},
        "subject": {
            "title": title,
            "type": subject_type,
            "url": subject_url,
            "latest_comment_url": latest_comment_url,
        },
    }


def _state_ids(state_file) -> set[str]:
    """Notification ids recorded in `notifications.state` ("<id>\\t<updated_at>")."""
    if not state_file.exists():
        return set()
    return {
        line.split("\t", 1)[0]
        for line in state_file.read_text().splitlines()
        if line.strip()
    }


def _run_check_notifications(run, notifications):
    """Invoke check_notifications with a mocked `gh api notifications` call."""
    mock_result = MagicMock(returncode=0, stdout=json.dumps(notifications))
    with patch(
        "gptme_runloops.project_monitoring.subprocess.run", return_value=mock_result
    ):
        return run.check_notifications()


def test_check_notifications_handles_commit_comments(workspace):
    """Commit-comment notifications must yield a WorkItem with a commit HTML URL."""
    run = ProjectMonitoringRun(workspace)
    items = _run_check_notifications(
        run,
        [
            _notification(
                "1",
                "Commit",
                "https://api.github.com/repos/owner/repo/commits/abc123def456",
                latest_comment_url="https://api.github.com/repos/owner/repo/comments/789",
            )
        ],
    )

    assert len(items) == 1
    item = items[0]
    assert item.item_type == "notification"
    assert item.number == 789
    assert (
        item.url
        == "https://github.com/owner/repo/commit/abc123def456#commitcomment-789"
    )
    assert "Type: Commit" in item.details


def test_check_notifications_pull_request_still_works(workspace):
    """PullRequest notifications keep their existing behavior."""
    run = ProjectMonitoringRun(workspace)
    items = _run_check_notifications(
        run,
        [
            _notification(
                "2",
                "PullRequest",
                "https://api.github.com/repos/owner/repo/pulls/123",
                reason="review_requested",
            )
        ],
    )

    assert len(items) == 1
    assert items[0].number == 123
    assert items[0].url == "https://github.com/owner/repo/pull/123"

    # Processed notifications are recorded in state so they aren't re-surfaced
    state_file = run.state_dir / "notifications.state"
    assert "2" in _state_ids(state_file)


def test_check_notifications_unparseable_not_marked_processed(workspace):
    """Notifications we can't parse must NOT be marked processed.

    Previously they were saved to state on first sight and permanently
    skipped, even if a later code update (e.g. commit-comment support)
    made them parseable.
    """
    run = ProjectMonitoringRun(workspace)
    items = _run_check_notifications(
        run,
        [
            _notification(
                "3",
                "Discussion",
                "https://api.github.com/repos/owner/repo/discussions/55",
            )
        ],
    )

    assert items == []
    state_file = run.state_dir / "notifications.state"
    assert "3" not in _state_ids(state_file)


def test_check_assigned_issues_concurrent_claim_is_emitted_once(workspace):
    """The state-file lock makes assigned-issue discovery a claim gate."""
    import threading

    issue_data = json.dumps(
        [{"number": 456, "title": "Fix bug", "url": "https://x/456"}]
    )
    barrier = threading.Barrier(2)
    results: list[list[WorkItem]] = []

    def check() -> None:
        run = ProjectMonitoringRun(workspace)
        barrier.wait()
        results.append(run.check_assigned_issues("gptme/gptme"))

    # Patch in main thread before spawning to avoid concurrent-patch race:
    # two threads patching the same attribute simultaneously can leave the mock
    # installed after both context managers exit (Thread B saves Thread A's mock
    # as "original" and restores it on __exit__, leaking it globally).
    with patch(
        "gptme_runloops.project_monitoring.subprocess.run",
        return_value=MagicMock(returncode=0, stdout=issue_data),
    ):
        threads = [threading.Thread(target=check) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert sorted(len(items) for items in results) == [0, 1]


def test_check_notifications_concurrent_claim_is_emitted_once(workspace):
    """Two monitoring instances cannot both surface one notification."""
    import threading

    notification = _notification(
        "42",
        "Issue",
        "https://api.github.com/repos/owner/repo/issues/123",
    )
    barrier = threading.Barrier(2)
    results: list[list[WorkItem]] = []
    mock_result = MagicMock(returncode=0, stdout=json.dumps([notification]))

    def check() -> None:
        run = ProjectMonitoringRun(workspace)
        barrier.wait()
        # Call check_notifications() directly rather than via _run_check_notifications
        # so the patch lives in the main thread (see test_check_assigned_issues_concurrent
        # for the rationale).
        results.append(run.check_notifications())

    # Patch before spawning threads — same race-avoidance rationale as above.
    with patch(
        "gptme_runloops.project_monitoring.subprocess.run",
        return_value=mock_result,
    ):
        threads = [threading.Thread(target=check) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert sorted(len(items) for items in results) == [0, 1]


def test_check_notifications_previously_processed_skipped(workspace):
    """A follow-up re-emits once; an unchanged thread stays skipped.

    GitHub reuses the notification id and advances `updated_at` for follow-up
    comments, so dedupe must be watermark-based, not presence-based
    (gptme-contrib#802). Two controls: an advanced timestamp is surfaced, an
    unchanged one is not.
    """
    run = ProjectMonitoringRun(workspace)
    state_file = run.state_dir / "notifications.state"

    def notification(ts: str) -> list[dict]:
        return [
            _notification(
                "4",
                "PullRequest",
                "https://api.github.com/repos/owner/repo/pulls/44",
                updated_at=ts,
            )
        ]

    # First sight: emitted, watermark recorded.
    assert len(_run_check_notifications(run, notification("2026-11-25T10:00:00Z"))) == 1
    assert "4" in _state_ids(state_file)

    # Unchanged updated_at: skipped (control).
    assert _run_check_notifications(run, notification("2026-11-25T10:00:00Z")) == []

    # Follow-up comment advanced updated_at: re-emitted.
    assert len(_run_check_notifications(run, notification("2026-11-25T11:00:00Z"))) == 1

    # Watermark advanced monotonically: the same follow-up is not re-emitted.
    assert _run_check_notifications(run, notification("2026-11-25T11:00:00Z")) == []


def test_check_notifications_legacy_presence_state_reemits_once(workspace):
    """A bare-id state file (presence-only) re-emits exactly once, then records.

    Migration contract from gptme-contrib#802/#2312: existing presence-only
    state must not silently keep swallowing the thread, and must not re-dispatch
    on every run afterwards.
    """
    run = ProjectMonitoringRun(workspace)
    state_file = run.state_dir / "notifications.state"
    state_file.write_text("7")

    notification = [
        _notification(
            "7",
            "Issue",
            "https://api.github.com/repos/owner/repo/issues/77",
            updated_at="2026-11-25T09:00:00Z",
        )
    ]

    assert len(_run_check_notifications(run, notification)) == 1
    # State rewritten with a watermark, so the next run is suppressed.
    assert "\t2026-11-25T09:00:00Z" in state_file.read_text()
    assert _run_check_notifications(run, notification) == []


# ── check_contributor_unreviewed ─────────────────────────────────────────────


def _make_pr(
    number: int,
    author: str = "outsider",
    is_draft: bool = False,
    state: str = "OPEN",
    head: str = "abc123def456",
    created_offset_hours: float = 48.0,
    checks_green: bool = True,
    url: str | None = None,
) -> dict:
    """Build a minimal gh pr list JSON object."""
    from datetime import datetime, timedelta, timezone

    created = (
        datetime.now(timezone.utc) - timedelta(hours=created_offset_hours)
    ).isoformat()
    checks = (
        [{"conclusion": "SUCCESS", "name": "tests"}]
        if checks_green
        else [{"conclusion": "FAILURE", "name": "tests"}]
    )
    return {
        "number": number,
        "title": f"PR #{number}",
        "author": {"login": author},
        "isDraft": is_draft,
        "state": state,
        "headRefOid": head,
        "url": url or f"https://github.com/owner/repo/pull/{number}",
        "createdAt": created,
        "statusCheckRollup": checks,
    }


def _rest_pr(pr: dict) -> dict:
    """REST pull-list shape, distinct from gh pr view's GraphQL shape."""
    return {
        "number": pr["number"],
        "title": pr["title"],
        "user": pr["author"],
        "head": {"sha": pr["headRefOid"]},
        "html_url": pr["url"],
        "draft": pr["isDraft"],
        "state": pr["state"],
        "created_at": pr["createdAt"],
    }


def _run_check_contributor_unreviewed(
    run: ProjectMonitoringRun,
    prs: list[dict],
    reviews: list[dict] | None = None,
) -> list[WorkItem]:
    """Call check_contributor_unreviewed with mocked subprocess.run."""
    if reviews is None:
        reviews = []

    pr_result = MagicMock(returncode=0, stdout=json.dumps(prs))
    review_result = MagicMock(returncode=0, stdout=json.dumps([reviews]))

    def fake_run(cmd, **kwargs):
        if "pr" in cmd and "list" in cmd:
            return pr_result
        if "api" in cmd and "/pulls?" in cmd[-1]:
            return MagicMock(
                returncode=0, stdout=json.dumps([[_rest_pr(pr) for pr in prs]])
            )
        if "pr" in cmd and "view" in cmd:
            pr = next(pr for pr in prs if str(pr["number"]) in cmd)
            return MagicMock(returncode=0, stdout=json.dumps(pr))
        if "api" in cmd:
            return review_result
        return MagicMock(returncode=1, stdout="")

    with patch(
        "gptme_runloops.project_monitoring.subprocess.run", side_effect=fake_run
    ):
        return run.check_contributor_unreviewed("owner/repo")


def test_check_contributor_unreviewed_emits_eligible_pr(workspace):
    """An open, green, old enough, unreviewed outside-contributor PR emits a work item."""
    run = ProjectMonitoringRun(workspace)
    pr = _make_pr(101, author="outside-dev")
    items = _run_check_contributor_unreviewed(run, [pr])
    assert len(items) == 1
    item = items[0]
    assert item.item_type == "contributor_unreviewed"
    assert item.number == 101
    assert item.repo == "owner/repo"
    token = next(
        part for part in item.details.split() if part.startswith("managed_logins=")
    )
    assert token == "managed_logins=TimeToBuildBob,ErikBjare"


def test_check_contributor_unreviewed_skips_managed_author(workspace):
    """PRs authored by a managed login are skipped."""
    run = ProjectMonitoringRun(workspace)
    pr = _make_pr(102, author="TimeToBuildBob")
    items = _run_check_contributor_unreviewed(run, [pr])
    assert items == []


def test_check_contributor_unreviewed_skips_configured_author(workspace):
    run = ProjectMonitoringRun(workspace, author="OtherAgent")
    assert (
        _run_check_contributor_unreviewed(run, [_make_pr(102, author="otheragent")])
        == []
    )


def test_check_contributor_unreviewed_honors_configured_author_review(workspace):
    run = ProjectMonitoringRun(workspace, author="OtherAgent")
    pr = _make_pr(103)
    assert (
        _run_check_contributor_unreviewed(
            run,
            [pr],
            reviews=[
                {
                    "user": {"login": "otheragent"},
                    "state": "COMMENTED",
                    "commit_id": pr["headRefOid"],
                }
            ],
        )
        == []
    )


def test_check_contributor_unreviewed_finds_pr_beyond_first_page(workspace):
    run = ProjectMonitoringRun(workspace)
    recent = [_make_pr(n, author="TimeToBuildBob") for n in range(100)]
    older = _make_pr(101)

    def fake_run(cmd, **kwargs):
        if "list" in cmd:
            return MagicMock(returncode=0, stdout=json.dumps(recent))
        if "/pulls?" in cmd[-1]:
            assert "--paginate" in cmd and "--slurp" in cmd
            pages = [[_rest_pr(pr) for pr in page] for page in (recent, [older])]
            return MagicMock(returncode=0, stdout=json.dumps(pages))
        if "view" in cmd:
            assert "101" in cmd
            return MagicMock(returncode=0, stdout=json.dumps(older))
        return MagicMock(returncode=0, stdout="[[]]")

    with patch(
        "gptme_runloops.project_monitoring.subprocess.run", side_effect=fake_run
    ):
        items = run.check_contributor_unreviewed("owner/repo")
    assert [item.number for item in items] == [101]


@pytest.mark.parametrize(
    "ci_result",
    [
        MagicMock(returncode=1, stdout=""),
        MagicMock(returncode=0, stdout="invalid json"),
        MagicMock(returncode=0, stdout="[]"),
        MagicMock(
            returncode=0,
            stdout=json.dumps(
                {
                    "headRefOid": "changed-head",
                    "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                }
            ),
        ),
    ],
)
def test_check_contributor_unreviewed_skips_unobservable_or_changed_ci(
    workspace, ci_result
):
    run = ProjectMonitoringRun(workspace)
    pr = _make_pr(104)
    with patch(
        "gptme_runloops.project_monitoring.subprocess.run",
        side_effect=[
            MagicMock(returncode=0, stdout=json.dumps([[_rest_pr(pr)]])),
            ci_result,
        ],
    ) as mocked:
        assert run.check_contributor_unreviewed("owner/repo") == []
    assert mocked.call_count == 2


def test_check_contributor_unreviewed_carries_configured_author(workspace):
    run = ProjectMonitoringRun(workspace, author="OtherAgent")
    items = _run_check_contributor_unreviewed(run, [_make_pr(105)])
    assert "managed_logins=TimeToBuildBob,ErikBjare,OtherAgent" in items[0].details


def test_check_contributor_unreviewed_skips_bot_author(workspace):
    """Bot-authored PRs are skipped (dependabot etc.)."""
    run = ProjectMonitoringRun(workspace)
    pr = _make_pr(103, author="dependabot[bot]")
    items = _run_check_contributor_unreviewed(run, [pr])
    assert items == []


def test_check_contributor_unreviewed_skips_draft(workspace):
    """Draft PRs are skipped."""
    run = ProjectMonitoringRun(workspace)
    pr = _make_pr(104, is_draft=True)
    items = _run_check_contributor_unreviewed(run, [pr])
    assert items == []


def test_check_contributor_unreviewed_skips_too_young(workspace):
    """PRs younger than 24h are skipped."""
    run = ProjectMonitoringRun(workspace)
    pr = _make_pr(105, created_offset_hours=12.0)
    items = _run_check_contributor_unreviewed(run, [pr])
    assert items == []


def test_check_contributor_unreviewed_skips_failing_ci(workspace):
    """PRs with failing CI are skipped."""
    run = ProjectMonitoringRun(workspace)
    pr = _make_pr(106, checks_green=False)
    items = _run_check_contributor_unreviewed(run, [pr])
    assert items == []


def test_check_contributor_unreviewed_skips_already_reviewed(workspace):
    """PRs already reviewed by a managed login on the current head are skipped."""
    run = ProjectMonitoringRun(workspace)
    head = "deadbeef1234"
    pr = _make_pr(107, head=head)
    review = {
        "user": {"login": "TimeToBuildBob"},
        "state": "APPROVED",
        "commit_id": head,
        "submittedAt": "2026-10-25T10:00:00Z",
    }
    items = _run_check_contributor_unreviewed(run, [pr], reviews=[review])
    assert items == []


def test_check_contributor_unreviewed_review_on_old_head_not_skip(workspace):
    """A managed review on a DIFFERENT (older) head does not block dispatch."""
    run = ProjectMonitoringRun(workspace)
    current_head = "newhead1234"
    old_head = "oldhead5678"
    pr = _make_pr(108, head=current_head)
    review = {
        "user": {"login": "TimeToBuildBob"},
        "state": "APPROVED",
        "commit_id": old_head,
        "submittedAt": "2026-10-24T08:00:00Z",
    }
    items = _run_check_contributor_unreviewed(run, [pr], reviews=[review])
    assert len(items) == 1
    assert items[0].number == 108


def test_check_contributor_unreviewed_skips_no_ci_checks(workspace):
    """PRs with empty CI check list are skipped (cannot confirm green)."""
    run = ProjectMonitoringRun(workspace)
    pr = _make_pr(109)
    pr["statusCheckRollup"] = []
    items = _run_check_contributor_unreviewed(run, [pr])
    assert items == []


def test_check_contributor_unreviewed_timeout_in_item_timeouts(workspace):
    """contributor_unreviewed has a timeout budget in _ITEM_TIMEOUTS."""
    run = ProjectMonitoringRun(workspace)
    assert "contributor_unreviewed" in run._ITEM_TIMEOUTS
    assert run._ITEM_TIMEOUTS["contributor_unreviewed"] >= 1500


def test_check_contributor_unreviewed_timeout_budget(workspace):
    """A single contributor_unreviewed item produces a >= 1500s session timeout."""
    run = ProjectMonitoringRun(workspace)
    items = [
        WorkItem(
            repo="owner/repo",
            item_type="contributor_unreviewed",
            number=200,
            title="Outside contrib",
            url="https://github.com/owner/repo/pull/200",
            details="managed_logins=TimeToBuildBob,ErikBjare",
        )
    ]
    assert run._compute_timeout(items) >= 1500


def test_discover_work_calls_check_contributor_unreviewed(workspace):
    """discover_work includes contributor_unreviewed items from check_contributor_unreviewed."""
    run = ProjectMonitoringRun(
        workspace,
        target_repos=["owner/repo"],
    )
    pr = _make_pr(300, author="outside-dev")
    contributor_item = WorkItem(
        repo="owner/repo",
        item_type="contributor_unreviewed",
        number=300,
        title="Outside contrib",
        url=pr["url"],
        details="managed_logins=TimeToBuildBob,ErikBjare",
    )
    # Patch the individual check methods so we isolate discover_work's wiring
    with (
        patch.object(run, "check_notifications", return_value=[]),
        patch.object(run, "check_linear_notifications", return_value=[]),
        patch.object(run, "discover_repositories", return_value=["owner/repo"]),
        patch.object(run, "check_pr_updates", return_value=[]),
        patch.object(run, "check_ci_failures", return_value=[]),
        patch.object(run, "check_assigned_issues", return_value=[]),
        patch.object(
            run, "check_contributor_unreviewed", return_value=[contributor_item]
        ),
    ):
        work = run.discover_work()

    assert any(w.item_type == "contributor_unreviewed" for w in work)


@pytest.mark.parametrize("mixed", [False, True])
def test_contributor_reviews_execute_in_isolated_review_only_sessions(workspace, mixed):
    """Legacy execution must never combine contributor reviews with repair prompts."""
    from gptme_runloops.utils.execution import ExecutionResult

    executor = MagicMock()
    executor.execute.return_value = ExecutionResult(exit_code=0)
    run = ProjectMonitoringRun(workspace, executor=executor, author="TimeToBuildBob")
    contributors = [
        WorkItem(
            repo="owner/repo",
            item_type="contributor_unreviewed",
            number=number,
            title="Outside contribution",
            url=f"https://github.com/owner/repo/pull/{number}",
            details="managed_logins=TimeToBuildBob,ErikBjare",
        )
        for number in (301, 302)
    ]
    run._discovered_work = contributors + (
        [
            WorkItem("team/repo", "pr_update", 400, "Repair", "url", "repair #400"),
            WorkItem(
                "owner/repo",
                "ci_failure",
                301,
                "Same contributor",
                "url",
                "fix contributor #301",
            ),
        ]
        if mixed
        else []
    )
    result = run.execute(run.generate_prompt())

    assert result.success
    calls = executor.execute.call_args_list
    assert len(calls) == 2 + int(mixed)
    review_prompts = [
        c.kwargs["prompt"]
        for c in calls
        if "Contributor Initial Review" in c.kwargs["prompt"]
    ]
    assert len(review_prompts) == 2
    for number, prompt in zip((301, 302), review_prompts):
        assert f"PR: #{number}" in prompt
        assert "Never push, commit" in prompt
        assert "commit_id" in prompt
        assert '["TimeToBuildBob", "ErikBjare"]' in prompt
        assert "Implement fixes, test, commit, push" not in prompt
        assert "repair #400" not in prompt
    if mixed:
        repair_prompt = next(
            c.kwargs["prompt"] for c in calls if "repair #400" in c.kwargs["prompt"]
        )
        assert "Implement fixes, test, commit, push" in repair_prompt
        assert "Outside contribution" not in repair_prompt
        assert "Contributor Unreviewed" not in repair_prompt
        assert "fix contributor #301" not in repair_prompt


@pytest.mark.parametrize("lookup", ["ci", "review"])
def test_contributor_review_timeout_does_not_abort_later_candidates(workspace, lookup):
    """A timed-out lookup skips only the unobservable PR, not its siblings."""
    import subprocess

    run = ProjectMonitoringRun(workspace)
    visited = []

    def fake_run(cmd, **kwargs):
        if "/pulls?" in cmd[-1]:
            return MagicMock(
                returncode=0,
                stdout=json.dumps([[_rest_pr(_make_pr(n)) for n in (401, 402)]]),
            )
        is_ci = "view" in cmd
        if is_ci == (lookup == "ci"):
            visited.append(cmd)
            if "401" in cmd or "/401/" in cmd[-1]:
                raise subprocess.TimeoutExpired(cmd, 30)
        if is_ci:
            return MagicMock(returncode=0, stdout=json.dumps(_make_pr(int(cmd[3]))))
        return MagicMock(returncode=0, stdout="[[]]")

    with patch(
        "gptme_runloops.project_monitoring.subprocess.run", side_effect=fake_run
    ):
        items = run.check_contributor_unreviewed("owner/repo")

    assert [item.number for item in items] == [402]
    assert len(visited) == 2


@pytest.mark.parametrize("mixed", [False, True])
def test_contributor_sessions_record_each_trajectory_once(workspace, mixed):
    from gptme_runloops.utils.execution import ExecutionResult

    results = [ExecutionResult(exit_code=1), ExecutionResult(exit_code=0)]
    executor = MagicMock()
    executor.execute.side_effect = results
    run = ProjectMonitoringRun(workspace, executor=executor)
    run._discovered_work = [
        WorkItem(
            "owner/repo",
            "contributor_unreviewed",
            1,
            "Review",
            "url",
            "managed_logins=Bob",
        ),
        WorkItem(
            "owner/repo",
            "pr_update" if mixed else "contributor_unreviewed",
            2,
            "Other",
            "url",
            "managed_logins=Bob",
        ),
    ]
    original_timeout = run.timeout
    with patch.object(run, "_record_session") as record:
        result = run.execute(run.generate_prompt())
        run.post_run(result)
    assert record.call_count == 2
    assert record.call_args_list[0].args[0] is results[0]
    assert record.call_args_list[1].args[0] is results[1]
    assert not result.success
    assert result.exit_code == 1
    assert run.timeout == original_timeout
    assert results[1].exit_code == 0
    assert results[1].success


def test_notification_takes_priority_over_initial_contributor_review(workspace):
    """Discovery must not consume a notification and then suppress its handler."""
    run = ProjectMonitoringRun(workspace, target_repos=["owner/repo"])
    notification = WorkItem(
        "owner/repo", "notification", 301, "Mention", "url", "answer mention"
    )
    contributor = WorkItem(
        "owner/repo",
        "contributor_unreviewed",
        301,
        "Review",
        "url",
        "managed_logins=Bob",
    )
    with (
        patch.object(run, "check_notifications", return_value=[notification]),
        patch.object(run, "check_linear_notifications", return_value=[]),
        patch.object(run, "discover_repositories", return_value=["owner/repo"]),
        patch.object(run, "check_pr_updates", return_value=[]),
        patch.object(run, "check_ci_failures", return_value=[]),
        patch.object(run, "check_assigned_issues", return_value=[]),
        patch.object(run, "check_contributor_unreviewed", return_value=[contributor]),
    ):
        run._discovered_work = run.discover_work()
    assert run._discovered_work == [notification]
    assert "answer mention" in run.generate_prompt()


@pytest.mark.parametrize(
    "checks,eligible",
    [
        ([{"__typename": "StatusContext", "state": "SUCCESS"}], True),
        (
            [
                {"conclusion": "SUCCESS"},
                {"__typename": "StatusContext", "state": "SUCCESS"},
            ],
            True,
        ),
        ([{"state": "PENDING"}], False),
        ([{"state": "FAILURE"}], False),
        ([{"conclusion": "FAILURE", "state": "SUCCESS"}], False),
        ([None], False),
        ([{"conclusion": "SUCCESS"}, None], False),
    ],
)
def test_contributor_ci_gate_handles_checks_and_commit_statuses(
    workspace, checks, eligible
):
    run = ProjectMonitoringRun(workspace)
    pr = _make_pr(501)
    pr["statusCheckRollup"] = checks
    items = _run_check_contributor_unreviewed(run, [pr])
    assert bool(items) is eligible


@pytest.mark.parametrize("bad", [b'{"error": "caf\xe9"}', b"[]", b"null", b'"x"'])
def test_linear_retry_survives_an_undecodable_notification_file(workspace, bad):
    """One non-UTF-8 or non-object file must not hide the other failed ones."""
    notifications = workspace / "logs" / "linear-notifications"
    notifications.mkdir()
    (notifications / "a-bad.json").write_bytes(bad)
    (notifications / "b-good.json").write_text(
        json.dumps(
            {
                "processed": False,
                "error": "boom",
                "payload": {"agentSession": {"issue": {"identifier": "ENG-1"}}},
            }
        ),
        encoding="utf-8",
    )
    script = workspace / "scripts" / "linear" / "linear-activity.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    run = ProjectMonitoringRun(workspace)
    token_ok = MagicMock(returncode=0, stdout="Expired: False")
    with patch(
        "gptme_runloops.project_monitoring.subprocess.run", return_value=token_ok
    ):
        items = run.check_linear_notifications()
    assert [i.title for i in items] == ["Retry: ENG-1 - Unknown"]


@pytest.mark.parametrize(
    "stamp,standing",
    [
        ({"reason": "rejected"}, False),
        ({"reason": "accepted-tradeoff"}, False),
        ({"reason": "wontfix"}, False),
        ({"reason": "fixed", "sha": "fe6865d68c68"}, False),
        ({"reason": "fixed", "sha": "not-a-commit"}, True),
        ({"reason": "other"}, True),
    ],
)
def test_standalone_monitoring_records_responses_without_review_package(
    workspace, monkeypatch, stamp, standing
):
    """The optional review package must not turn a response into fresh work."""
    import builtins

    original_import = builtins.__import__

    def standalone_import(name, *args, **kwargs):
        if name == "gptme_review" or name.startswith("gptme_review."):
            raise ImportError("standalone runloops installation")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", standalone_import)
    marker = (
        "<!-- bob-ai-review "
        + json.dumps(
            {
                "sha": _HEAD_3638,
                "score": 4,
                "findings": [{"fp": "543152f97269", "severity": "P2"}],
                "dispositions": {"543152f97269": stamp},
            }
        )
        + " -->"
    )
    run = ProjectMonitoringRun(workspace, author=SELF)
    assert run._marker_has_standing_findings(marker, _HEAD_3638) is standing
    with patch("gptme_runloops.project_monitoring.subprocess.run") as mock_run:
        mock_run.side_effect = [
            MagicMock(
                returncode=0,
                stdout=_last_comment_json(
                    SELF,
                    "Addressed the finding.",
                    "2026-12-29T22:00:00Z",
                    marker=marker,
                    head_sha=_HEAD_3638,
                ),
                stderr="",
            ),
            MagicMock(returncode=0, stdout="null", stderr=""),
        ]
        assert run._is_last_activity_by_self("gptme/gptme", 1549) is (not standing)
