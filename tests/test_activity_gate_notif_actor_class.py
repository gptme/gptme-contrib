"""Repeat author/comment PR notifications with bot/self-only activity must not emit.

The 2026-09-27 PM dispatch audit attributes 47% of equivalent dispatches (31.7
slot-hours, 2.33M output tokens) to the undifferentiated ``notification``
class. That class merges human asks (``mention``/``assign``/
``review_requested``) with ``author``/``comment`` bumps whose only new activity
is automation (Codecov/Greptile/Dependabot). This gate preserves the human
reasons and suppresses an ``author``/``comment`` PR notification only when the
most recent comment/review actor is a bot or self and no unseen human activity
exists. First-sight bot-only reports are consumed, while any earlier human
comment or review preserves dispatch. The 2026-10-07 audit found
83/214 self-actor echo completions despite the other self-trigger guards.

The emitted ``detail`` carries the actor class (``; actor_class=<class>``) so
the reason and actor survive into the grouped work file and the dispatch
ledger for a by-subtype seven-day readout.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "github" / "activity-gate.sh"

NOTIF_ID = "25314090843"
NOTIF_REPO = "ActivityWatch/aw-server-rust"
NOTIF_NUMBER = 660

FAKE_GH = r"""#!/usr/bin/env python3
from __future__ import annotations
import json, os, re, subprocess as sp, sys

argv = sys.argv[1:]
notif_updated = os.environ.get("TEST_NOTIF_UPDATED_AT", "2026-08-26T17:15:04Z")
notif_id = os.environ.get("TEST_NOTIF_ID", "25314090843")
notif_repo = os.environ.get("TEST_NOTIF_REPO", "ActivityWatch/aw-server-rust")
notif_number = int(os.environ.get("TEST_NOTIF_NUMBER", "660"))
notif_reason = os.environ.get("TEST_NOTIF_REASON", "author")
subject_type = os.environ.get("TEST_SUBJECT_TYPE", "PullRequest")
subject_state = os.environ.get("TEST_SUBJECT_STATE", "open")
head_sha = os.environ.get("TEST_HEAD_SHA", "a65ead926a4080f6a17de9af384a6a87774f5761")
comments = json.loads(os.environ.get("TEST_COMMENTS_JSON", "[]"))
reviews = json.loads(os.environ.get("TEST_REVIEWS_JSON", "[]"))
inline_comments = json.loads(os.environ.get("TEST_INLINE_COMMENTS_JSON", "[]"))
if os.environ.get("TEST_LARGE_BODY"):
    for comment in comments + inline_comments:
        comment["body"] = comment.get("body", "") + "x" * 200_000
latest_comment_url = os.environ.get("TEST_LATEST_COMMENT_URL", "")
latest_comment_login = os.environ.get("TEST_LATEST_COMMENT_LOGIN", "ErikBjare")


def apply_jq(data, jq_expr):
    if not jq_expr:
        return json.dumps(data)
    r = sp.run(["jq", "-r", jq_expr], input=json.dumps(data), capture_output=True, text=True)
    return r.stdout.strip()


def parse_endpoint_and_jq(args):
    endpoint, jq_expr = "", ""
    i = 1
    while i < len(args):
        if args[i] == "--jq" and i + 1 < len(args):
            jq_expr = args[i + 1]; i += 2; continue
        if args[i] in ("-f", "-F", "-H", "-q") and i + 1 < len(args):
            i += 2; continue
        if args[i] in ("--paginate", "--silent"):
            i += 1; continue
        if args[i].startswith("--"):
            i += 1; continue
        if args[i] != "api":
            endpoint = args[i]
        i += 1
    return endpoint, jq_expr


def pages(items):
    return [items[index:index + 100] for index in range(0, len(items), 100)] or [[]]


if not argv:
    sys.exit(2)

