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
    # The exclusion regrades a copy: PostSessionResult.signals stays the raw
    # extractor dict, so callers cannot observe a rewritten signal payload.
    assert result.signals == signals
    assert signals["git_commits"] == [value]
    assert signals["productive"] is True


def test_discovered_commit_with_alias_trailer_is_not_foreign(tmp_path: Path):
    """A discovery whose trailer names the harness-native id is own work.

    ``classify_commit_ownership`` needs the same alias set the trajectory path
    uses, or a commit this session made under its native id is dropped as
    explicitly foreign and never reaches deliverables or the grade.
    """
    sha = "e" * 40
    result = post_session(
        store=SessionStore(sessions_dir=tmp_path / "sessions"),
        harness="claude-code",
        model="test",
        session_id="own",
        harness_session_id="native-abc",
        repo_commits={"owner/other": [sha]},
        commit_trailers={sha: ["native-abc"]},
    )
    assert result.record.deliverables == [sha]
    assert result.record.deliverable_details[0]["repo"] == "owner/other"
    assert result.record.outcome == "productive"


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


def test_discovery_cannot_override_mixed_case_foreign_trailer(tmp_path: Path):
    """Trailer keys arrive in either case; a mixed-case key still proves foreign."""
    sha = "f" * 40
    result = post_session(
        store=SessionStore(sessions_dir=tmp_path / "sessions"),
        harness="gptme",
        model="test",
        session_id="own",
        repo_commits={"owner/other": [sha]},
        commit_trailers={sha.upper(): ["sibling"]},
    )
    assert sha not in result.record.deliverables


def test_foreign_exclusion_regrades_with_inferred_category(tmp_path: Path):
    """The exclusion regrade keeps the inferred category's non-commit floor."""
    sha = "e" * 40
    trajectory = tmp_path / "trajectory.jsonl"
    trajectory.touch()
    signals = {
        "session_duration_s": 120,
        "productive": True,
        "grade": 0.6,
        "inferred_category": "triage",
        "git_commits": [sha],
        "deliverables": [sha],
        "deliverable_details": [],
        "file_writes": [],
        "error_count": 0,
        "retry_count": 0,
        "tool_calls": {"shell": 1},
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
    assert result.record.outcome == "noop"
    # Tool-active triage with no remaining writes floors at 0.35, not 0.25.
    assert result.grade == 0.35


def test_discovered_commit_counts_on_unreliable_trajectory(tmp_path: Path):
    """Discovery is trailer-verified, so it earns trailer credit on fallback too."""
    from gptme_sessions.signals import grade_signals

    sha = "1" * 40
    trajectory = tmp_path / "trajectory.jsonl"
    trajectory.touch()
    signals = {
        "session_duration_s": 10,
        "productive": True,
        "grade": 0.25,
        "git_commits": [],
        "deliverables": [],
        "deliverable_details": [],
        "file_writes": [],
        "error_count": 0,
        "retry_count": 0,
        "tool_calls": {"shell": 1},
    }
    with patch("gptme_sessions.post_session.extract_from_path", return_value=signals):
        result = post_session(
            store=SessionStore(sessions_dir=tmp_path / "sessions"),
            harness="gptme",
            model="test",
            session_id="own",
            duration_seconds=600,
            trajectory_path=trajectory,
            repo_commits={"owner/other": [sha]},
        )
    assert result.record.deliverables == [sha]
    assert result.record.deliverable_details[0]["provenance_class"] == "session_trailer_owned"
    assert result.record.deliverable_details[0]["repo"] == "owner/other"
    expected = {
        "session_duration_s": 10,
        "productive": True,
        "grade": 0.25,
        "git_commits": [f"(trailer-owned) ({sha[:12]})"],
        "deliverables": [],
        "file_writes": [],
        "error_count": 0,
        "retry_count": 0,
        "tool_calls": {"shell": 1},
    }
    assert result.grade == round(grade_signals(expected), 4)


@pytest.mark.parametrize("discover_own", [False, True])
@pytest.mark.parametrize("foreign_bookkeeping", [False, True])
def test_foreign_exclusion_survives_later_regrades(
    tmp_path: Path, discover_own: bool, foreign_bookkeeping: bool
):
    """Bookkeeping and trailer regrades must not resurrect excluded commits."""
    from gptme_sessions.signals import grade_signals

    foreign_sha = "a" * 40
    own_sha = "b" * 40
    value = f"feat: sibling ({foreign_sha[:10]})"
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
            commit_trailers={foreign_sha: ["sibling"]},
            repo_commits={"owner/other": [own_sha]} if discover_own else None,
            commit_files={foreign_sha: ["journal/today.md"]} if foreign_bookkeeping else None,
            bookkeeping_path_prefixes=("journal/",),
        )
    expected_signals = dict(signals)
    expected_signals["git_commits"] = [f"(trailer-owned) ({own_sha[:12]})"] if discover_own else []
    assert result.grade == round(grade_signals(expected_signals), 4)
    assert result.record.deliverables == ([own_sha] if discover_own else [])
    assert result.record.outcome == ("productive" if discover_own else "noop")
    assert result.signals == signals
