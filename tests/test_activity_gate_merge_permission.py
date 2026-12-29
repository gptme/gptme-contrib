"""Regression tests for merge-permission suppression in activity-gate.sh.

A merge-ready PR on a repo where the bot has pull-only access (e.g. an external
upstream contributed to via a fork) can NEVER be self-merged, so dispatching a
monitoring session for it is always a NOOP. check_merge_ready must instead post a
one-time maintainer-waiting comment (surfacing the ready PR to a human and arming
has_maintainer_waiting_comment) and suppress the emit. On a repo the bot CAN
merge, merge_ready must still emit as normal.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "github" / "activity-gate.sh"

TEST_REPO = "testorg/testrepo"
TEST_PR = 42
TEST_HEAD_SHA = "deadbeef1234"
# A full-length head, so the head-scoped PM handoff marker is written.
TEST_FULL_HEAD_SHA = "8cc026a3e2c8e1f8fd05a0243f99452351611161"

# Fake gh: drives check_merge_ready. Permission is env-controlled (TEST_CAN_MERGE),
# the PR is CLEAN/MERGEABLE, there are no prior bot comments (so the existing
# comment-suppression does not fire), and `pr comment` records to COMMENT_MARKER.
FAKE_GH = r"""#!/usr/bin/env python3
from __future__ import annotations
import os, sys, json, subprocess

argv = sys.argv[1:]
repo = os.environ.get("TEST_REPO", "testorg/testrepo")
pr_number = int(os.environ.get("TEST_PR_NUMBER", "42"))
head_sha = os.environ.get("TEST_HEAD_SHA", "abc123")
can_merge = os.environ.get("TEST_CAN_MERGE", "true")
marker = os.environ.get("COMMENT_MARKER", "")

if not argv:
    sys.exit(2)

# `gh pr comment <n> --repo R --body ...` — record that a comment was posted.
if argv[0] == "pr" and len(argv) > 1 and argv[1] == "comment":
    if marker:
        with open(marker, "a") as fh:
            fh.write("comment:%s\n" % (argv[2] if len(argv) > 2 else "?"))
            fh.write(argv[argv.index("--body") + 1] + "\n")
    sys.exit(0)

if argv[0] == "pr" and len(argv) > 1 and argv[1] == "list":
    pr = [{
        "number": pr_number,
        "title": "Test PR #%d" % pr_number,
        "updatedAt": os.environ.get("TEST_UPDATED_AT", "2026-06-12T00:00:00Z"),
        "comments": [],
        "latestReviews": [],
        "statusCheckRollup": json.loads(os.environ.get("TEST_ROLLUP_JSON", "null")),
        "mergeable": "MERGEABLE",
        "mergeStateStatus": os.environ.get("TEST_MERGE_STATE", "CLEAN"),
        "headRefOid": head_sha,
        "isDraft": False,
    }]
    print(json.dumps(pr))
    sys.exit(0)

if argv[0] == "repo" and len(argv) > 1 and argv[1] == "list":
    sys.exit(0)

if argv[0] in ("issue", "run") and len(argv) > 1 and argv[1] == "list":
    print("[]")
    sys.exit(0)

if argv[0] == "api" and len(argv) > 1 and argv[1] == "notifications":
    sys.exit(0)

if argv[0] == "api" and len(argv) > 1:
    if "-X" in argv and argv[argv.index("-X") + 1] == "PATCH":
        if os.environ.get("TEST_FAIL_PATCH") == "1":
            sys.exit(1)
        # `gh api -X PATCH repos/<repo>/issues/comments/<id> -f body=...`
        patch_path = next((a for a in argv[1:] if a.startswith("repos/")), "")
        body = ""
        for i, a in enumerate(argv):
            if a == "-f" and i + 1 < len(argv) and argv[i + 1].startswith("body="):
                body = argv[i + 1][5:]
        if marker:
            with open(marker, "a") as fh:
                fh.write("patch:%s\n%s\n" % (patch_path.rsplit("/", 1)[-1], body))
        sys.exit(0)
    path = argv[1]
    jq = argv[argv.index("--jq") + 1] if "--jq" in argv else ""
    # Permission probe: `gh api repos/<repo> --jq '.permissions | ...'`
    if path == "repos/" + repo and "permissions" in jq:
        if can_merge == "error":
            sys.exit(1)
        print(can_merge)
        sys.exit(0)
    if "/pulls/" in path and "/comments" in path:
        if os.environ.get("TEST_FAIL_INLINE") == "1":
            sys.exit(1)
        with open(os.environ["TEST_INLINE_FILE"]) as fh:
            comments = json.load(fh)
        pages = [comments[i:i + 100] for i in range(0, len(comments), 100)] or [[]]
        if "--paginate" not in argv:
            pages = pages[:1]
        for page in pages:
            print(json.dumps(page))
        sys.exit(0)
    if "/reviews" in path:
        with open(os.environ["TEST_REVIEWS_FILE"]) as fh:
            reviews = json.load(fh)
        pages = [reviews[i:i + 100] for i in range(0, len(reviews), 100)] or [[]]
        if "--paginate" not in argv:
            pages = pages[:1]
        for page in pages:
            print(json.dumps(page))
        sys.exit(0)
    # Bot comment history (has_maintainer_waiting_comment). Default: no prior
    # comments. TEST_COMMENTS_JSON serves a real list through real jq, so a
    # filter error surfaces exactly as gh's --jq would surface it.
    if "comments" in path:
        comments = os.environ.get("TEST_COMMENTS_JSON")
        if comments is None:
            sys.exit(0)
        # GitHub returns the oldest page unless pagination was requested.
        comments = json.loads(comments)
        pages = [comments[i:i + 100] for i in range(0, len(comments), 100)] or [[]]
        if "--paginate" not in argv:
            pages = pages[:1]
        if not jq:
            for page in pages:
                print(json.dumps(page))
            sys.exit(0)
        r = subprocess.run(["jq", "-r", jq], input=json.dumps(pages[0]), capture_output=True, text=True)
        sys.stdout.write(r.stdout)
        sys.stderr.write(r.stderr)
        sys.exit(1 if r.returncode else 0)
    if "--jq" in argv:
        sys.exit(0)
    print("[]")
    sys.exit(0)

