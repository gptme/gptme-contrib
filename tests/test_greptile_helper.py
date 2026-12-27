"""Black-box tests for scripts/github/greptile-helper.sh.

The fake gh stub returns raw GitHub API response arrays and applies --jq
via real jq, so the script's jq expressions (score regex, date filtering,
sort ordering) are exercised by every test.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, overload

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "github" / "greptile-helper.sh"


def host_env() -> dict[str, str]:
    """The host environment without the helper's own settings, which an agent's shell may export."""
    ours = ("GREPTILE_", "MAX_RE_TRIGGERS", "MAX_TOTAL_TRIGGERS")
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(ours) and not k.endswith("_GRACE_SECONDS")
    }


# Fake gh stub: returns raw API data, applies --jq via real jq binary.
FAKE_GH = r'''#!/usr/bin/env python3
"""Fake gh CLI that returns raw GitHub API responses and applies --jq via jq."""
from pathlib import Path
import json
import os
import subprocess as sp
import sys

fixture = json.loads(Path(os.environ["GH_FIXTURE"]).read_text())
argv = sys.argv[1:]

# Optional call log (one JSON argv per line) for budget/caching assertions.
if os.environ.get("GH_CALLS"):
    with open(os.environ["GH_CALLS"], "a") as fh:
        fh.write(json.dumps(argv) + "\n")

if argv[:2] == ["pr", "comment"]:
    Path(os.environ["GH_LOG"]).write_text(json.dumps(argv))
    raise SystemExit(0)

if not argv or argv[0] != "api":
    raise SystemExit(2)

# Parse flags
endpoint = ""
jq_expr = ""
fields: dict = {}
i = 1
while i < len(argv):
    arg = argv[i]
    if arg == "--jq":
        jq_expr = argv[i + 1]; i += 2; continue
    if arg in ("-f", "-F") and i + 1 < len(argv):
        kv = argv[i + 1]
        if "=" in kv:
            k, v = kv.split("=", 1)
            fields[k] = v
        i += 2; continue
    if arg in ("-q", "-H"):
        i += 2; continue
    if arg == "--paginate":
        i += 1; continue
    if arg.startswith("-"):
        i += 1; continue
    endpoint = arg; i += 1

github_author = os.environ.get("GITHUB_AUTHOR", "test-user")
pr_number = fixture["pr_number"]

# REST POST to comments endpoint (script uses gh api instead of gh pr comment)
if "body" in fields and endpoint.endswith(f"/issues/{pr_number}/comments"):
    if fixture.get("trigger_api_error"):
        raise SystemExit(1)  # Simulate API failure (e.g. rate-limit or network error)
    Path(os.environ["GH_LOG"]).write_text(json.dumps({"body": fields["body"]}))
    # Optional barrier AFTER the call is logged: hold the lock with no timestamp
    # until the concurrent-run test explicitly releases this POST.
    if os.environ.get("GH_POST_RELEASE"):
        import time
        while not Path(os.environ["GH_POST_RELEASE"]).exists():
            time.sleep(0.01)
    raise SystemExit(0)

# REST head read (greptile-helper's _current_head_sha): `.head.sha` on the PR
# object. rest_head_error simulates that one read failing; other PR reads (the
# initial-review state/created_at lookup) are unaffected.
if (
    fixture.get("rest_head_error")
    and endpoint.endswith(f"/pulls/{pr_number}")
    and ".head.sha" in jq_expr
):
    raise SystemExit(1)

# GraphQL: PR head SHA + commit dates (greptile-helper's _fetch_pr_commit_info).
# Derived from the same raw_pr / raw_commits fixtures the REST routes serve, so
# every existing test exercises the GraphQL path whenever raw_pr carries a head.
# graphql_head_sha overrides only the GraphQL headRefOid, so a test can make the
# GraphQL head lag the REST head independently (a successful but stale read).
if endpoint == "graphql":
    if fixture.get("graphql_error"):
        raise SystemExit(1)
    head = (fixture.get("raw_pr") or {}).get("head", {}).get("sha")
    head = fixture.get("graphql_head_sha", head)
    nodes = [
        {"commit": {"committedDate": c["commit"]["committer"]["date"]}}
        for c in fixture.get("raw_commits", [])
    ]
    print(json.dumps({"data": {"repository": {"pullRequest": {
        "headRefOid": head,
        "commits": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": nodes},
    }}}}))
    raise SystemExit(0)

# Route to fixture data
data = None
if endpoint == "user":
    print(github_author)
    raise SystemExit(0)
elif endpoint.endswith(f"/issues/{pr_number}/comments"):
    if fixture.get("comments_api_error"):
        raise SystemExit(1)
    data = fixture.get("raw_comments", [])
elif endpoint.endswith(f"/pulls/{pr_number}/commits"):
    data = fixture.get("raw_commits", [])
elif endpoint.split("?", 1)[0].endswith(f"/pulls/{pr_number}/reviews"):
    data = fixture.get("raw_reviews", [])
elif endpoint.endswith(f"/pulls/{pr_number}"):
    data = fixture.get(
        "raw_pr", {"state": "open", "created_at": "2020-01-01T00:00:00Z"}
    )
    if endpoint.endswith(f"/pulls/{pr_number}") and isinstance(data, dict):
        data = {"state": "open", **data}
elif endpoint.endswith("/reactions"):
    if fixture.get("reactions_error"):
        raise SystemExit(1)
    data = [{"user": {"login": "greptile-apps[bot]"}}] * fixture.get("bot_reaction_count", 0)
else:
    raise SystemExit(4)

raw = json.dumps(data)
if jq_expr:
    # Use jq -r to match gh --jq behavior (outputs raw strings, not quoted)
    r = sp.run(["jq", "-r", jq_expr], input=raw, capture_output=True, text=True)
    print(r.stdout.strip())
else:
    print(raw)
'''


def _iso_ago(*, minutes: int) -> str:
    ts = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _make_greptile_comment(
    score: int,
    reviewed_at: str,
    updated_at: str | None = None,
    reviewed_commit: str | None = None,
) -> dict:
    """Fake Greptile summary comment.

    reviewed_commit: when set, append the real summary's "Last reviewed commit"
    footer. That footer is the provenance self-merge-check.py gates on, so the
    helper must honour it too.
    """
    body = (
        f"<h3>Greptile Summary</h3>\nFindings.\n"
        f"<h3>Confidence Score: {score}/5</h3>\nDetails."
    )
    if reviewed_commit:
        body += (
            f'\n\n<sub>Reviews (1): Last reviewed commit: ["fix(ci): x"]'
            f"(https://github.com/o/r/commit/{reviewed_commit})</sub>"
        )
    return {
        "user": {"login": "greptile-apps[bot]"},
        "created_at": reviewed_at,
        "updated_at": updated_at or reviewed_at,
        "body": body,
    }


def _make_trigger_comment(
    author: str, created_at: str, head_sha: str | None = None
) -> dict:
    body = "@greptileai review"
    if head_sha:
        body += f"\n\n<!-- greptile-helper head-sha: {head_sha} -->"
    return {
        "id": 12345,
        "user": {"login": author},
        "created_at": created_at,
        "updated_at": created_at,
        "body": body,
    }


def _make_commit(date: str) -> dict:
    return {
        "sha": "abc123",
        "commit": {
            "author": {"date": date},
            "committer": {"date": date},
            "message": "test commit",
        },
    }


def _pr_hash(repo: str, pr_number: int) -> str:
    """Compute the per-PR hash used for lock and trigger-timestamp file names.

    Mirrors the shell: printf '%s#%s' "$REPO" "$PR_NUMBER" | md5sum | cut -c1-12
    """
    return hashlib.md5(
        f"{repo}#{pr_number}".encode(), usedforsecurity=False
    ).hexdigest()[:12]


@overload
def _run_helper(
    command: str,
    fixture: dict[str, object],
    *,
    capture_gh_log: Literal[False] = ...,
    capture_ts_file: Literal[False] = ...,
    pre_trigger_ts: str | None = ...,
    ts_file_unwritable: bool = ...,
    repo: str = ...,
    extra_env: dict[str, str] | None = ...,
) -> subprocess.CompletedProcess[str]: ...


@overload
def _run_helper(
    command: str,
    fixture: dict[str, object],
    *,
    capture_gh_log: Literal[True],
    capture_ts_file: Literal[False] = ...,
    pre_trigger_ts: str | None = ...,
    ts_file_unwritable: bool = ...,
    repo: str = ...,
    extra_env: dict[str, str] | None = ...,
) -> tuple[subprocess.CompletedProcess[str], str]: ...


@overload
def _run_helper(
    command: str,
    fixture: dict[str, object],
    *,
    capture_gh_log: Literal[False] = ...,
    capture_ts_file: Literal[True],
    pre_trigger_ts: str | None = ...,
    ts_file_unwritable: bool = ...,
    repo: str = ...,
    extra_env: dict[str, str] | None = ...,
) -> tuple[subprocess.CompletedProcess[str], str | None]: ...


def _run_helper(
    command: str,
    fixture: dict[str, object],
    *,
    capture_gh_log: bool = False,
    capture_ts_file: bool = False,
    pre_trigger_ts: str | None = None,
    ts_file_unwritable: bool = False,
    repo: str = "gptme/gptme",
    extra_env: dict[str, str] | None = None,
) -> (
    subprocess.CompletedProcess[str]
    | tuple[subprocess.CompletedProcess[str], str]
    | tuple[subprocess.CompletedProcess[str], str | None]
):
    """Run greptile-helper.sh with a fake gh stub.

    Args:
        command: check | trigger | status
        fixture: fake API data for the gh stub
        capture_gh_log: if True, returns (result, gh_log_content) tuple
        capture_ts_file: if True, returns (result, ts_content_or_None) tuple;
            ts_content is the content of _TRIGGER_TS_FILE if it was written, else None
        pre_trigger_ts: if set, pre-create the local trigger-timestamp file with
            this timestamp (simulates a prior successful trigger in the same TMPDIR)
        ts_file_unwritable: create a DIRECTORY at the trigger-timestamp path so the
            helper's write fails, without making TMPDIR itself unwritable (the
            gh stub and its log live there too)
        repo: repo string passed to the helper (default "gptme/gptme")
        extra_env: environment overrides for the helper subprocess
    """
    if capture_gh_log and capture_ts_file:
        raise ValueError("capture_gh_log and capture_ts_file are mutually exclusive")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        fixture_path = tmp_path / "fixture.json"
        fixture_path.write_text(json.dumps(fixture))

        fake_gh = tmp_path / "gh"
        fake_gh.write_text(FAKE_GH)
        fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

        # Pre-seed the trigger-timestamp file if the test needs it
        if pre_trigger_ts is not None:
            pr_number = int(str(fixture["pr_number"]))
            ts_file = tmp_path / f"greptile-trigger-ts-{_pr_hash(repo, pr_number)}.txt"
            ts_file.write_text(pre_trigger_ts)

        # Make only the TS path unwritable — a directory at that exact name.
        # Chmod-ing TMPDIR would also break the gh stub and its log, which live
        # in the same directory.
        if ts_file_unwritable:
            pr_number = int(str(fixture["pr_number"]))
            (tmp_path / f"greptile-trigger-ts-{_pr_hash(repo, pr_number)}.txt").mkdir()

        gh_log = tmp_path / "gh-log.json"
        env = host_env()
        env["GH_FIXTURE"] = str(fixture_path)
        env["GH_LOG"] = str(gh_log)
        env["GITHUB_AUTHOR"] = "test-user"
        env["PATH"] = f"{tmp}:{env['PATH']}"
        env["TMPDIR"] = tmp  # ensure helper writes state files to test's temp dir
        env.update(extra_env or {})

        result = subprocess.run(
            ["bash", str(SCRIPT), command, repo, str(fixture["pr_number"])],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

        # Collect optional outputs before the temp dir is cleaned up
        if capture_gh_log:
            log_content = gh_log.read_text() if gh_log.exists() else ""
            return result, log_content
        if capture_ts_file:
            pr_number = int(str(fixture["pr_number"]))
            ts_path = tmp_path / f"greptile-trigger-ts-{_pr_hash(repo, pr_number)}.txt"
            ts_content = ts_path.read_text().strip() if ts_path.exists() else None
            return result, ts_content
        return result


def test_check_blocks_recently_acknowledged_trigger():
    """Trigger < 20min with bot ack → in-progress."""
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            _make_trigger_comment("test-user", _iso_ago(minutes=16)),
        ],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 1,
    }
    result = _run_helper("check", fixture)
    assert result.returncode == 1, f"stderr: {result.stderr}"

    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "awaiting-initial-review"


def test_check_retries_acknowledged_trigger_after_timeout():
    """Stale-acked trigger (> ACK_GRACE_SECONDS=7200s=120min, bot ack, no review) → still awaiting-initial-review; check skips."""
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            _make_trigger_comment("test-user", _iso_ago(minutes=130)),
        ],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=200)},
        "bot_reaction_count": 1,
    }
    result = _run_helper("check", fixture)
    assert (
        result.returncode == 1
    ), f"Should skip (no review yet, never trigger initial). stderr: {result.stderr}"

    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "awaiting-initial-review"


def test_rereview_ignores_old_trigger_from_previous_review_cycle():
    """Score 4/5 + new commits since review → needs-re-review."""
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=60), updated_at=reviewed_at
            ),
            _make_trigger_comment("test-user", _iso_ago(minutes=45)),
        ],
        "raw_commits": [
            _make_commit(_iso_ago(minutes=10)),
        ],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 1,
    }
    result = _run_helper("check", fixture)
    assert result.returncode == 0, f"stderr: {result.stderr}"

    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "needs-re-review"


def test_spent_trigger_with_backdated_commit_does_not_suppress():
    """Regression for gptme/gptme#2987: Greptile updates its comment in-place
    (advancing reviewed_at), making our prior trigger 'spent'. The new commit has
    committer.date BEFORE the trigger timestamp (written locally then pushed), so the
    date comparison incorrectly reports 'no new commits since our last trigger'.
    The fix: only consider in-cycle triggers (after review_cutoff) when gating.

    Timeline:
      R1 = 60min ago   Greptile posts initial PR review on commit OLDSHA
      T1 = 40min ago   We trigger re-review (@greptileai review comment)
      R2 = 20min ago   Greptile updates its issue comment in-place (reviewed_at = R2)
                       → T1 is now 'spent' (T1 < R2, trigger_status = 'none')
                       → Greptile's PR review commit_id still points at OLDSHA
      D  = 45min ago   New commit pushed (HEAD = NEWSHA), committer.date = 45min ago
                       → committer.date (45min) < T1 (40min) in absolute time
                       → Old guard: head_date < last_trigger_date → SUPPRESS (bug!)
                       → New guard: no trigger after R2 → allow ✓
    """
    # Greptile created comment 60min ago, updated in-place 20min ago (reviewed_at = R2)
    reviewed_at = _iso_ago(minutes=20)
    fixture = {
        "pr_number": 2987,
        "raw_comments": [
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=60), updated_at=reviewed_at
            ),
            # T1 = 40min ago, "spent" because T1 (40min) < R2 (20min) in absolute time
            _make_trigger_comment("test-user", _iso_ago(minutes=40)),
        ],
        # SHA-based primary path: Greptile reviewed OLDSHA, PR head is NEWSHA
        "raw_reviews": [_make_greptile_review("OLDSHA", _iso_ago(minutes=60))],
        "raw_pr": {"head": {"sha": "NEWSHA"}, "created_at": _iso_ago(minutes=120)},
        "raw_commits": [
            # Commit pushed to PR after T1, but committer.date = 45min ago (before T1=40min)
            _make_commit(_iso_ago(minutes=45)),
        ],
        "bot_reaction_count": 0,
    }
    # Must NOT suppress: the "spent" pre-review trigger must not gate the new re-review
    result = _run_helper("check", fixture)
    assert result.returncode == 0, (
        f"Spent trigger with backdated commit must not suppress re-review. "
        f"stderr: {result.stderr}"
    )

    status = _run_helper("status", fixture)
    assert (
        status.stdout.strip() == "needs-re-review"
    ), f"Expected needs-re-review, got: {status.stdout.strip()}"

    # Trigger must also succeed: spent trigger + no in-cycle trigger → allow
    result, log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, (
        f"Spent trigger with backdated commit must allow re-trigger. "
        f"stdout: {result.stdout}, stderr: {result.stderr}"
    )
    assert (
        "@greptileai review" in log
    ), f"Trigger must post a review comment. log: {log}"


def _make_greptile_review(commit_id: str, submitted_at: str) -> dict:
    return {
        "user": {"login": "greptile-apps[bot]"},
        "commit_id": commit_id,
        "submitted_at": submitted_at,
        "state": "COMMENTED",
        "body": "Greptile review",
    }


def test_sha_mismatch_forces_re_review_even_when_date_says_no():
    """SHA-based primary: a fix commit after Greptile's review must re-trigger even
    when the date heuristic would skip it (regression for ErikBjare/bob#890).

    Greptile reviewed commit OLDSHA; PR head is now NEWSHA. raw_commits has only an
    OLD commit (date BEFORE the review), so the date fallback alone would say "no
    re-review" — but the SHA mismatch correctly forces it.
    """
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at, updated_at=reviewed_at),
        ],
        "raw_reviews": [_make_greptile_review("OLDSHA", reviewed_at)],
        "raw_pr": {"head": {"sha": "NEWSHA"}, "created_at": _iso_ago(minutes=120)},
        # Date heuristic would NOT fire: the only commit predates the review.
        "raw_commits": [_make_commit(_iso_ago(minutes=90))],
        "bot_reaction_count": 1,
    }
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "needs-re-review", f"stderr: {status.stderr}"


def test_sha_match_skips_re_review_even_when_date_says_yes():
    """SHA-based primary is loop-safe: when Greptile already reviewed the current
    head, do NOT re-trigger even if the date heuristic sees "new" commits."""
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(5, reviewed_at=reviewed_at, updated_at=reviewed_at),
        ],
        "raw_reviews": [_make_greptile_review("HEADSHA", reviewed_at)],
        "raw_pr": {"head": {"sha": "HEADSHA"}, "created_at": _iso_ago(minutes=120)},
        # A "new" commit (after the review) — date heuristic would say re-review,
        # but the SHA already matches head, so we must NOT re-trigger (loop-safe).
        "raw_commits": [_make_commit(_iso_ago(minutes=5))],
        "bot_reaction_count": 1,
    }
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "already-reviewed", f"stderr: {status.stderr}"


def test_inplace_comment_response_to_marker_trigger_suppresses_re_review():
    """Regression for gptme-contrib#1246 spam: Greptile responds to a re-review
    trigger by updating its issue comment in-place, never advancing the formal
    review's commit_id. The SHA mismatch alone would say "re-review needed"
    forever. Our trigger comment carries a head-SHA marker matching the current
    head, and Greptile's comment was updated after that trigger → Greptile has
    already processed this head → suppress."""
    fixture = {
        "pr_number": 1246,
        "raw_comments": [
            # Greptile comment created 90min ago, updated in-place 20min ago
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=90), updated_at=_iso_ago(minutes=20)
            ),
            # Our trigger 40min ago, posted for the current head
            _make_trigger_comment(
                "test-user", _iso_ago(minutes=40), head_sha="beef1234"
            ),
        ],
        # Formal review stuck on a stale commit (SHA mismatch with head)
        "raw_reviews": [_make_greptile_review("0abc1234", _iso_ago(minutes=90))],
        "raw_pr": {"head": {"sha": "beef1234"}, "created_at": _iso_ago(minutes=180)},
        "raw_commits": [_make_commit(_iso_ago(minutes=60))],
        "bot_reaction_count": 1,
    }
    result = _run_helper("check", fixture)
    assert result.returncode == 2, (
        f"In-place response for current head must suppress re-trigger. "
        f"stderr: {result.stderr}"
    )

    status = _run_helper("status", fixture)
    assert (
        status.stdout.strip() == "already-reviewed"
    ), f"Expected already-reviewed, got: {status.stdout.strip()}"

    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, f"Should NOT have posted a trigger, got: {gh_log}"


def test_marker_trigger_does_not_mask_new_backdated_head():
    """Greptile P1 on gptme-contrib#1247: a new HEAD whose committer.date is older
    than Greptile's comment edit must still get a re-review. The marker shows our
    trigger was for the PREVIOUS head; the current head differs → re-review needed,
    regardless of commit dates (written-locally-then-pushed commits look old)."""
    fixture = {
        "pr_number": 1247,
        "raw_comments": [
            # Greptile responded in-place 20min ago...
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=90), updated_at=_iso_ago(minutes=20)
            ),
            # ...to our trigger for the previous head
            _make_trigger_comment(
                "test-user", _iso_ago(minutes=40), head_sha="beef1234"
            ),
        ],
        "raw_reviews": [_make_greptile_review("0abc1234", _iso_ago(minutes=90))],
        # New head pushed after Greptile's comment edit, but with an OLD
        # committer.date (45min ago) — a date compare would wrongly suppress.
        "raw_pr": {"head": {"sha": "f00d5678"}, "created_at": _iso_ago(minutes=180)},
        "raw_commits": [_make_commit(_iso_ago(minutes=45))],
        "bot_reaction_count": 0,
    }
    status = _run_helper("status", fixture)
    assert (
        status.stdout.strip() == "needs-re-review"
    ), f"New head must not be masked by comment timestamp, got: {status.stdout.strip()}"


def test_marker_trigger_without_response_does_not_suppress():
    """Marker matches the current head but Greptile's comment was last updated
    BEFORE our trigger (no response yet) → not proof of processing → the
    SHA-mismatch path must still report re-review needed.

    The trigger is acked and older than ACK_GRACE_SECONDS (2h) → "stale-acked",
    which bypasses the no-new-commit guard — so the ONLY path that could
    suppress here is the marker check in _needs_re_review. If the marker logic
    falsely treated the pre-trigger comment update as a response, status would
    read already-reviewed. Otherwise the status command reports the stuck-acked
    state as "stale" (normalized from stale-acked) — still actionable."""
    fixture = {
        "pr_number": 1249,
        "raw_comments": [
            # Greptile comment last updated 3h ago — BEFORE our 2.5h-ago trigger
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=240), updated_at=_iso_ago(minutes=180)
            ),
            _make_trigger_comment(
                "test-user", _iso_ago(minutes=150), head_sha="beef1234"
            ),
        ],
        "raw_reviews": [_make_greptile_review("0abc1234", _iso_ago(minutes=240))],
        "raw_pr": {"head": {"sha": "beef1234"}, "created_at": _iso_ago(minutes=300)},
        "raw_commits": [_make_commit(_iso_ago(minutes=200))],
        # Acked, and trigger age (2.5h) > ACK_GRACE_SECONDS (2h) → stale-acked
        "bot_reaction_count": 1,
    }
    status = _run_helper("status", fixture)
    assert status.stdout.strip() in {
        "stale",
        "needs-re-review",
    }, f"Unanswered trigger must stay actionable, got: {status.stdout.strip()}"


def test_trigger_embeds_head_sha_marker():
    """A posted trigger comment must embed the current head SHA so future
    _needs_re_review calls can match in-place responses to this exact head."""
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 780,
        "raw_comments": [
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=60), updated_at=reviewed_at
            ),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"head": {"sha": "beef1234"}, "created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Re-triggered successfully" in result.stdout
    assert "@greptileai review" in gh_log
    assert (
        "greptile-helper head-sha: beef1234" in gh_log
    ), f"Trigger body must embed the head SHA marker. log: {gh_log}"


def test_no_pr_review_object_falls_back_to_date_heuristic():
    """When Greptile posted only an issue comment (no PR review with commit_id),
    fall back to the date heuristic — behaviour unchanged for that case."""
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at, updated_at=reviewed_at),
        ],
        "raw_reviews": [],  # no PR-review commit_id → fallback
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "raw_commits": [_make_commit(_iso_ago(minutes=5))],  # new commit → re-review
        "bot_reaction_count": 1,
    }
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "needs-re-review", f"stderr: {status.stderr}"


def test_summary_footer_stale_sha_forces_re_review_when_date_says_no():
    """Regression: gptme/gptme-cloud#892 (2026-09-02).

    Greptile posted no formal PR review — only an issue comment whose footer
    named the PREVIOUS commit. The new head was committed 32s BEFORE that
    comment landed, so the date heuristic counted zero new commits and the
    helper reported 'already-reviewed'. Meanwhile self-merge-check.py read the
    same footer and refused the merge as stale: the PR could neither be merged
    nor re-reviewed, while repo-wide CI stayed red.
    """
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 892,
        "raw_comments": [
            _make_greptile_comment(
                5,
                reviewed_at=reviewed_at,
                updated_at=reviewed_at,
                reviewed_commit="63f9d6b7f16420bfe5c188fb01b97d7fa0649fde",
            ),
        ],
        "raw_reviews": [],  # no formal review object → footer is the only provenance
        "raw_pr": {
            "head": {"sha": "dcf167eaafa3d6ecd4ddc8a7861edd231e294b53"},
            "created_at": _iso_ago(minutes=120),
        },
        # Head predates the review comment, so the date heuristic sees no new
        # commits — this is exactly what masked the stale review on #892.
        "raw_commits": [_make_commit(_iso_ago(minutes=31))],
        "bot_reaction_count": 1,
    }
    status = _run_helper("status", fixture, repo="gptme/gptme-cloud")
    assert status.stdout.strip() == "needs-re-review", f"stderr: {status.stderr}"


def test_summary_footer_matching_head_suppresses_re_review():
    """Loop-safety control: footer names the current head → no re-review, even
    though the date heuristic sees a commit newer than the review timestamp.

    Without this the fix above would re-trigger on every PR whose commit dates
    postdate the review, reintroducing the #1246 spam class.
    """
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 893,
        "raw_comments": [
            _make_greptile_comment(
                5,
                reviewed_at=reviewed_at,
                updated_at=reviewed_at,
                reviewed_commit="dcf167eaafa3d6ecd4ddc8a7861edd231e294b53",
            ),
        ],
        "raw_reviews": [],
        "raw_pr": {
            "head": {"sha": "dcf167eaafa3d6ecd4ddc8a7861edd231e294b53"},
            "created_at": _iso_ago(minutes=120),
        },
        "raw_commits": [_make_commit(_iso_ago(minutes=5))],  # date says "new"
        "bot_reaction_count": 1,
    }
    status = _run_helper("status", fixture, repo="gptme/gptme-cloud")
    assert status.stdout.strip() == "already-reviewed", f"stderr: {status.stderr}"


def test_thread_reply_review_on_head_does_not_mask_stale_summary_footer():
    """Regression: gptme/gptme#4494 (2026-10-25).

    Greptile scored OLDSHA 4/5 in the summary footer. A fix commit advanced
    HEAD. Greptile then posted empty-body PR reviews (thread withdrawals)
    whose commit_id is the new HEAD. Taking the last formal review's
    commit_id reported already-reviewed and refused to re-trigger.
    self-merge-check.py read the footer (OLDSHA) and called the review
    stale: the score could not iterate and the helper would not unstick it.
    """
    reviewed_at = _iso_ago(minutes=30)
    old = "e78b820945d39620907462b6b8d18d6cc950f64a"
    new = "8dc0cb69b15df0371c158f78fc5750fa901c7dda"
    fixture = {
        "pr_number": 4494,
        "raw_comments": [
            _make_greptile_comment(
                4,
                reviewed_at=reviewed_at,
                updated_at=reviewed_at,
                reviewed_commit=old,
            ),
        ],
        "raw_reviews": [
            _make_greptile_review(old, reviewed_at),
            # Thread-reply withdrawals stamp HEAD without a new summary.
            _make_greptile_review(new, _iso_ago(minutes=28)),
        ],
        "raw_pr": {"head": {"sha": new}, "created_at": _iso_ago(minutes=120)},
        "raw_commits": [_make_commit(_iso_ago(minutes=29))],
        "bot_reaction_count": 1,
    }
    status = _run_helper("status", fixture, repo="gptme/gptme")
    assert status.stdout.strip() == "needs-re-review", f"stderr: {status.stderr}"

    result = _run_helper("check", fixture, repo="gptme/gptme")
    assert result.returncode == 0, (
        f"Stale summary footer must allow re-trigger even when a later "
        f"thread-reply review stamps HEAD. stderr: {result.stderr}"
    )


def test_fresh_pr_awaits_initial_review():
    """Fresh PR (< 20 min, no review, no trigger) → awaiting-initial-review."""
    fixture = {
        "pr_number": 456,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=5)},
        "bot_reaction_count": 0,
    }
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "awaiting-initial-review"

    result = _run_helper("check", fixture)
    assert result.returncode == 1, f"Should skip fresh PR. stderr: {result.stderr}"


def test_old_pr_without_review_awaits_initial_review():
    """Old PR (> 20 min, no review, no trigger) → awaiting-initial-review (never trigger initial)."""
    fixture = {
        "pr_number": 789,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=60)},
        "bot_reaction_count": 0,
    }
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "awaiting-initial-review"

    result = _run_helper("check", fixture)
    assert (
        result.returncode == 1
    ), f"Should skip (never trigger initial review). stderr: {result.stderr}"


def test_score_5_is_already_reviewed():
    """Score 5/5 → already-reviewed."""
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(5, reviewed_at=_iso_ago(minutes=30)),
        ],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    result = _run_helper("check", fixture)
    assert result.returncode == 2, f"stderr: {result.stderr}"

    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "already-reviewed"


def test_score_5_with_new_commits_needs_rereview():
    """Score 5/5 is not terminal once new commits land after the review."""
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 124,
        "raw_comments": [
            _make_greptile_comment(
                5, reviewed_at=_iso_ago(minutes=60), updated_at=reviewed_at
            ),
        ],
        "raw_commits": [
            _make_commit(_iso_ago(minutes=10)),
        ],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    result = _run_helper("check", fixture)
    assert result.returncode == 0, f"stderr: {result.stderr}"

    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "needs-re-review"


def test_trigger_waits_for_auto_review_within_grace():
    """No review yet and inside the grace window → do not race Greptile's auto-review.

    This is the primary behaviour: manually triggering the first review races the
    bot and yields two reviews.
    """
    fixture = {
        "pr_number": 999,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=10)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Awaiting" in result.stdout
    assert (
        not gh_log
    ), "gh pr comment should NOT have been called inside the grace window"


def test_trigger_falls_back_to_initial_review_after_grace():
    """Auto-review never arrived → trigger once, rather than dead-ending forever.

    Regression test for 2026-08-06/07: Greptile stopped auto-reviewing
    gptme-contrib entirely (#1380-#1383) while still reviewing other repos in
    minutes. This branch previously returned unconditionally, so those PRs could
    never obtain the Greptile review the self-merge gate requires.
    """
    fixture = {
        "pr_number": 999,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"state": "open", "created_at": _iso_ago(minutes=60)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "triggering initial review" in result.stdout
    assert gh_log, "a trigger comment should have been posted after the grace window"


def test_trigger_fallback_skips_closed_pr():
    """Never post a fresh review request on a closed or merged PR."""
    fixture = {
        "pr_number": 998,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"state": "closed", "created_at": _iso_ago(minutes=60)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, "a closed PR must not receive an initial-review trigger"
    assert "not open" in result.stdout


def test_trigger_fallback_accepts_offset_creation_timestamp():
    """ISO offsets must work without relying on platform-specific date flags."""
    fixture = {
        "pr_number": 996,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"state": "open", "created_at": "2020-01-01T01:00:00+01:00"},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "triggering initial review" in result.stdout
    assert gh_log, "an old PR with an offset timestamp should receive the fallback"


def test_trigger_fallback_invalid_creation_timestamp_fails_safe():
    """Unparseable age must neither trigger early nor masquerade as fresh forever."""
    fixture = {
        "pr_number": 995,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"state": "open", "created_at": "not-a-timestamp"},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 3, f"stdout: {result.stdout}\nstderr: {result.stderr}"
    assert "Could not parse" in result.stdout
    assert not gh_log, f"fallback posted without a trustworthy PR age: {gh_log!r}"


def test_trigger_fallback_invalid_grace_uses_default():
    """A malformed grace override must not disable the anti-race window."""
    fixture = {
        "pr_number": 997,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"state": "open", "created_at": _iso_ago(minutes=10)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper(
        "trigger",
        fixture,
        capture_gh_log=True,
        extra_env={"GREPTILE_INITIAL_GRACE_MINS": "not-a-number"},
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, "malformed grace must fall back to 45 minutes, not trigger early"
    assert "using 45 minutes" in result.stderr
    assert "Awaiting" in result.stdout


def test_trigger_fallback_enforces_lifetime_cap():
    """The initial-review path keeps the helper's trigger ceiling explicit.

    bot_reaction_count=1 makes every one of the 8 triggers "answered" (acked),
    so they all consume a lifetime-cap slot despite no full review ever
    landing. Without an ack/response, unanswered triggers no longer count
    (see test_unanswered_triggers_excluded_from_lifetime_cap) — this test is
    specifically about the cap still firing when Greptile DID respond.
    """
    fixture = {
        "pr_number": 1385,
        "raw_comments": [
            _make_trigger_comment("test-user", _iso_ago(minutes=40)) for _ in range(8)
        ],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 1,
    }
    result, gh_log = _run_helper(
        "trigger",
        fixture,
        capture_gh_log=True,
        extra_env={"MAX_TOTAL_TRIGGERS": "8"},
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, f"fallback exceeded the lifetime cap: {gh_log!r}"
    assert "BACKOFF" in result.stdout, f"stdout: {result.stdout!r}"
    assert "cap 8" in result.stdout, f"stdout: {result.stdout!r}"


def test_trigger_fallback_does_not_repost_over_stale_trigger():
    """Initial-review fallback must fire ONCE, not once per grace window.

    Regression test: the fallback originally backed off only on "in-progress".
    A trigger comment older than TRIGGER_GRACE_SECONDS with no Greptile ack
    reports "stale", which fell through and posted another `@greptileai review`
    — re-posting on every subsequent invocation until MAX_TOTAL_TRIGGERS (8).

    Any status other than "none" means our one trigger already exists, so the
    fallback must back off and leave escalation to a human.
    """
    fixture = {
        "pr_number": 1385,
        # Our trigger from 40min ago, never acked by Greptile → "stale".
        # No greptile-authored comment at all → still no review.
        "raw_comments": [_make_trigger_comment("test-user", _iso_ago(minutes=40))],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 0,  # never acked → "stale", not "stale-acked"
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, (
        f"fallback must not re-post over an existing (stale) trigger comment. "
        f"Got log: {gh_log!r}"
    )
    assert "already attempted" in result.stdout, f"stdout: {result.stdout!r}"


def test_trigger_fallback_does_not_repost_another_authors_trigger():
    """Initial-review deduplication is per PR, not per helper account."""
    fixture = {
        "pr_number": 1385,
        "raw_comments": [_make_trigger_comment("maintainer", _iso_ago(minutes=40))],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, f"fallback duplicated another author's trigger: {gh_log!r}"
    assert "already attempted" in result.stdout, f"stdout: {result.stdout!r}"


def test_trigger_fallback_counts_trigger_with_trailing_newline():
    """A multiline helper trigger must suppress the initial fallback."""
    trigger = _make_trigger_comment(
        "maintainer", _iso_ago(minutes=40), head_sha="abc123"
    )
    fixture = {
        "pr_number": 1385,
        "raw_comments": [trigger],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, f"fallback duplicated a multiline trigger: {gh_log!r}"
    assert "already attempted" in result.stdout, f"stdout: {result.stdout!r}"


def test_other_authors_triggers_do_not_consume_helper_lifetime_cap():
    """Manual maintainer triggers must not force the helper into global backoff."""
    reviewed_at = _iso_ago(minutes=60)
    fixture = {
        "pr_number": 1385,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at),
            *[
                _make_trigger_comment("maintainer", _iso_ago(minutes=50 - index))
                for index in range(8)
            ],
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 0,
    }
    status = _run_helper(
        "status",
        fixture,
        extra_env={"MAX_TOTAL_TRIGGERS": "8"},
    )
    assert status.returncode == 0, f"stderr: {status.stderr}"
    assert status.stdout.strip() == "needs-re-review"


def test_unanswered_triggers_excluded_from_lifetime_cap():
    """8 of OUR triggers that Greptile never acked/answered must not hit the cap.

    Regression for gptme/gptme#3620: 3 re-triggers landed in a Greptile dark
    window (2026-08-10..08-28) and got no response, permanently contributing
    to the lifetime cap under the old count-everything logic. All 8 triggers
    here are old (well past UNANSWERED_GRACE_SECONDS), unacked
    (bot_reaction_count=0), and no Greptile activity followed any of them —
    so none count, and the PR must NOT report "backoff".
    """
    reviewed_at = _iso_ago(minutes=200)
    fixture = {
        "pr_number": 3620,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at),
            *[
                _make_trigger_comment("test-user", _iso_ago(minutes=minutes))
                for minutes in (150, 140, 130, 120, 110, 100, 90, 80)
            ],
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=300)},
        "bot_reaction_count": 0,
    }
    status = _run_helper(
        "status",
        fixture,
        extra_env={"MAX_TOTAL_TRIGGERS": "8", "MAX_RE_TRIGGERS": "20"},
    )
    assert status.returncode == 0, f"stderr: {status.stderr}"
    assert (
        status.stdout.strip() != "backoff"
    ), "unanswered (dark-window) triggers must not count toward the lifetime cap"
    assert status.stdout.strip() == "needs-re-review"


def _write_availability_file(
    tmp_path: Path, repo: str, status: str, since: str
) -> Path:
    path = tmp_path / "greptile-availability.json"
    path.write_text(json.dumps({"repos": {repo: {"status": status, "since": since}}}))
    return path


def test_post_recovery_bonus_allows_trigger_past_cap(tmp_path: Path):
    """--post-recovery allows exactly one trigger past the lifetime cap.

    8 triggers, all acked (bot_reaction_count=1) so all count and the PR sits
    at the cap. GREPTILE_AVAILABILITY_FILE records the repo recovering AFTER
    the last of those triggers, and GREPTILE_POST_RECOVERY=1 — the bonus
    should fire once, embedding a "post-recovery" marker in the comment body.
    """
    reviewed_at = _iso_ago(minutes=300)
    last_trigger_at = _iso_ago(minutes=130)
    avail_file = _write_availability_file(
        tmp_path, "gptme/gptme", "responding", since=_iso_ago(minutes=60)
    )
    fixture = {
        "pr_number": 3620,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at),
            *[
                _make_trigger_comment("test-user", _iso_ago(minutes=minutes))
                for minutes in (200, 190, 180, 170, 160, 150, 140)
            ],
            _make_trigger_comment("test-user", last_trigger_at),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=400)},
        "bot_reaction_count": 1,
    }
    result, gh_log = _run_helper(
        "trigger",
        fixture,
        capture_gh_log=True,
        extra_env={
            "MAX_TOTAL_TRIGGERS": "8",
            "MAX_RE_TRIGGERS": "20",
            "GREPTILE_POST_RECOVERY": "1",
            "GREPTILE_AVAILABILITY_FILE": str(avail_file),
        },
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Post-recovery bonus" in result.stdout, f"stdout: {result.stdout!r}"
    assert gh_log, "post-recovery bonus should have posted a trigger comment"
    body = json.loads(gh_log)["body"]
    assert "greptile-helper post-recovery" in body


def test_post_recovery_bonus_used_only_once(tmp_path: Path):
    """The post-recovery bonus is spent once per PR, even across a later recovery.

    A post-recovery trigger was already posted (marker present) for an
    earlier dark->responding flip. A SECOND, more recent recovery must not
    grant a second bonus — "exactly one trigger per PR", not one per
    recovery event.
    """
    reviewed_at = _iso_ago(minutes=300)
    bonus_trigger = _make_trigger_comment(
        "test-user", _iso_ago(minutes=40), head_sha="abcdef1234567890"
    )
    bonus_trigger["body"] += "\n<!-- greptile-helper post-recovery -->"
    avail_file = _write_availability_file(
        tmp_path, "gptme/gptme", "responding", since=_iso_ago(minutes=30)
    )
    fixture = {
        "pr_number": 3620,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at),
            *[
                _make_trigger_comment("test-user", _iso_ago(minutes=minutes))
                for minutes in (200, 190, 180, 170, 160, 150, 140, 130)
            ],
            bonus_trigger,
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=400)},
        "bot_reaction_count": 1,
    }
    result, gh_log = _run_helper(
        "trigger",
        fixture,
        capture_gh_log=True,
        extra_env={
            "MAX_TOTAL_TRIGGERS": "8",
            "MAX_RE_TRIGGERS": "20",
            "GREPTILE_POST_RECOVERY": "1",
            "GREPTILE_AVAILABILITY_FILE": str(avail_file),
        },
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, f"bonus already spent — must not trigger again: {gh_log!r}"
    assert "BACKOFF" in result.stdout, f"stdout: {result.stdout!r}"


def test_trigger_fallback_stale_acked_does_not_repost():
    """Same as above for "stale-acked" (Greptile acked but never reviewed).

    The re-review path deliberately re-triggers on "stale-acked" to unstick
    gptme#1651-style hangs. The initial-review fallback must NOT: our single
    trigger is already posted and acked, so another comment adds only spam.
    """
    fixture = {
        "pr_number": 1386,
        # Trigger 3h ago — older than ACK_GRACE_SECONDS (7200s) — and acked.
        "raw_comments": [_make_trigger_comment("test-user", _iso_ago(minutes=180))],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=300)},
        "bot_reaction_count": 1,  # acked but never reviewed → "stale-acked"
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, (
        f"fallback must not re-post over an acked-but-unreviewed trigger. "
        f"Got log: {gh_log!r}"
    )
    assert "already attempted" in result.stdout, f"stdout: {result.stdout!r}"


def test_trigger_fallback_ignores_unrelated_greptileai_mention():
    """An unrelated comment mentioning greptileai must not suppress the fallback.

    Regression test: the fallback backed off on any `_our_trigger_status` other
    than "none", but that function's selector matches ANY comment of ours whose
    body contains "greptileai" (case-insensitive) — not specifically
    `@greptileai review`. On this path review_cutoff is empty, so neither the
    spent-trigger normalisation nor the max-retries guard can age the match out.

    We post comments of exactly this shape routinely when addressing review
    feedback ("Thanks for the catch @greptileai! Fixed in ..."), so a single one
    reported "stale" forever and permanently suppressed the initial-review
    fallback on exactly the PRs it exists to rescue.

    The back-off must key on real `@greptileai review` trigger comments instead.
    """
    fixture = {
        "pr_number": 1389,
        "raw_comments": [
            {
                "id": 4242,
                "user": {"login": "test-user"},
                "created_at": _iso_ago(minutes=50),
                "updated_at": _iso_ago(minutes=50),
                # Contains the exact trigger substring, but is prose rather than a
                # trigger command. Substring matching must not count this.
                "body": "I saw @greptileai review this; thanks for the catch.",
            }
        ],
        "raw_commits": [],
        "raw_pr": {"state": "open", "created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert gh_log, (
        "an unrelated comment merely mentioning greptileai must not suppress the "
        f"initial-review fallback. stdout: {result.stdout!r}"
    )
    assert "triggering initial review" in result.stdout, f"stdout: {result.stdout!r}"


def test_unreviewed_status_remains_awaiting_while_fallback_is_in_flight():
    """Unreviewed PRs keep the documented public status during deduplication."""
    fixture = {
        "pr_number": 1387,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 0,
    }
    status = _run_helper(
        "status",
        fixture,
        pre_trigger_ts=_iso_ago(minutes=5),
        repo="gptme/gptme-contrib",
    )
    assert status.returncode == 0, f"stderr: {status.stderr}"
    assert status.stdout.strip() == "awaiting-initial-review"


def test_trigger_fallback_local_timestamp_blocks_with_no_prior_review():
    """TS-file fast-path must apply when review_cutoff is empty (no prior review).

    Regression test for the propagation-delay hole the initial-review fallback
    opened: the fast-path only marked the local timestamp "in cycle" when a
    review cutoff existed, on the (now-false) invariant that only re-reviews
    write the file. The fallback writes it too, so with no prior review the
    guard was skipped entirely and the function fell through to the comments
    API — which lags by minutes. Two sequential runs both saw "none" and both
    posted.

    Simulates INCIDENT #5 on an unreviewed PR: we triggered 5 minutes ago, the
    comment is not visible in the API yet, a second run must still back off.
    """
    fixture = {
        "pr_number": 1387,
        "raw_comments": [],  # propagation delay: our trigger is not visible yet
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},  # well past the grace window
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper(
        "trigger",
        fixture,
        capture_gh_log=True,
        pre_trigger_ts=_iso_ago(minutes=5),
        repo="gptme/gptme-contrib",
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, (
        f"local TS < 15min must block the initial-review fallback even though the "
        f"API shows no trigger comment. Got log: {gh_log!r}"
    )


def test_trigger_fallback_stale_local_timestamp_still_allows_first_trigger():
    """A TS file older than the grace window must not permanently block the fallback.

    Guards the fix for the empty-cutoff fast-path against over-correcting into a
    permanent block: with no visible trigger comment and a 60-minute-old local
    timestamp, the fast-path expires and the API (authoritative) says "none".
    """
    fixture = {
        "pr_number": 1388,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper(
        "trigger",
        fixture,
        capture_gh_log=True,
        pre_trigger_ts=_iso_ago(minutes=60),
        repo="gptme/gptme-contrib",
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert (
        gh_log
    ), "stale local TS + no trigger comment in API should still trigger once"


def test_trigger_skips_fresh_pr():
    """Trigger on fresh PR (< 20 min) → skips, waits for auto-review."""
    fixture = {
        "pr_number": 888,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=5)},
        "bot_reaction_count": 0,
    }
    result = _run_helper("trigger", fixture)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Awaiting" in result.stdout


def test_trigger_re_reviews_on_low_score_with_new_commits():
    """Trigger on PR with score 4/5 + new commits → posts re-review comment."""
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 777,
        "raw_comments": [
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=60), updated_at=reviewed_at
            ),
            # Old trigger from previous cycle (before review)
            _make_trigger_comment("test-user", _iso_ago(minutes=45)),
        ],
        "raw_commits": [
            _make_commit(_iso_ago(minutes=10)),  # New commit after review
        ],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 1,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Re-triggered successfully" in result.stdout
    assert (
        gh_log
    ), "comment was never posted (neither gh pr comment nor gh api REST call)"
    assert "@greptileai review" in gh_log


def test_trigger_re_reviews_after_score_5_when_new_commits_land():
    """A 5/5 review still needs a fresh pass if the PR head changed afterward."""
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 778,
        "raw_comments": [
            _make_greptile_comment(
                5, reviewed_at=_iso_ago(minutes=60), updated_at=reviewed_at
            ),
        ],
        "raw_commits": [
            _make_commit(_iso_ago(minutes=10)),
        ],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Re-triggered successfully" in result.stdout
    assert gh_log, "comment was never posted"
    assert "@greptileai review" in gh_log


def test_trigger_re_review_skips_merged_pr():
    """A re-review trigger must not post on a PR that already merged or closed.

    Regression for gptme/gptme#5121 (2026-11-25): Erik merged the PR at
    00:14:55Z and a caller still posted `@greptileai review` at 00:17:43Z. Only
    the initial-review branch checked the PR state; the re-review branch
    posted whenever new commits post-dated the last review.
    """
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 779,
        "raw_comments": [
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=60), updated_at=reviewed_at
            ),
        ],
        "raw_commits": [
            _make_commit(_iso_ago(minutes=10)),
        ],
        "raw_pr": {"state": "closed", "created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, "a merged/closed PR must not receive a re-review trigger"
    assert "not open" in result.stdout


def test_max_retries_guard_blocks_after_repeated_triggers():
    """3 triggers since last review (Greptile acked but never reviewed) → blocked.

    Regression test for gptme#1651 (2026-03-18): 7 @greptileai review comments
    posted in one day because the 20-min ACK_GRACE_SECONDS expiry kept marking
    prior triggers as 'stale' even though Greptile had acked each one.
    """
    reviewed_at = _iso_ago(minutes=120)
    fixture = {
        "pr_number": 1651,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at),
            # Three re-review triggers posted after the review, none responded to
            _make_trigger_comment("test-user", _iso_ago(minutes=90)),
            _make_trigger_comment("test-user", _iso_ago(minutes=60)),
            _make_trigger_comment("test-user", _iso_ago(minutes=30)),
        ],
        "raw_commits": [
            _make_commit(_iso_ago(minutes=10)),  # New commits since review
        ],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 1,  # Greptile acks each trigger but never posts a review
    }
    # check: should block (max retries reached)
    result = _run_helper("check", fixture)
    assert (
        result.returncode == 1
    ), f"Should block after max retries. stderr: {result.stderr}"

    # status: should report in-progress (trigger loop blocked)
    status = _run_helper("status", fixture)
    assert (
        status.stdout.strip() == "in-progress"
    ), f"Expected in-progress, got: {status.stdout.strip()}"

    # trigger: should NOT post a new comment
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert not gh_log, f"Should NOT have posted trigger comment, got: {gh_log}"


def test_max_retries_guard_allows_below_threshold():
    """2 triggers since last review (< MAX_RE_TRIGGERS=3) → NOT blocked, should re-trigger.

    Lower-bound boundary check: the guard only fires at >= threshold, not below.
    """
    reviewed_at = _iso_ago(minutes=120)
    fixture = {
        "pr_number": 1651,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at),
            # Two re-review triggers posted after the review (below the threshold of 3)
            _make_trigger_comment("test-user", _iso_ago(minutes=60)),
            _make_trigger_comment("test-user", _iso_ago(minutes=30)),
        ],
        "raw_commits": [
            _make_commit(_iso_ago(minutes=10)),  # New commits since review
        ],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 0,  # Last trigger not yet acked — age guard doesn't apply
    }
    # status: should NOT be in-progress (guard not fired yet)
    status = _run_helper("status", fixture)
    assert (
        status.stdout.strip() != "in-progress"
    ), f"Should NOT block at count=2 (< MAX_RE_TRIGGERS=3), got: {status.stdout.strip()}"


# --- Tests for local trigger-timestamp file (API propagation delay guard) ---


def test_trigger_writes_local_timestamp_on_success():
    """Successful trigger → writes _TRIGGER_TS_FILE to TMPDIR.

    This is the core of the API-propagation-delay guard: if a sequential
    caller checks within TRIGGER_GRACE_SECONDS, it must see "in-progress"
    even before the GitHub API surfaces the comment.
    """
    reviewed_at = _iso_ago(minutes=60)
    fixture = {
        "pr_number": 555,
        "raw_comments": [
            _make_greptile_comment(3, reviewed_at=reviewed_at),
            # trigger > ACK_GRACE_SECONDS (7200s = 120min) old + acked = stale-acked
            # → stale-acked bypasses no-new-commit guard, so trigger fires
            _make_trigger_comment("test-user", _iso_ago(minutes=130)),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=200)},
        "bot_reaction_count": 1,
    }
    result, ts_content = _run_helper("trigger", fixture, capture_ts_file=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Re-triggered successfully" in result.stdout

    assert ts_content is not None, "_TRIGGER_TS_FILE should have been written"
    # Timestamp should be a recent ISO 8601 UTC string
    age = (
        datetime.now(timezone.utc)
        - datetime.fromisoformat(ts_content.replace("Z", "+00:00"))
    ).total_seconds()
    assert 0 <= age < 30, f"Timestamp should be very recent, got age={age}s"


def test_failed_trigger_does_not_write_timestamp():
    """Failed gh api call → TS file must NOT be written.

    Only a *successful* trigger should write the propagation-delay guard file.
    A transient API failure must leave the TS untouched so the next caller
    can attempt a fresh trigger rather than being blocked by a phantom timestamp.
    """
    reviewed_at = _iso_ago(minutes=60)
    fixture = {
        "pr_number": 561,
        "raw_comments": [
            _make_greptile_comment(3, reviewed_at=reviewed_at),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
        "trigger_api_error": True,  # gh api POST returns non-zero
    }
    result, ts_content = _run_helper(
        "trigger", fixture, capture_ts_file=True, repo="gptme/gptme-contrib"
    )
    # Confirm the failure branch was actually reached (script prints this on non-zero gh exit)
    assert "Trigger failed" in result.stdout, (
        f"Expected 'Trigger failed' in stdout to confirm failure branch was reached,"
        f" got: {result.stdout!r}"
    )
    assert (
        ts_content is None
    ), f"TS file must NOT be written after a failed API call, got: {ts_content!r}"


def test_local_timestamp_blocks_sequential_retrigger():
    """Pre-seeded local timestamp < 15min old → in-progress even with no API trigger comment.

    Simulates the INCIDENT #5 scenario: fb40 session triggers at 00:15Z, post-session
    pipeline runs at 00:20Z. The second call sees no API trigger comment (API propagation
    delay) but should still be blocked by the local timestamp file.
    """
    reviewed_at = _iso_ago(minutes=60)
    fixture = {
        "pr_number": 504,
        # No trigger comment visible in API (propagation delay simulation)
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    # Pre-seed: local TS file says we triggered 5 minutes ago
    pre_ts = _iso_ago(minutes=5)
    result, gh_log = _run_helper(
        "trigger",
        fixture,
        capture_gh_log=True,
        pre_trigger_ts=pre_ts,
        repo="gptme/gptme-contrib",
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert (
        not gh_log
    ), f"Should NOT have posted trigger (local TS shows recent trigger), got: {gh_log}"
    # result.returncode==0 and empty gh_log confirm the trigger was blocked;
    # we intentionally avoid asserting exact stdout message text (fragile)


def test_local_timestamp_status_returns_in_progress():
    """Pre-seeded local timestamp < 15min → status returns 'in-progress'."""
    reviewed_at = _iso_ago(minutes=60)
    fixture = {
        "pr_number": 505,
        "raw_comments": [
            _make_greptile_comment(3, reviewed_at=reviewed_at),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    pre_ts = _iso_ago(minutes=3)
    status = _run_helper(
        "status", fixture, pre_trigger_ts=pre_ts, repo="gptme/gptme-contrib"
    )
    assert (
        status.stdout.strip() == "in-progress"
    ), f"Expected in-progress (local TS < 15min), got: {status.stdout.strip()}"


def test_stale_local_timestamp_does_not_block():
    """Pre-seeded local timestamp > 15min old → NOT treated as in-progress.

    Once the grace window passes, the local TS is stale and the API is the
    authoritative source for trigger status.
    """
    reviewed_at = _iso_ago(minutes=60)
    fixture = {
        "pr_number": 555,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    # Local TS is 20 minutes old → beyond TRIGGER_GRACE_SECONDS (15min = 900s)
    pre_ts = _iso_ago(minutes=20)
    status = _run_helper("status", fixture, pre_trigger_ts=pre_ts, repo="gptme/gptme")
    # Should NOT be in-progress (old TS doesn't block)
    assert (
        status.stdout.strip() != "in-progress"
    ), f"Stale local TS (20min) should not report in-progress, got: {status.stdout.strip()}"


def test_local_timestamp_from_previous_cycle_does_not_block():
    """Local TS from before the last Greptile review is from a stale cycle → doesn't block.

    After Greptile posts a new review, an old local TS (from a trigger that led to
    that review) should not block re-review triggers for new commits.
    """
    # Greptile reviewed 30 minutes ago
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 777,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},
        "bot_reaction_count": 0,
    }
    # Local TS from 35 minutes ago (BEFORE the last review — stale cycle)
    pre_ts = _iso_ago(minutes=35)
    status = _run_helper("status", fixture, pre_trigger_ts=pre_ts, repo="gptme/gptme")
    # Should NOT be in-progress — the stale cycle TS is before the review
    assert (
        status.stdout.strip() != "in-progress"
    ), f"Pre-review local TS should not block re-review, got: {status.stdout.strip()}"


def test_stale_unacked_trigger_no_new_commits_does_not_retrigger():
    """Regression for gptme-contrib#1246 spam: old unacked trigger + no new commits
    since the trigger + SHA mismatch must NOT re-trigger.

    Before the stale-bypass fix, a 'stale' (unacked) trigger behaved the same as
    'stale-acked' and bypassed the no-new-commit guard, causing repeated @greptileai
    review comments every 15+ min with no new pushes.

    After the fix: 'stale' (never acked by Greptile) keeps the no-new-commit guard
    active. The status command must report 'already-reviewed' (treated as up-to-date)
    and check/trigger must NOT re-trigger.

    Timeline:
      R1 = 90min ago  Greptile reviews at OLDSHA (formal PR review)
      C1 = 35min ago  New commit pushed (HEAD = NEWSHA, SHA mismatch vs R1)
      T1 = 30min ago  We trigger re-review; Greptile never acks (no bot_reaction)
      Now:            No commits since T1 → stale unacked trigger; no-new-commit guard fires
    """
    fixture = {
        "pr_number": 1246,
        "raw_comments": [
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=90), updated_at=_iso_ago(minutes=90)
            ),
            # Trigger 30min ago, NOT acked by Greptile (bot_reaction_count=0) → stale
            _make_trigger_comment("test-user", _iso_ago(minutes=30)),
        ],
        # Formal review on OLDSHA; current head is NEWSHA → SHA mismatch
        "raw_reviews": [_make_greptile_review("OLDSHA", _iso_ago(minutes=90))],
        "raw_pr": {"head": {"sha": "NEWSHA"}, "created_at": _iso_ago(minutes=180)},
        # Commit at 35min ago (BEFORE our 30min-ago trigger) → no new commits since trigger
        "raw_commits": [_make_commit(_iso_ago(minutes=35))],
        "bot_reaction_count": 0,  # Never acked → "stale" (not "stale-acked")
    }

    # status: no new commits since stale trigger → treated as up-to-date
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "already-reviewed", (
        f"Stale unacked trigger + no new commits must report already-reviewed "
        f"(not spam-retrigger). Got: {status.stdout.strip()!r}"
    )

    # check: must block (exit 2 = already-reviewed / nothing new to review)
    result = _run_helper("check", fixture)
    assert result.returncode == 2, (
        f"check must block re-trigger (exit 2) when stale unacked + no new commits. "
        f"stderr: {result.stderr}"
    )

    # trigger: must NOT post a new comment
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert (
        result.returncode == 0
    ), f"trigger must exit 0 (skipped), stderr: {result.stderr}"
    assert not gh_log, (
        f"trigger must NOT post @greptileai review comment on stale+no-new-commits. "
        f"Got log: {gh_log!r}"
    )


def test_fallback_refuses_to_trigger_when_ts_file_cannot_be_written():
    """No propagation-delay guard → no trigger. Not "trigger anyway and warn".

    The timestamp used to be written *after* a successful post, so a failed
    write (read-only TMPDIR, full disk) left a window with no guard at all: the
    next invocation inside TRIGGER_GRACE_SECONDS finds no TS file, the comments
    API has not yet surfaced the comment we just made, `_our_trigger_status`
    reports "none", and we post a second `@greptileai review`. That is INCIDENT
    #5 (2026-03-19) exactly; warning that the guard is disabled does not prevent
    it.

    Writing first and treating a failed write as fatal costs one cycle. The
    alternative costs a duplicate review comment.
    """
    fixture = {
        "pr_number": 999,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=60)},
        "bot_reaction_count": 0,
    }
    result, gh_log = _run_helper(
        "trigger", fixture, capture_gh_log=True, ts_file_unwritable=True
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "refusing to trigger" in result.stdout, result.stdout
    assert not gh_log, f"posted a trigger with no propagation guard: {gh_log}"


def test_fallback_comments_api_failure_is_fail_safe():
    """Missing duplicate-check data must never become an initial trigger."""
    fixture = {
        "pr_number": 999,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=60)},
        "bot_reaction_count": 0,
        "comments_api_error": True,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 3, f"stdout: {result.stdout}\nstderr: {result.stderr}"
    assert "Refusing to trigger" in result.stdout, result.stdout
    assert not gh_log, f"posted despite comments API failure: {gh_log}"


def test_fallback_failed_post_retains_provisional_timestamp():
    """An ambiguous POST failure must retain the propagation-delay guard."""
    fixture = {
        "pr_number": 999,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=60)},
        "bot_reaction_count": 0,
        "trigger_api_error": True,
    }
    result, ts_content = _run_helper("trigger", fixture, capture_ts_file=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "ambiguous" in result.stdout, result.stdout
    assert ts_content, "ambiguous post failure removed its propagation-delay guard"


def test_fallback_records_the_timestamp_before_posting():
    """The happy path still records the guard (and still posts)."""
    fixture = {
        "pr_number": 999,
        "raw_comments": [],
        "raw_commits": [],
        "raw_pr": {"created_at": _iso_ago(minutes=60)},
        "bot_reaction_count": 0,
    }
    result, ts_content = _run_helper("trigger", fixture, capture_ts_file=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "triggering initial review" in result.stdout
    assert ts_content, "_TRIGGER_TS_FILE should have been written by the fallback"


# --- PR commit-info fetch: GraphQL + short-TTL cross-process cache ---


def _sha_mismatch_fixture() -> dict:
    reviewed_at = _iso_ago(minutes=30)
    return {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at, updated_at=reviewed_at),
        ],
        "raw_reviews": [_make_greptile_review("OLDSHA", reviewed_at)],
        "raw_pr": {"head": {"sha": "NEWSHA"}, "created_at": _iso_ago(minutes=120)},
        "raw_commits": [_make_commit(_iso_ago(minutes=90))],
        "bot_reaction_count": 1,
    }


def _calls(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


def _rest_commit_calls(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if any(a.endswith("/pulls/123/commits") for a in c)]


def _graphql_calls(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if c[:2] == ["api", "graphql"]]


def _rest_review_calls(calls: list[list[str]]) -> list[list[str]]:
    return [c for c in calls if any("/pulls/123/reviews" in argument for argument in c)]


def test_review_reads_use_one_cacheable_request(tmp_path: Path):
    """Formal reviews share one ETag-eligible request per helper process."""
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(tmp_path / "c")}
    fixture = _sha_mismatch_fixture()
    # A prior trigger comment makes the trigger-count path read reviews too, so
    # two call sites must share the one request.
    fixture["raw_comments"].append(
        _make_trigger_comment("test-user", _iso_ago(minutes=60))
    )
    status = _run_helper("status", fixture, extra_env=env)
    assert status.stdout.strip() == "needs-re-review", f"stderr: {status.stderr}"
    review_calls = _rest_review_calls(_calls(calls))
    assert review_calls == [["api", "repos/gptme/gptme/pulls/123/reviews?per_page=100"]]


def test_full_review_page_falls_back_to_pagination(tmp_path: Path):
    """A full page may hide the newest reviews, so it is re-read with --paginate."""
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(tmp_path / "c")}
    fixture = _sha_mismatch_fixture()
    fixture["raw_reviews"] = [
        _make_greptile_review("OLDSHA", _iso_ago(minutes=30)) for _ in range(100)
    ]
    status = _run_helper("status", fixture, extra_env=env)
    assert status.stdout.strip() == "needs-re-review", f"stderr: {status.stderr}"
    assert _rest_review_calls(_calls(calls)) == [
        ["api", "repos/gptme/gptme/pulls/123/reviews?per_page=100"],
        ["api", "repos/gptme/gptme/pulls/123/reviews", "--paginate"],
    ]


def test_head_decision_reads_rest_head_once_and_no_commit_list(tmp_path: Path):
    """A head mismatch is settled by the formal review and one REST head read.

    No commit list is needed (and no paginated REST traversal): the verdict must not
    depend on GraphQL or cached commit data at all.
    """
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(tmp_path / "c")}
    status = _run_helper("status", _sha_mismatch_fixture(), extra_env=env)
    assert status.stdout.strip() == "needs-re-review", f"stderr: {status.stderr}"
    logged = _calls(calls)
    assert _rest_commit_calls(logged) == []
    assert _graphql_calls(logged) == []
    assert len(_rest_head_calls(logged)) == 1


def test_commit_info_falls_back_to_rest_when_graphql_fails(tmp_path: Path):
    """GraphQL failure must not change the decision: the commit list falls back to REST.

    A marker-less trigger 20min old makes the no-new-commit guard consult commit
    dates, so the failing GraphQL commit read is actually exercised here.
    """
    fixture = {
        **_sha_mismatch_fixture(),
        "graphql_error": True,
        "raw_comments": [
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=30), updated_at=_iso_ago(minutes=30)
            ),
            _make_trigger_comment("test-user", _iso_ago(minutes=20)),
        ],
        "bot_reaction_count": 0,
    }
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(tmp_path / "c")}
    status = _run_helper("status", fixture, extra_env=env)
    # The only commit (90min) predates our 20min-old trigger, so the legacy date
    # guard correctly sees nothing new since that trigger.
    assert status.stdout.strip() == "already-reviewed", f"stderr: {status.stderr}"
    # One fallback fetch for the whole decision: a failed GraphQL read is not memoized,
    # so a second fetch here would repeat the paginated REST traversal.
    assert len(_rest_commit_calls(_calls(calls))) == 1, "expected one REST fallback"
    # Failed GraphQL reads are not what gets shared, but the REST result is.
    assert list((tmp_path / "c").glob("pr-commits-*.json"))


def test_commit_info_cache_is_shared_across_processes(tmp_path: Path):
    """Commit dates (the legacy date fallback) are shared across runs in the TTL."""
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(5, reviewed_at=reviewed_at, updated_at=reviewed_at),
        ],
        # No formal review object: the date fallback is the one reading commit dates.
        "raw_reviews": [],
        "raw_pr": {"head": {"sha": "HEADSHA"}, "created_at": _iso_ago(minutes=120)},
        "raw_commits": [_make_commit(_iso_ago(minutes=60))],
        "bot_reaction_count": 1,
    }
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(tmp_path / "c")}
    first = _run_helper("status", fixture, extra_env=env)
    assert first.stdout.strip() == "already-reviewed", f"stderr: {first.stderr}"
    assert len(_graphql_calls(_calls(calls))) == 1
    calls.unlink()
    second = _run_helper("status", fixture, extra_env=env)
    assert second.stdout.strip() == "already-reviewed", f"stderr: {second.stderr}"
    # The second run is served by the shared commit cache: no GraphQL query.
    assert _graphql_calls(_calls(calls)) == []

    # TTL=0 disables sharing.
    calls.unlink(missing_ok=True)
    third = _run_helper(
        "status", fixture, extra_env={**env, "GREPTILE_COMMITS_CACHE_TTL": "0"}
    )
    assert third.stdout.strip() == "already-reviewed"
    assert len(_graphql_calls(_calls(calls))) == 1


def test_stale_cached_head_mismatch_is_confirmed_live(tmp_path: Path):
    """A stale commit-cache head must not cause a spurious re-review.

    The cache says OLDSHA while Greptile reviewed NEWSHA, the live head. The head
    decision reads REST, never the cached head, so it matches and suppresses.
    """
    reviewed_at = _iso_ago(minutes=2)
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(5, reviewed_at=reviewed_at, updated_at=reviewed_at),
        ],
        # Greptile already reviewed the NEW head ...
        "raw_reviews": [_make_greptile_review("NEWSHA", reviewed_at)],
        "raw_pr": {"head": {"sha": "NEWSHA"}, "created_at": _iso_ago(minutes=120)},
        "raw_commits": [_make_commit(_iso_ago(minutes=5))],
        "bot_reaction_count": 1,
    }
    # ... but a sibling process cached the pre-push head moments ago.
    cache_dir = tmp_path / "c"
    cache_dir.mkdir()
    (cache_dir / f"pr-commits-{_pr_hash('gptme/gptme', 123)}.json").write_text(
        json.dumps({"head_sha": "OLDSHA", "dates": [_iso_ago(minutes=60)]})
    )
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(cache_dir)}
    status = _run_helper("status", fixture, extra_env=env)
    assert status.stdout.strip() == "already-reviewed", f"stderr: {status.stderr}"
    logged = _calls(calls)
    assert _graphql_calls(logged) == [], "stale cached head must not be consulted"
    assert len(_rest_head_calls(logged)) == 1


def test_footerless_review_refreshes_mismatching_shared_commit_cache(tmp_path: Path):
    """A cache predating a push cannot force another review of an already-reviewed head."""
    fixture = {
        "pr_number": 123,
        "raw_comments": [_make_greptile_comment(5, reviewed_at=_iso_ago(minutes=2))],
        "raw_reviews": [],  # Legacy summary: no formal review or SHA footer.
        "raw_pr": {"head": {"sha": "NEWSHA"}, "created_at": _iso_ago(minutes=120)},
        "raw_commits": [_make_commit(_iso_ago(minutes=5))],
    }
    cache_dir = tmp_path / "c"
    cache_dir.mkdir()
    cache_file = cache_dir / f"pr-commits-{_pr_hash('gptme/gptme', 123)}.json"
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(cache_dir)}
    for command in ("status", "trigger"):
        cache_file.write_text(
            json.dumps({"head_sha": "OLDSHA", "dates": [_iso_ago(minutes=60)]})
        )
        calls.unlink(missing_ok=True)
        result, gh_log = _run_helper(
            command, fixture, extra_env=env, capture_gh_log=True
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert not gh_log, f"unnecessary re-review posted: {gh_log}"
        if command == "status":
            assert result.stdout.strip() == "already-reviewed", result.stderr
        assert len(_graphql_calls(_calls(calls))) == 1
        assert len(_rest_head_calls(_calls(calls))) == 1
        assert json.loads(cache_file.read_text())["head_sha"] == "NEWSHA"


def _rest_head_calls(calls: list[list[str]]) -> list[list[str]]:
    """The explicit REST current-head read (`.head.sha` on pulls/N)."""
    return [
        c
        for c in calls
        if "repos/gptme/gptme/pulls/123" in c and any(".head.sha" in a for a in c)
    ]


def test_stale_graphql_head_does_not_suppress_rest_head_change(tmp_path: Path):
    """A successful GraphQL response can lag the independently read REST head.

    A successful but lagging GraphQL read still reports the OLD head, which
    matches the reviewed SHA, while REST shows a newly pushed NEWSHA. The
    helper must not report already-reviewed for the obsolete head: the REST
    head is authoritative, so re-review is required.
    """
    fixture = {
        **_sha_mismatch_fixture(),
        "graphql_head_sha": "OLDSHA",  # lagging GraphQL headRefOid
    }
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(tmp_path / "c")}
    status = _run_helper("status", fixture, extra_env=env)
    assert status.stdout.strip() == "needs-re-review", (
        f"Lagging GraphQL OLDSHA must not hide REST NEWSHA. "
        f"got: {status.stdout.strip()!r} stderr: {status.stderr}"
    )
    assert len(_rest_head_calls(_calls(calls))) == 1


# Real-looking hex SHAs: the trigger marker and footer parsers only accept hex.
OLD_SHA = "0a1b2c3d4e5f60718293a4b5c6d7e8f901234567"
NEW_SHA = "e5f6a7b8c9d0e1f2a3b4c5d6e7f8091a2b3c4d5e"


def _lagging_graphql_fixture(**overrides: object) -> dict:
    """Formal review OLD_SHA, REST head NEW_SHA, GraphQL still reporting OLD_SHA."""
    return {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=30), updated_at=_iso_ago(minutes=30)
            ),
        ],
        "raw_reviews": [_make_greptile_review(OLD_SHA, _iso_ago(minutes=30))],
        "raw_pr": {"head": {"sha": NEW_SHA}, "created_at": _iso_ago(minutes=120)},
        "graphql_head_sha": OLD_SHA,
        "raw_commits": [_make_commit(_iso_ago(minutes=90))],
        "bot_reaction_count": 1,
        **overrides,
    }


def test_lagging_graphql_head_triggers_rereview_through_trigger(tmp_path: Path):
    """The trigger guard must not be fooled by the lagging GraphQL dates either.

    Our legacy trigger (no marker) was posted 20min ago, after the review, and every
    commit date predates it. With a lagging GraphQL head those dates describe the
    OLD head, so they cannot prove nothing was pushed: the re-review is posted.
    """
    fixture = _lagging_graphql_fixture(
        raw_comments=[
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=30), updated_at=_iso_ago(minutes=30)
            ),
            _make_trigger_comment("test-user", _iso_ago(minutes=20)),
        ],
        bot_reaction_count=0,
    )
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Re-triggered successfully" in result.stdout, result.stdout
    assert f"greptile-helper head-sha: {NEW_SHA}" in gh_log, gh_log


def test_legacy_trigger_date_guard_still_suppresses_when_heads_agree(tmp_path: Path):
    """Control: with GraphQL and REST agreeing, the legacy date guard is unchanged."""
    fixture = _lagging_graphql_fixture(
        graphql_head_sha=NEW_SHA,
        raw_comments=[
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=30), updated_at=_iso_ago(minutes=30)
            ),
            _make_trigger_comment("test-user", _iso_ago(minutes=20)),
        ],
        bot_reaction_count=0,
    )
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "no new commits since our last" in result.stdout, result.stdout
    assert not gh_log, f"duplicate trigger posted: {gh_log}"


def test_footer_provenance_uses_rest_head_over_lagging_graphql(tmp_path: Path):
    """Footer provenance (no formal review): OLD footer + REST NEW must re-review."""
    fixture = _lagging_graphql_fixture(
        raw_comments=[
            _make_greptile_comment(
                5,
                reviewed_at=_iso_ago(minutes=30),
                updated_at=_iso_ago(minutes=30),
                reviewed_commit=OLD_SHA,
            ),
        ],
        raw_reviews=[],
    )
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "needs-re-review", f"stderr: {status.stderr}"


def test_footer_matching_rest_head_suppresses_despite_lagging_graphql(tmp_path: Path):
    """Footer provenance control: footer and REST head agree on NEW → suppress,
    even though the lagging GraphQL head still says OLD."""
    fixture = _lagging_graphql_fixture(
        raw_comments=[
            _make_greptile_comment(
                5,
                reviewed_at=_iso_ago(minutes=30),
                updated_at=_iso_ago(minutes=30),
                reviewed_commit=NEW_SHA,
            ),
        ],
        raw_reviews=[],
    )
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "already-reviewed", f"stderr: {status.stderr}"


def test_formal_matching_rest_head_suppresses_despite_lagging_graphql(tmp_path: Path):
    """Formal provenance control: REST NEW reviewed → suppress, even though the
    lagging GraphQL head says OLD (the stale head must not force a re-review)."""
    fixture = _lagging_graphql_fixture(
        raw_reviews=[_make_greptile_review(NEW_SHA, _iso_ago(minutes=30))],
    )
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "already-reviewed", f"stderr: {status.stderr}"


def test_rest_head_failure_reports_error_and_never_already_reviewed(tmp_path: Path):
    """REST head unreadable → status 'error' (no authoritative verdict), even when
    the formal review matches the head."""
    fixture = _lagging_graphql_fixture(
        raw_reviews=[_make_greptile_review(NEW_SHA, _iso_ago(minutes=30))],
        rest_head_error=True,
    )
    result = _run_helper("status", fixture)
    assert result.stdout.strip() == "error", result.stdout + result.stderr
    assert result.returncode == 0


def test_rest_head_failure_check_exits_api_error(tmp_path: Path):
    """check: REST head failure is exit 3 (api error = skip), never 0 or 2."""
    result = _run_helper("check", _lagging_graphql_fixture(rest_head_error=True))
    assert result.returncode == 3, f"stderr: {result.stderr}"


def test_rest_head_failure_never_posts_a_trigger(tmp_path: Path):
    """No trigger spam on uncertain transport: repeated trigger runs post nothing."""
    fixture = _lagging_graphql_fixture(rest_head_error=True)
    for _ in range(3):
        result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "Not triggering" in result.stdout
        assert not gh_log, f"trigger posted on REST failure: {gh_log}"


def test_rest_head_failure_reads_head_once_per_process(tmp_path: Path):
    """Negative results are memoized too: a failing REST head is attempted once."""
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(tmp_path / "c")}
    _run_helper("status", _lagging_graphql_fixture(rest_head_error=True), extra_env=env)
    assert len(_rest_head_calls(_calls(calls))) == 1


def _marker_trigger_fixture(*, marker_sha: str, **overrides: object) -> dict:
    """Our trigger (20min old, unacked) carries marker_sha; review still names OLD.

    Unacked means the trigger is "stale", so the no-new-commit guard (not the
    in-progress path) decides, which is what these tests exercise.
    """
    return _lagging_graphql_fixture(
        raw_comments=[
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=60), updated_at=_iso_ago(minutes=60)
            ),
            _make_trigger_comment(
                "test-user", _iso_ago(minutes=20), head_sha=marker_sha
            ),
        ],
        raw_reviews=[_make_greptile_review(OLD_SHA, _iso_ago(minutes=60))],
        bot_reaction_count=0,
        **overrides,
    )


def test_matching_marker_suppresses_duplicate_trigger(tmp_path: Path):
    """Marker, no-new-commit guard and review decision agree on the REST head.

    Our trigger was posted for NEW, the live head, while the lagging GraphQL and the
    formal review still name OLD. Nothing was pushed since that trigger, so status is
    up to date and repeated trigger calls must not post a duplicate.
    """
    fixture = _marker_trigger_fixture(marker_sha=NEW_SHA)
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "already-reviewed", f"stderr: {status.stderr}"
    for _ in range(2):
        result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
        assert result.returncode == 0, f"stderr: {result.stderr}"
        assert not gh_log, f"duplicate trigger for matching head: {gh_log}"


def test_moved_head_past_marker_allows_rereview(tmp_path: Path):
    """Marker says OLD, the live head is NEW: the head moved after our trigger, so
    the guard allows a re-review and the new trigger embeds the NEW marker."""
    fixture = _marker_trigger_fixture(marker_sha=OLD_SHA)
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert f"greptile-helper head-sha: {NEW_SHA}" in gh_log, gh_log


def test_empty_rest_head_keeps_legacy_date_fallback(tmp_path: Path):
    """REST legitimately returns no SHA (not a failure): the review's commit_id is
    not comparable, so the legacy commit-date comparison decides as before."""
    reviewed_at = _iso_ago(minutes=30)
    base = {
        "pr_number": 123,
        "raw_comments": [
            _make_greptile_comment(4, reviewed_at=reviewed_at, updated_at=reviewed_at),
        ],
        "raw_reviews": [_make_greptile_review(OLD_SHA, reviewed_at)],
        "raw_pr": {"created_at": _iso_ago(minutes=120)},  # no head.sha at all
        "bot_reaction_count": 1,
    }
    newer = _run_helper(
        "status", {**base, "raw_commits": [_make_commit(_iso_ago(minutes=5))]}
    )
    assert newer.stdout.strip() == "needs-re-review", f"stderr: {newer.stderr}"
    older = _run_helper(
        "status", {**base, "raw_commits": [_make_commit(_iso_ago(minutes=90))]}
    )
    assert older.stdout.strip() == "already-reviewed", f"stderr: {older.stderr}"


def test_rest_head_is_read_once_across_all_decision_points(tmp_path: Path):
    """One REST head per process even though the gate, review comparison, marker and
    no-new-commit guard each consume it."""
    calls = tmp_path / "calls.jsonl"
    env = {"GH_CALLS": str(calls), "GREPTILE_HELPER_CACHE_DIR": str(tmp_path / "c")}
    fixture = _marker_trigger_fixture(marker_sha=NEW_SHA)
    status = _run_helper("status", fixture, extra_env=env)
    assert status.stdout.strip() == "already-reviewed", f"stderr: {status.stderr}"
    assert len(_rest_head_calls(_calls(calls))) == 1


def test_initial_review_head_transport_failure_does_not_post_or_spend_guard():
    """Even the one-time initial fallback waits for successful head transport."""
    fixture = {
        "pr_number": 123,
        "raw_comments": [],
        "raw_reviews": [],
        "raw_pr": {"head": {"sha": NEW_SHA}, "created_at": _iso_ago(minutes=120)},
        "rest_head_error": True,
    }
    result, gh_log = _run_helper("trigger", fixture, capture_gh_log=True)
    assert result.returncode == 3, result.stdout + result.stderr
    assert not gh_log
    result, ts = _run_helper("trigger", fixture, capture_ts_file=True)
    assert result.returncode == 3
    assert ts is None


def test_rest_head_gate_preserves_parent_cache_cleanup(tmp_path: Path):
    """The REST gate must not clear the parent EXIT trap used by all caches."""
    result = _run_helper(
        "status", _lagging_graphql_fixture(), extra_env={"TMPDIR": str(tmp_path)}
    )
    assert result.stdout.strip() == "needs-re-review"
    leftovers = [p.name for p in tmp_path.glob("greptile-*") if p.is_file()]
    assert leftovers == [], leftovers


def _minimize_fixture() -> dict[str, object]:
    """A re-trigger case whose thread already holds earlier trigger comments."""
    reviewed_at = _iso_ago(minutes=30)

    def trigger(cid: int, node: str, login: str, body: str, minutes: int):
        ts = _iso_ago(minutes=minutes)
        return {
            "id": cid,
            "node_id": node,
            "user": {"login": login},
            "body": body,
            "created_at": ts,
            "updated_at": ts,
        }

    marked = "@greptileai review\n\n<!-- greptile-helper head-sha: {} -->"
    return {
        "pr_number": 781,
        "raw_comments": [
            trigger(1, "IC_old1", "test-user", marked.format("aaa1111"), 300),
            trigger(2, "IC_manual", "test-user", "@greptileai review", 240),
            trigger(3, "IC_human", "someone-else", marked.format("bbb2222"), 200),
            trigger(4, "IC_old2", "test-user", marked.format("ccc3333"), 90),
            _make_greptile_comment(
                4, reviewed_at=_iso_ago(minutes=60), updated_at=reviewed_at
            ),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"head": {"sha": "beef1234"}, "created_at": _iso_ago(minutes=400)},
        "bot_reaction_count": 1,
    }


def _minimized_ids(calls_path: Path) -> list[str]:
    ids = []
    for line in calls_path.read_text(encoding="utf-8").splitlines():
        argv = json.loads(line)
        if argv[:2] == ["api", "graphql"] and any("minimizeComment" in a for a in argv):
            ids += [a.split("=", 1)[1] for a in argv if a.startswith("id=")]
    return ids


def test_trigger_minimizes_own_superseded_helper_triggers(tmp_path):
    """After a re-trigger posts, earlier helper triggers by this identity collapse.

    Never a manual trigger (no helper marker) or another author's comment.
    """
    calls = tmp_path / "calls.jsonl"
    result, gh_log = _run_helper(
        "trigger",
        _minimize_fixture(),
        capture_gh_log=True,
        extra_env={"GH_CALLS": str(calls)},
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Re-triggered successfully" in result.stdout
    assert "greptile-helper head-sha: beef1234" in gh_log
    assert sorted(_minimized_ids(calls)) == ["IC_old1", "IC_old2"]


def test_trigger_minimize_opt_out(tmp_path):
    calls = tmp_path / "calls.jsonl"
    result = _run_helper(
        "trigger",
        _minimize_fixture(),
        extra_env={"GH_CALLS": str(calls), "GREPTILE_MINIMIZE_SUPERSEDED": "0"},
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    assert "Re-triggered successfully" in result.stdout
    assert _minimized_ids(calls) == []


def test_deleted_account_comment_does_not_hide_greptile_review():
    """A `"user": null` comment (deleted account) must not erase the review.

    `.user.login | test("greptile")` errored on null, the jq failure fell back
    to `has_review: false`, and the helper reported an already-reviewed PR as
    awaiting review (gptme/gptme-contrib#2384 follow-through).
    """
    reviewed_at = _iso_ago(minutes=30)
    fixture = {
        "pr_number": 123,
        "raw_comments": [
            {
                "user": None,
                "created_at": _iso_ago(minutes=60),
                "updated_at": _iso_ago(minutes=60),
                "body": "Comment by an account that was later deleted.",
            },
            _make_greptile_comment(5, reviewed_at=reviewed_at, updated_at=reviewed_at),
        ],
        "raw_pr": {"head": {"sha": "HEADSHA"}, "created_at": _iso_ago(minutes=120)},
        "raw_commits": [_make_commit(_iso_ago(minutes=90))],
        "bot_reaction_count": 1,
    }
    status = _run_helper("status", fixture)
    assert status.stdout.strip() == "already-reviewed", f"stderr: {status.stderr}"
