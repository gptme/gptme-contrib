"""Trailer-discovered commits keep their repository identity through recording."""

from pathlib import Path
from unittest.mock import patch

import pytest

from gptme_sessions.post_session import post_session
from gptme_sessions.store import SessionStore


def test_repo_commits_recover_truncated_other_repo_commit(tmp_path: Path):
    import subprocess

    repo = tmp_path / "other"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "--allow-empty",
            "-qm",
            "feat: recovered\n\nGit-Session-Id: own",
        ],
        check=True,
    )
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    placeholder = "(commit output truncated) [lost]"
    trajectory = tmp_path / "trajectory.jsonl"
    trajectory.touch()
    signals = {
        "productive": True,
        "grade": 0.3,
        "duration_seconds": 120,
        "file_writes": [],
        "prs_created": [],
        "tool_calls": {"shell": 1},
        "error_count": 0,
        "retry_count": 0,
        "git_commits": [placeholder],
        "deliverables": [placeholder],
        "deliverable_details": [
            {
                "value": placeholder,
                "kind": "commit",
                "provenance_class": "session_committed",
                "evidence": {"repo": str(repo), "truncated_output": True},
            }
        ],
    }
    with patch("gptme_sessions.post_session.extract_from_path", return_value=signals):
        result = post_session(
            store=SessionStore(sessions_dir=tmp_path / "sessions"),
            harness="gptme",
            model="test",
            session_id="own",
            duration_seconds=120,
            trajectory_path=trajectory,
            repo_commits={"owner/other": [sha]},
        )
    assert result.record.deliverables == [sha]
    detail = result.record.deliverable_details[0]
    assert detail["sha"] == sha
    assert detail["repo"] == "owner/other"
    assert detail["provenance_class"] == "session_trailer_owned"
    assert result.record.outcome == "productive"


def test_discovery_cannot_override_foreign_trailer(tmp_path: Path):
    sha = "a" * 40
    result = post_session(
        store=SessionStore(sessions_dir=tmp_path / "sessions"),
        harness="gptme",
        model="test",
        session_id="own",
        repo_commits={"owner/other": [sha]},
        commit_trailers={sha: ["sibling"]},
    )
    assert sha not in result.record.deliverables


def test_repo_commit_without_trajectory_and_bookkeeping(tmp_path: Path):
    sha = "b" * 40
    result = post_session(
        store=SessionStore(sessions_dir=tmp_path / "sessions"),
        harness="gptme",
        model="test",
        session_id="own",
        repo_commits={"owner/other": [sha]},
        commit_files={sha: ["journal/today.md"]},
        bookkeeping_path_prefixes=("journal/",),
    )
    assert result.record.deliverables == [sha]
    assert result.record.deliverable_details[0]["repo"] == "owner/other"
    assert result.record.outcome == "productive"


@pytest.mark.parametrize("bare", [False, True])
def test_foreign_only_trajectory_is_not_productive(tmp_path: Path, bare: bool):
    sha = "c" * 40
    value = sha if bare else f"feat: sibling ({sha[:10]})"
    trajectory = tmp_path / "trajectory.jsonl"
    trajectory.touch()
    signals = {
        "session_duration_s": 120,
        "productive": True,
        "grade": 0.6,
        "git_commits": [value],
        "deliverables": [value],
        "deliverable_details": [],
        "file_writes": [],
        "error_count": 0,
        "retry_count": 0,
        "tool_calls": {"shell": 2},
    }
    with patch("gptme_sessions.post_session.extract_from_path", return_value=signals):
        result = post_session(
            store=SessionStore(sessions_dir=tmp_path / "sessions"),
            harness="gptme",
            model="test",
            session_id="own",
            duration_seconds=120,
            trajectory_path=trajectory,
            commit_trailers={sha: ["sibling"]},
        )
    assert result.record.deliverables == []
    assert result.record.outcome == "noop"
    assert result.grade < 0.6


def test_discovered_commit_already_observed_is_counted_once(tmp_path: Path):
    sha = "d" * 40
    value = f"feat: own ({sha[:10]})"
    trajectory = tmp_path / "trajectory.jsonl"
    trajectory.touch()
    signals = {
        "session_duration_s": 120,
        "productive": True,
        "grade": 0.6,
        "git_commits": [value],
        "deliverables": [value],
        "deliverable_details": [
            {
                "value": value,
                "kind": "commit",
                "sha": sha[:10],
                "subject": "feat: own",
                "provenance_class": "session_committed",
            }
        ],
        "file_writes": [],
        "error_count": 0,
        "retry_count": 0,
        "tool_calls": {"shell": 2},
    }
    with patch("gptme_sessions.post_session.extract_from_path", return_value=signals):
        result = post_session(
            store=SessionStore(sessions_dir=tmp_path / "sessions"),
            harness="gptme",
            model="test",
            session_id="own",
            duration_seconds=120,
            trajectory_path=trajectory,
            repo_commits={"owner/other": [sha]},
        )
    assert result.record.deliverables == [value]
    assert result.record.deliverable_details[0]["sha"] == sha
    assert result.record.deliverable_details[0]["repo"] == "owner/other"