sys.exit(0)
"""


def _run_gate(
    tmp: Path,
    state_dir: Path,
    *,
    can_merge: str,
    marker: Path,
    fmt: str = "jsonl",
    comments: list[dict] | None = None,
    reviews: list[dict] | None = None,
    inline_comments: list[dict] | None = None,
    fail_inline: bool = False,
    updated_at: str | None = None,
    rollup: list[dict] | None = None,
    head_sha: str = TEST_HEAD_SHA,
    merge_state: str = "CLEAN",
    fail_patch: bool = False,
) -> subprocess.CompletedProcess[str]:
    fake_gh = tmp / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["TEST_REPO"] = TEST_REPO
    env["TEST_PR_NUMBER"] = str(TEST_PR)
    env["TEST_HEAD_SHA"] = head_sha
    # Pin the marker name: the script honours an inherited override, and a
    # runner that sets one would make the negative assertion vacuous and the
    # positive one fail spuriously.
    env["PM_HUMAN_MERGE_MARKER"] = "bob-pm-human-merge-required"
    env["TEST_CAN_MERGE"] = can_merge
    env["TEST_MERGE_STATE"] = merge_state
    reviews_file = tmp / "reviews.json"
    reviews_file.write_text(json.dumps(reviews or []))
    env["TEST_REVIEWS_FILE"] = str(reviews_file)
    inline_file = tmp / "inline.json"
    inline_file.write_text(json.dumps(inline_comments or []))
    env["TEST_INLINE_FILE"] = str(inline_file)
    env["TEST_FAIL_INLINE"] = "1" if fail_inline else "0"
    env["COMMENT_MARKER"] = str(marker)
    if comments is not None:
        env["TEST_COMMENTS_JSON"] = json.dumps(comments)
    if updated_at is not None:
        env["TEST_UPDATED_AT"] = updated_at
    if rollup is not None:
        env["TEST_ROLLUP_JSON"] = json.dumps(rollup)
    if fail_patch:
        env["TEST_FAIL_PATCH"] = "1"
    else:
        env.pop("TEST_FAIL_PATCH", None)
    env["PATH"] = f"{tmp}:{env['PATH']}"

    return subprocess.run(
        [
            str(SCRIPT),
            "--author",
            "test-author",
            "--org",
            "testorg",
            "--repo",
            TEST_REPO,
            "--state-dir",
            str(state_dir),
            "--format",
            fmt,
        ],
        capture_output=True,
        text=True,
        env=env,
    )


def test_pull_only_repo_suppresses_merge_ready_and_posts_comment() -> None:
    """Bot lacks merge permission → no merge_ready emit, one maintainer comment."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        marker = tmp / "comment_marker"

        result = _run_gate(tmp, state_dir, can_merge="false", marker=marker)
        assert result.returncode in (0, 1), result.stderr
        assert "merge_ready" not in result.stdout, result.stdout
        assert marker.exists(), "expected a maintainer-waiting comment to be posted"
        assert marker.read_text().count("comment:") == 1, marker.read_text()
        # A short/unknown head cannot be head-scoped, so no marker is claimed.
        assert (
            "bob-pm-human-merge-required" not in marker.read_text()
        ), marker.read_text()


