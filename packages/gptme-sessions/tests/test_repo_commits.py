"""Trailer-discovered commits keep their repository identity through recording."""

import os
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from gptme_sessions.deliverables import build_deliverable_detail
from gptme_sessions.post_session import post_session
from gptme_sessions.store import SessionStore


@pytest.fixture
def hermetic_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep fixture repos independent of the developer's git config."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _git_repo_with_commit(path: Path, message: str, remote: str | None = None) -> str:
    """Init a repo at ``path`` with a repo-local identity and one empty commit."""
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@t"], check=True)
    if remote is not None:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "--allow-empty", "-qm", message],
        check=True,
    )
    return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()


def test_repo_commits_recover_truncated_other_repo_commit(tmp_path: Path, hermetic_git: None):
    repo = tmp_path / "other"
    sha = _git_repo_with_commit(repo, "feat: recovered\n\nGit-Session-Id: own")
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


def _post_with_observed_commit(
    tmp_path: Path,
    value: str,
    evidence: dict[str, Any],
    repo_commits: dict[str, list[str]],
    commit_trailers: dict[str, list[str]] | None = None,
    kind: str = "commit",
    commit_files: dict[str, list[str]] | None = None,
):
    """Run post_session on a trajectory commit detail built by the real builder."""
    detail = build_deliverable_detail(
        value, kind=kind, provenance_class="session_committed", evidence=evidence
    )
    trajectory = tmp_path / "trajectory.jsonl"
    trajectory.touch()
    signals = {
        "session_duration_s": 120,
        "productive": True,
        "grade": 0.6,
        "git_commits": [value],
        "deliverables": [value],
        "deliverable_details": [detail],
        "file_writes": [],
        "error_count": 0,
        "retry_count": 0,
        "tool_calls": {"shell": 2},
    }
    with patch("gptme_sessions.post_session.extract_from_path", return_value=signals):
        return post_session(
            store=SessionStore(sessions_dir=tmp_path / "sessions"),
            harness="gptme",
            model="test",
            session_id="own",
            duration_seconds=120,
            trajectory_path=trajectory,
            repo_commits=repo_commits,
            commit_trailers=commit_trailers,
            commit_files=commit_files,
            bookkeeping_path_prefixes=("journal/",),
        )


@pytest.mark.parametrize(
    ("remote", "rewritten"),
    [
        ("https://github.com/ActivityWatch/aw-core.git", False),
        ("git@github.com:gptme/gptme-contrib.git", True),
    ],
)
def test_prefix_match_rewrites_only_same_repo_detail(
    tmp_path: Path, hermetic_git: None, remote: str, rewritten: bool
):
    """A short-SHA prefix match must not relabel a detail from another repo.

    The commit object exists in the checkout the trajectory committed in and
    the caller reports the same full SHA under ``gptme/gptme-contrib`` (fork
    mirror, submodule, vendored tree). Only a detail whose recorded checkout
    resolves to that slug may take its repo and the trailer-owned upgrade.
    """
    repo = tmp_path / "checkout"
    sha = _git_repo_with_commit(repo, "feat: work\n\nGit-Session-Id: own", remote=remote)
    value = f"feat: work ({sha[:10]})"
    result = _post_with_observed_commit(
        tmp_path,
        value,
        {"source": "trajectory", "tool_name": "Bash", "repo": str(repo)},
        {"gptme/gptme-contrib": [sha]},
    )
    assert result.grade == 0.6
    detail = result.record.deliverable_details[0]
    if rewritten:
        assert result.record.deliverables == [value]
        assert detail["sha"] == sha
        assert detail["repo"] == "gptme/gptme-contrib"
        assert detail["provenance_class"] == "session_trailer_owned"
    else:
        assert detail["sha"] == sha[:10]
        assert detail.get("repo") != "gptme/gptme-contrib"
        assert detail["evidence"]["repo"] == str(repo)
        assert detail["provenance_class"] == "session_committed"
        _assert_discovery_kept(result, value, sha)


def _assert_discovery_kept(result, value: str, sha: str) -> None:
    """A rejected prefix match keeps the discovery as its own deliverable."""
    assert result.record.deliverables == [value, sha]
    discovered = result.record.deliverable_details[1]
    assert discovered["sha"] == sha
    assert discovered["repo"] == "gptme/gptme-contrib"
    assert discovered["provenance_class"] == "session_trailer_owned"
    assert discovered["evidence"] == {
        "source": "caller",
        "validation": "git_session_id_trailer",
    }


