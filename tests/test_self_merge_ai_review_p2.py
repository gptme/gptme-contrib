"""Self-merge AI-review gate: an open P2 at head blocks (operator decision 2026-12-07).

The P2 half of the 2026-11-25 `clean-is-no-literal-5of5` decision: an undisposed
finding of any severity blocks self-merge; reviewer-demoted `non_blocking`
findings stay exempt. Split from test_self_merge_ai_review_gate.py (2000-line cap).
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from gptme_review import core, writer

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_self_merge_ai_review_gate import (  # type: ignore[import-not-found]  # noqa: E402
    _comment,
    _finding_thread,
    _marker,
    _retired_p1_thread,
    _status,
    smc,
)


@pytest.fixture
def gh_comments(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Same canned issue-comments stub as the gate module's fixture."""

    def _install(lines: list[str]) -> None:
        def fake_run_gh(args: list[str], timeout: int = 30) -> str:
            return "\n".join(lines)

        monkeypatch.setattr(smc, "run_gh", fake_run_gh)
        monkeypatch.setattr(smc, "run_gh_checked", fake_run_gh)

    return _install


def test_retired_p2_on_unchanged_lines_blocks_until_disposed(
    gh_comments: Any,
) -> None:
    """Operator decision 2026-12-07: a P2 is disposed by a fix or a reasoned
    won't-fix reply. A later pass omitting it on unchanged lines is neither."""
    fp = "cf0fa961d63c"
    thread = _retired_p1_thread(fp, isOutdated=False)
    node = thread["comments"]["nodes"][0]
    node["body"] = node["body"].replace("**P1**", "**P2**")
    marker = _marker(score=5, findings=[], auto_resolved=[fp])
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is False
    assert "P2" in (status["detail"] or "")