def test_pull_only_handoff_carries_head_marker() -> None:
    """The handoff comment ends with the head-scoped PM marker.

    PM dispatch recovery recognises a handoff only by
    ``<!-- bob-pm-human-merge-required head=<40-char sha> -->``. The anchor
    phrase alone suppresses this gate but left recovery re-arming the slot and
    relaunching workers at a handed-off head (ActivityWatch/aw-webui#1604,
    2026-12-29).
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        marker = tmp / "comment_marker"

        result = _run_gate(
            tmp,
            state_dir,
            can_merge="false",
            marker=marker,
            head_sha=TEST_FULL_HEAD_SHA,
        )
        assert result.returncode in (0, 1), result.stderr
        body = marker.read_text()
        assert (
            f"<!-- bob-pm-human-merge-required head={TEST_FULL_HEAD_SHA} -->" in body
        ), body


def test_mergeable_repo_still_emits_merge_ready() -> None:
    """Bot has merge permission → merge_ready emits, no comment posted."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        marker = tmp / "comment_marker"

        result = _run_gate(tmp, state_dir, can_merge="true", marker=marker)
        assert result.returncode in (0, 1), result.stderr
        assert "merge_ready" in result.stdout, result.stdout
        assert not marker.exists(), "no maintainer comment should be posted"


def test_markdown_mode_does_not_write_state_file() -> None:
    """In markdown preview mode, pull-only repos must NOT write the state file.

    If the state file were written during a markdown pass, the subsequent jsonl
    dispatch pass (the one that actually posts comments and emits items) would
    see the state file within its 12 h cooldown window and skip the PR entirely
    — the maintainer-waiting comment would never be posted.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        marker = tmp / "comment_marker"

        # First pass: markdown mode (preview) — pull-only repo
        result = _run_gate(
            tmp, state_dir, can_merge="false", marker=marker, fmt="markdown"
        )
        assert result.returncode in (0, 1), result.stderr
        assert "merge_ready" not in result.stdout

        # No comment should be posted in markdown mode
        assert not marker.exists(), "no comment should be posted in markdown mode"

        # No state file should be written — the next jsonl pass must still fire
        state_files = list(state_dir.glob("*-merge-ready.state"))
        assert not state_files, f"state file written during markdown pass; next jsonl run would skip the PR: {state_files}"

        # Second pass: jsonl mode — NOW the comment should be posted
        result2 = _run_gate(
            tmp, state_dir, can_merge="false", marker=marker, fmt="jsonl"
        )
        assert result2.returncode in (0, 1), result2.stderr
        assert "merge_ready" not in result2.stdout
        assert marker.exists(), "jsonl run must post the maintainer-waiting comment"
        assert marker.read_text().count("comment:") == 1, marker.read_text()


def test_deleted_account_comment_does_not_repost_waiting_handoff() -> None:
    """A `"user": null` comment must not hide the existing handoff.

    gptme/gptme-contrib#2384 (#1811): `.user.login | ascii_downcase` errored
    on a deleted account's comment, `|| return 1` read that as "no handoff",
    and the gate re-posted the maintainer-waiting comment every cycle.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        marker = tmp / "comment_marker"
        comments: list[dict] = [
            {"user": None, "body": "Comment by a deleted account."},
            {
                "user": {"login": "test-author", "type": "User"},
                "body": "CI-green and mergeable — waiting only on a maintainer click.",
            },
        ]

        result = _run_gate(
            tmp, state_dir, can_merge="false", marker=marker, comments=comments
        )
        assert result.returncode in (0, 1), result.stderr
        assert "merge_ready" not in result.stdout, result.stdout
        assert not marker.exists(), marker.read_text()


# GitHub App check (e.g. Greptile): no Actions run behind it.
APP_CHECK = {
    "name": "Greptile Review",
    "status": "COMPLETED",
    "conclusion": "SUCCESS",
    "checkSuite": {"workflowRun": None},
}
# The two shapes of an Actions check, and a commit status.
ACTIONS_GRAPHQL = {
    "name": "test",
    "conclusion": "SUCCESS",
    "checkSuite": {"workflowRun": {"workflow": {"id": "W", "name": "Test"}}},
}
ACTIONS_PR_LIST = {"name": "test", "conclusion": "SUCCESS", "workflowName": "Test"}
COMMIT_STATUS = {"context": "ci/build", "state": "SUCCESS"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("can_merge", ["false", "true"])
def test_fresh_head_with_only_an_app_check_is_deferred(
    tmp_path: Path, can_merge: str
) -> None:
    """CLEAN before any CI registers is not "CI green".

    ActivityWatch/aw-webui#1387: the handoff was posted while Greptile was the
    only check on the head; the first Actions job started 23 seconds later.
    """
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge=can_merge,
        marker=marker,
        updated_at=_now(),
        rollup=[APP_CHECK],
    )
    assert result.returncode in (0, 1), result.stderr
    assert "merge_ready" not in result.stdout, result.stdout
    assert not marker.exists(), "no handoff before CI reports"
    # No cooldown state: the next cycle must re-read the rollup.
    assert not list(state_dir.glob("*-merge-ready.state"))