if argv[0] == "api":
    endpoint, jq_expr = parse_endpoint_and_jq(argv)
    if os.environ.get("TEST_FAIL_ENDPOINT") and os.environ["TEST_FAIL_ENDPOINT"] in endpoint:
        sys.exit(1)
    if endpoint and endpoint == os.environ.get("TEST_FAIL_EXACT_ENDPOINT"):
        sys.exit(1)
    if endpoint == "graphql" and "TEST_THREADS_RESOLVED" in os.environ:
        nodes = [{"isResolved": r} for r in json.loads(os.environ["TEST_THREADS_RESOLVED"])]
        threads = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}
        print(json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}}))
        sys.exit(0)
    if "notifications" in endpoint:
        notifs = [{
            "id": notif_id,
            "reason": notif_reason,
            "updated_at": notif_updated,
            "subject": {
                "title": "build(deps): bump aw-webui",
                "url": os.environ.get("TEST_SUBJECT_URL")
                or f"https://api.github.com/repos/{notif_repo}/pulls/{notif_number}",
                "type": subject_type,
                "latest_comment_url": latest_comment_url,
            },
            "repository": {"full_name": notif_repo},
        }]
        print(apply_jq(notifs, jq_expr))
        sys.exit(0)
    # Single-comment lookup for subject.latest_comment_url (last_commenter).
    if re.search(r"/(comments|reviews)/\d+$", endpoint):
        print(apply_jq({"user": {"login": latest_comment_login}}, jq_expr))
        sys.exit(0)
    if ("/issues/" in endpoint or "/commits/" in endpoint) and "/comments" in endpoint:
        if "--paginate" in argv:
            out = pages(comments)
        else:
            out = comments[:100]
        print(apply_jq(out, jq_expr) if jq_expr else json.dumps(out))
        sys.exit(0)
    if "/pulls/" in endpoint and "/reviews" in endpoint:
        if "--paginate" in argv:
            out = pages(reviews)
        else:
            out = reviews[:100]
        print(apply_jq(out, jq_expr) if jq_expr else json.dumps(out))
        sys.exit(0)
    if "/pulls/" in endpoint and "/comments" in endpoint:
        out = pages(inline_comments) if "--paginate" in argv else inline_comments[:100]
        print(apply_jq(out, jq_expr) if jq_expr else json.dumps(out))
        sys.exit(0)
    if endpoint.endswith(f"/issues/{notif_number}"):
        print(apply_jq({"state": subject_state}, jq_expr))
        sys.exit(0)
    if "/pulls/" in endpoint and endpoint.endswith(str(notif_number)):
        print(apply_jq({"head": {"sha": head_sha}, "user": {"login": "pr-author"}}, jq_expr))
        sys.exit(0)
    print("[]")
    sys.exit(0)

sys.exit(0)
"""


def _run_gate(
    tmp: Path,
    state_dir: Path,
    *,
    reason: str = "author",
    comments: list[dict] | None = None,
    reviews: list[dict] | None = None,
    inline_comments: list[dict] | None = None,
    author: str = "test-author",
    prior_timestamp: str | None = None,
    output_format: str = "jsonl",
    subject_type: str = "PullRequest",
    latest_comment_url: str = "",
) -> subprocess.CompletedProcess[str]:
    fake_gh = tmp / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["TEST_NOTIF_ID"] = NOTIF_ID
    env["TEST_NOTIF_REPO"] = NOTIF_REPO
    env["TEST_NOTIF_NUMBER"] = str(NOTIF_NUMBER)
    env["TEST_NOTIF_REASON"] = reason
    env["TEST_SUBJECT_TYPE"] = subject_type
    env["TEST_LATEST_COMMENT_URL"] = latest_comment_url
    env["TEST_COMMENTS_JSON"] = json.dumps(comments or [])
    env["TEST_REVIEWS_JSON"] = json.dumps(reviews or [])
    env["TEST_INLINE_COMMENTS_JSON"] = json.dumps(inline_comments or [])
    env.pop("BOT_USERNAME", None)
    env["PATH"] = f"{tmp}:{env['PATH']}"

    # Established state dir: seed a sibling so first-sight emits.
    (state_dir / "notif-99999999999.state").write_text("2026-08-01T00:00:00Z")

    # Optionally pre-seed a prior timestamp for the tested notification to
    # simulate a second-or-later run (prior is set, notification is revisited).
    if prior_timestamp is not None:
        (state_dir / f"notif-{NOTIF_ID}.state").write_text(prior_timestamp)

    return subprocess.run(
        [
            str(SCRIPT),
            "--author",
            author,
            "--org",
            "ActivityWatch",
            "--repo",
            NOTIF_REPO,
            "--state-dir",
            str(state_dir),
            "--format",
            output_format,
        ],
        capture_output=True,
        text=True,
        env=env,
    )


def _emitted_notifications(stdout: str) -> list[dict]:
    items = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "notification":
            items.append(obj)
    return items


def _bot_comment(
    created_at: str = "2026-08-26T16:30:00Z",
    *,
    updated_at: str | None = None,
) -> dict:
    comment = {
        "user": {"login": "codecov[bot]", "type": "Bot"},
        "body": "Coverage report",
        "created_at": created_at,
    }
    if updated_at is not None:
        comment["updated_at"] = updated_at
    return comment


def _human_comment(created_at: str = "2026-08-26T17:00:00Z") -> dict:
    return {
        "user": {"login": "ErikBjare", "type": "User"},
        "body": "@test-author Please update the changelog.",
        "created_at": created_at,
    }


def test_activity_after_notification_snapshot_is_deferred() -> None:
    """Actor classification must not consume activity from a later snapshot."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            comments=[
                _bot_comment(
                    created_at="2026-08-26T16:30:00Z",
                    updated_at="2026-08-26T17:15:04Z",
                ),
                _human_comment(created_at="2026-08-26T17:30:00Z"),
            ],
            prior_timestamp="2026-08-26T16:00:00Z",
        )
        assert result.returncode in (0, 1), result.stderr
        assert _emitted_notifications(result.stdout) == [], result.stdout
        state_file = state_dir / f"notif-{NOTIF_ID}.state"
        assert state_file.read_text().strip() == "2026-08-26T17:15:04Z"


