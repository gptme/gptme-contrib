"""A foreign Git-Session-Id trailer beats trajectory-observed (gptme/gptme-contrib#3218)."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from gptme_sessions.post_session import post_session
from gptme_sessions.store import SessionStore

_post_session_mod = sys.modules["gptme_sessions.post_session"]


def _signals(commits: list[str]) -> dict:
    return {
        "session_duration_s": 1500,
        "productive": True,
        "grade": 0.6,
        "inferred_category": "code",
        "deliverables": list(commits),
        "deliverable_details": [
            {"value": v, "kind": "commit", "provenance_class": "session_committed"} for v in commits
        ],
        "git_commits": list(commits),
        "file_writes": [],
        "error_count": 0,
        "retry_count": 0,
        "tool_calls": {"Bash": 40},
    }


def test_post_session_foreign_trailer_beats_trajectory_observed(tmp_path: Path):
    """A scraped commit whose trailer names another session is not credited (#3218)."""
    store = SessionStore(sessions_dir=tmp_path)
    fake_traj = tmp_path / "trajectory.jsonl"
    fake_traj.write_text("")
    own_sha = "abc1234567890abcdef1234567890abcdef1234"
    foreign_sha = "def4567890abcdef1234567890abcdef1234567"
    untagged_sha = "0123456789abcdef0123456789abcdef01234567"
    own, foreign, untagged = (
        f"feat: mine ({own_sha[:10]})",
        f"docs(journal): 84c7 sibling ({foreign_sha[:10]})",
        f"fix: no hook ({untagged_sha[:10]})",
    )
    signals = _signals([own, foreign, untagged])
    with patch.object(_post_session_mod, "extract_from_path", return_value=signals):
        result = post_session(
            store=store,
            harness="claude-code",
            model="claude-sonnet-5-5",
            session_id="21e9",
            duration_seconds=1500,
            trajectory_path=fake_traj,
            deliverables=[own_sha, foreign_sha],
            commit_trailers={own_sha: ["21e9"], foreign_sha: ["84c7"]},
        )

    assert foreign not in result.record.deliverables
    assert foreign_sha not in result.record.deliverables
    assert own in result.record.deliverables
    assert untagged in result.record.deliverables
    assert foreign not in [d["value"] for d in result.record.deliverable_details]
    # Persisted so a later sync, which sees no trailer data, cannot re-add it.
    assert foreign in result.record.foreign_deliverables


@pytest.mark.parametrize("other_evidence", [None, "owned", "untagged", "url"])
def test_foreign_caller_sha_cannot_make_noop_trajectory_format_blind(
    tmp_path: Path, other_evidence: str | None
):
    """Rejected sibling commits cannot downgrade a duration-reliable noop."""
    store = SessionStore(sessions_dir=tmp_path)
    fake_traj = tmp_path / "trajectory.jsonl"
    fake_traj.write_text("")
    foreign_sha = "def4567890abcdef1234567890abcdef1234567"
    own_sha = "abc1234567890abcdef1234567890abcdef1234"
    other = {
        "owned": own_sha,
        "untagged": "0123456789abcdef0123456789abcdef01234567",
        "url": "https://github.com/gptme/gptme-contrib/pull/3220",
    }.get(other_evidence)
    signals = _signals([])
    signals.update(productive=False, grade=0.0, tool_calls={})
    with patch.object(_post_session_mod, "extract_from_path", return_value=signals):
        result = post_session(
            store=store,
            harness="claude-code",
            model="claude-sonnet-5-5",
            session_id="21e9",
            duration_seconds=1500,
            trajectory_path=fake_traj,
            deliverables=[foreign_sha, other] if other else [foreign_sha],
            commit_trailers={foreign_sha: ["84c7"], own_sha: ["21e9"]},
        )

    assert foreign_sha not in result.record.deliverables
    assert result.record.unknown_reason is None
    if other:
        assert other in result.record.deliverables
        assert result.record.outcome == "productive"
        assert result.record.outcome_flip_reason == "format_blind_trajectory_caller_deliverables"
    else:
        assert result.record.deliverables == []
        assert result.record.outcome == "noop"
        assert result.record.outcome_flip_reason is None


@pytest.mark.parametrize(
    "trajectory",
    ["foreign_only", "foreign_with_file", "foreign_with_url", "empty", "unreliable", "missing"],
)
@pytest.mark.parametrize("has_other_caller_commits", [False, True])
def test_foreign_caller_sha_cannot_return_through_fallback(
    tmp_path: Path, trajectory: str, has_other_caller_commits: bool
):
    """The caller's shared git range cannot restore a known sibling commit."""
    store = SessionStore(sessions_dir=tmp_path)
    fake_traj = tmp_path / "trajectory.jsonl"
    fake_traj.write_text("")
    foreign_sha = "def4567890abcdef1234567890abcdef1234567"
    own_sha = "abc1234567890abcdef1234567890abcdef1234"
    untagged_sha = "0123456789abcdef0123456789abcdef01234567"
    foreign = f"docs: sibling ({foreign_sha[:10]})"
    signals = _signals([foreign] if trajectory.startswith("foreign_") else [])
    if trajectory == "foreign_with_file":
        signals["deliverables"].append("src/owned.py")
    elif trajectory == "foreign_with_url":
        signals["deliverables"].append("https://github.com/gptme/gptme-contrib/pull/3220")
    if trajectory == "unreliable":
        signals.update(productive=False, session_duration_s=1)
    with patch.object(_post_session_mod, "extract_from_path", return_value=signals):
        result = post_session(
            store=store,
            harness="claude-code",
            model="claude-sonnet-5-5",
            session_id="21e9",
            duration_seconds=1500,
            trajectory_path=None if trajectory == "missing" else fake_traj,
            deliverables=[foreign_sha, own_sha, untagged_sha]
            if has_other_caller_commits
            else [foreign_sha],
            commit_trailers={foreign_sha: ["84c7"], own_sha: ["21e9"]},
        )

    assert foreign_sha not in result.record.deliverables
    assert foreign not in result.record.deliverables
    if has_other_caller_commits:
        assert own_sha in result.record.deliverables
        if trajectory.startswith("foreign_"):
            assert untagged_sha not in result.record.deliverables
            assert untagged_sha not in [d["value"] for d in result.record.deliverable_details]
            own_detail = next(d for d in result.record.deliverable_details if d["value"] == own_sha)
            assert own_detail["provenance_class"] == "session_trailer_owned"
        else:
            assert untagged_sha in result.record.deliverables
    elif trajectory == "foreign_with_file":
        assert result.record.deliverables == ["src/owned.py"]
    elif trajectory == "foreign_with_url":
        assert result.record.deliverables == ["https://github.com/gptme/gptme-contrib/pull/3220"]
    else:
        assert result.record.deliverables == []
    assert foreign_sha not in [d["value"] for d in result.record.deliverable_details]
    assert foreign not in [d["value"] for d in result.record.deliverable_details]


def test_native_id_trailer_is_owned_not_foreign(tmp_path: Path):
    """The hook's harness-native fallback trailer is this session's own commit.

    When the launcher mapping is missing at commit time the hook writes the
    Claude Code session UUID; that must not strip the session's own credit.
    """
    store = SessionStore(sessions_dir=tmp_path)
    fake_traj = tmp_path / "trajectory.jsonl"
    fake_traj.write_text("")
    own_sha = "abc1234567890abcdef1234567890abcdef1234"
    missed_sha = "fedcba9876543210fedcba9876543210fedcba98"
    foreign_sha = "def4567890abcdef1234567890abcdef1234567"
    own = f"feat: mine ({own_sha[:10]})"
    foreign = f"fix: sibling ({foreign_sha[:10]})"
    signals = _signals([own, foreign])
    native = "0f2c9a1e-1111-4222-8333-944455556666"
    with patch.object(_post_session_mod, "extract_from_path", return_value=signals):
        result = post_session(
            store=store,
            harness="claude-code",
            model="claude-sonnet-5-5",
            session_id="21e9",
            harness_session_id=native,
            duration_seconds=1500,
            trajectory_path=fake_traj,
            deliverables=[own_sha, missed_sha, foreign_sha],
            commit_trailers={
                own_sha: [native.upper()],
                missed_sha: [native],
                foreign_sha: ["9e9e9e9e-0000-4000-8000-000000000000"],
            },
        )

    credited = " ".join(result.record.deliverables)
    assert own_sha[:10] in credited
    assert missed_sha[:10] in credited
    assert foreign_sha[:10] not in credited


def test_codex_thread_id_trailer_is_owned_via_rollout_name(tmp_path: Path):
    """Unmapped Codex commits carry CODEX_THREAD_ID, the rollout filename's id."""
    store = SessionStore(sessions_dir=tmp_path)
    thread = "01a226eb-2cd4-73e2-a891-af783146e6b8"
    rollout = tmp_path / f"rollout-2026-12-14T10-00-00-{thread}.jsonl"
    rollout.write_text("")
    sha = "abc1234567890abcdef1234567890abcdef1234"
    with patch.object(_post_session_mod, "extract_from_path", return_value=_signals([])):
        result = post_session(
            store=store,
            harness="codex",
            model="gpt-6.1",
            session_id="bob-codex-1",
            duration_seconds=1500,
            trajectory_path=rollout,
            deliverables=[sha],
            commit_trailers={sha: [thread]},
        )
    assert sha[:10] in " ".join(result.record.deliverables)


def test_inherited_cc_session_id_env_is_not_an_alias(tmp_path: Path, monkeypatch):
    """A nested worker's inherited CC_SESSION_ID names the outer session."""
    monkeypatch.setenv("CC_SESSION_ID", "outer-uuid")
    store = SessionStore(sessions_dir=tmp_path)
    fake_traj = tmp_path / "trajectory.jsonl"
    fake_traj.write_text("")
    sha = "abc1234567890abcdef1234567890abcdef1234"
    with patch.object(_post_session_mod, "extract_from_path", return_value=_signals([])):
        result = post_session(
            store=store,
            harness="claude-code",
            model="claude-sonnet-5-5",
            session_id="nested-1",
            duration_seconds=1500,
            trajectory_path=fake_traj,
            deliverables=[sha],
            commit_trailers={sha: ["outer-uuid"]},
        )
    assert sha[:10] not in " ".join(result.record.deliverables)