@pytest.mark.parametrize("check", [ACTIONS_GRAPHQL, ACTIONS_PR_LIST, COMMIT_STATUS])
def test_fresh_head_with_ci_is_handed_over(tmp_path: Path, check: dict) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        updated_at=_now(),
        rollup=[APP_CHECK, check],
    )
    assert "CI-green and mergeable" in marker.read_text()


def test_quiet_head_without_ci_is_handed_over_without_claiming_green(
    tmp_path: Path,
) -> None:
    """A repo without CI must still reach its maintainer."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    _run_gate(tmp_path, state_dir, can_merge="false", marker=marker, rollup=[APP_CHECK])
    text = marker.read_text()
    assert "CI-green" not in text
    assert "waiting only on a maintainer click" in text


@pytest.mark.parametrize(
    ("reviewed_sha", "expect_score"),
    [("0ldhead00000", False), (TEST_HEAD_SHA, True), ("", True)],
)
def test_maintainer_note_cites_greptile_only_for_current_head(
    tmp_path: Path, reviewed_sha: str, expect_score: bool
) -> None:
    """aw-android#387: a pre-rebase 5/5 was posted as if it covered the head.

    The score is cached against the current head (field 3) with a fresh TTL,
    exactly as production held it; field 6 is the commit Greptile reviewed.
    An empty field 6 (state written before this field existed) keeps the old
    behaviour.
    """
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    repo_safe = TEST_REPO.replace("/", "-")
    now = int(datetime.now(timezone.utc).timestamp())
    (state_dir / f"{repo_safe}-pr-{TEST_PR}-greptile.state").write_text(
        f"5:{now}:{TEST_HEAD_SHA}:clean::{reviewed_sha}\n"
    )

    result = _run_gate(tmp_path, state_dir, can_merge="false", marker=marker)
    assert result.returncode in (0, 1), result.stderr
    body = marker.read_text()
    assert "waiting only on a maintainer click" in body, body
    assert ("Greptile 5/5" in body) is expect_score, body
    # The cache hit must carry field 6 forward, not drop it.
    state = (state_dir / f"{repo_safe}-pr-{TEST_PR}-greptile.state").read_text()
    assert state.strip().split(":")[5] == reviewed_sha, state


@pytest.mark.parametrize("can_merge", ["false", "true"])
@pytest.mark.parametrize("already_dark", [False, True])
@pytest.mark.parametrize(
    ("reviewed_sha", "expect_score"),
    [("abcdef01234", False), (TEST_HEAD_SHA, True), ("", True)],
)
def test_dark_cache_preserves_reviewed_commit_for_handoff(
    tmp_path: Path,
    can_merge: str,
    already_dark: bool,
    reviewed_sha: str,
    expect_score: bool,
) -> None:
    """Losing the review SHA must not turn a known stale score into legacy data."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    repo_safe = TEST_REPO.replace("/", "-")
    state_file = state_dir / f"{repo_safe}-pr-{TEST_PR}-greptile.state"
    now = int(datetime.now(timezone.utc).timestamp())
    score, preserved = ("", "5") if already_dark else ("5", "")
    state_file.write_text(
        f"{score}:{now - 7200}:{TEST_HEAD_SHA}:clean:{preserved}:{reviewed_sha}\n"
    )

    # No Greptile score in the response: transition to dark, then stay dark.
    for _ in range(2):
        result = _run_gate(
            tmp_path, state_dir, can_merge=can_merge, marker=marker, comments=[]
        )
        assert result.returncode in (0, 1), result.stderr
        fields = state_file.read_text().strip().split(":")
        assert fields[0] == "", fields  # force a fresh AI verdict next cycle
        assert fields[4:] == ["5", reviewed_sha], fields
        if can_merge == "false":
            body = marker.read_text()
            assert "waiting only on a maintainer click" in body
            assert ("Greptile 5/5" in body) is expect_score, body
            marker.unlink()
        else:
            items = [json.loads(line) for line in result.stdout.splitlines()]
            ready = next(item for item in items if item["type"] == "merge_ready")
            assert ("Greptile 5/5" in ready["detail"]) is expect_score, ready
        # Allow another handoff so the second dark write is exercised too.
        for cooldown in state_dir.glob("*-merge-ready.state"):
            cooldown.unlink()


