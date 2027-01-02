"""Assigned-issue last-actor checks stay fresh across cached gate runs."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "scripts/github/activity-gate.sh"

FAKE_GH = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
payload = json.loads(Path(os.environ["ISSUE_PAYLOAD"]).read_text())
if args[:2] == ["issue", "list"]:
    print(json.dumps([{
        "number": 7,
        "title": payload.get("title", "Please help"),
        "updatedAt": payload.get("updatedAt"),
        "comments": payload.get("comments", 1),
    }]))
elif args[:2] in (["pr", "list"], ["run", "list"]):
    print("[]")
elif args[0] == "api" and "comments" in args[1]:
    with Path(os.environ["COMMENTS_CALLS"]).open("a") as f:
        f.write("read\n")
    listed = payload.get("comments", 1)
    count = listed if isinstance(listed, int) else len(listed)
    print(json.dumps([{"id": i, "user": {"login": payload["actor"]}} for i in range(count)]))
elif args[0] == "api" and "notifications" in args[1]:
    pass
else:
    raise SystemExit(f"unexpected gh call: {args}")
"""


@pytest.mark.parametrize("comments_ttl", ["0", "180"])
def test_assigned_issue_reply_closes_loop_before_comments_ttl(tmp_path, comments_ttl):
    """Scan, reply, restart with refreshed issues but still-fresh comments cache."""
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(0o755)
    payload = tmp_path / "issue.json"
    calls = tmp_path / "comments-calls"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "ISSUE_PAYLOAD": str(payload),
        "COMMENTS_CALLS": str(calls),
        "GH_CACHE_DIR": str(tmp_path / "cache"),
        # Refresh the issue list each run while keeping the comments cache warm.
        "GH_CACHE_TTL_ISSUE": "0",
        "GH_CACHE_TTL_COMMENTS": comments_ttl,
        "ACTIVITY_GATE_BYPASS_COMMENTS_CACHE": "0",
    }

    def scan(actor: str, updated_at: str) -> list[dict]:
        payload.write_text(json.dumps({"actor": actor, "updatedAt": updated_at}))
        result = subprocess.run(
            [
                str(GATE),
                "--author",
                "test-author",
                "--repo",
                "o/r",
                "--state-dir",
                str(tmp_path / "state"),
                "--format",
                "jsonl",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode in (0, 1), result.stderr
        return [json.loads(line) for line in result.stdout.splitlines()]

    first = scan("maintainer", "2026-12-30T08:00:00Z")
    assert [item["type"] for item in first] == ["assigned_issue"]
    assert scan("test-author", "2026-12-30T08:02:00Z") == []
    # A subsequent human follow-up must also be seen without waiting for TTL.
    third = scan("maintainer", "2026-12-30T08:03:00Z")
    assert [item["type"] for item in third] == ["assigned_issue"]
    assert len(calls.read_text().splitlines()) == 3


def test_stale_issue_list_ttl_does_not_hide_a_new_reply(tmp_path):
    """A reply that lands while the 600s issue list would still say U0 is visible.

    The list cache outlives the comments TTL. Last-actor decisions used to
    bypass that cache; keying comments on a stale list updatedAt hides the reply.
    """
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(0o755)
    payload = tmp_path / "issue.json"
    calls = tmp_path / "comments-calls"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "ISSUE_PAYLOAD": str(payload),
        "COMMENTS_CALLS": str(calls),
        "GH_CACHE_DIR": str(tmp_path / "cache"),
        "GH_CACHE_TTL_ISSUE": "600",
        "GH_CACHE_TTL_COMMENTS": "180",
        "ACTIVITY_GATE_BYPASS_COMMENTS_CACHE": "0",
    }

    def scan(actor: str, updated_at: str) -> list[dict]:
        payload.write_text(json.dumps({"actor": actor, "updatedAt": updated_at}))
        result = subprocess.run(
            [
                str(GATE),
                "--author",
                "test-author",
                "--repo",
                "o/r",
                "--state-dir",
                str(tmp_path / "state"),
                "--format",
                "jsonl",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode in (0, 1), result.stderr
        return [json.loads(line) for line in result.stdout.splitlines()]

    assert scan("test-author", "2026-12-30T08:00:00Z") == []
    second = scan("maintainer", "2026-12-30T08:01:00Z")
    assert [item["type"] for item in second] == ["assigned_issue"]
    assert len(calls.read_text().splitlines()) == 2


def test_assigned_issue_blank_updated_at_keeps_backslash_title(tmp_path):
    """A missing updatedAt must not swallow the title, and @tsv must not double backslashes."""
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(0o755)
    payload = tmp_path / "issue.json"
    calls = tmp_path / "comments-calls"
    calls.touch()
    title = r"Fix C:\path"
    payload.write_text(
        json.dumps({"actor": "maintainer", "updatedAt": None, "title": title})
    )
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "ISSUE_PAYLOAD": str(payload),
        "COMMENTS_CALLS": str(calls),
        "GH_CACHE_DIR": str(tmp_path / "cache"),
        "GH_CACHE_TTL_ISSUE": "0",
        "GH_CACHE_TTL_COMMENTS": "180",
        "ACTIVITY_GATE_BYPASS_COMMENTS_CACHE": "0",
    }
    result = subprocess.run(
        [
            str(GATE),
            "--author",
            "test-author",
            "--repo",
            "o/r",
            "--state-dir",
            str(tmp_path / "state"),
            "--format",
            "jsonl",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    items = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(items) == 1
    assert items[0]["number"] == 7
    assert items[0]["title"] == title
    assert items[0]["type"] == "assigned_issue"


def test_same_second_reply_is_not_hidden_by_updated_at(tmp_path):
    """updatedAt is one-second precision. A new comment in that second bumps the count."""
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(0o755)
    payload = tmp_path / "issue.json"
    calls = tmp_path / "comments-calls"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "ISSUE_PAYLOAD": str(payload),
        "COMMENTS_CALLS": str(calls),
        "GH_CACHE_DIR": str(tmp_path / "cache"),
        "GH_CACHE_TTL_ISSUE": "600",
        "GH_CACHE_TTL_COMMENTS": "180",
        "ACTIVITY_GATE_BYPASS_COMMENTS_CACHE": "0",
    }
    stamp = "2026-12-30T08:00:00Z"

    def scan(actor: str, comments: int) -> list[dict]:
        payload.write_text(
            json.dumps(
                {
                    "actor": actor,
                    "updatedAt": stamp,
                    "comments": comments,
                }
            )
        )
        result = subprocess.run(
            [
                str(GATE),
                "--author",
                "test-author",
                "--repo",
                "o/r",
                "--state-dir",
                str(tmp_path / "state"),
                "--format",
                "jsonl",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode in (0, 1), result.stderr
        return [json.loads(line) for line in result.stdout.splitlines()]

    assert scan("test-author", 1) == []
    second = scan("maintainer", 2)
    assert [item["type"] for item in second] == ["assigned_issue"]
    assert len(calls.read_text().splitlines()) == 2


def test_comment_objects_do_not_enter_the_activity_key(tmp_path):
    """gh issue list exports comments as objects. A body containing '|' must not be the key."""
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(0o755)
    payload = tmp_path / "issue.json"
    calls = tmp_path / "comments-calls"
    state = tmp_path / "state"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "ISSUE_PAYLOAD": str(payload),
        "COMMENTS_CALLS": str(calls),
        "GH_CACHE_DIR": str(tmp_path / "cache"),
        "GH_CACHE_TTL_ISSUE": "0",
        "GH_CACHE_TTL_COMMENTS": "180",
        "ACTIVITY_GATE_BYPASS_COMMENTS_CACHE": "0",
    }
    stamp = "2026-12-30T08:00:00Z"

    def scan(actor: str, comments: list[dict]) -> list[dict]:
        payload.write_text(
            json.dumps(
                {
                    "actor": actor,
                    "updatedAt": stamp,
                    "comments": comments,
                }
            )
        )
        result = subprocess.run(
            [
                str(GATE),
                "--author",
                "test-author",
                "--repo",
                "o/r",
                "--state-dir",
                str(state),
                "--format",
                "jsonl",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode in (0, 1), result.stderr
        return [json.loads(line) for line in result.stdout.splitlines()]

    assert scan("test-author", [{"body": "see a|b before you close this"}]) == []
    recorded = (state / "o-r-issue-7.state").read_text().strip()
    assert recorded.startswith(f"{stamp}#1|"), recorded
    assert "a|b" not in recorded
    assert "|" not in recorded.split("|", 1)[0]
    second = scan(
        "maintainer",
        [
            {"body": "see a|b before you close this"},
            {"body": "still waiting"},
        ],
    )
    assert [item["type"] for item in second] == ["assigned_issue"]


@pytest.mark.parametrize(
    ("changed", "elapsed", "expected"),
    [
        (False, 60, []),
        (False, 3601, ["assigned_issue"]),
        (True, 60, ["assigned_issue"]),
    ],
)
@pytest.mark.parametrize("missing_timestamp", [False, True])
def test_legacy_state_preserves_cooldown(
    tmp_path, changed, elapsed, expected, missing_timestamp
):
    """Run the gate against the timestamp-only state deployed before this PR."""
    import time

    fake_gh = tmp_path / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(0o755)
    payload = tmp_path / "issue.json"
    stamp = "null" if missing_timestamp else "2026-12-30T08:00:00Z"
    current = (
        "2026-12-30T08:01:00Z" if changed else (None if missing_timestamp else stamp)
    )
    payload.write_text(
        json.dumps({"actor": "maintainer", "updatedAt": current, "comments": 1})
    )
    state = tmp_path / "state"
    state.mkdir()
    last_emit = int(time.time()) - elapsed
    state_file = state / "o-r-issue-7.state"
    state_file.write_text(f"{stamp}|{last_emit}\n")
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "ISSUE_PAYLOAD": str(payload),
        "COMMENTS_CALLS": str(tmp_path / "comments-calls"),
        "GH_CACHE_DIR": str(tmp_path / "cache"),
        "GH_CACHE_TTL_COMMENTS": "180",
        "ACTIVITY_GATE_BYPASS_COMMENTS_CACHE": "0",
    }
    command = [
        str(GATE),
        "--author",
        "test-author",
        "--repo",
        "o/r",
        "--state-dir",
        str(state),
        "--format",
        "jsonl",
    ]
    result = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode in (0, 1), result.stderr
    assert [json.loads(line)["type"] for line in result.stdout.splitlines()] == expected
    if not expected:
        # Migrate the key without resetting the cooldown clock. The next reply,
        # even within the same second, must still advance this new key.
        expected_key = "" if missing_timestamp else f"{stamp}#1"
        assert state_file.read_text().strip() == f"{expected_key}|{last_emit}"
        if missing_timestamp:
            return  # Without updatedAt, the existing last-actor/TTL fallback applies.
        payload.write_text(
            json.dumps({"actor": "maintainer", "updatedAt": stamp, "comments": 2})
        )
        result = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stderr
        assert [json.loads(line)["type"] for line in result.stdout.splitlines()] == [
            "assigned_issue"
        ]
