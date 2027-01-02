"""NUL field splits keep empty updatedAt values and backslashes in titles."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

GATE = Path(__file__).resolve().parents[1] / "scripts/github/activity-gate.sh"

FAKE_GH = r"""#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(os.environ["PR_PAYLOAD"])
elif args[0] == "api" and len(args) > 1 and args[1] == "graphql":
    raise SystemExit(1)
elif args[:2] in (["issue", "list"], ["run", "list"]):
    print("[]")
elif args[0] == "api" and "notifications" in args[1]:
    pass
elif args[0] == "api":
    print("[]")
else:
    raise SystemExit(f"unexpected gh call: {args}")
"""


def test_blank_updated_at_does_not_swallow_pr_json(tmp_path):
    """check_pr_updates seeds state with updatedAt, not the PR document."""
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(0o755)
    prs = [
        {
            "number": 9,
            "title": r"Fix C:\path",
            "updatedAt": None,
            "isDraft": False,
            "comments": [],
            "latestReviews": [],
            "headRefOid": "abc",
        }
    ]
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "PR_PAYLOAD": json.dumps(prs),
        "GH_CACHE_DIR": str(tmp_path / "cache"),
        "GH_CACHE_TTL_PR": "0",
        "GH_CACHE_TTL_LIVE_PR": "0",
        "GH_CACHE_TTL_ISSUE": "0",
        "GH_CACHE_TTL_COMMENTS": "0",
    }
    state = tmp_path / "state"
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
    seeded = (state / "o-r-pr-9.state").read_text()
    assert seeded.strip() == ""
    assert "Fix C:" not in seeded
