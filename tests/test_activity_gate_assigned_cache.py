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
    print(json.dumps([{"number": 7, "title": "Please help", "updatedAt": payload["updatedAt"]}]))
elif args[:2] in (["pr", "list"], ["run", "list"]):
    print("[]")
elif args[0] == "api" and "comments" in args[1]:
    with Path(os.environ["COMMENTS_CALLS"]).open("a") as f:
        f.write("read\n")
    print(json.dumps([{"id": 1, "user": {"login": payload["actor"]}}]))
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