HEAD_A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
HEAD_B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def test_stale_handoff_marker_patched_in_place_when_ready_at_new_head(
    tmp_path: Path,
) -> None:
    """Note at head A, PR ready at head B: one PATCH in place, no second comment."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    comments = [
        {
            "id": 9001,
            "user": {"login": "test-author", "type": "User"},
            "body": (
                "CI-green and mergeable — **waiting only on a maintainer click**.\n\n"
                f"<!-- bob-pm-human-merge-required head={HEAD_A} -->"
            ),
        }
    ]
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    assert marker.exists(), "expected PATCH to refresh stale marker"
    log = marker.read_text()
    assert log.startswith("patch:9001\n"), log
    assert "comment:" not in log, log
    assert f"<!-- bob-pm-human-merge-required head={HEAD_B} -->" in log, log
    assert HEAD_A not in log, log


def test_stale_handoff_marker_untouched_when_not_ready_at_new_head(
    tmp_path: Path,
) -> None:
    """Note at head A, PR not ready at head B: neither edit nor new comment."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    comments = [
        {
            "id": 9001,
            "user": {"login": "test-author", "type": "User"},
            "body": (
                "CI-green and mergeable — **waiting only on a maintainer click**.\n\n"
                f"<!-- bob-pm-human-merge-required head={HEAD_A} -->"
            ),
        }
    ]
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
        merge_state="UNSTABLE",
    )
    assert result.returncode in (0, 1), result.stderr
    assert not marker.exists(), marker.read_text()


def test_stale_handoff_marker_untouched_when_human_commented_after_note(
    tmp_path: Path,
) -> None:
    """A human reply after the handoff note prevents in-place marker refresh."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    comments = [
        {
            "id": 9001,
            "user": {"login": "test-author", "type": "User"},
            "body": (
                "CI-green and mergeable — **waiting only on a maintainer click**.\n\n"
                f"<!-- bob-pm-human-merge-required head={HEAD_A} -->"
            ),
        },
        {
            "id": 9002,
            "user": {"login": "ErikBjare", "type": "User"},
            "body": "Please also update the changelog.",
        },
    ]
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    assert not marker.exists(), marker.read_text()


def test_handoff_without_marker_gets_marker_appended_in_place(tmp_path: Path) -> None:
    """Legacy handoff note without any marker gets the head marker appended via PATCH."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    comments = [
        {
            "id": 9003,
            "user": {"login": "test-author", "type": "User"},
            "body": "CI-green and mergeable — **waiting only on a maintainer click**.",
        }
    ]
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    assert marker.exists(), "expected PATCH to append marker"
    log = marker.read_text()
    assert log.startswith("patch:9003\n"), log
    assert "comment:" not in log, log
    assert f"<!-- bob-pm-human-merge-required head={HEAD_B} -->" in log, log


@pytest.mark.parametrize("handoff_index", [89, 129])
def test_paginated_handoff_refresh_respects_later_human(
    tmp_path: Path, handoff_index: int
) -> None:
    """The actual gate must see a maintainer reply on page two in either case."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    comments = [
        {"id": i, "user": {"login": "codecov[bot]", "type": "Bot"}, "body": "CI"}
        for i in range(140)
    ]
    comments[handoff_index] = {
        "id": 9001,
        "user": {"login": "test-author", "type": "User"},
        "body": (
            "CI-green and mergeable — waiting only on a maintainer click.\n\n"
            f"<!-- bob-pm-human-merge-required head={HEAD_A} -->"
        ),
    }
    comments[139] = {
        "id": 9002,
        "user": {"login": "ErikBjare", "type": "User"},
        "body": "Please also update the changelog.",
    }
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    assert not marker.exists(), marker.read_text()


def test_handoff_on_second_page_is_refreshed_without_duplicate(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    comments = [
        {"id": i, "user": {"login": "codecov[bot]", "type": "Bot"}, "body": "CI"}
        for i in range(100)
    ] + [
        {
            "id": 9001,
            "user": {"login": "test-author", "type": "User"},
            "body": "CI-green and mergeable — waiting only on a maintainer click.",
        }
    ]
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    log = marker.read_text()
    assert log.startswith("patch:9001\n"), log
    assert "comment:" not in log, log
    assert f"<!-- bob-pm-human-merge-required head={HEAD_B} -->" in log, log


@pytest.mark.parametrize("existing_marker", [False, True])
def test_merge_permission_does_not_stamp_terminal_handoff(
    tmp_path: Path, existing_marker: bool
) -> None:
    """A phrase or old marker does not classify the new head as human-only."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    body = "CI-green and mergeable — ready to merge when convenient."
    if existing_marker:
        body += f"\n\n<!-- bob-pm-human-merge-required head={HEAD_A} -->"
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="true",
        marker=marker,
        comments=[
            {
                "id": 9001,
                "user": {"login": "test-author", "type": "User"},
                "body": body,
            }
        ],
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    assert not marker.exists(), marker.read_text()


@pytest.mark.parametrize("bot_username", ['bot"name', r"bot\name"])
def test_refresh_treats_configured_identity_as_literal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bot_username: str
) -> None:
    monkeypatch.setenv("BOT_USERNAME", bot_username)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[
            {
                "id": 9001,
                "user": {"login": "test-author", "type": "User"},
                "body": "CI-green and mergeable — waiting only on a maintainer click.",
            }
        ],
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    log = marker.read_text()
    assert log.startswith("patch:9001\n"), log
    assert "comment:" not in log, log
    assert f"<!-- bob-pm-human-merge-required head={HEAD_B} -->" in log, log


