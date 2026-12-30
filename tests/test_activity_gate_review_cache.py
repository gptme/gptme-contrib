"""Review decisions must not promote a stale comments snapshot into state."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from tests.test_activity_gate_greptile_dark import (
    TEST_HEAD_SHA,
    TEST_REPO,
    _bob_ai_review_comment,
    _greptile_items,
    _pr,
    _run_gate,
    _state_file,
)
from tests.test_activity_gate_merge_permission import _run_gate as _run_merge_gate


def _greptile_comment(score: int) -> dict:
    return {
        "id": 222,
        "user": {"login": "greptile-app[bot]"},
        "body": f"Score: {score}/5\nLast reviewed commit: https://github.com/{TEST_REPO}/commit/{TEST_HEAD_SHA}",
    }


@pytest.mark.parametrize("comments_ttl", ["0", "180"])
@pytest.mark.parametrize("change", ["greptile_score", "ai_verdict", "dark_resolved"])
def test_review_refresh_ignores_warm_comments_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, comments_ttl: str, change: str
) -> None:
    """Restart the real CLI after a review edit with a warm, old disk snapshot."""
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("GH_CACHE_DIR", str(cache))
    monkeypatch.setenv("GH_CACHE_TTL_COMMENTS", comments_ttl)
    monkeypatch.setenv("GH_CACHE_TTL_PR", "0")
    monkeypatch.setenv("GH_CACHE_TTL_LIVE_PR", "0")
    monkeypatch.setenv("ACTIVITY_GATE_BYPASS_COMMENTS_CACHE", "0")
    state_dir = tmp_path / "state"
    if change == "greptile_score":
        old = [_greptile_comment(5)]
        new = [_greptile_comment(2)]
    elif change == "ai_verdict":
        old = [_greptile_comment(5), _bob_ai_review_comment(TEST_HEAD_SHA, score=5)]
        new = [_greptile_comment(5), _bob_ai_review_comment(TEST_HEAD_SHA, score=3)]
    else:
        old = [_bob_ai_review_comment(TEST_HEAD_SHA, score=3)]
        new = [_bob_ai_review_comment(TEST_HEAD_SHA, score=5)]
    fixture = {"prs": [_pr()], "comments": old}
    first = _run_gate(tmp_path, fixture, state_dir=state_dir)
    assert first.returncode in (0, 1), first.stderr
    # Expire only the hourly review state. A separate caller can have just
    # populated the shorter comments cache with the old review snapshot.
    fields = _state_file(state_dir).read_text().strip().split(":")
    fields[1] = str(int(time.time()) - 3601)
    _state_file(state_dir).write_text(":".join(fields) + "\n")
    (cache / "comments-testorg__testrepo-42.json").write_text(json.dumps(old))
    fixture["comments"] = new
    second = _run_gate(tmp_path, fixture, state_dir=state_dir)
    assert second.returncode in (0, 1), second.stderr
    fields = _state_file(state_dir).read_text().strip().split(":")
    items = _greptile_items(second)
    if change == "greptile_score":
        assert fields[0] == "2", second.stdout
        assert any(item["type"] == "reviewer_needs_fix" for item in items)
    elif change == "ai_verdict":
        assert fields[3] == "dirty", second.stdout
        assert any(item["type"] == "reviewer_needs_fix" for item in items)
    else:
        assert fields[3] == "clean", second.stdout
        assert items == []


@pytest.mark.parametrize("comments_ttl", ["0", "180"])
def test_deleted_handoff_after_preview_does_not_arm_merge_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, comments_ttl: str
) -> None:
    """Markdown preview must not lend a deleted handoff to JSONL dispatch."""
    monkeypatch.setenv("GH_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("GH_CACHE_TTL_COMMENTS", comments_ttl)
    monkeypatch.setenv("ACTIVITY_GATE_BYPASS_COMMENTS_CACHE", "0")
    state_dir = tmp_path / "state"
    marker = tmp_path / "comment-marker"
    comments = [
        {
            "id": 9001,
            "user": {"login": "test-author", "type": "User"},
            "body": "CI-green and mergeable — waiting only on a maintainer click.",
        }
    ]
    preview = _run_merge_gate(
        tmp_path,
        state_dir,
        can_merge="true",
        marker=marker,
        comments=comments,
        fmt="markdown",
    )
    assert preview.returncode in (0, 1), preview.stderr
    assert not list(state_dir.glob("*-merge-ready.state"))
    dispatch = _run_merge_gate(
        tmp_path,
        state_dir,
        can_merge="true",
        marker=marker,
        comments=[],
        fmt="jsonl",
    )
    assert dispatch.returncode in (0, 1), dispatch.stderr
    items = [json.loads(line) for line in dispatch.stdout.splitlines()]
    assert any(item["type"] == "merge_ready" for item in items), dispatch.stdout
    assert not marker.exists()
