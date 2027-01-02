"""A late, capped or failed comment read must not hide a reply on an assigned issue."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "scripts/github/activity-gate.sh"
ME = "test-author"

# "listed" is the comment count in the issue list (capped at 100, as in gh);
# "rest" is who wrote the comments that the comments endpoint returns.
FAKE_GH = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
world = json.loads(Path(os.environ["WORLD"]).read_text())
if args[:2] == ["issue", "list"]:
    if world.get("list_fails"):
        raise SystemExit(1)
    print(json.dumps([{
        "number": 7,
        "title": "Please help",
        "updatedAt": world["updated_at"],
        "comments": [{"body": "x"}] * min(world["listed"], 100),
    }]))
elif args[:2] in (["pr", "list"], ["run", "list"]):
    print("[]")
elif args[0] == "api" and "/comments" in args[1]:
    with Path(os.environ["COMMENT_READS"]).open("a") as f:
        f.write("read\n")
    if world.get("comments_fail"):
        raise SystemExit(1)
    print(json.dumps([{"id": i, "user": {"login": a}} for i, a in enumerate(world["rest"])]))
elif args[0] == "api" and args[1].endswith("/issues/7"):
    print(world.get("opened_by", "maintainer"))
elif args[0] == "api" and "notifications" in args[1]:
    pass
elif args[0] == "api":
    print("[]")
else:
    raise SystemExit(f"unexpected gh call: {args}")
"""


class Gate:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.world = tmp_path / "world.json"
        self.reads = tmp_path / "reads"
        self.reads.touch()
        self.cache = tmp_path / "cache"
        self.state_file = tmp_path / "state" / "o-r-issue-7.state"
        gh = tmp_path / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)

    def scan(self, listed: int, rest: list[str], stamp: str = "08:00", **extra) -> bool:
        """Run the gate once; True when it reports the issue."""
        self.world.write_text(
            json.dumps(
                {
                    "listed": listed,
                    "rest": rest,
                    "updated_at": f"2026-12-30T{stamp}:00Z",
                    **extra,
                }
            )
        )
        command = [str(GATE), "--author", ME, "--repo", "o/r"]
        command += ["--state-dir", str(self.tmp_path / "state"), "--format", "jsonl"]
        result = subprocess.run(
            command,
            env={
                **os.environ,
                "PATH": f"{self.tmp_path}:{os.environ['PATH']}",
                "WORLD": str(self.world),
                "COMMENT_READS": str(self.reads),
                "GH_CACHE_DIR": str(self.cache),
                "GH_CACHE_TTL_COMMENTS": "180",
                "ACTIVITY_GATE_BYPASS_COMMENTS_CACHE": "0",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode in (0, 1), result.stderr
        items = [json.loads(line)["type"] for line in result.stdout.splitlines()]
        assert items in ([], ["assigned_issue"])
        return bool(items)

    def read_count(self) -> int:
        return len(self.reads.read_text().splitlines())


@pytest.fixture
def gate(tmp_path: Path) -> Gate:
    return Gate(tmp_path)


def test_late_comments_read_does_not_hide_the_reply(gate):
    """The list already counts the reply, the comments endpoint doesn't show it yet."""
    assert not gate.scan(1, [ME])
    assert not gate.scan(2, [ME], "08:01")
    # Same list answer, within both the cache TTL and the one-hour cooldown.
    assert gate.scan(2, [ME, "maintainer"], "08:01")
    # Reported once: the cooldown works again from here.
    assert not gate.scan(2, [ME, "maintainer"], "08:01")


def test_late_empty_comments_read_does_not_hide_the_first_reply(gate):
    """With no comments shown, the issue's own author counts as the last speaker."""
    assert not gate.scan(1, [], opened_by=ME)
    assert gate.scan(1, ["maintainer"], opened_by=ME)


def test_only_a_complete_read_is_cached(gate):
    gate.scan(2, [ME])
    gate.scan(2, [ME])
    assert gate.read_count() == 2
    gate.scan(2, [ME, ME])
    gate.scan(2, [ME, ME])
    assert gate.read_count() == 3


def test_reply_past_the_list_cap_in_the_same_second(gate):
    """From 100 comments on, neither the listed count nor updatedAt moves."""
    assert not gate.scan(100, [ME] * 100)
    assert gate.scan(101, [ME] * 100 + ["maintainer"])


@pytest.mark.parametrize("opened_by", [ME, "maintainer"])
def test_failed_comments_read_is_retried(gate, opened_by):
    """A failed read must not fall back to the issue's author as last speaker."""
    assert not gate.scan(1, [], comments_fail=True, opened_by=opened_by)
    assert not gate.state_file.exists()
    assert gate.scan(1, ["maintainer"], opened_by=opened_by)


def test_failed_issue_list_is_retried(gate):
    assert not gate.scan(1, ["maintainer"], list_fails=True)
    assert not gate.state_file.exists()
    assert gate.scan(1, ["maintainer"])


def test_cached_comments_expire(gate):
    gate.scan(1, [ME])
    gate.scan(1, [ME])
    assert gate.read_count() == 1
    (entry,) = gate.cache.glob("comments-validated-o__r-7.json")
    old = time.time() - 181
    os.utime(entry, (old, old))
    gate.scan(1, [ME])
    assert gate.read_count() == 2