@pytest.mark.parametrize(
    ("review_login", "submitted_at", "should_patch"),
    [
        ("ErikBjare", "2026-12-29T02:00:00Z", False),
        ("ErikBjare", "2026-12-29T01:00:00Z", False),
        ("ErikBjare", "2026-12-29T00:00:00Z", True),
        ("test-author", "2026-12-29T02:00:00Z", True),
    ],
)
def test_refresh_checks_submitted_reviews_on_later_pages(
    tmp_path: Path, review_login: str, submitted_at: str, should_patch: bool
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    reviews = [
        {
            "user": {"login": "review[bot]", "type": "Bot"},
            "submitted_at": "2026-12-29T02:00:00Z",
            "state": "COMMENTED",
        }
        for _ in range(100)
    ] + [
        {
            "user": {"login": review_login, "type": "User"},
            "submitted_at": submitted_at,
            "state": "COMMENTED",
            "body": "Please update the changelog.",
        }
    ]
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[
            {
                "id": 9001,
                "user": {"login": "test-author", "type": "User"},
                "created_at": "2026-12-29T01:00:00Z",
                "body": "CI-green and mergeable — waiting only on a maintainer click.",
            }
        ],
        reviews=reviews,
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    assert marker.exists() == should_patch
    if should_patch:
        assert marker.read_text().startswith("patch:9001\n")


def test_markdown_preview_does_not_consume_handoff_refresh_cooldown(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    comments = [
        {
            "id": 9001,
            "user": {"login": "test-author", "type": "User"},
            "body": (
                "CI-green and mergeable — waiting only on a maintainer click.\n\n"
                f"<!-- bob-pm-human-merge-required head={HEAD_A} -->"
            ),
        }
    ]
    preview = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
        fmt="markdown",
    )
    assert preview.returncode in (0, 1), preview.stderr
    assert not marker.exists()
    dispatch = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
        fmt="jsonl",
    )
    assert dispatch.returncode in (0, 1), dispatch.stderr
    log = marker.read_text()
    assert log.startswith("patch:9001\n"), log
    assert f"<!-- bob-pm-human-merge-required head={HEAD_B} -->" in log, log