@pytest.mark.parametrize(
    ("recorded", "rewritten"),
    [
        ("ActivityWatch/aw-core", False),
        ("GPTME/gptme-contrib", True),
    ],
)
def test_prefix_match_compares_slug_evidence_repo(tmp_path: Path, recorded: str, rewritten: bool):
    """A slug-shaped evidence repo is compared directly, case-insensitively."""
    sha = "9" * 40
    value = f"feat: work ({sha[:7]})"
    result = _post_with_observed_commit(
        tmp_path,
        value,
        {"source": "trajectory", "repo": recorded},
        {"gptme/gptme-contrib": [sha]},
    )
    detail = result.record.deliverable_details[0]
    assert detail["sha"] == (sha if rewritten else sha[:7])
    assert detail.get("repo") == ("gptme/gptme-contrib" if rewritten else None)
    assert detail["provenance_class"] == (
        "session_trailer_owned" if rewritten else "session_committed"
    )
    if not rewritten:
        _assert_discovery_kept(result, value, sha)


def test_prefix_match_keeps_unresolvable_checkout(tmp_path: Path, hermetic_git: None):
    """A recorded checkout with no resolvable remote cannot prove a match."""
    repo = tmp_path / "noremote"
    sha = _git_repo_with_commit(repo, "feat: work")
    value = f"feat: work ({sha[:10]})"
    result = _post_with_observed_commit(
        tmp_path,
        value,
        {"source": "trajectory", "repo": str(repo)},
        {"gptme/gptme-contrib": [sha]},
    )
    detail = result.record.deliverable_details[0]
    assert detail["sha"] == sha[:10]
    assert detail["provenance_class"] == "session_committed"
    _assert_discovery_kept(result, value, sha)


@pytest.mark.parametrize("recorded_repo", ["ActivityWatch/aw-core", "gptme/gptme-contrib"])
def test_full_sha_observation_preserves_discovered_repo(tmp_path: Path, recorded_repo: str):
    """An exact value collision cannot erase a discovery in another repo."""
    sha = "a" * 40
    result = _post_with_observed_commit(
        tmp_path,
        sha,
        {"source": "trajectory", "repo": recorded_repo},
        {"gptme/gptme-contrib": [sha]},
    )
    assert result.grade == 0.6
    details = result.record.deliverable_details
    if recorded_repo == "gptme/gptme-contrib":
        assert result.record.deliverables == [sha]
        assert details[0]["repo"] == recorded_repo
        assert details[0]["provenance_class"] == "session_trailer_owned"
    else:
        qualified = f"gptme/gptme-contrib ({sha})"
        assert result.record.deliverables == [sha, qualified]
        assert details[0]["evidence"]["repo"] == recorded_repo
        assert details[0]["provenance_class"] == "session_committed"
        assert details[1]["value"] == qualified
        assert details[1]["sha"] == sha
        assert details[1]["repo"] == "gptme/gptme-contrib"
        assert details[1]["provenance_class"] == "session_trailer_owned"
        assert details[1]["evidence"] == {
            "source": "caller",
            "validation": "git_session_id_trailer",
        }


def test_shared_prefix_is_disambiguated_by_recorded_repo(tmp_path: Path):
    sha_a = "abc1234" + "a" * 33
    sha_b = "abc1234" + "b" * 33
    value = "work (abc1234)"
    result = _post_with_observed_commit(
        tmp_path,
        value,
        {"source": "trajectory", "repo": "owner/a"},
        {"owner/a": [sha_a], "owner/b": [sha_b]},
    )
    assert result.record.deliverables == [value, sha_b]
    assert result.grade == 0.7
    observed, discovered = result.record.deliverable_details
    assert observed["sha"] == sha_a
    assert observed["repo"] == "owner/a"
    assert observed["provenance_class"] == "session_trailer_owned"
    assert discovered["sha"] == sha_b
    assert discovered["repo"] == "owner/b"
    assert discovered["evidence"]["validation"] == "git_session_id_trailer"


@pytest.mark.parametrize("trailers", [None, ["own"], ["sibling"]])
def test_mirrored_discovery_is_one_order_independent_product(tmp_path: Path, trailers):
    sha = "d" * 40
    for repos in [("org/source", "org/fork"), ("org/fork", "org/source")]:
        store = SessionStore(sessions_dir=tmp_path / repos[0])
        record = post_session(
            store=store,
            harness="gptme",
            model="test",
            session_id="own",
            repo_commits={repo: [sha, sha.upper()] for repo in repos},
            commit_trailers={sha.upper(): trailers} if trailers else None,
        ).record
        assert store.load_all()[0].deliverable_details == record.deliverable_details
        if trailers == ["sibling"]:
            assert not record.deliverables
            assert not record.deliverable_details
            continue
        assert record.deliverables == [sha]
        (detail,) = record.deliverable_details
        assert detail["sha"] == sha
        assert detail["provenance_class"] == "session_trailer_owned"
        assert "repo" not in detail
        assert detail["repo_candidates"] == ["org/fork", "org/source"]


