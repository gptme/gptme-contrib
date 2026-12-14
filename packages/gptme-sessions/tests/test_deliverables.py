from gptme_sessions.deliverables import (
    build_deliverable_detail,
    classify_commit_ownership,
    parse_commit_deliverable,
    project_deliverable_details,
)
import pytest


def test_classify_commit_ownership_trajectory_beats_missing_trailer():
    sha = "abc1234567890abcdef1234567890abcdef1234"
    assert classify_commit_ownership(sha, traj_sha_prefixes={"abc1234"}) == "trajectory_observed"


def test_classify_commit_ownership_trailer_match_is_owned():
    sha = "abc1234567890abcdef1234567890abcdef1234"
    assert (
        classify_commit_ownership(sha, session_id="73be", trailer_ids=["73be"])
        == "session_trailer_owned"
    )


def test_classify_commit_ownership_trailer_match_is_case_insensitive():
    sha = "abc1234567890abcdef1234567890abcdef1234"
    assert (
        classify_commit_ownership(sha, session_id="Session-Mine", trailer_ids=["session-mine"])
        == "session_trailer_owned"
    )


def test_classify_commit_ownership_other_trailer_is_foreign():
    sha = "abc1234567890abcdef1234567890abcdef1234"
    assert (
        classify_commit_ownership(sha, session_id="73be", trailer_ids=["6869"])
        == "explicitly_foreign"
    )


def test_classify_commit_ownership_untagged_is_ambiguous():
    sha = "b59e7f7f48353205eb6adbde9f06094b9dbf9f35"
    assert classify_commit_ownership(sha, session_id="73be") == "ambiguous"


def test_build_deliverable_detail_allows_explicit_kind_override():
    detail = build_deliverable_detail(
        "fix: ship thing (abc1234)",
        kind="commit",
        provenance_class="session_committed",
        evidence={"source": "trajectory", "tool_name": "shell"},
    )

    assert detail == {
        "value": "fix: ship thing (abc1234)",
        "kind": "commit",
        "provenance_class": "session_committed",
        "evidence": {"source": "trajectory", "tool_name": "shell"},
        "sha": "abc1234",
        "subject": "fix: ship thing",
    }


def test_project_deliverable_details_gap_fills_missing_entries():
    details = project_deliverable_details(
        ["src/app.py", "abc1234567890abcdef1234567890abcdef1234"],
        {
            "src/app.py": build_deliverable_detail(
                "src/app.py",
                provenance_class="tool_authored",
                evidence={"source": "trajectory", "tool_name": "Write"},
            )
        },
        fallback_evidence={"source": "projection_fallback"},
    )

    assert details == [
        {
            "value": "src/app.py",
            "kind": "file",
            "provenance_class": "tool_authored",
            "evidence": {"source": "trajectory", "tool_name": "Write"},
        },
        {
            "value": "abc1234567890abcdef1234567890abcdef1234",
            "kind": "commit",
            "provenance_class": "fallback_observed",
            "evidence": {"source": "projection_fallback"},
            "sha": "abc1234567890abcdef1234567890abcdef1234",
        },
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("ABC1234567", ("abc1234567", None)),
        ("docs(voice): x (y) (ABC1234567)", ("abc1234567", "docs(voice): x (y)")),
        ("(commit output truncated) (abc1234567)", ("abc1234567", None)),
        ("merge-commit (abc1234)", ("abc1234", None)),
        ("(commit output truncated) [odT6YrUQ]", (None, None)),
        ("src/app.py", (None, None)),
        ("", (None, None)),
    ],
)
def test_parse_commit_deliverable(value, expected):
    assert parse_commit_deliverable(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "fix: thing ( abc1234 )",
        "fix: thing (abc1234 )",
        "fix: thing ( abc1234)",
        "fix: thing (\tABC1234\t)",
    ],
)
@pytest.mark.parametrize("kind", [None, "commit"])
def test_commit_detail_normalizes_parenthesized_sha(value, kind):
    detail = build_deliverable_detail(
        value,
        kind=kind,
        provenance_class="session_committed",
        evidence={"source": "trajectory"},
    )

    assert detail["kind"] == "commit"
    assert detail["sha"] == "abc1234"
    assert detail["subject"] == "fix: thing"
    assert detail["value"] == value


@pytest.mark.parametrize("kind", [None, "merge_commit"])
@pytest.mark.parametrize("subject", [None, "Merge pull request #42"])
def test_merge_commit_detail_uses_evidence_subject_not_label(kind, subject):
    detail = build_deliverable_detail(
        "merge-commit (abc1234)",
        kind=kind,
        provenance_class="server_generated",
        evidence={"source": "gh_api", "action": "gh_pr_merge", "subject": subject},
    )

    assert detail["kind"] == "merge_commit"
    assert detail["sha"] == "abc1234"
    assert detail.get("subject") == subject


def test_truncated_commit_detail_takes_subject_from_evidence():
    detail = build_deliverable_detail(
        "(commit output truncated) [odT6YrUQ]",
        kind="commit",
        provenance_class="session_committed",
        evidence={"source": "trajectory", "subject": "chore: pm note"},
    )

    assert "sha" not in detail
    assert detail["subject"] == "chore: pm note"