def test_bot_only_author_notification_suppressed() -> None:
    """A Codecov-only bump re-seen after a prior dispatch is consumed, not dispatched.

    Suppression requires prior to be set: we must have already dispatched the
    notification once (at the prior timestamp), so any human ask that existed
    at that time was already handled.  A purely-bot bump since then is safe to
    drop.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        # prior = timestamp of the previous dispatch cycle (before the bot bump)
        result = _run_gate(
            tmp,
            state_dir,
            comments=[_bot_comment()],
            prior_timestamp="2026-08-26T16:00:00Z",
        )
        assert result.returncode in (0, 1), result.stderr
        assert _emitted_notifications(result.stdout) == [], result.stdout
        # Persisted so the bump is not retried until updated_at advances.
        state_file = state_dir / f"notif-{NOTIF_ID}.state"
        assert state_file.exists()
        assert state_file.read_text().strip() == "2026-08-26T17:15:04Z"


def test_bot_only_comment_notification_suppressed() -> None:
    """Same suppression (with prior set) applies to the `comment` reason on a PR."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            reason="comment",
            comments=[_bot_comment()],
            prior_timestamp="2026-08-26T16:00:00Z",
        )
        assert result.returncode in (0, 1), result.stderr
        assert _emitted_notifications(result.stdout) == [], result.stdout


def test_first_sight_with_human_comment_predating_bot_emits() -> None:
    """First-sight notification with a human comment before the bot must emit.

    A human commented at T1, then a bot commented at T2 > T1. The notification
    is first seen with updated_at=T2. Classification must inspect all activity,
    not just the newest actor, so consuming bot-only reports cannot hide the ask.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        # No prior_timestamp — this is the first time the gate sees this notification.
        # Human commented at T1, bot bumped at T2 (notification updated_at = T2).
        result = _run_gate(
            tmp,
            state_dir,
            comments=[
                _human_comment(created_at="2026-08-26T16:00:00Z"),
                _bot_comment(created_at="2026-08-26T16:30:00Z"),
            ],
        )
        assert result.returncode in (0, 1), result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout


def test_human_reply_after_bot_activity_emits_with_actor_class() -> None:
    """A later human comment reopens the thread and the actor class is carried."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(tmp, state_dir, comments=[_bot_comment(), _human_comment()])
        assert result.returncode in (0, 1), result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == "author; actor_class=human"


def test_human_review_after_bot_activity_emits() -> None:
    """A human review (not just a comment) is later human activity."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            comments=[_bot_comment()],
            reviews=[
                {
                    "user": {"login": "ErikBjare", "type": "User"},
                    "state": "CHANGES_REQUESTED",
                    "submitted_at": "2026-08-26T17:00:00Z",
                }
            ],
        )
        assert result.returncode in (0, 1), result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == "author; actor_class=human"


def test_author_notification_preserves_review_before_later_bot_edit() -> None:
    """Fresh human review outranks a later bot edit after the watermark."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            comments=[
                _bot_comment(
                    created_at="2026-08-26T15:00:00Z",
                    updated_at="2026-08-26T17:00:00Z",
                )
            ],
            reviews=[
                {
                    "user": {"login": "ErikBjare", "type": "User"},
                    "state": "CHANGES_REQUESTED",
                    "submitted_at": "2026-08-26T16:30:00Z",
                }
            ],
            prior_timestamp="2026-08-26T16:00:00Z",
        )
        assert result.returncode in (0, 1), result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == "author; actor_class=human"


