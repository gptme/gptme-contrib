"""greptile-helper.sh posts no review request in a repo Greptile has paused."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_greptile_helper import (  # type: ignore[import-not-found]  # noqa: E402
    _iso_ago,
    _make_commit,
    _make_greptile_comment,
    _run_helper,
)


@pytest.mark.parametrize("review_exists", [False, True])
@pytest.mark.parametrize(
    ("row", "posts"),
    [
        ({"status": "dark", "checked_at": _iso_ago(minutes=60)}, False),
        ({"status": "dark", "checked_at": _iso_ago(minutes=25 * 60)}, True),
        ({"status": "dark"}, True),
        ({"status": "responding", "checked_at": _iso_ago(minutes=60)}, True),
        (None, True),
    ],
    ids=["dark", "stale-row", "no-checked-at", "responding", "other-repo"],
)
def test_trigger_posts_nothing_in_a_dark_repo(
    tmp_path: Path, row: dict | None, posts: bool, review_exists: bool
):
    """A paused repo never answers, so a request there is only noise.

    2026-12-24/26: Greptile had paused two repos until January, and nearly every
    new PR in them still got an unanswered ``@greptileai review`` comment.
    """
    avail_file = tmp_path / "availability.json"
    avail_file.write_text(json.dumps({"repos": {"gptme/gptme": row} if row else {}}))
    reviewed = _iso_ago(minutes=60)
    fixture = {
        "pr_number": 999,
        "raw_comments": (
            [_make_greptile_comment(4, reviewed_at=reviewed, updated_at=reviewed)]
            if review_exists
            else []
        ),
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"state": "open", "created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper(
        "trigger",
        fixture,
        capture_gh_log=True,
        extra_env={"GREPTILE_AVAILABILITY_FILE": str(avail_file)},
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert bool(gh_log) is posts, result.stdout
    assert ("not reviewing gptme/gptme" in result.stdout) is not posts

    env = {"GREPTILE_AVAILABILITY_FILE": str(avail_file)}
    if review_exists:
        check = _run_helper("check", fixture, extra_env=env)
        assert check.returncode == (0 if posts else 1), check.stderr
    # The merge gate reads the status, so a pause must not change it.
    status = _run_helper("status", fixture, extra_env=env)
    assert status.stdout.strip() == (
        "needs-re-review" if review_exists else "awaiting-initial-review"
    )