@pytest.mark.parametrize("recorded", [None, "org/source", "ORG/FORK"])
@pytest.mark.parametrize("bare", [False, True])
def test_mirrored_observation_uses_only_recorded_repo(tmp_path: Path, recorded, bare):
    sha = "c" * 40
    value = sha if bare else f"work ({sha[:10]})"
    for repos in [("org/source", "org/fork"), ("org/fork", "org/source")]:
        result = _post_with_observed_commit(
            tmp_path, value, {"source": "trajectory", "repo": recorded}, {r: [sha] for r in repos}
        )
        assert result.record.deliverables == [value]
        (detail,) = result.record.deliverable_details
        assert detail["sha"] == sha
        assert detail["provenance_class"] == "session_trailer_owned"
        if recorded:
            assert detail["repo"] == recorded.lower()
        else:
            assert "repo" not in detail
            assert detail["repo_candidates"] == ["org/fork", "org/source"]
        assert result.signals["deliverable_details"][0]["provenance_class"] == "session_committed"


def test_unqualified_prefix_does_not_consume_two_full_shas(tmp_path: Path):
    first, second = "abc1234" + "a" * 33, "abc1234" + "b" * 33
    for repos in [{"org/a": [first], "org/b": [second]}, {"org/b": [second], "org/a": [first]}]:
        result = _post_with_observed_commit(tmp_path, "work (abc1234)", {}, repos)
        owned = [
            (d["sha"], d.get("repo"))
            for d in result.record.deliverable_details
            if d["provenance_class"] == "session_trailer_owned"
        ]
        assert result.record.deliverables == [first, second]
        assert result.grade == 0.7
        assert result.signals["git_commits"] == ["work (abc1234)"]
        assert owned == [(first, "org/a"), (second, "org/b")]
        assert result.signals["deliverables"] == ["work (abc1234)"]


def test_foreign_prefix_collision_does_not_promote_observation(tmp_path: Path):
    first, second = "abc1234" + "a" * 33, "abc1234" + "b" * 33
    for keys in [(second.upper(), second), (second, second.upper())]:
        result = _post_with_observed_commit(
            tmp_path,
            "work (abc1234)",
            {"source": "trajectory"},
            {"org/a": [first], "org/b": [second]},
            {keys[0]: ["sibling"], keys[1]: []},
        )
        assert result.record.deliverables == [first]
        (discovery,) = result.record.deliverable_details
        assert discovery["evidence"]["source"] == "caller"
        assert discovery["repo"] == "org/a"
        assert result.signals["deliverables"] == ["work (abc1234)"]


def test_mirrored_discovery_preserves_unrelated_checkout(tmp_path: Path):
    sha = "a" * 40
    result = _post_with_observed_commit(
        tmp_path,
        sha,
        {"source": "trajectory", "repo": "org/other"},
        {"org/b": [sha], "org/a": [sha]},
    )
    observed, discovery = result.record.deliverable_details
    assert observed["evidence"]["repo"] == "org/other"
    assert observed["provenance_class"] == "session_committed"
    assert "repo" not in discovery
    assert discovery["repo_candidates"] == ["org/a", "org/b"]
    assert discovery["sha"] == sha


@pytest.mark.parametrize(
    ("slugs", "expected"),
    [(["org/a", "ORG/A"], "org/a"), (["ORG/A", "org/a"], "org/a"), (["Org/A"], "Org/A")],
)
def test_case_variants_of_one_slug_are_not_mirrors(tmp_path: Path, slugs, expected):
    sha = "a" * 40
    result = _post_with_observed_commit(
        tmp_path,
        "work (aaaaaaa)",
        {},
        {slug: [sha] for slug in slugs},
    )
    (detail,) = result.record.deliverable_details
    assert detail["repo"] == expected
    assert "repo_candidates" not in detail


@pytest.mark.parametrize("sibling_repo_known", [False, True])
def test_sibling_checkout_with_shared_prefix_is_excluded(tmp_path: Path, sibling_repo_known):
    first, second = "abc1234" + "a" * 33, "abc1234" + "b" * 33
    result = _post_with_observed_commit(
        tmp_path,
        "work (abc1234)",
        {"source": "trajectory", "repo": "org/b"},
        {"org/a": [first], "org/b": [second]} if sibling_repo_known else {"org/a": [first]},
        {second: ["sibling"]},
    )
    assert result.record.deliverables == [first]
    assert result.signals["deliverables"] == ["work (abc1234)"]