def test_direct_mention_not_suppressed_by_bot_activity() -> None:
    """mention stays emit-eligible and keeps its reason token (routing contract)."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(tmp, state_dir, reason="mention", comments=[_bot_comment()])
        assert result.returncode in (0, 1), result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == "mention"


def test_first_sight_self_comment_emits_with_actor_class() -> None:
    """First sight still emits: activity before our first poll is not yet handled.

    The October 7 dispatch audit found 83/214 self-actor echo completions despite
    the maintainer-waiting/self-trigger guards. Repeat self bumps must be consumed,
    but that evidence does not justify swallowing a first-sight notification.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            comments=[
                {
                    "user": {"login": "test-author", "type": "User"},
                    "body": "Pushed a follow-up.",
                    "created_at": "2026-08-26T17:00:00Z",
                }
            ],
        )
        assert result.returncode in (0, 1), result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == "author; actor_class=self"
        assert emitted[0]["notification_state"] == {
            "id": NOTIF_ID,
            "updated_at": "2026-08-26T17:15:04Z",
        }


@pytest.mark.parametrize("output_format", ["jsonl", "markdown"])
@pytest.mark.parametrize(
    ("state", "threads", "fail_endpoint", "human", "emits"),
    [
        ("closed", "[]", "", False, False),
        ("closed", "[true, true]", "", False, False),
        # A finding left open on a merged PR is still work.
        ("closed", "[true, false]", "", False, True),
        ("open", "[]", "", False, True),
        # A person wrote before our comment: they may be owed a reply.
        ("closed", "[]", "", True, True),
        # Failed lookups must not swallow the notification.
        ("closed", "[]", "graphql", False, True),
        ("closed", "[]", f"repos/{NOTIF_REPO}/issues/{NOTIF_NUMBER}", False, True),
    ],
)
def test_first_sight_self_comment_on_closed_pr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    threads: str,
    fail_endpoint: str,
    human: bool,
    emits: bool,
    output_format: str,
) -> None:
    """Our own comment on a merged PR with nothing open starts no session.

    On 2026-12-26 and 12-27, 90 of the 92 sessions started this way did nothing.
    """
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setenv("TEST_SUBJECT_STATE", state)
    monkeypatch.setenv("TEST_THREADS_RESOLVED", threads)
    monkeypatch.setenv("TEST_FAIL_EXACT_ENDPOINT", fail_endpoint)
    own = {
        "user": {"login": "test-author", "type": "User"},
        "body": "Review: no findings.",
        "created_at": "2026-08-26T17:00:00Z",
    }
    earlier = [_human_comment("2026-08-26T16:00:00Z")] if human else []
    result = _run_gate(
        tmp_path,
        state_dir,
        reason="comment",
        comments=[*earlier, own],
        output_format=output_format,
    )
    assert result.returncode in (0, 1), result.stderr
    if output_format == "jsonl":
        actor = "human" if human else "self"
        assert [item["detail"] for item in _emitted_notifications(result.stdout)] == (
            [f"comment; actor_class={actor}"] if emits else []
        )
    else:
        assert ("notification" in result.stdout.lower()) == emits, result.stdout
    # Consumed either way, so the next poll does not look it up again.
    assert (state_dir / f"notif-{NOTIF_ID}.state").read_text() == "2026-08-26T17:15:04Z"


def test_actor_probe_failure_fails_open() -> None:
    """An empty/no-activity fixture is 'unknown' and must still emit."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(tmp, state_dir, comments=[], reviews=[])
        assert result.returncode in (0, 1), result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == "author; actor_class=unknown"


@pytest.mark.parametrize("reason", ["author", "comment"])
@pytest.mark.parametrize("activity_kind", ["comment", "review"])
def test_repeat_self_activity_is_consumed(reason: str, activity_kind: str) -> None:
    """Self echoes are not work; persist the bump so the next poll cannot retry it."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        activity = {"user": {"login": "test-author", "type": "User"}}
        comments = []
        reviews = []
        if activity_kind == "comment":
            comments = [
                dict(
                    activity,
                    body="Pushed a follow-up.",
                    created_at="2026-08-26T17:00:00Z",
                )
            ]
        else:
            reviews = [
                dict(activity, state="COMMENTED", submitted_at="2026-08-26T17:00:00Z")
            ]
        result = _run_gate(
            tmp,
            state_dir,
            reason=reason,
            comments=comments,
            reviews=reviews,
            prior_timestamp="2026-08-26T16:00:00Z",
        )
        assert result.returncode in (0, 1), result.stderr
        assert _emitted_notifications(result.stdout) == [], result.stdout
        assert (
            state_dir / f"notif-{NOTIF_ID}.state"
        ).read_text() == "2026-08-26T17:15:04Z"
        assert (
            state_dir / f"notif-{NOTIF_ID}.map"
        ).read_text() == f"{NOTIF_REPO}#{NOTIF_NUMBER}"