@pytest.mark.parametrize("marker_only", [False, True])
@pytest.mark.parametrize(
    "human_activity",
    [
        "comment",
        "review",
        "same-second-review",
        "inline-reply",
        "edited-comment",
        "edited-inline",
    ],
)
def test_human_after_handoff_blocks_refresh_and_new_note(
    tmp_path: Path, marker_only: bool, human_activity: str
) -> None:
    """Both caller paths must preserve a human reply, not post a new handoff."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    note = _gate_note(HEAD_A)
    if marker_only:
        note["body"] = (
            f"Needs a human merge.\n\n<!-- bob-pm-human-merge-required head={HEAD_A} -->"
        )
    comments = [note]
    reviews = []
    inline_comments = []
    human = {
        "user": {"login": "ErikBjare", "type": "User"},
        "body": "Please update the changelog.",
    }
    if human_activity == "comment":
        # Put the reply on page two, beyond the note and intervening automation.
        comments += [
            {"id": i, "user": {"login": "ci[bot]", "type": "Bot"}, "body": "CI"}
            for i in range(100)
        ] + [human | {"id": 9002, "created_at": "2026-12-29T02:00:00Z"}]
    elif human_activity == "edited-comment":
        comments.insert(
            0,
            human
            | {
                "id": 8000,
                "created_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T02:00:00Z",
            },
        )
    elif human_activity == "edited-inline":
        inline_comments = [
            human
            | {
                "in_reply_to_id": 1,
                "created_at": "2026-12-29T00:00:00Z",
                "updated_at": "2026-12-29T02:00:00Z",
            }
        ]
    elif human_activity == "inline-reply":
        # The parent review predates the handoff; replying does not resubmit it.
        reviews = [
            {
                "user": {"login": "test-author", "type": "User"},
                "submitted_at": "2026-12-29T00:00:00Z",
                "state": "COMMENTED",
            }
        ]
        inline_comments = [
            {"id": i, "user": {"login": "ci[bot]", "type": "Bot"}} for i in range(100)
        ] + [human | {"in_reply_to_id": 1, "created_at": "2026-12-29T02:00:00Z"}]
    else:
        submitted_at = (
            note["created_at"]
            if human_activity == "same-second-review"
            else "2026-12-29T02:00:00Z"
        )
        reviews = [human | {"submitted_at": submitted_at, "state": "COMMENTED"}]

    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        reviews=reviews,
        inline_comments=inline_comments,
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    assert "merge_ready" not in result.stdout, result.stdout
    assert not marker.exists(), marker.read_text()
    assert not (state_dir / "testorg-testrepo-pr-42-merge-ready.state").exists()


@pytest.mark.parametrize("bold", [False, True])
def test_legacy_readiness_line_is_recomputed(tmp_path: Path, bold: bool) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    anchor = "waiting only on a maintainer click"
    if bold:
        anchor = f"**{anchor}**"
    note = _gate_note(HEAD_A)
    note["body"] = (
        f"CI-green and mergeable (Greptile 5/5) — {anchor}.\n\n"
        f"<!-- bob-pm-human-merge-required head={HEAD_A} -->"
    )
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[note],
        head_sha=HEAD_B,
        rollup=[APP_CHECK],
    )
    assert result.returncode in (0, 1), result.stderr
    body = marker.read_text()
    assert body.startswith("patch:9001\n"), body
    assert "CI-green" not in body, body
    assert "Greptile 5/5" not in body, body
    assert "no Actions run or commit status on this head" in body, body
    assert HEAD_B in body and HEAD_A not in body, body


@pytest.mark.parametrize(
    "actor", ["older-human", "self", "bot", "deleted", "api-error"]
)
def test_inline_history_controls(tmp_path: Path, actor: str) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    user = {
        "older-human": {"login": "ErikBjare", "type": "User"},
        "self": {"login": "test-author", "type": "User"},
        "bot": {"login": "ci[bot]", "type": "Bot"},
        "deleted": None,
        "api-error": None,
    }[actor]
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[_gate_note(HEAD_A)],
        head_sha=HEAD_B,
        inline_comments=[
            {
                "user": user,
                "created_at": (
                    "2026-12-29T00:00:00Z"
                    if actor == "older-human"
                    else "2026-12-29T02:00:00Z"
                ),
            }
        ],
        fail_inline=actor == "api-error",
    )
    assert result.returncode in (0, 1), result.stderr
    if actor == "api-error":
        assert not marker.exists(), marker.read_text()
        assert not list(state_dir.glob("*-merge-ready.state"))
    else:
        assert marker.read_text().startswith("patch:9001\n")


def test_large_review_history_does_not_exceed_jq_argument_limit(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[
            {
                "id": 9001,
                "user": {"login": "test-author", "type": "User"},
                "created_at": "2026-12-29T01:00:00Z",
                "body": "CI-green and mergeable — waiting only on a maintainer click.",
            }
        ],
        reviews=[
            {
                "user": {"login": "review[bot]", "type": "Bot"},
                "submitted_at": "2026-12-29T02:00:00Z",
                "state": "COMMENTED",
                "body": "x" * 2000,
            }
            for _ in range(101)
        ],
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    log = marker.read_text()
    assert log.startswith("patch:9001\n"), log
    assert f"<!-- bob-pm-human-merge-required head={HEAD_B} -->" in log, log


@pytest.mark.parametrize(
    "actor",
    [
        None,
        {"login": "ghost-mannequin", "type": "Mannequin"},
        {"login": "some-org", "type": "Organization"},
    ],
)
def test_refresh_ignores_non_user_actors_after_handoff(
    tmp_path: Path, actor: dict | None
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[
            {
                "id": 9001,
                "user": {"login": "test-author", "type": "User"},
                "created_at": "2026-12-29T01:00:00Z",
                "body": (
                    "CI-green and mergeable — waiting only on a maintainer click.\n\n"
                    f"<!-- bob-pm-human-merge-required head={HEAD_A} -->"
                ),
            },
            {
                "id": 9002,
                "user": actor,
                "created_at": "2026-12-29T02:00:00Z",
                "body": "automated or deleted-account note",
            },
        ],
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    log = marker.read_text()
    assert log.startswith("patch:9001\n"), log
    assert f"<!-- bob-pm-human-merge-required head={HEAD_B} -->" in log, log


def test_failed_refresh_does_not_arm_cooldown(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    comments = [
        {
            "id": 9001,
            "user": {"login": "test-author", "type": "User"},
            "created_at": "2026-12-29T01:00:00Z",
            "body": (
                "CI-green and mergeable — waiting only on a maintainer click.\n\n"
                f"<!-- bob-pm-human-merge-required head={HEAD_A} -->"
            ),
        }
    ]
    failed = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
        fail_patch=True,
    )
    assert failed.returncode in (0, 1), failed.stderr
    assert not marker.exists()

    # Next cycle retries immediately because cooldown was not armed on failure.
    retried = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=comments,
        head_sha=HEAD_B,
        fail_patch=False,
    )
    assert retried.returncode in (0, 1), retried.stderr
    log = marker.read_text()
    assert log.startswith("patch:9001\n"), log
    assert f"<!-- bob-pm-human-merge-required head={HEAD_B} -->" in log, log


def _gate_note(head: str) -> dict:
    """The gate's own note, as posted for a head that Greptile had scored."""
    return {
        "id": 9001,
        "user": {"login": "test-author", "type": "User"},
        "created_at": "2026-12-29T01:00:00Z",
        "body": (
            "CI-green and mergeable (Greptile 5/5) — **waiting only on a maintainer click**.\n\n"
            "This PR is ready to merge, but the bot has pull-only access to this repo and "
            "can't self-merge.\n\n"
            f"<!-- bob-pm-human-merge-required head={head} -->"
        ),
    }