@pytest.mark.parametrize("second", [None, "org/b"])
@pytest.mark.parametrize("unrelated", [False, True])
def test_mirrored_observations_resolve_together(tmp_path: Path, second, unrelated):
    sha = "a" * 40
    trajectory = tmp_path / "trajectory.jsonl"
    trajectory.touch()
    details = [
        build_deliverable_detail(
            f"work ({sha[:length]})",
            provenance_class="session_committed",
            evidence={"source": "trajectory", "repo": repo},
        )
        for length, repo in [(7, "org/a"), (10, second)]
    ]
    if unrelated:
        details.append(
            build_deliverable_detail(
                sha,
                provenance_class="session_committed",
                evidence={"source": "trajectory", "repo": "org/other"},
            )
        )
    for ordered in [details, details[::-1]]:
        values = [d["value"] for d in ordered]
        signals = {
            "deliverables": values,
            "git_commits": values,
            "file_writes": [],
            "error_count": 0,
            "retry_count": 0,
            "tool_calls": {"shell": 2},
            "deliverable_details": ordered,
            "productive": True,
            "grade": 0.6,
        }
        with patch("gptme_sessions.post_session.extract_from_path", return_value=signals):
            result = post_session(
                store=SessionStore(sessions_dir=tmp_path / "sessions"),
                harness="gptme",
                model="test",
                session_id="own",
                trajectory_path=trajectory,
                repo_commits={"org/b": [sha], "org/a": [sha]},
            )
        assert result.grade == 0.6
        products = result.record.deliverable_details
        assert len(products) == len(set(result.record.deliverables)) == 1 + int(unrelated)
        if unrelated:
            (original,) = [d for d in products if d["value"] == sha]
            assert original["evidence"]["repo"] == "org/other"
        (detail,) = [d for d in products if d["provenance_class"] == "session_trailer_owned"]
        if second:
            assert "repo" not in detail
            assert detail["repo_candidates"] == ["org/a", "org/b"]
            assert detail["evidence"]["source"] == "caller"
        else:
            assert detail["repo"] == "org/a"
            assert detail["evidence"]["repo"] == "org/a"


@pytest.mark.parametrize("length", [7, 40])
def test_sha_like_filename_cannot_consume_a_discovery(tmp_path: Path, length):
    sha = "a" * 40
    result = _post_with_observed_commit(
        tmp_path, sha[:length], {"source": "trajectory"}, {"org/a": [sha]}, kind="file"
    )
    observed, discovery = result.record.deliverable_details
    assert observed["kind"] == "file"
    assert "sha" not in observed
    assert discovery["sha"] == sha


def test_foreign_collision_preserves_own_checkout_observation(tmp_path: Path):
    first, second = "abc1234" + "a" * 33, "abc1234" + "b" * 33
    evidence = {"source": "trajectory", "repo": "org/a"}
    result = _post_with_observed_commit(
        tmp_path,
        "work (abc1234)",
        evidence,
        {"org/a": [first], "org/b": [second]},
        {second: ["sibling"]},
    )
    (detail,) = result.record.deliverable_details
    assert detail["value"] == "work (abc1234)"
    assert detail["sha"] == first
    assert detail["evidence"] == evidence
    assert result.grade == 0.6


def test_shared_prefix_grades_bookkeeping_by_full_identity(tmp_path: Path):
    first, second = "abc1234" + "a" * 33, "abc1234" + "b" * 33
    result = _post_with_observed_commit(
        tmp_path,
        "work (abc1234)",
        {},
        {"org/a": [first], "org/b": [second]},
        commit_files={first: ["journal/a.md"], second: ["journal/b.md"]},
    )
    assert result.record.deliverables == [first, second]
    assert result.grade == 0.4  # two file writes
    assert result.signals["git_commits"] == ["work (abc1234)"]


@pytest.mark.parametrize("length", [7, 10, 40])
@pytest.mark.parametrize("checkout", ["org/fork", "org/source"])
def test_grade_counts_one_object_across_checkouts(tmp_path: Path, length, checkout):
    sha = "abc1234" + "a" * 33
    value = f"work ({sha[:length]})"
    result = _post_with_observed_commit(
        tmp_path, value, {"source": "trajectory", "repo": checkout}, {"org/source": [sha]}
    )
    assert result.grade == 0.6
    assert result.signals["git_commits"] == [value]
    if checkout != "org/source":
        assert result.record.deliverables == [value, sha]


def test_strip_excluded_deliverables_rederives_category():
    """AI-review P2 on #3334: the category must not survive the commits it was voted on."""
    from gptme_sessions.repo_commits import strip_excluded_deliverables

    commit = "feat(sessions): add thing (abc1234)"
    result = {
        "git_commits": [commit, "fix(sessions): other thing (abc1234)"],
        "deliverables": ["abc1234"],
        "deliverable_details": [],
        "file_writes": [],
        "error_count": 0,
        "retry_count": 0,
        "tool_calls": {},
        "inferred_category": "code",
    }
    stripped = strip_excluded_deliverables(["abc1234"], result)
    assert stripped["git_commits"] == []
    assert stripped["inferred_category"] is None