@pytest.mark.parametrize("reason", ["mention", "assign", "review_requested"])
def test_explicit_handoff_after_self_activity_emits(reason: str) -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            reason=reason,
            comments=[
                {
                    "user": {"login": "test-author", "type": "User"},
                    "body": "Pushed a follow-up.",
                    "created_at": "2026-08-26T17:00:00Z",
                }
            ],
            prior_timestamp="2026-08-26T16:00:00Z",
        )
        assert result.returncode in (0, 1), result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == reason


@pytest.mark.parametrize("reason", ["author", "comment"])
def test_fresh_human_activity_before_self_reply_still_emits(reason: str) -> None:
    """Do not hide an unseen human ask behind Bob's later acknowledgement."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            reason=reason,
            comments=[
                _human_comment(created_at="2026-08-26T16:30:00Z"),
                {
                    "user": {"login": "test-author", "type": "User"},
                    "body": "Acknowledged.",
                    "created_at": "2026-08-26T17:00:00Z",
                },
            ],
            prior_timestamp="2026-08-26T16:00:00Z",
        )
        assert result.returncode in (0, 1), result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == f"{reason}; actor_class=human"


@pytest.mark.parametrize("reason", ["author", "comment"])
@pytest.mark.parametrize(
    "actor,expected", [("test-author", 0), ("codecov[bot]", 0), ("ErikBjare", 1)]
)
def test_markdown_count_matches_actor_suppression(
    reason: str, actor: str, expected: int
) -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            reason=reason,
            output_format="markdown",
            comments=[
                {
                    "user": {
                        "login": actor,
                        "type": "Bot" if "[bot]" in actor else "User",
                    },
                    "body": "Follow-up.",
                    "created_at": "2026-08-26T17:00:00Z",
                }
            ],
            prior_timestamp="2026-08-26T16:00:00Z",
        )
        assert result.returncode == (0 if expected else 1), result.stderr
        assert ("notifications — 1 actionable" in result.stdout) == bool(
            expected
        ), result.stdout
        assert (
            state_dir / f"notif-{NOTIF_ID}.state"
        ).read_text() == "2026-08-26T17:15:04Z"


@pytest.mark.parametrize("reason", ["author", "comment"])
@pytest.mark.parametrize("output_format", ["jsonl", "markdown"])
def test_first_sight_codecov_only_is_consumed(reason: str, output_format: str) -> None:
    """A new PR's routine coverage report is not an LLM work item (#2598)."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            reason=reason,
            comments=[_bot_comment()],
            output_format=output_format,
        )
        assert result.returncode in (0, 1), result.stderr
        assert _emitted_notifications(result.stdout) == [], result.stdout
        assert "notifications — 1 actionable" not in result.stdout
        assert (
            state_dir / f"notif-{NOTIF_ID}.state"
        ).read_text() == "2026-08-26T17:15:04Z"
        assert (
            state_dir / f"notif-{NOTIF_ID}.map"
        ).read_text() == f"{NOTIF_REPO}#{NOTIF_NUMBER}"


@pytest.mark.parametrize("reason", ["author", "comment"])
@pytest.mark.parametrize("output_format", ["jsonl", "markdown"])
@pytest.mark.parametrize("activity_kind", ["comment", "review", "inline"])
def test_first_sight_human_before_coverage_report_is_preserved(
    reason: str, output_format: str, activity_kind: str
) -> None:
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        human = _human_comment(created_at="2026-08-26T16:00:00Z")
        result = _run_gate(
            tmp,
            state_dir,
            reason=reason,
            output_format=output_format,
            comments=([human] if activity_kind == "comment" else []) + [_bot_comment()],
            reviews=[
                {
                    "user": human["user"],
                    "state": "CHANGES_REQUESTED",
                    "submitted_at": human["created_at"],
                }
            ]
            if activity_kind == "review"
            else [],
            inline_comments=[human] if activity_kind == "inline" else [],
        )
        assert result.returncode == 0, result.stderr
        if output_format == "jsonl":
            emitted = _emitted_notifications(result.stdout)
            assert len(emitted) == 1, result.stdout
            assert emitted[0]["detail"] == f"{reason}; actor_class=human"
        else:
            assert "notifications — 1 actionable" in result.stdout