def test_open_p2_blocks_until_replied_and_resolved(gh_comments: Any) -> None:
    """An open P2 thread at head blocks self-merge (the P2 half of
    `clean-is-no-literal-5of5`, gptme/gptme#5746); reply + resolve clears it."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=4))],
        review_data=([], [_finding_thread("P2", resolved=False, total=1)]),
    )
    assert status["accepted"] is False
    assert "P2 finding is not resolved" in (status["detail"] or "")
    status = _status(
        gh_comments,
        [_comment(_marker(score=4))],
        review_data=([], [_finding_thread("P2", resolved=True, total=2)]),
    )
    assert status["accepted"] is True


def test_marker_p2_without_a_disposed_thread_blocks(gh_comments: Any) -> None:
    """The per-fingerprint recall guard demands a disposed thread for a P2 too."""
    marker = _marker(score=4, findings=[{"fp": "aaaabbbbcccc", "severity": "P2"}])
    status = _status(gh_comments, [_comment(marker)], review_data=([], []))
    assert status["accepted"] is False
    assert "1 P2" in (status["detail"] or "")


@pytest.mark.parametrize("with_thread", [False, True])
def test_round_capped_writer_marker_does_not_block(
    gh_comments: Any, with_thread: bool
) -> None:
    """Real round-cap -> writer -> gate, including a surviving inline thread."""
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="bob-ai-review"))
    finding = {"file": "src/main.py", "line": 12, "severity": "P2", "body": "bug"}
    assert w.apply_round_cap([finding], review_round_count=6) == 1
    marker = w.build_marker_state(
        head_sha=_marker()["sha"],
        score=core.confidence_score([finding]),
        engine="test",
        findings=[finding],
        consensus=_marker()["consensus"],
    )
    fp = core.finding_fingerprint(finding)
    threads = (
        [_finding_thread("P2", resolved=False, total=1, fp=fp)] if with_thread else []
    )
    status = _status(gh_comments, [_comment(marker)], review_data=([], threads))
    assert status["accepted"] is True, status["detail"]


def test_test_demoted_advisory_writer_marker_exempts_retired_p2(
    gh_comments: Any,
) -> None:
    """The test-round hook sends demotions via advisories, not findings."""
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="bob-ai-review"))
    finding = {
        "file": "tests/test_main.py",
        "line": 12,
        "severity": "P2",
        "body": "bug",
        "non_blocking": True,
        "non_blocking_reason": "test_finding_round_cap",
    }
    fp = core.finding_fingerprint(finding)
    marker = w.build_marker_state(
        head_sha=_marker()["sha"],
        score=5,
        engine="test",
        findings=[],
        advisories=[finding],
        consensus=_marker()["consensus"],
    )
    marker["auto_resolved"] = [fp]
    thread = _retired_p1_thread(fp, isOutdated=False)
    thread["comments"]["nodes"][0]["body"] = thread["comments"]["nodes"][0][
        "body"
    ].replace("**P1**", "**P2**")
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is True, status["detail"]


@pytest.mark.parametrize("severity", ["P0", "P1"])
def test_non_blocking_flag_never_exempts_unanchored_high_severity(
    gh_comments: Any, severity: str
) -> None:
    marker = _marker(
        score=4,
        findings=[
            {
                "fp": "aaaabbbbcccc",
                "severity": severity,
                "non_blocking": True,
            }
        ],
    )
    status = _status(gh_comments, [_comment(marker)], review_data=([], []))
    assert status["accepted"] is False
    assert f"1 {severity}" in (status["detail"] or "")


@pytest.mark.parametrize("severity", ["P0", "P1", None])
def test_p2_demotion_never_exempts_higher_or_unreadable_thread(
    gh_comments: Any, severity: str | None
) -> None:
    fp = "aaaabbbbcccc"
    marker = _marker(
        score=5,
        findings=[],
        advisories=[
            {
                "fp": fp,
                "severity": "P2",
                "non_blocking": True,
            }
        ],
    )
    thread = _finding_thread(severity or "P2", resolved=False, total=1, fp=fp)
    if severity is None:
        node = thread["comments"]["nodes"][0]
        node["body"] = node["body"].replace("**P2**", "unreadable")
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is False


@pytest.mark.parametrize("stale", [False, True])
def test_advisory_requires_explicit_current_head_demotion(
    gh_comments: Any, stale: bool
) -> None:
    fp = "aaaabbbbcccc"
    marker = _marker(
        score=5,
        findings=[],
        advisories=[
            {
                "fp": fp,
                "severity": "P2",
                "non_blocking": stale,
            }
        ],
    )
    if stale:
        marker["sha"] = "abcdef123456"
    thread = _finding_thread("P2", resolved=False, total=1, fp=fp)
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is False
    assert "P2 finding is not resolved" in (status["detail"] or "")


@pytest.mark.parametrize("findings", [None, []])
def test_score_four_requires_verifiable_p2_disposition(
    gh_comments: Any, findings: Any
) -> None:
    marker = _marker(score=4)
    if findings is not None:
        marker["findings"] = findings
    status = _status(gh_comments, [_comment(marker)], review_data=([], []))
    assert status["accepted"] is False
    assert "P2" in (status["detail"] or "")


def test_carried_demotion_exempts_omitted_retired_thread(gh_comments: Any) -> None:
    fp = "abcdef123456"
    marker = _marker(
        score=5,
        findings=[],
        auto_resolved=[fp],
        non_blocking_findings=[
            {"fp": fp, "severity": "P2", "non_blocking": True},
        ],
    )
    thread = _retired_p1_thread(fp, isOutdated=False)
    node = thread["comments"]["nodes"][0]
    node["body"] = node["body"].replace("**P1**", "**P2**")
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is True, status["detail"]


@pytest.mark.parametrize(
    "marker_sha,equivalent_diff,accepted",
    [
        # Exact head: the demotion is current, so the unanchored P2 is exempt.
        ("b" * 12, True, True),
        # Older sha whose diff against base is validated equivalent: carried.
        ("a" * 12, True, True),
        # Older sha with a genuinely different diff: the demotion is stale and
        # must not exempt the unanchored P2.
        ("a" * 12, False, False),
    ],
    ids=["exact-head", "equivalent-diff", "stale-diff"],
)
def test_marker_demotion_exempts_unanchored_p2_only_when_review_is_current(
    gh_comments: Any,
    monkeypatch: pytest.MonkeyPatch,
    marker_sha: str,
    equivalent_diff: bool,
    accepted: bool,
) -> None:
    """Drive the real ``fetch_ai_review_status`` currency path (not a default
    ``marker_current=False``): exact head, validated equivalent diff, stale diff."""
    marker = _marker(
        score=4,
        findings=[{"fp": "abcdef123456", "severity": "P2", "non_blocking": True}],
    )
    marker["sha"] = marker_sha
    gh_comments([_comment(marker)])
    monkeypatch.setattr(
        smc,
        "_pr_diff_patch_id",
        lambda repo, base, sha: "same" if equivalent_diff else f"diff-{sha[:12]}",
    )
    status = smc.fetch_ai_review_status(
        "gptme/gptme-contrib",
        2937,
        head_sha="b" * 40,
        base_ref="master",
        expected_author="TimeToBuildBob",
        review_data=([], []),
    )
    assert status["accepted"] is accepted, status["detail"]
    if not accepted:
        assert "1 P2" in (status["detail"] or "")


def _capped_p2_retained_as_p1() -> tuple[dict[str, Any], str]:
    """Producer path for gptme-contrib#2937: round-capped fresh P2 reconciled
    to a live P1 thread, then the real scoring and marker writer."""
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="bob-ai-review"))
    finding = {"file": "src/main.py", "line": 12, "severity": "P2", "body": "bug"}
    fp = core.finding_fingerprint(finding)
    assert w.apply_round_cap([finding], review_round_count=6) == 1
    assert finding["non_blocking"] is True
    kept = {0: {"fp": fp, "severity": "P1"}}
    w.apply_kept_identities([finding], kept)
    marker = w.build_marker_state(
        head_sha=_marker()["sha"],
        score=core.confidence_score([finding]),
        engine="test",
        findings=[finding],
        kept=kept,
        consensus=_marker()["consensus"],
    )
    return marker, fp


def test_capped_p2_retained_as_p1_keeps_score_and_marker_consistent() -> None:
    marker, fp = _capped_p2_retained_as_p1()
    assert marker["score"] == 3  # one blocking P1, not the non-blocking 4
    assert marker["findings"] == [{"fp": fp, "severity": "P1"}]


def test_capped_p2_retained_as_p1_fully_disposed_head_is_accepted(
    gh_comments: Any,
) -> None:
    """A disposed P1 must not need another review (the reported deadlock)."""
    marker, fp = _capped_p2_retained_as_p1()
    thread = _finding_thread("P1", resolved=True, total=2, fp=fp)
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is True, status["detail"]


@pytest.mark.parametrize(
    "resolved,total",
    [(False, 1), (False, 2), (True, 1)],
    ids=["open", "replied-unresolved", "resolved-unreplied"],
)
def test_capped_p2_retained_as_p1_undisposed_still_blocks(
    gh_comments: Any, resolved: bool, total: int
) -> None:
    marker, fp = _capped_p2_retained_as_p1()
    assert marker["score"] == 3
    thread = _finding_thread("P1", resolved=resolved, total=total, fp=fp)
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is False
    expected_reason = (
        "P1 finding resolved without a reply (not disposed)"
        if resolved
        else "P1 finding is not resolved"
    )
    assert expected_reason in (status["detail"] or "")


def test_capped_p2_retained_as_p1_without_thread_still_blocks(
    gh_comments: Any,
) -> None:
    marker, _ = _capped_p2_retained_as_p1()
    status = _status(gh_comments, [_comment(marker)], review_data=([], []))
    assert status["accepted"] is False
    assert "1 P1" in (status["detail"] or "")


def test_retained_identity_keeps_demotion_when_severity_stays_p2() -> None:
    """Only a raise above P2 clears the P2-only demotion."""
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="bob-ai-review"))
    finding = {"file": "src/main.py", "line": 12, "severity": "P2", "body": "bug"}
    w.apply_round_cap([finding], review_round_count=6)
    w.apply_kept_identities([finding], {0: {"fp": "abcdef123456", "severity": "P2"}})
    assert finding["non_blocking"] is True
    assert finding["non_blocking_reason"] == "round_cap"


@pytest.mark.parametrize("with_thread", [False, True])
@pytest.mark.parametrize("equivalent_diff", [False, True])
@pytest.mark.parametrize("advisory", [False, True])
def test_writer_demotion_uses_validated_review_currency(
    gh_comments: Any,
    monkeypatch: pytest.MonkeyPatch,
    with_thread: bool,
    equivalent_diff: bool,
    advisory: bool,
) -> None:
    """Base-only moves carry demotions, but a genuinely changed diff does not."""
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="bob-ai-review"))
    finding = {"file": "src/main.py", "line": 12, "severity": "P2", "body": "bug"}
    w.apply_round_cap([finding], review_round_count=6)
    marker = w.build_marker_state(
        head_sha=_marker()["sha"],
        score=core.confidence_score([finding]),
        engine="test",
        findings=[] if advisory else [finding],
        advisories=[finding] if advisory else [],
        consensus=_marker()["consensus"],
    )
    if advisory:
        marker["score"] = 5
    fp = core.finding_fingerprint(finding)
    threads = (
        [_finding_thread("P2", resolved=False, total=1, fp=fp)] if with_thread else []
    )
    gh_comments([_comment(marker)])
    # Exercise the real currency predicate; only GitHub's diff lookup is stubbed.
    monkeypatch.setattr(
        smc,
        "_pr_diff_patch_id",
        lambda repo, base, sha: (
            "same" if equivalent_diff or sha == marker["sha"] else "changed"
        ),
    )
    status = smc.fetch_ai_review_status(
        "gptme/gptme-contrib",
        2931,
        head_sha="b" * 40,
        base_ref="master",
        expected_author="TimeToBuildBob",
        review_data=([], threads),
    )
    assert status["accepted"] is equivalent_diff, status["detail"]


@pytest.mark.parametrize("reopened", [False, True])
def test_writer_advisory_reopen_restores_hold_immediately(
    gh_comments: Any, reopened: bool
) -> None:
    """Retirement plus an unresolved thread is a reopen, not an exemption."""
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="bob-ai-review"))
    finding = {
        "file": "tests/test_main.py",
        "line": 12,
        "severity": "P2",
        "body": "bug",
        "non_blocking": True,
    }
    fp = core.finding_fingerprint(finding)
    marker = w.build_marker_state(
        head_sha=_marker()["sha"],
        score=5,
        engine="test",
        findings=[],
        advisories=[finding],
        consensus=_marker()["consensus"],
    )
    marker["auto_resolved"] = [fp]
    thread = _retired_p1_thread(fp, isOutdated=False, isResolved=not reopened)
    node = thread["comments"]["nodes"][0]
    node["body"] = node["body"].replace("**P1**", "**P2**")
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is not reopened, status["detail"]
    if reopened:
        assert "P2 finding is not resolved" in status["detail"]


@pytest.mark.parametrize("severity,score", [("P0", 1), ("P1", 3), ("P2", 4)])
def test_republished_retired_hold_clears_after_explicit_disposition(
    gh_comments: Any, severity: str, score: int
) -> None:
    fp = "abcdef123456"
    thread = _retired_p1_thread(fp, isOutdated=False)
    thread["comments"]["nodes"][0]["body"] = thread["comments"]["nodes"][0][
        "body"
    ].replace("**P1**", f"**{severity}**")
    thread["comments"]["totalCount"] = 2
    thread["comments"]["nodes"].append(
        {
            "author": {"login": "TimeToBuildBob"},
            "body": f'Fixed. <!-- bob-ai-review-disposition {{"fp": "{fp}", "reason": "fixed"}} -->',
        }
    )
    marker = _marker(
        score=score,
        auto_resolved=[fp],
        findings=[{"fp": fp, "severity": severity}],
    )
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is True, status["detail"]