def test_refreshed_note_does_not_carry_claims_about_the_old_head(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[_gate_note(HEAD_A)],
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    log = marker.read_text()
    assert log.startswith("patch:9001\n"), log
    assert "Greptile" not in log, log
    assert "waiting only on a maintainer click" in log, log
    assert log.count(f"bob-pm-human-merge-required head={HEAD_B}") == 1, log


def test_failed_permission_check_does_not_arm_cooldown(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    for can_merge in ("error", "false"):
        assert not marker.exists()
        result = _run_gate(
            tmp_path,
            state_dir,
            can_merge=can_merge,
            marker=marker,
            comments=[_gate_note(HEAD_A)],
            head_sha=HEAD_B,
        )
        assert result.returncode in (0, 1), result.stderr
        assert "merge_ready" not in result.stdout
    assert marker.read_text().startswith("patch:9001\n")


@pytest.mark.parametrize(
    "line",
    [
        "CI green, ready to merge @maintainer",
        "CI-green and mergeable — ready to merge when convenient.",
        "CI-green and mergeable — waiting only on a maintainer merge click.",
        "CI-green and mergeable — blocked by missing MergePullRequest permission.",
    ],
)
def test_one_line_note_is_replaced_for_the_new_head(tmp_path: Path, line: str) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    note = _gate_note(HEAD_A) | {"body": line}
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[note],
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    log = marker.read_text()
    assert log.startswith("patch:9001\nMergeable, with no Actions run"), log
    assert line not in log, log
    assert f"bob-pm-human-merge-required head={HEAD_B}" in log, log


def test_status_reply_that_reads_as_a_handoff_keeps_its_text(tmp_path: Path) -> None:
    """Only the gate's own note is replaced; a reply that says more is stamped."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    reply = (
        "CI green ✅ — addressed the review: switched X to Y, dropped Z. "
        "Ready to merge @ErikBjare"
    )
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[_gate_note(HEAD_A) | {"body": reply}],
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    log = marker.read_text()
    assert log.startswith(f"patch:9001\n{reply}"), log
    assert f"bob-pm-human-merge-required head={HEAD_B}" in log, log


def test_human_reply_to_a_current_note_still_arms_the_cooldown(tmp_path: Path) -> None:
    """A note for this head is finished; re-reading the PR every cycle is waste."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    reply = {
        "id": 9002,
        "user": {"login": "ErikBjare", "type": "User"},
        "created_at": "2026-12-29T02:00:00Z",
        "body": "Thanks, will merge tomorrow.",
    }
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[_gate_note(HEAD_B), reply],
        head_sha=HEAD_B,
        fail_inline=True,  # proves the inline comments are not read at all
    )
    assert result.returncode in (0, 1), result.stderr
    assert not marker.exists(), marker.read_text()
    [state] = state_dir.glob("*-merge-ready.state")
    assert state.read_text().startswith(f"{HEAD_B}:")


@pytest.mark.parametrize("fail_patch", [False, True])
def test_marker_only_note_is_edited_not_repeated(
    tmp_path: Path, fail_patch: bool
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    body = f"Needs a human merge.\n\n<!-- bob-pm-human-merge-required head={HEAD_A} -->"
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[_gate_note(HEAD_A) | {"body": body}],
        head_sha=HEAD_B,
        fail_patch=fail_patch,
    )
    assert result.returncode in (0, 1), result.stderr
    if fail_patch:  # the next cycle tries again
        assert not marker.exists()
        assert not list(state_dir.glob("*-merge-ready.state"))
        return
    log = marker.read_text()
    assert log.startswith("patch:9001\nNeeds a human merge."), log
    assert "comment:" not in log, log
    assert HEAD_A not in log, log


def test_note_already_at_this_head_is_not_repeated(tmp_path: Path) -> None:
    """The fake gh can't look up the PR's head, so the gate can't match the marker."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    marker = tmp_path / "comment_marker"
    body = f"Needs a human merge.\n\n<!-- bob-pm-human-merge-required head={HEAD_B} -->"
    result = _run_gate(
        tmp_path,
        state_dir,
        can_merge="false",
        marker=marker,
        comments=[_gate_note(HEAD_B) | {"body": body}],
        head_sha=HEAD_B,
    )
    assert result.returncode in (0, 1), result.stderr
    assert not marker.exists(), marker.read_text()