@pytest.mark.parametrize(
    "comment_path",
    [
        "comments/123456",
        "issues/comments/123456",
        "pulls/comments/123456",
        "pulls/660/reviews/123456",
    ],
)
def test_mention_detail_carries_last_commenter_login(comment_path):
    """A mention notification records who commented last, for mention routing.

    The notification reason alone carries no actor, so the asks projection
    fell back to the generic human budget.
    """
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            reason="mention",
            subject_type="Issue",
            latest_comment_url=(
                "https://api.github.com/repos/ActivityWatch/aw-server-rust"
                f"/{comment_path}"
            ),
        )
        assert result.returncode == 0, result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == "mention; last_commenter: ErikBjare"


def test_notification_detail_omits_last_commenter_without_url():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            reason="mention",
            subject_type="Issue",
            latest_comment_url="",
        )
        assert result.returncode == 0, result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == "mention"


@pytest.mark.parametrize(
    "latest_url",
    ["", "https://api.github.com/repos/ActivityWatch/aw-server-rust/pulls/660"],
)
@pytest.mark.parametrize("activity_kind", ["comment", "review", "inline"])
def test_mention_resolves_activity_when_comment_url_is_missing_or_pr(
    latest_url, activity_kind
):
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        activity = {
            "user": {"login": "ErikBjare"},
            "body": "@TEST-AUTHOR please review",
            "created_at": "2026-08-26T17:14:00Z",
        }
        result = _run_gate(
            tmp,
            state_dir,
            reason="mention",
            latest_comment_url=latest_url,
            comments=[activity] if activity_kind == "comment" else [],
            reviews=[
                {
                    "user": activity["user"],
                    "body": activity["body"],
                    "submitted_at": activity["created_at"],
                }
            ]
            if activity_kind == "review"
            else [],
            inline_comments=[activity] if activity_kind == "inline" else [],
        )
        assert result.returncode == 0, result.stderr
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == 1, result.stdout
        assert emitted[0]["detail"] == "mention; last_commenter: ErikBjare"


@pytest.mark.parametrize(
    ("updated_at", "expected"),
    [
        ("2026-08-26T17:15:00Z", "mention; last_commenter: ErikBjare"),
        ("2026-08-26T17:17:00Z", "mention"),
    ],
)
def test_mention_fallback_uses_notification_snapshot_and_prior_watermark(
    updated_at, expected
):
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            reason="mention",
            prior_timestamp="2026-08-26T17:13:00Z",
            comments=[
                {
                    "user": {"login": "old-commenter"},
                    "created_at": "2026-08-26T17:12:00Z",
                },
                {
                    "user": {"login": "TimeToBuildBob"},
                    "created_at": "2026-08-26T17:16:00Z",
                },
            ],
            inline_comments=[
                {
                    "user": {"login": "ErikBjare"},
                    "body": "@test-author please review",
                    "created_at": "2026-08-26T17:14:00Z",
                    "updated_at": updated_at,
                }
            ],
        )
        assert result.returncode == 0, result.stderr
        assert _emitted_notifications(result.stdout)[0]["detail"] == expected


def test_mention_fallback_does_not_attribute_old_activity():
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()
        result = _run_gate(
            tmp,
            state_dir,
            reason="mention",
            prior_timestamp="2026-08-26T17:13:00Z",
            inline_comments=[
                {"user": {"login": "ErikBjare"}, "created_at": "2026-08-26T17:12:00Z"}
            ],
        )
        assert result.returncode == 0, result.stderr
        assert _emitted_notifications(result.stdout)[0]["detail"] == "mention"


@pytest.mark.parametrize(
    "endpoint", ["/issues/660/comments", "/pulls/660/reviews", "/pulls/660/comments"]
)
def test_mention_activity_lookup_failure_keeps_notification(
    tmp_path, monkeypatch, endpoint
):
    monkeypatch.setenv("TEST_FAIL_ENDPOINT", endpoint)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    result = _run_gate(
        tmp_path, state_dir, reason="mention", inline_comments=[_human_comment()]
    )
    assert result.returncode == 0, result.stderr
    assert _emitted_notifications(result.stdout)[0]["detail"] == "mention"


def test_mention_fallback_finds_inline_actor_beyond_first_page(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    result = _run_gate(
        tmp_path,
        state_dir,
        reason="mention",
        inline_comments=[_bot_comment("2026-08-26T16:30:00Z")] * 100
        + [_human_comment()],
    )
    assert result.returncode == 0, result.stderr
    assert (
        _emitted_notifications(result.stdout)[0]["detail"]
        == "mention; last_commenter: ErikBjare"
    )


def test_mention_fallback_on_issue_skips_pull_request_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_FAIL_ENDPOINT", "/pulls/")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    result = _run_gate(
        tmp_path,
        state_dir,
        reason="mention",
        subject_type="Issue",
        comments=[_human_comment()],
    )
    assert result.returncode == 0, result.stderr
    assert (
        _emitted_notifications(result.stdout)[0]["detail"]
        == "mention; last_commenter: ErikBjare"
    )


