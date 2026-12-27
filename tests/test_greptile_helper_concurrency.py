"""Concurrent-run tests for scripts/github/greptile-helper.sh.

Kept apart from test_greptile_helper.py, which is over the file-size ratchet.
Reuses its fake gh stub and fixture builders.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_greptile_helper import (  # type: ignore[import-not-found]  # noqa: E402
    FAKE_GH,
    SCRIPT,
    _iso_ago,
    _make_commit,
    _make_greptile_comment,
)

# --- Concurrent triggers -------------------------------------------------------
#
# Invariant (the reason the helper exists): N sessions that fire `trigger` for
# the same PR at the same time post exactly one `@greptileai review`.
# Incident 2026-03-18 (gptme-agent-template#72/#73): every session saw 0 trigger
# comments, so every session posted. Two independent guards cover it: the flock
# (overlapping runs) and the local trigger-timestamp file (sequential runs that
# beat GitHub's comments-API propagation delay). Every earlier test runs the
# helper once, so neither guard was exercised against a real second process.


def _spawn_helper(
    tmp_path: Path,
    fixture: dict[str, object],
    *,
    extra_env: dict[str, str] | None = None,
    repo: str = "gptme/gptme",
) -> subprocess.Popen[str]:
    """Start `trigger` against a fixture; all callers share tmp_path as TMPDIR."""
    fixture_path = tmp_path / "fixture.json"
    if not fixture_path.exists():
        fixture_path.write_text(json.dumps(fixture))
    fake_gh = tmp_path / "gh"
    if not fake_gh.exists():
        fake_gh.write_text(FAKE_GH)
        fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)
    env = os.environ.copy()
    # An agent's shell may export its live state file, which can pause any repo.
    env.pop("GREPTILE_AVAILABILITY_FILE", None)
    env["GH_FIXTURE"] = str(fixture_path)
    env["GH_LOG"] = str(tmp_path / "gh-log.json")
    env["GH_CALLS"] = str(tmp_path / "gh-calls.jsonl")
    env["GITHUB_AUTHOR"] = "test-user"
    env["PATH"] = f"{tmp_path}:{env['PATH']}"
    env["TMPDIR"] = str(tmp_path)  # shared: lock and timestamp files must collide
    env.update(extra_env or {})
    return subprocess.Popen(
        ["bash", str(SCRIPT), "trigger", repo, str(fixture["pr_number"])],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _posted_triggers(tmp_path: Path) -> int:
    """Number of comment POSTs the fake gh saw (its GH_LOG keeps only the last)."""
    calls = tmp_path / "gh-calls.jsonl"
    if not calls.exists():
        return 0
    posts = 0
    for line in calls.read_text().splitlines():
        argv = json.loads(line)
        if (
            argv[:1] == ["api"]
            and any(a.endswith("/comments") for a in argv)
            and any(str(a).startswith("body=") for a in argv)
        ):
            posts += 1
    return posts


def _rereview_needed_fixture(pr_number: int) -> dict[str, object]:
    """Reviewed an hour ago, new commit since, no trigger yet: one post is due."""
    return {
        "pr_number": pr_number,
        "raw_comments": [
            _make_greptile_comment(
                4,
                reviewed_at=_iso_ago(minutes=90),
                updated_at=_iso_ago(minutes=60),
            ),
        ],
        "raw_commits": [_make_commit(_iso_ago(minutes=10))],
        "raw_pr": {"created_at": _iso_ago(minutes=180)},
        "bot_reaction_count": 0,
    }


def _wait_for_post(tmp_path: Path, *, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _posted_triggers(tmp_path) >= 1:
            return
        time.sleep(0.05)
    raise AssertionError("first helper never reached its comment POST")


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock not installed")
def test_overlapping_triggers_are_serialized_by_flock(tmp_path: Path):
    """A second trigger started while the first is mid-post must not post.

    The first helper is held inside its POST (GH_POST_RELEASE) after taking the
    lock but before writing the local timestamp, so the timestamp guard cannot
    help: only the flock can stop the second helper.
    """
    fixture = _rereview_needed_fixture(8801)
    release = tmp_path / "release-post"
    first = _spawn_helper(
        tmp_path, fixture, extra_env={"GH_POST_RELEASE": str(release)}
    )
    procs = [first]
    try:
        _wait_for_post(tmp_path)
        second = _spawn_helper(tmp_path, fixture)
        procs.append(second)
        second_out, second_err = second.communicate(timeout=20)
        # Only this test can release the winner, regardless of runner speed.
        assert first.poll() is None, "winner should remain blocked inside its POST"
        release.touch()
        first_out, first_err = first.communicate(timeout=30)
    finally:
        # Release even on assertion/timeout, so no fake gh child is left waiting.
        release.touch()
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)

    assert first.returncode == 0, f"stderr: {first_err}"
    assert "Re-triggered successfully" in first_out
    assert second.returncode == 0, f"stderr: {second_err}"
    assert "Another session is handling" in second_out
    assert "Re-triggered successfully" not in second_out
    assert _posted_triggers(tmp_path) == 1


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock not installed")
def test_burst_of_concurrent_triggers_posts_exactly_once(tmp_path: Path):
    """Six simultaneous triggers, no artificial delay: whatever the interleaving
    (flock loser, or a later run that sees the local timestamp), one post."""
    fixture = _rereview_needed_fixture(8802)
    procs = [_spawn_helper(tmp_path, fixture) for _ in range(6)]
    outputs = []
    try:
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            outputs.append((proc.returncode, out, err))
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()

    for code, _out, err in outputs:
        assert code == 0, f"stderr: {err}"
    assert sum("Re-triggered successfully" in out for _c, out, _e in outputs) == 1
    assert _posted_triggers(tmp_path) == 1