@pytest.mark.parametrize("reason", ["mention", "author"])
def test_large_comment_bodies_do_not_exceed_shell_argument_limit(
    tmp_path, monkeypatch, reason
):
    monkeypatch.setenv("TEST_LARGE_BODY", "1")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    result = _run_gate(tmp_path, state_dir, reason=reason, comments=[_human_comment()])
    assert result.returncode == 0, result.stderr
    detail = (
        "mention; last_commenter: ErikBjare"
        if reason == "mention"
        else "author; actor_class=human"
    )
    assert _emitted_notifications(result.stdout)[0]["detail"] == detail
    assert "Argument list too long" not in result.stderr
    assert "maintainer-waiting check failed" not in result.stderr


@pytest.mark.parametrize(
    "later_actor",
    [
        {"login": "test-author", "type": "User"},
        {"login": "TEST-AUTHOR"},
        {"login": "codecov[bot]", "type": "Bot"},
        {"login": "greptile-apps"},
        {"login": "some-app", "type": "Bot"},
    ],
)
def test_mention_fallback_ignores_later_self_and_bot_activity(tmp_path, later_actor):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    result = _run_gate(
        tmp_path,
        state_dir,
        reason="mention",
        prior_timestamp="2026-08-26T16:59:00Z",
        inline_comments=[_human_comment()],
        comments=[
            {
                "user": later_actor,
                "body": "@test-author review",
                "created_at": "2026-08-26T17:10:00Z",
                "updated_at": "2026-08-26T17:14:00Z",
            }
        ],
    )
    assert result.returncode == 0, result.stderr
    assert (
        _emitted_notifications(result.stdout)[0]["detail"]
        == "mention; last_commenter: ErikBjare"
    )


def test_large_waiting_handoff_still_suppresses_author_notification(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TEST_LARGE_BODY", "1")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    result = _run_gate(
        tmp_path,
        state_dir,
        reason="author",
        comments=[
            {
                "user": {"login": "test-author", "type": "User"},
                "body": "Waiting only on a maintainer click. ",
                "created_at": "2026-08-26T17:00:00Z",
            }
        ],
    )
    assert result.returncode == 1, result.stderr  # No actionable notifications.
    assert _emitted_notifications(result.stdout) == [], result.stdout
    assert "Argument list too long" not in result.stderr
    assert "maintainer-waiting check failed" not in result.stderr


@pytest.mark.parametrize(
    "later_body", ["Unrelated follow-up", "@test-author-extra review"]
)
def test_mention_fallback_ignores_unrelated_human_activity(tmp_path, later_body):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    result = _run_gate(
        tmp_path,
        state_dir,
        reason="mention",
        prior_timestamp="2026-08-26T16:59:00Z",
        inline_comments=[_human_comment()],
        comments=[
            {
                "user": {"login": "another-human", "type": "User"},
                "body": later_body,
                "created_at": "2026-08-26T17:10:00Z",
            }
        ],
    )
    assert result.returncode == 0, result.stderr
    assert (
        _emitted_notifications(result.stdout)[0]["detail"]
        == "mention; last_commenter: ErikBjare"
    )


@pytest.mark.parametrize("activity_kind", ["comments", "inline_comments"])
@pytest.mark.parametrize("has_snapshot_mention", [False, True])
def test_mention_fallback_does_not_backdate_post_snapshot_body(
    tmp_path, activity_kind, has_snapshot_mention
):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    activity = [_human_comment()] if has_snapshot_mention else []
    activity.append(
        {
            "user": {"login": "another-human", "type": "User"},
            "body": "@test-author added after the notification snapshot",
            "created_at": "2026-08-26T17:14:00Z",
            "updated_at": "2026-08-26T17:17:00Z",
        }
    )
    result = _run_gate(
        tmp_path,
        state_dir,
        reason="mention",
        prior_timestamp="2026-08-26T16:59:00Z",
        comments=activity if activity_kind == "comments" else [],
        inline_comments=activity if activity_kind == "inline_comments" else [],
    )
    assert result.returncode == 0, result.stderr
    expected = (
        "mention; last_commenter: ErikBjare" if has_snapshot_mention else "mention"
    )
    assert _emitted_notifications(result.stdout)[0]["detail"] == expected


def test_mention_fallback_without_matching_mention_stays_unknown(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    comment = _human_comment()
    comment["body"] = "Unrelated comment, no mention"
    result = _run_gate(tmp_path, state_dir, reason="mention", comments=[comment])
    assert result.returncode == 0, result.stderr
    assert _emitted_notifications(result.stdout)[0]["detail"] == "mention"


COMMIT_SHA = "bbafce40284464f55a59e509bfc648232ca3a387"


@pytest.fixture
def commit_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "TEST_SUBJECT_URL",
        f"https://api.github.com/repos/{NOTIF_REPO}/commits/{COMMIT_SHA}",
    )


@pytest.mark.parametrize("output_format", ["jsonl", "markdown"])
@pytest.mark.parametrize(
    ("reason", "comments", "emits"),
    [
        ("author", ["github-actions[bot]"], False),
        ("comment", ["github-actions[bot]"], False),
        ("author", ["ErikBjare", "github-actions[bot]"], True),
        ("author", ["github-actions[bot]", "ErikBjare"], True),
        ("mention", ["github-actions[bot]"], True),
        ("author", [], True),
    ],
)
def test_bot_only_commit_comment_is_consumed(
    tmp_path: Path,
    commit_subject: None,
    output_format: str,
    reason: str,
    comments: list[str],
    emits: bool,
) -> None:
    """A CI bot's comment on a commit is consumed; a person's still dispatches."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    result = _run_gate(
        tmp_path,
        state_dir,
        reason=reason,
        subject_type="Commit",
        output_format=output_format,
        comments=[
            {
                "user": {"login": login, "type": "Bot" if "[bot]" in login else "User"},
                "body": "x",
                "created_at": f"2026-08-26T16:3{index}:00Z",
                "updated_at": f"2026-08-26T16:3{index}:00Z",
            }
            for index, login in enumerate(comments)
        ],
    )
    assert result.returncode == (0 if emits else 1), result.stderr
    if output_format == "jsonl":
        emitted = _emitted_notifications(result.stdout)
        assert len(emitted) == int(emits)
        assert all("subject_id" not in item for item in emitted)
    else:
        assert ("notifications — 1 actionable" in result.stdout) is emits
    # Consumed or emitted, the watermark is written, so it is not looked at again.
    assert (state_dir / f"notif-{NOTIF_ID}.state").read_text() == "2026-08-26T17:15:04Z"


def test_failed_commit_comment_lookup_still_emits(
    tmp_path: Path, commit_subject: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_FAIL_ENDPOINT", f"/commits/{COMMIT_SHA}/comments")
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    # A bot comment, so a lookup that worked would consume the notification.
    result = _run_gate(
        tmp_path, state_dir, subject_type="Commit", comments=[_bot_comment()]
    )
    assert result.returncode == 0, result.stderr
    assert len(_emitted_notifications(result.stdout)) == 1


@pytest.mark.parametrize("output_format", ["jsonl", "markdown"])
@pytest.mark.parametrize(
    ("logins", "prior", "emits"),
    [
        (["github-actions[bot]", "test-author"], "2026-08-26T16:00:00Z", False),
        (["ErikBjare", "test-author"], "2026-08-26T16:00:00Z", True),
        (["github-actions[bot]", "test-author"], None, True),
    ],
)
def test_own_reply_on_a_commit_is_consumed_once_seen(
    tmp_path: Path,
    commit_subject: None,
    output_format: str,
    logins: list[str],
    prior: str | None,
    emits: bool,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    result = _run_gate(
        tmp_path,
        state_dir,
        reason="comment",
        subject_type="Commit",
        output_format=output_format,
        prior_timestamp=prior,
        comments=[
            {
                "user": {"login": login, "type": "Bot" if "[bot]" in login else "User"},
                "body": "x",
                "created_at": f"2026-08-26T16:3{index}:00Z",
            }
            for index, login in enumerate(logins)
        ],
    )
    assert result.returncode == (0 if emits else 1), result.stderr


def test_crashed_scan_is_not_reported_as_no_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit 1 means "scanned, nothing found"; a crash must exit 2."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    broken_sort = tmp_path / "sort"  # _run_gate puts tmp_path first on PATH
    broken_sort.write_text("#!/bin/sh\nexit 1\n")
    broken_sort.chmod(0o755)
    callers_dir = tmp_path / "callers"
    callers_dir.mkdir()
    monkeypatch.setenv("PARALLEL_TMPDIR", str(callers_dir))
    result = _run_gate(tmp_path, state_dir)
    assert callers_dir.is_dir(), "the gate deleted a directory it did not make"
    assert result.returncode == 2, result.stderr
    assert "scan ended early (exit 1)" in result.stderr
