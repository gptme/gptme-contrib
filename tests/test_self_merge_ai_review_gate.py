"""Our own review may satisfy the self-merge gate — but only at full strength.

The gate hard-required Greptile, so on a repo Greptile does not cover it was
unsatisfiable: gptme/gptme-contrib#1382 reported

    Eligible: NO
    - Greptile review not found

while our self-hosted reviewer had already posted a complete review of that PR.

Strictness is set by which direction the errors run. The reviewer's measured
precision is 37%, but precision governs *false findings*, and a false finding
lowers the score, which makes the gate more conservative — a wasted round, not a
bad merge. The dangerous direction is recall: a missed bug yields a clean score
and an unreviewed merge. So the tests below are mostly about refusing to accept a
5/5 that was reached on thin evidence — stale head, degraded consensus, abstain,
forged author — and about the Greptile path being untouched.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "github" / "self-merge-check.py"
)
spec = importlib.util.spec_from_file_location("self_merge_check_ai_gate", MODULE_PATH)
if spec is None or spec.loader is None:
    pytest.skip(f"Could not load {MODULE_PATH}", allow_module_level=True)
smc = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = smc
spec.loader.exec_module(smc)

AUTHOR = "TimeToBuildBob"
HEAD_SHA = "9af637526840aa11bb22cc33dd44ee55ff667788"
MARKER_SHA = HEAD_SHA[:12]

FULL_CONSENSUS = {
    "requested": 3,
    "answered": 3,
    "jobs_requested": 9,
    "jobs_answered": 9,
    "min_agreement": 2,
    "min_agreement_requested": 2,
    "rejected": 4,
    "failures": [],
}


def _marker(**overrides: Any) -> dict[str, Any]:
    """A clean, current, full-consensus marker as the reviewer writes it.

    No ``findings`` key by default: that is the legacy marker shape, and it is
    what exercises the score/severity-count guard. Tests for per-fingerprint
    matching pass ``findings=[...]`` explicitly — and must pass one consistent
    with the score they set, since a marker claiming a P0 while publishing no
    P0 entry is refused as self-contradictory rather than downgraded."""
    marker: dict[str, Any] = {
        "sha": MARKER_SHA,
        "score": 5,
        "engine": "llm",
        "consensus": dict(FULL_CONSENSUS),
        "history": [],
        "suppressed": [],
    }
    marker.update(overrides)
    return marker


def _comment(marker: dict[str, Any] | None, author: str = AUTHOR) -> str:
    """One `gh api --jq` output line: a comment carrying the summary marker."""
    body = "## AI Review\n\nConfidence Score: 5/5\n"
    if marker is not None:
        body += f"\n<!-- bob-ai-review {json.dumps(marker)} -->"
    return json.dumps({"author": author, "body": body})


@pytest.fixture
def gh_comments(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Stub the gh helpers so the issue-comments fetch returns canned JSONL.

    Both ``run_gh`` and ``run_gh_checked`` are stubbed: the marker fetch uses the
    checked variant so it can tell a failed call from an empty one, while other
    call sites still use the plain one.
    """

    def _install(lines: list[str]) -> list[list[str]]:
        calls: list[list[str]] = []

        def fake_run_gh(args: list[str], timeout: int = 30) -> str:
            calls.append(args)
            return "\n".join(lines)

        monkeypatch.setattr(smc, "run_gh", fake_run_gh)
        monkeypatch.setattr(smc, "run_gh_checked", fake_run_gh)
        return calls

    return _install


def _status(
    gh_comments: Any,
    lines: list[str],
    head: str = HEAD_SHA,
    review_data: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = (
        [],
        [],
    ),
) -> dict[str, Any]:
    gh_comments(lines)
    result: dict[str, Any] = smc.fetch_ai_review_status(
        "gptme/gptme-contrib",
        1382,
        head_sha=head,
        expected_author=AUTHOR,
        review_data=review_data,
    )
    return result


# --- the case that motivated this: a clean review should satisfy the gate ---


def test_clean_current_full_consensus_review_is_accepted(gh_comments: Any) -> None:
    status = _status(gh_comments, [_comment(_marker())])
    assert status["accepted"] is True
    assert "5/5" in (status["detail"] or "")


def test_short_marker_sha_matches_full_head(gh_comments: Any) -> None:
    """The marker may abbreviate the authoritative full PR head."""
    assert smc._sha_matches_head(MARKER_SHA, HEAD_SHA)
    assert not smc._sha_matches_head(HEAD_SHA, MARKER_SHA)
    status = _status(gh_comments, [_comment(_marker(sha=HEAD_SHA))])
    assert status["accepted"] is True


def test_latest_marker_wins(gh_comments: Any) -> None:
    """A legacy append-style history reads at its most recent verdict, not its first."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=2)), _comment(_marker())],
    )
    assert status["accepted"] is True


# --- recall guards: a 5/5 reached on thin evidence must NOT be accepted ---


ONE_AGREEMENT = {"min_agreement": 1, "min_agreement_requested": 1}


def test_lost_pass_at_agreement_one_is_accepted(gh_comments: Any) -> None:
    """No finding is filtered by agreement, so a lost pass loses no evidence.

    2 of 3 passes answered, every answered pass complete.
    """
    consensus = dict(FULL_CONSENSUS, answered=2, jobs_answered=6, **ONE_AGREEMENT)
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is True


def test_lost_pass_at_agreement_two_is_rejected(gh_comments: Any) -> None:
    """gptme/gptme#6282 shape: 2/3 passes, agreement 2 becomes a 2-of-2 filter.

    A P1 seen by only one surviving pass is dropped, which master never accepted.
    Widening this needs Erik's explicit decision.
    """
    consensus = dict(FULL_CONSENSUS, answered=2, jobs_answered=6)
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "agreement threshold above 1" in (status["detail"] or "")


def test_lost_pass_with_incomplete_answered_pass_is_rejected(gh_comments: Any) -> None:
    """2/3 passes, but the answered passes lost jobs (5 of the 6 they owed)."""
    consensus = dict(FULL_CONSENSUS, answered=2, jobs_answered=5, **ONE_AGREEMENT)
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "5/6 jobs" in (status["detail"] or "")


def test_lost_pass_with_underivable_job_share_is_rejected(gh_comments: Any) -> None:
    consensus = dict(
        FULL_CONSENSUS, answered=2, jobs_requested=10, jobs_answered=10, **ONE_AGREEMENT
    )
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "degraded" in (status["detail"] or "")


def test_no_pass_answered_is_rejected(gh_comments: Any) -> None:
    consensus = dict(FULL_CONSENSUS, answered=0)
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False


def test_lost_fanout_jobs_are_rejected(gh_comments: Any) -> None:
    """The loss the pass count cannot see: 3/3 passes "answered" on 3 of 9 jobs.

    A pass counts as answered when any single aspect job returns, so this run
    reports full consensus while two thirds of the evidence is missing.
    """
    consensus = dict(FULL_CONSENSUS, jobs_answered=3)
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "3/9 jobs" in (status["detail"] or "")


@pytest.mark.parametrize(
    ("field", "requested_field", "kind"),
    [
        ("answered", "requested", "pass"),
        ("jobs_answered", "jobs_requested", "job"),
    ],
)
def test_impossible_consensus_counts_are_rejected(
    gh_comments: Any, field: str, requested_field: str, kind: str
) -> None:
    consensus = dict(FULL_CONSENSUS)
    requested = consensus[requested_field]
    assert isinstance(requested, int)
    consensus[field] = requested + 1
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert f"invalid {kind} counts" in (status["detail"] or "")


def test_clamped_agreement_threshold_is_rejected(gh_comments: Any) -> None:
    """A weaker filter than the one requested is not the filter that was calibrated."""
    consensus = dict(FULL_CONSENSUS, min_agreement=1)
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "clamped" in (status["detail"] or "")


@pytest.mark.parametrize(
    ("applied", "asked"),
    [
        (0, 0),  # unclamped, but no agreement was ever required
        (0, 2),  # clamped to nothing — caught twice over, still must fail
        (-1, -1),  # nonsense thresholds must not read as "not clamped"
        (2, 0),  # asked for nothing; `applied < asked` is False here
    ],
)
def test_sub_unit_agreement_thresholds_are_rejected(
    gh_comments: Any, applied: int, asked: int
) -> None:
    """A threshold below 1 is no consensus at all, clamped or not.

    The regression guarded here: `applied < asked` alone accepts `0/0` as
    undegraded, and since one answered pass satisfies `answered >= 1`, a
    single-pass review would enter the gate wearing a full-consensus record —
    the exact recall guard this path exists to enforce, bypassed.
    """
    consensus = dict(
        FULL_CONSENSUS, min_agreement=applied, min_agreement_requested=asked
    )
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "below 1" in (status["detail"] or "")


@pytest.mark.parametrize("score", ["5", 5.0, True, [5]])
def test_non_integer_score_is_named_as_a_type_defect(
    gh_comments: Any, score: Any
) -> None:
    """A malformed score must not be reported as a threshold failure.

    `AI review score 5/5 below 5/5` is false on its face and sends a reader
    hunting for a scoring bug instead of the marker corruption that caused it.
    Fails closed either way; this pins the *diagnostic*.
    """
    marker = _marker()
    marker["score"] = score
    status = _status(gh_comments, [_comment(marker)])
    assert status["accepted"] is False
    detail = status["detail"] or ""
    assert "is not an integer" in detail
    assert "below" not in detail


def test_zero_answered_passes_are_rejected(gh_comments: Any) -> None:
    """Every call failed → no findings → a clean 5/5 off an empty result."""
    consensus = dict(FULL_CONSENSUS, answered=0, jobs_answered=0)
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "no consensus pass answered" in (status["detail"] or "")


def test_missing_consensus_record_is_rejected(gh_comments: Any) -> None:
    """The hourly sweep runs `--passes 1`, which writes no consensus key at all.

    The reviewer documents a missing record as "unknown, never full consensus",
    and this is the marker shape actually observed live on contrib#1382.
    """
    marker = _marker()
    del marker["consensus"]
    status = _status(gh_comments, [_comment(marker)])
    assert status["accepted"] is False
    assert "no consensus record" in (status["detail"] or "")


def test_complete_single_pass_is_accepted(gh_comments: Any) -> None:
    """A clean, fully answered single pass is merge evidence (Erik, 2026-11-24)."""
    consensus = dict(
        FULL_CONSENSUS,
        requested=1,
        answered=1,
        jobs_requested=1,
        jobs_answered=1,
        min_agreement=1,
        min_agreement_requested=1,
    )
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is True, status["detail"]

    # Explicitly asking for agreement 2 is still a clamp, not a complete 1/1.
    clamped = dict(consensus, min_agreement_requested=2)
    status = _status(gh_comments, [_comment(_marker(consensus=clamped))])
    assert status["accepted"] is False
    assert "clamped" in (status["detail"] or "")

    # A single pass that lost its job still reached its score on no evidence.
    degraded = dict(consensus, jobs_requested=3, jobs_answered=1)
    status = _status(gh_comments, [_comment(_marker(consensus=degraded))])
    assert status["accepted"] is False
    assert "degraded" in (status["detail"] or "")


@pytest.mark.parametrize(
    "field",
    [
        "requested",
        "answered",
        "jobs_requested",
        "jobs_answered",
        "min_agreement",
        "min_agreement_requested",
    ],
)
def test_boolean_consensus_counts_are_rejected(gh_comments: Any, field: str) -> None:
    """Booleans are JSON-valid but are not trustworthy numeric counts."""
    consensus = dict(FULL_CONSENSUS, **{field: True})
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "missing" in (status["detail"] or "")


@pytest.mark.parametrize("field", ["min_agreement", "min_agreement_requested"])
def test_missing_agreement_threshold_is_rejected(gh_comments: Any, field: str) -> None:
    consensus = dict(FULL_CONSENSUS)
    del consensus[field]
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "missing agreement thresholds" in (status["detail"] or "")


def test_stale_sha_is_rejected(gh_comments: Any) -> None:
    """A review of an earlier push says nothing about the code about to merge."""
    status = _status(gh_comments, [_comment(_marker(sha="deadbeefcafe"))])
    assert status["accepted"] is False
    assert "stale" in (status["detail"] or "")


def test_abstain_is_rejected(gh_comments: Any) -> None:
    """`score: null` is the submodule pointer-bump case: no verdict, never a pass."""
    status = _status(gh_comments, [_comment(_marker(score=None))])
    assert status["accepted"] is False
    assert "abstain" in (status["detail"] or "")


@pytest.mark.parametrize("score", [1, 2, 3])
def test_p0p1_scores_are_rejected_when_no_thread_proves_disposition(
    gh_comments: Any, score: int
) -> None:
    """Scores claiming a P0/P1 on this head block unless a finding thread proves
    it was disposed. With no finding thread at all (unanchored findings, or a
    reviewer that stopped posting), we cannot verify disposition — fail closed."""
    status = _status(gh_comments, [_comment(_marker(score=score))])
    assert status["accepted"] is False
    assert "disposed" in (status["detail"] or "")


def test_p2_only_score_requires_a_disposition(gh_comments: Any) -> None:
    """A legacy 4/5 reports a P2; an empty thread list cannot dispose it."""
    status = _status(gh_comments, [_comment(_marker(score=4))])
    assert status["accepted"] is False
    assert "disposed P2" in (status["detail"] or "")


def test_marker_from_another_account_is_ignored(gh_comments: Any) -> None:
    """The marker is plain text; anyone who can comment could otherwise forge it."""
    status = _status(gh_comments, [_comment(_marker(), author="drive-by-contributor")])
    assert status["accepted"] is False
    assert status["detail"] is None


def test_unknown_identity_trusts_nothing(gh_comments: Any) -> None:
    gh_comments([_comment(_marker())])
    status = smc.fetch_ai_review_status(
        "gptme/gptme-contrib", 1382, head_sha=HEAD_SHA, expected_author=""
    )
    assert status["accepted"] is False


def test_no_marker_at_all(gh_comments: Any) -> None:
    status = _status(gh_comments, [_comment(None)])
    assert status["accepted"] is False
    assert status["detail"] is None


def test_inline_finding_marker_is_not_a_summary_marker() -> None:
    """`-finding` and `-fp {..}` share the prefix; only `bob-ai-review {` counts."""
    assert not list(smc._iter_ai_review_markers(smc._AI_REVIEW_FINDING_MARKER))
    assert not list(smc._iter_ai_review_markers('<!-- bob-ai-review-fp {"a": 1} -->'))
    assert list(smc._iter_ai_review_markers('<!-- bob-ai-review {"sha": "x"} -->'))


def test_nested_json_marker_parses_whole() -> None:
    """The real marker nests objects; parsing must reach the top-level close."""
    marker = _marker(history=[{"sha": "aaaabbbbcccc", "score": 3}])
    parsed = list(
        smc._iter_ai_review_markers(
            f"text\n<!-- bob-ai-review {json.dumps(marker)} -->\n"
        )
    )
    assert parsed[0]["consensus"]["jobs_answered"] == 9


def test_multiple_markers_and_malformed_marker_recover() -> None:
    body = "\n".join(
        [
            '<!-- bob-ai-review {"broken": } -->',
            '<!-- bob-ai-review {"score": 3} -->',
            '<!-- bob-ai-review {"score": 5, "nested": {"ok": true}} -->',
        ]
    )
    assert [marker["score"] for marker in smc._iter_ai_review_markers(body)] == [3, 5]


def test_truncated_sha_cannot_prefix_match_any_head() -> None:
    assert not smc._sha_matches_head("9a", HEAD_SHA)
    assert not smc._sha_matches_head("", HEAD_SHA)
    assert not smc._sha_matches_head(MARKER_SHA, "")


def test_kill_switch_restores_greptile_only(
    gh_comments: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(smc.SELF_MERGE_ACCEPT_AI_REVIEW_ENV, "0")
    status = _status(gh_comments, [_comment(_marker())])
    assert status["accepted"] is False


def test_enabled_by_default_and_for_non_falsey_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(smc.SELF_MERGE_ACCEPT_AI_REVIEW_ENV, raising=False)
    assert smc._ai_review_enabled()
    monkeypatch.setenv(smc.SELF_MERGE_ACCEPT_AI_REVIEW_ENV, "1")
    assert smc._ai_review_enabled()
    monkeypatch.setenv(smc.SELF_MERGE_ACCEPT_AI_REVIEW_ENV, "off")
    assert not smc._ai_review_enabled()


# --- end-to-end through evaluate_pr, including the untouched Greptile path ---


def _pr_payload() -> dict[str, Any]:
    return {
        "number": 1382,
        "title": "docs: cross-reference the review implementations",
        "url": "https://github.com/gptme/gptme-contrib/pull/1382",
        "author": {"login": AUTHOR},
        "headRefOid": HEAD_SHA,
        "isDraft": False,
        "state": "OPEN",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        "reviewDecision": None,
        "files": [{"path": "docs/review-tools.md"}],
        "labels": [],
    }


@pytest.fixture
def evaluate(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Drive evaluate_pr with everything but the review signal stubbed out."""

    def _run(
        *,
        greptile: dict[str, Any],
        comments: list[str],
        reviewed_sha: str | None = None,
        greptile_score: int = 5,
        summary_signal: dict[str, Any] | None = None,
        file_shapes: list[dict[str, Any]] | None = None,
        publish_on_summary: bool = False,
        late_comments: list[str] | None = None,
        raw_diff: str | None = None,
        review_data: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = (
            [],
            [],
        ),
    ) -> tuple[Any, list[list[str]]]:
        calls: list[list[str]] = []

        def fake_run_gh(args: list[str], timeout: int = 30) -> str | None:
            calls.append(args)
            if "Accept: application/vnd.github.diff" in args:
                return raw_diff
            return "\n".join(
                late_comments
                if summary_published and late_comments is not None
                else comments
            )

        monkeypatch.setattr(smc, "run_gh", fake_run_gh)
        monkeypatch.setattr(smc, "run_gh_checked", fake_run_gh)
        monkeypatch.setattr(smc, "fetch_pr", lambda repo, number: _pr_payload())
        monkeypatch.setattr(
            smc,
            "_fetch_contrib_pr_file_shapes",
            lambda repo, number: [
                {
                    "path": "docs/review-tools.md",
                    "status": "modified",
                    "patch": "+Document the review tools.\n",
                }
            ],
        )
        monkeypatch.setattr(
            smc,
            "_fetch_pr_file_shapes",
            lambda repo, number: (
                file_shapes
                if file_shapes is not None
                else [
                    {
                        "path": "docs/review-tools.md",
                        "status": "modified",
                        "patch": "+Document the review tools.\n",
                    }
                ]
            ),
        )
        monkeypatch.setattr(smc, "get_gh_user", lambda: AUTHOR)
        monkeypatch.setattr(smc, "merge_permission", lambda repo: True)
        summary_published = False

        def fetch_threads(r: str, n: int) -> Any:
            if publish_on_summary and not summary_published:
                return ([], [])
            return review_data

        def fetch_summary(r: str, n: int) -> dict[str, Any]:
            nonlocal summary_published
            summary_published = True
            return (
                summary_signal
                if summary_signal is not None
                else {"score": greptile_score, "reviewed_commit": reviewed_sha}
            )

        monkeypatch.setattr(smc, "_fetch_greptile_review_data", fetch_threads)
        monkeypatch.setattr(
            smc, "fetch_greptile_status", lambda r, n, review_data=None: greptile
        )
        monkeypatch.setattr(
            smc,
            "fetch_unresolved_human_threads",
            lambda r, n, review_data=None, **k: {
                "unresolved": 0,
                "total": 0,
                "authors": [],
            },
        )
        monkeypatch.setattr(smc, "greptile_summary_score", lambda r, n: greptile_score)
        monkeypatch.setattr(
            smc,
            "_fetch_greptile_summary_signal",
            fetch_summary,
            raising=False,
        )
        monkeypatch.setattr(
            smc, "greptile_summary_reviewed_commit", lambda r, n: reviewed_sha
        )
        result = smc.evaluate_pr(
            "gptme/gptme-contrib", 1382, workspace_repos=["gptme/gptme-contrib"]
        )
        return result, calls

    return _run


NO_GREPTILE = {"has_review": False, "unresolved": 0, "total": 0}
GREPTILE_CLEAN = {"has_review": True, "unresolved": 0, "total": 0}


def test_evaluate_pr_accepts_our_clean_review_without_greptile(evaluate: Any) -> None:
    """The #1382 regression: eligible on our own review, no Greptile anywhere."""
    result, _ = evaluate(greptile=NO_GREPTILE, comments=[_comment(_marker())])
    assert result.eligible is True
    assert result.reasons == []
    assert any("AI review accepted" in w for w in result.warnings)


def test_evaluate_pr_blocks_fallback_when_greptile_state_fetch_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A positive AI verdict cannot establish that unread human threads are safe."""
    monkeypatch.setattr(smc, "fetch_pr", lambda repo, number: _pr_payload())
    monkeypatch.setattr(
        smc,
        "_fetch_contrib_pr_file_shapes",
        lambda repo, number: [
            {
                "path": "docs/review-tools.md",
                "status": "modified",
                "patch": "+Document the review tools.\n",
            }
        ],
    )
    monkeypatch.setattr(smc, "get_gh_user", lambda: AUTHOR)
    monkeypatch.setattr(smc, "merge_permission", lambda repo: True)
    monkeypatch.setattr(smc, "_fetch_greptile_review_data", lambda r, n: None)
    monkeypatch.setattr(smc, "greptile_summary_score", lambda r, n: 5)
    monkeypatch.setattr(
        smc,
        "fetch_ai_review_status",
        lambda *a, **k: {
            "accepted": True,
            "detail": "5/5 at current head, findings disposed",
        },
    )
    monkeypatch.setattr(
        smc,
        "fetch_unresolved_human_threads",
        lambda *a, **k: {"unresolved": 0, "authors": []},
    )
    result = smc.evaluate_pr(
        "gptme/gptme-contrib", 1382, workspace_repos=["gptme/gptme-contrib"]
    )
    assert result.eligible is False
    assert any("Could not verify review thread state" in r for r in result.reasons)


def test_evaluate_pr_blocks_on_degraded_review(evaluate: Any) -> None:
    consensus = dict(FULL_CONSENSUS, jobs_answered=4)
    result, _ = evaluate(
        greptile=NO_GREPTILE, comments=[_comment(_marker(consensus=consensus))]
    )
    assert result.eligible is False
    assert any("Greptile review not found" in w for w in result.warnings)
    assert any("degraded" in r for r in result.reasons)


def test_evaluate_pr_blocks_on_stale_review(evaluate: Any) -> None:
    result, _ = evaluate(
        greptile=NO_GREPTILE, comments=[_comment(_marker(sha="deadbeefcafe"))]
    )
    assert result.eligible is False
    assert any("stale" in r for r in result.reasons)


def test_evaluate_pr_blocks_on_abstain(evaluate: Any) -> None:
    result, _ = evaluate(greptile=NO_GREPTILE, comments=[_comment(_marker(score=None))])
    assert result.eligible is False
    assert any("abstain" in r for r in result.reasons)


def test_evaluate_pr_reason_unchanged_when_no_ai_review(evaluate: Any) -> None:
    """No reviewer at all: AI review required; Greptile absence is advisory."""
    result, _ = evaluate(greptile=NO_GREPTILE, comments=[_comment(None)])
    assert result.eligible is False
    assert "AI review required" in result.reasons
    assert any("Greptile review not found" in w for w in result.warnings)


def test_greptile_path_is_untouched_and_pays_one_marker_fetch(evaluate: Any) -> None:
    """It's an OR: a Greptile review still decides the outcome on its own.

    The marker *is* fetched now, because the abstention blocker has to read it on
    every PR regardless of Greptile. What matters is that it costs exactly one
    fetch shared by both readers, not one each, and that it does not change the
    verdict on the Greptile path.
    """
    result, calls = evaluate(greptile=GREPTILE_CLEAN, comments=[_comment(_marker())])
    assert result.eligible is True
    marker_fetches = [c for c in calls if "issues/1382/comments" in " ".join(c)]
    assert len(marker_fetches) == 1


# --- A current-head Greptile review as the machine-review alternative ---------
# Erik's 2026-10-23 standup: routine PRs "just need the Greptile or the AI
# reviewer". Before this, a fresh Greptile was still paired with a mandatory
# own-AI-review marker, so a capacity-limited reviewer (no marker / one pass)
# blocked PRs Greptile had already covered at the exact head.


def test_greptile_clean_at_head_substitutes_for_missing_ai_review(
    evaluate: Any,
) -> None:
    """No own-review marker, but Greptile 5/5 at the current head: eligible."""
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(None)],
        reviewed_sha=HEAD_SHA,
    )
    assert result.eligible is True
    assert result.reasons == []
    assert any("AI review substituted" in w for w in result.warnings)


@pytest.mark.parametrize(
    "shapes",
    [
        [],
        [{"path": "docs/review-tools.md", "patch": None}],
        [
            {
                "path": "docs/review-tools.md",
                "patch": "@@ -0,0 +1 @@\n+Subproject commit " + "b" * 40 + "\n",
            }
        ],
        [{"path": "wrong-path.md", "patch": "+ordinary text"}],
        [
            {
                "path": "docs/review-tools.md",
                "patch": "-Subproject commit "
                + "a" * 40
                + "\n+Subproject commit "
                + "b" * 40,
            }
        ],
    ],
)
def test_greptile_substitution_requires_proven_non_pointer_diff(
    evaluate: Any, shapes: list[dict[str, Any]]
) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(None)],
        reviewed_sha=HEAD_SHA,
        file_shapes=shapes,
    )
    assert not result.eligible
    assert any("AI review required" in r for r in result.reasons)
    assert not any("AI review substituted" in w for w in result.warnings)


@pytest.mark.parametrize(
    "signal",
    [
        {"reviewed_commit": "a" * 40, "score": 5},
        {"reviewed_commit": HEAD_SHA, "score": 2},
        {},
    ],
)
def test_greptile_substitution_requires_score_and_head_from_same_snapshot(
    evaluate: Any,
    signal: dict[str, Any],
) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(None)],
        reviewed_sha=HEAD_SHA,
        greptile_score=5,
        summary_signal=signal,
    )
    assert not result.eligible
    assert not any("AI review substituted" in w for w in result.warnings)


@pytest.mark.parametrize("late_state", ["greptile", "own-p1", "unreadable"])
def test_greptile_substitution_checks_threads_published_with_summary(
    evaluate: Any, monkeypatch: pytest.MonkeyPatch, late_state: str
) -> None:
    """A summary published after the first thread read must not launder findings."""
    monkeypatch.setenv("SELF_MERGE_MIN_GREPTILE_SCORE", "4")
    threads: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None
    if late_state == "greptile":
        threads = (
            [],
            [
                {
                    "isResolved": False,
                    "comments": {
                        "nodes": [
                            {
                                "author": {"login": "greptile-apps[bot]"},
                                "body": "P2 published just before the summary",
                            }
                        ]
                    },
                }
            ],
        )
    elif late_state == "own-p1":
        threads = ([], [_finding_thread("P1", resolved=False, total=1)])
    else:
        threads = None
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(None)],
        reviewed_sha=HEAD_SHA,
        greptile_score=4,
        publish_on_summary=True,
        review_data=threads,
    )
    assert not result.eligible, result.warnings
    assert not any("AI review substituted" in w for w in result.warnings)


@pytest.mark.parametrize("initial", [None, _marker(score=None)])
@pytest.mark.parametrize("file_shapes", [None, []])
def test_greptile_substitution_accepts_newly_qualifying_ai_review(
    evaluate: Any,
    initial: dict[str, Any] | None,
    file_shapes: list[dict[str, Any]] | None,
) -> None:
    """A qualifying refreshed AI review needs no Greptile substitution waiver."""
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(initial)],
        reviewed_sha=HEAD_SHA,
        late_comments=[_comment(_marker())],
        file_shapes=file_shapes,
    )
    assert result.eligible, result.reasons
    assert any("AI review accepted" in warning for warning in result.warnings)
    assert not any("AI review substituted" in warning for warning in result.warnings)


@pytest.mark.parametrize("initial", [None, _marker(score=None)])
@pytest.mark.parametrize("resolved", [False, True])
def test_newly_qualifying_ai_review_preserves_refreshed_greptile_threads(
    evaluate: Any, initial: dict[str, Any] | None, resolved: bool
) -> None:
    """Accepting a late AI verdict must not discard another reviewer's finding."""
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(initial)],
        reviewed_sha=HEAD_SHA,
        late_comments=[_comment(_marker())],
        publish_on_summary=True,
        review_data=(
            [],
            [
                {
                    "isResolved": resolved,
                    "comments": {
                        "nodes": [
                            {
                                "author": {"login": "greptile-apps[bot]"},
                                "body": "P2 published after review submission",
                            }
                        ]
                    },
                }
            ],
        ),
    )
    assert result.eligible is resolved, (result.reasons, result.warnings)
    if not resolved:
        assert any("1 unresolved thread(s)" in reason for reason in result.reasons)


@pytest.mark.parametrize("initial", [None, _marker(score=None)])
def test_greptile_substitution_refreshes_summary_only_negative_verdict(
    evaluate: Any, initial: dict[str, Any] | None
) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(initial)],
        reviewed_sha=HEAD_SHA,
        late_comments=[
            _comment(_marker(score=1, findings=[{"fp": "late-p0", "severity": "P0"}]))
        ],
    )
    assert not result.eligible, result.warnings
    assert any("P0" in reason for reason in result.reasons)
    assert not any("AI review substituted" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    "mode_headers,allowed",
    [
        ("index aaaaaaa..bbbbbbb 100644", True),
        ("new file mode 100644\nindex 0000000..bbbbbbb", True),
        ("index aaaaaaa..bbbbbbb 160000", False),
        ("new file mode 160000\nindex 0000000..bbbbbbb", False),
        ("deleted file mode 160000\nindex aaaaaaa..0000000", False),
        ("old mode 160000\nnew mode 100644\nindex aaaaaaa..bbbbbbb", False),
        ("index aaaaaaa..bbbbbbb", False),
        ("", False),
    ],
)
def test_greptile_substitution_allows_documented_pointer_text(
    evaluate: Any, mode_headers: str, allowed: bool
) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(None)],
        reviewed_sha=HEAD_SHA,
        file_shapes=[
            {
                "path": "docs/review-tools.md",
                "patch": "+Subproject commit " + "b" * 40 + "\n",
            }
        ],
        raw_diff=(
            "diff --git a/docs/review-tools.md b/docs/review-tools.md\n"
            f"{mode_headers}\n"
            "--- a/docs/review-tools.md\n+++ b/docs/review-tools.md\n"
            "@@ -0,0 +1 @@\n+Subproject commit " + "b" * 40 + "\n"
        ),
    )
    assert result.eligible is allowed, (result.reasons, result.warnings)


def test_greptile_substitution_counts_threads_before_review_submission(
    evaluate: Any,
) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(None)],
        reviewed_sha=HEAD_SHA,
        review_data=(
            [],
            [
                {
                    "isResolved": False,
                    "comments": {
                        "nodes": [
                            {
                                "author": {"login": "greptile-apps[bot]"},
                                "createdAt": "2026-11-09T12:04:00Z",
                                "body": "Fix this before merge",
                            }
                        ]
                    },
                }
            ],
        ),
    )
    assert not result.eligible
    assert not any("AI review substituted" in w for w in result.warnings)


def test_unreadable_threads_block_even_with_ai_disabled(
    evaluate: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(smc.SELF_MERGE_ACCEPT_AI_REVIEW_ENV, "0")
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(None)],
        reviewed_sha=HEAD_SHA,
        review_data=None,
    )
    assert not result.eligible
    assert any("review thread state" in r for r in result.reasons)


def test_one_pass_marker_needs_no_greptile_substitution(evaluate: Any) -> None:
    """A complete single-pass AI marker is itself accepted; nothing is substituted."""
    consensus = dict(
        FULL_CONSENSUS,
        requested=1,
        answered=1,
        jobs_requested=1,
        jobs_answered=1,
        min_agreement=1,
        min_agreement_requested=1,
    )
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(_marker(consensus=consensus))],
        reviewed_sha=HEAD_SHA,
    )
    assert result.eligible is True
    assert not any("AI review substituted" in w for w in result.warnings)


def test_greptile_substitution_accepts_a_stale_ai_marker(evaluate: Any) -> None:
    """Greptile covers the current head; an older AI marker names a dead head."""
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(_marker(sha="deadbeefcafe"))],
        reviewed_sha=HEAD_SHA,
    )
    assert result.eligible is True
    assert any("AI review substituted" in w for w in result.warnings)


def test_greptile_substitution_refuses_a_stale_greptile(evaluate: Any) -> None:
    """Changed head voided the Greptile review: no substitute, still blocked.

    This is the gptme/gptme#4547 shape — a positive score left over from an
    older commit cannot stand in for a review of the current head.
    """
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(None)],
        reviewed_sha="1111111111",
    )
    assert result.eligible is False
    assert "AI review required" in result.reasons
    assert not any("AI review substituted" in w for w in result.warnings)


def test_greptile_substitution_refuses_missing_greptile_provenance(
    evaluate: Any,
) -> None:
    """Fresh-looking status with no reviewed commit is unknown, not clean."""
    result, _ = evaluate(
        greptile={"has_review": True, "unresolved": 0, "total": 0},
        comments=[_comment(None)],
        reviewed_sha=None,
    )
    assert result.eligible is False
    assert "AI review required" in result.reasons


def test_greptile_substitution_refuses_below_the_score_floor(evaluate: Any) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(None)],
        reviewed_sha=HEAD_SHA,
        greptile_score=4,
    )
    assert result.eligible is False
    assert not any("AI review substituted" in w for w in result.warnings)


def test_greptile_substitution_refuses_unresolved_threads(evaluate: Any) -> None:
    result, _ = evaluate(
        greptile={"has_review": True, "unresolved": 1, "total": 1},
        comments=[_comment(None)],
        reviewed_sha=HEAD_SHA,
    )
    assert result.eligible is False
    assert not any("AI review substituted" in w for w in result.warnings)


def test_greptile_substitution_refuses_an_unknown_greptile_state() -> None:
    """An API failure is unknown, and unknown is never a clean substitute."""
    substitute = smc.greptile_satisfies_ai_review(
        ai_review={"accepted": False, "refusal": "absent", "detail": None},
        greptile_is_fresh=True,
        greptile_unknown=True,
        greptile_unresolved=0,
        greptile_score=5,
    )
    assert substitute is None


def test_greptile_substitution_never_erases_an_open_p0(evaluate: Any) -> None:
    """A negative own-review verdict is not "no verdict" and stays blocking.

    The marker is current-head with a raw P0/P1 score but no thread proves the
    finding was disposed, so the own reviewer's verdict stands: a Greptile 5/5
    must not launder it (the gptme/gptme#4622 constant-provenance class).
    """
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(_marker(score=2))],
        reviewed_sha=HEAD_SHA,
    )
    assert result.eligible is False
    assert any("AI review" in r for r in result.reasons)
    assert not any("AI review substituted" in w for w in result.warnings)


@pytest.mark.parametrize(
    "marker",
    [
        _marker(sha="deadbeefcafe", score=3),
        _marker(sha="deadbeefcafe"),
        _marker(score=None),
        None,
    ],
    ids=["stale-negative", "stale-clean", "abstained", "absent"],
)
@pytest.mark.parametrize("severity", ["P0", "P1"])
def test_greptile_substitution_checks_threads_before_early_refusals(
    evaluate: Any, marker: dict[str, Any] | None, severity: str
) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(marker)],
        reviewed_sha=HEAD_SHA,
        review_data=([], [_finding_thread(severity, resolved=False, total=1)]),
    )
    assert result.eligible is False
    assert any("not resolved" in r for r in result.reasons)
    assert not any("AI review substituted" in w for w in result.warnings)


@pytest.mark.parametrize(
    "marker", [_marker(sha="deadbeefcafe"), _marker(score=None), None]
)
def test_greptile_substitution_requires_readable_threads_for_early_refusals(
    evaluate: Any, marker: dict[str, Any] | None
) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(marker)],
        reviewed_sha=HEAD_SHA,
        review_data=None,
    )
    assert result.eligible is False
    assert any("could not read review thread state" in r for r in result.reasons)


def test_greptile_substitution_refuses_stale_off_diff_p1(evaluate: Any) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(_marker(sha="deadbeefcafe", score=3))],
        reviewed_sha=HEAD_SHA,
    )
    assert result.eligible is False
    assert any("disposed P1" in r for r in result.reasons)


def test_greptile_substitution_accepts_disposed_stale_p1(evaluate: Any) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(_marker(sha="deadbeefcafe", score=3))],
        reviewed_sha=HEAD_SHA,
        review_data=([], [_finding_thread("P1", resolved=True, total=2)]),
    )
    assert result.eligible is True
    assert any("AI review substituted" in w for w in result.warnings)


def test_greptile_substitution_is_a_noop_when_ai_review_is_accepted(
    evaluate: Any,
) -> None:
    result, _ = evaluate(
        greptile=GREPTILE_CLEAN,
        comments=[_comment(_marker())],
        reviewed_sha=HEAD_SHA,
    )
    assert result.eligible is True
    assert not any("AI review substituted" in w for w in result.warnings)


def test_greptile_stale_with_unresolved_is_advisory_with_clean_ai_review(
    evaluate: Any,
) -> None:
    """Stale Greptile (even with old unresolved threads) is advisory; clean AI review wins.

    The evaluate fixture stubs greptile_summary_reviewed_commit → None, so the review
    is treated as stale regardless of the has_review flag.  Branch 2 of the new
    3-branch policy fires: the stale review becomes an advisory warning and the AI
    reviewer's clean verdict is the gate.  Unresolved thread counts from stale reviews
    are not surfaced (only a fresh Greptile head-match triggers that path).
    """
    greptile = {"has_review": True, "unresolved": 2, "total": 3}
    result, _ = evaluate(greptile=greptile, comments=[_comment(_marker())])
    assert result.eligible is True
    assert not result.reasons
    assert any("Greptile review stale" in w for w in result.warnings)


@pytest.mark.parametrize("score", [6, 7, 100])
def test_score_above_the_rubric_is_rejected(gh_comments: Any, score: int) -> None:
    """`confidence_score` emits 1-5; a 6 is corruption, not a better review.

    `score < AI_REVIEW_CLEAN_SCORE` waved these through as clean while author,
    SHA and consensus checks all still passed — one corrupted numeric field was
    enough to satisfy the whole alternative path.
    """
    status = _status(gh_comments, [_comment(_marker(score=score))])
    assert status["accepted"] is False
    assert "outside the rubric" in (status["detail"] or "")


def test_failed_summary_comment_fetch_is_unknown_not_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient comment-API failure must not open the AI-review fallback.

    `run_gh` returns "" for both "no Greptile comment" and "the call failed", so
    `fetch_greptile_status` reported `has_review: False` on a timeout. That is
    the same shape as a genuinely un-reviewed PR, and `evaluate_pr` only guarded
    on the GraphQL fetch — so a flaky comment fetch could hand the AI marker a
    PR that Greptile had unresolved feedback on.
    """
    monkeypatch.setattr(smc, "run_gh_checked", lambda *a, **k: None)
    status = smc.fetch_greptile_status(
        "gptme/gptme-contrib", 1382, review_data=([], [])
    )
    assert status["has_review"] is False
    assert status["unknown"] is True


def test_empty_summary_comment_fetch_is_absence_not_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other side of the same coin: a real empty result stays actionable."""
    monkeypatch.setattr(smc, "run_gh_checked", lambda *a, **k: "")
    status = smc.fetch_greptile_status(
        "gptme/gptme-contrib", 1382, review_data=([], [])
    )
    assert status["has_review"] is False
    assert not status.get("unknown")


# --- disposition-based acceptance (replaces the 5/5 score floor) ------------
#
# The literal `score == 5` floor is a sampling event, not a converged state:
# measured on gptme-contrib#1393 with the head frozen, six re-review passes
# with zero code changes scored 4,5,4,5,4. So the gate now reads the finding
# threads directly: no open P0/P1, every P0/P1 finding addressed (replied) AND
# disposed (resolved), and surviving P2s never block.


def _finding_thread(
    severity: str, *, resolved: bool, total: int, fp: str | None = None
) -> dict[str, Any]:
    """One AI finding thread with the reviewer's marker, severity, and replies."""
    fp_line = f'<!-- bob-ai-review-fp {{"fp": "{fp}"}} -->\n' if fp else ""
    body = (
        f"{smc._AI_REVIEW_FINDING_MARKER}\n"
        f"{fp_line}"
        f"🛑 **{severity}** — the hash ignores .state"
    )
    return {
        "isResolved": resolved,
        "comments": {
            "totalCount": total,
            "nodes": [{"author": {"login": AUTHOR}, "body": body}],
        },
    }


def test_open_p0_finding_blocks(gh_comments: Any) -> None:
    """A P0 finding thread that is not resolved hard-blocks, whatever the score."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=1))],
        review_data=([], [_finding_thread("P0", resolved=False, total=1)]),
    )
    assert status["accepted"] is False
    assert "not resolved" in (status["detail"] or "")


def test_open_p1_finding_blocks(gh_comments: Any) -> None:
    status = _status(
        gh_comments,
        [_comment(_marker(score=3))],
        review_data=([], [_finding_thread("P1", resolved=False, total=1)]),
    )
    assert status["accepted"] is False
    assert "P1" in (status["detail"] or "")
    assert "not resolved" in (status["detail"] or "")


def test_resolved_p1_with_reply_is_accepted(gh_comments: Any) -> None:
    """A P1 that was replied to AND resolved is disposed — that is the gate."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=3))],
        review_data=([], [_finding_thread("P1", resolved=True, total=2)]),
    )
    assert status["accepted"] is True


def test_resolved_without_reply_blocks(gh_comments: Any) -> None:
    """The #1389 failure: a resolved P0/P1 thread with no reply is not a
    disposition. Resolution alone is not evidence anybody addressed it."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=3))],
        review_data=([], [_finding_thread("P1", resolved=True, total=1)]),
    )
    assert status["accepted"] is False
    assert "without a reply" in (status["detail"] or "")


def test_resolved_without_reply_but_auto_resolved_is_accepted(
    gh_comments: Any,
) -> None:
    """The reviewer retires a finding a later pass no longer reports — the
    marker's `auto_resolved` ledger names those fingerprints. Together with an
    outdated thread (the flagged lines changed after it was posted) that is
    evidence of a fix, so no reply is owed. Retirement on unchanged lines is
    not: see `test_retired_p1_on_unchanged_lines_blocks_the_1430_replay`.

    Scored 5, not 3, because those are the states that can actually coexist: the
    retirement and the score are written by the same reviewer run, so a run that
    retired the P1 no longer reports one. A score of 3 alongside nothing but
    auto-resolved threads is a contradiction, and the recall guard blocks it —
    see `test_auto_resolved_thread_does_not_satisfy_the_recall_guard`."""
    fp = "abcdef123456"
    body = (
        f"{smc._AI_REVIEW_FINDING_MARKER}\n"
        f'<!-- bob-ai-review-fp {{"fp": "{fp}"}} -->\n'
        f"🛑 **P1** — the hash ignores .state"
    )
    thread = {
        "isResolved": True,
        "isOutdated": True,
        "comments": {
            "totalCount": 1,
            "nodes": [{"author": {"login": AUTHOR}, "body": body}],
        },
    }
    marker = _marker(score=5, auto_resolved=[fp])
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is True


def _retired_p1_thread(fp: str, **extra: Any) -> dict[str, Any]:
    """A P1 thread the reviewer resolved with no reply (totalCount 1)."""
    body = (
        f"{smc._AI_REVIEW_FINDING_MARKER}\n"
        f'<!-- bob-ai-review-fp {{"fp": "{fp}"}} -->\n'
        f"🛑 **P1** — a cancel before the final usage chunk bills only "
        f"visible output"
    )
    thread: dict[str, Any] = {
        "isResolved": True,
        "comments": {
            "totalCount": 1,
            "nodes": [{"author": {"login": AUTHOR}, "body": body}],
        },
    }
    thread.update(extra)
    return thread


def test_retired_p1_on_unchanged_lines_blocks_the_1430_replay(
    gh_comments: Any,
) -> None:
    """Replay of gptme/gptme-cloud#1430 (ErikBjare/bob#1810).

    1. The reviewer posts P1 `cf0fa961d63c` on the billing path.
    2. The head moves (`025ea7c24`) without touching the flagged lines, so
       GitHub keeps the thread `isOutdated: false`.
    3. The next pass, at the new head, omits the finding: the marker scores 5,
       publishes no findings, and records the fingerprint in `auto_resolved`
       after resolving the thread with no reply.

    The old gate read the ledger entry as "the fix stopped it reproducing" and
    merged. The finding was real (gptme/gptme-cloud#1440 fixed it a day later),
    so the gate must refuse and still count the P1 as open."""
    fp = "cf0fa961d63c"
    marker = _marker(score=5, findings=[], auto_resolved=[fp])
    status = _status(
        gh_comments,
        [_comment(marker)],
        review_data=([], [_retired_p1_thread(fp, isOutdated=False)]),
    )
    assert status["accepted"] is False
    detail = status["detail"] or ""
    assert "P1 finding retired by the reviewer on unchanged lines" in detail
    assert "not disposed" in detail


def test_retired_p1_with_unknown_outdated_flag_blocks(gh_comments: Any) -> None:
    """A thread payload without `isOutdated` (an older query, a cached
    snapshot) must not retire a P1: only an explicit `true` proves the flagged
    lines changed."""
    fp = "cf0fa961d63c"
    marker = _marker(score=5, findings=[], auto_resolved=[fp])
    for extra in ({}, {"isOutdated": None}, {"isOutdated": "true"}):
        status = _status(
            gh_comments,
            [_comment(marker)],
            review_data=([], [_retired_p1_thread(fp, **extra)]),
        )
        assert status["accepted"] is False, extra


def test_retired_outdated_p1_reopened_by_a_human_blocks(gh_comments: Any) -> None:
    """An outdated thread the reviewer retired counts as superseded only while
    it stays resolved. A human reopening it before the next review pass makes
    the P1 live again, so the gate must refuse until it is resolved."""
    fp = "cf0fa961d63c"
    marker = _marker(score=5, findings=[], auto_resolved=[fp])
    thread = _retired_p1_thread(fp, isOutdated=True, isResolved=False)
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is False
    assert "not resolved" in (status["detail"] or "")


def test_retired_outdated_p1_still_resolved_is_superseded(gh_comments: Any) -> None:
    """Counterpart: the resolved, outdated, omitted P1 keeps clearing."""
    fp = "cf0fa961d63c"
    marker = _marker(score=5, findings=[], auto_resolved=[fp])
    thread = _retired_p1_thread(fp, isOutdated=True)
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is True


def test_retired_p1_on_unchanged_lines_clears_on_a_disposing_reply(
    gh_comments: Any,
) -> None:
    """The way out is a disposition: a reply citing the fix or the
    counter-evidence (`ai-review-dispose.py`) makes the thread resolved AND
    replied, which the gate accepts as before."""
    fp = "cf0fa961d63c"
    thread = _retired_p1_thread(fp, isOutdated=False)
    thread["comments"]["totalCount"] = 2
    thread["comments"]["nodes"].append(
        {
            "author": {"login": AUTHOR},
            "body": "Fixed in abc1234.\n"
            f'<!-- bob-ai-review-disposition {{"fp": "{fp}", '
            '"reason": "fixed"} -->',
        }
    )
    marker = _marker(score=5, findings=[], auto_resolved=[fp])
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is True
    # A subsequent acknowledgment must not undo the idempotent disposition.
    thread["comments"]["nodes"].append({"body": "thanks, agreed"})
    thread["comments"]["totalCount"] = 3
    thread["lastReply"] = {"nodes": [{"body": "thanks, agreed"}]}
    status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
    assert status["accepted"] is True


def test_retired_p1_with_a_bare_second_comment_still_blocks(
    gh_comments: Any,
) -> None:
    """A second comment is not a disposition (ErikBjare/bob#1810, item 2).
    Replies with no stamp, or a stamp for another finding, leave the P1 open."""
    fp = "cf0fa961d63c"
    marker = _marker(score=5, findings=[], auto_resolved=[fp])
    other = '<!-- bob-ai-review-disposition {"fp": "0123456789ab"} -->'
    for last in (
        {"nodes": [{"body": "ack, looking"}]},
        {"nodes": [{"body": other}]},
        None,
    ):
        thread = _retired_p1_thread(fp, isOutdated=False)
        thread["comments"]["totalCount"] = 2
        if last is not None:
            thread["comments"]["nodes"].extend(last["nodes"])
        status = _status(gh_comments, [_comment(marker)], review_data=([], [thread]))
        assert status["accepted"] is False, last
        assert "not disposed" in (status["detail"] or "")


def test_unanchored_p0p1_fails_closed(gh_comments: Any) -> None:
    """A score <= 3 with no P0/P1 finding thread at all is unverifiable. The
    finding may be unanchored (only in the summary body) or the reviewer may
    have stopped posting. Fail closed rather than merge an unverified P0/P1."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=2))],
        review_data=([], []),
    )
    assert status["accepted"] is False
    assert "disposed" in (status["detail"] or "")


def test_unreadable_thread_state_fails_closed(gh_comments: Any) -> None:
    """review_data=None (fetch failed) is unknown, never clean — same fail-closed
    property as the Greptile fallback."""
    status = _status(gh_comments, [_comment(_marker())], review_data=None)
    assert status["accepted"] is False
    assert "could not read" in (status["detail"] or "")


def test_p0p1_score_with_all_disposed_passes(gh_comments: Any) -> None:
    """A score of 3 (one P1 reported) is acceptable when the P1 thread proves
    it was replied to and resolved — the disposition is the truth, not the
    score."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=3))],
        review_data=([], [_finding_thread("P1", resolved=True, total=2)]),
    )
    assert status["accepted"] is True
    assert "findings disposed" in (status["detail"] or "")


# --- fail-closed on unreadable severity, and the recall guard's blind spot ---


def _finding_thread_body(
    severity_text: str, *, fp: str | None = None, resolved: bool, total: int
) -> dict[str, Any]:
    """A finding thread whose severity text is written verbatim, so a test can
    render a malformed / missing severity the way a protocol drift would."""
    fp_line = f'<!-- bob-ai-review-fp {{"fp": "{fp}"}} -->\n' if fp else ""
    body = f"{smc._AI_REVIEW_FINDING_MARKER}\n{fp_line}{severity_text}"
    return {
        "isResolved": resolved,
        "comments": {
            "totalCount": total,
            "nodes": [{"author": {"login": AUTHOR}, "body": body}],
        },
    }


def test_finding_without_severity_text_blocks_instead_of_defaulting_to_p2(
    gh_comments: Any,
) -> None:
    """A thread carrying our finding marker whose severity does not parse is NOT
    a P2. The renderer that writes `**P0**` lives in another repo, so a body
    without it means the wire protocol drifted or the body is malformed —
    downgrading a possible P0 to non-blocking would be a fail-open on the parse.
    """
    status = _status(
        gh_comments,
        [_comment(_marker(score=5))],
        review_data=(
            [],
            [
                _finding_thread_body(
                    "Security vulnerability in auth", resolved=False, total=1
                )
            ],
        ),
    )
    assert status["accepted"] is False
    assert "unreadable severity" in (status["detail"] or "")


def test_finding_without_severity_text_can_still_be_disposed(
    gh_comments: Any,
) -> None:
    """Blocking on an unreadable severity must stay clearable the same way a
    P0/P1 is — replied to and resolved — not become a permanent wedge."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=5))],
        review_data=(
            [],
            [
                _finding_thread_body(
                    "Security vulnerability in auth", resolved=True, total=2
                )
            ],
        ),
    )
    assert status["accepted"] is True


def test_severity_below_p2_still_never_blocks(gh_comments: Any) -> None:
    """A readable severity below P2 (P3 if the rubric grows) is non-blocking.
    The fail-closed rule above applies only to severities we
    cannot read at all, so widening the rubric does not wedge the gate."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=5))],
        review_data=(
            [],
            [_finding_thread_body("⚠️ **P3** — nit", resolved=False, total=1)],
        ),
    )
    assert status["accepted"] is True


def test_auto_resolved_thread_does_not_satisfy_the_recall_guard(
    gh_comments: Any,
) -> None:
    """`auto_resolved` is the reviewer's own record that a finding stopped
    reproducing and it retired the thread as bookkeeping. Such a thread is by
    construction not the P0/P1 the score reports for THIS head, so it must not
    stand in for a real disposition — otherwise the reviewer's bookkeeping
    silently disarms the recall guard for an unanchored finding."""
    fp = "abcdef123456"
    status = _status(
        gh_comments,
        [
            _comment(
                _marker(
                    score=2,
                    auto_resolved=[fp],
                    findings=[
                        {"fp": fp, "severity": "P1"},
                        {"fp": "feedface5678", "severity": "P1"},
                    ],
                )
            )
        ],
        review_data=(
            [],
            [
                # Outdated, so the retirement itself is a valid supersession
                # and this test isolates the recall guard.
                {
                    **_finding_thread_body(
                        "🛑 **P1** — the hash ignores .state",
                        fp=fp,
                        resolved=True,
                        total=1,
                    ),
                    "isOutdated": True,
                }
            ],
        ),
    )
    assert status["accepted"] is False
    assert "current marker findings lack disposed threads for: 2 P1" in (
        status["detail"] or ""
    )


def test_refusal_detail_is_not_double_prefixed(gh_comments: Any) -> None:
    """The caller prefixes `AI review `; the shortfall returns a bare fragment.
    Both prefixing produced `AI review AI review P1 finding is not resolved`."""
    status = _status(
        gh_comments,
        [
            _comment(
                _marker(score=3, findings=[{"fp": "cafe1234beef", "severity": "P1"}])
            )
        ],
        review_data=(
            [],
            [_finding_thread("P1", resolved=False, total=1, fp="cafe1234beef")],
        ),
    )
    detail = status["detail"] or ""
    assert detail.count("AI review") == 1, detail
    assert detail == "AI review P1 finding is not resolved"


# --- the recall guard must match the finding the SCORE claims ---------------
#
# `confidence_score` is arithmetic over the finding severities, so a score
# names its findings exactly: 1 = any P0, 2 = 2+ P1, 3 = exactly one P1. A
# single "did we see a P0/P1 thread" boolean let one disposed P1 vouch for a
# different, unanchored P0.


def test_disposed_p1_does_not_vouch_for_an_unanchored_p0(gh_comments: Any) -> None:
    """A score of 1 means the reviewer found a P0 on this head. A resolved and
    replied-to *P1* thread does not verify that P0 was addressed — if the P0
    was unanchored ("Comments outside the diff"), accepting here merges it
    unreviewed, which is exactly what the guard exists to stop."""
    status = _status(
        gh_comments,
        [
            _comment(
                _marker(score=1, findings=[{"fp": "c0ffee123abc", "severity": "P0"}])
            )
        ],
        review_data=(
            [],
            [_finding_thread("P1", resolved=True, total=2, fp="deadbeef1234")],
        ),
    )
    assert status["accepted"] is False
    assert "current marker findings lack disposed threads for: 1 P0" in (
        status["detail"] or ""
    )


def test_two_p1_score_needs_two_disposed_p1_threads(gh_comments: Any) -> None:
    """A score of 2 means two or more P1s. One disposed P1 thread leaves the
    other unaccounted for, so the count has to match, not just the severity."""
    marker = _marker(
        score=2,
        findings=[
            {"fp": "a1b2c3d4e5f6", "severity": "P1"},
            {"fp": "b1c2d3e4f5a6", "severity": "P1"},
        ],
    )
    one_disposed = _status(
        gh_comments,
        [_comment(marker)],
        review_data=(
            [],
            [_finding_thread("P1", resolved=True, total=2, fp="a1b2c3d4e5f6")],
        ),
    )
    assert one_disposed["accepted"] is False
    assert "current marker findings lack disposed threads for: 1 P1" in (
        one_disposed["detail"] or ""
    )

    both_disposed = _status(
        gh_comments,
        [_comment(marker)],
        review_data=(
            [],
            [
                _finding_thread("P1", resolved=True, total=2, fp="a1b2c3d4e5f6"),
                _finding_thread("P1", resolved=True, total=2, fp="b1c2d3e4f5a6"),
            ],
        ),
    )
    assert both_disposed["accepted"] is True


def test_disposed_p0_satisfies_a_p0_score(gh_comments: Any) -> None:
    """The guard is a correspondence check, not a ban on low scores: a score of
    1 with its P0 replied to and resolved is disposed, and passes."""
    status = _status(
        gh_comments,
        [
            _comment(
                _marker(score=1, findings=[{"fp": "facefeed1234", "severity": "P0"}])
            )
        ],
        review_data=(
            [],
            [_finding_thread("P0", resolved=True, total=2, fp="facefeed1234")],
        ),
    )
    assert status["accepted"] is True


def test_unreadable_severity_thread_does_not_credit_a_claimed_p0(
    gh_comments: Any,
) -> None:
    """A disposed thread whose severity did not parse could have been anything.
    Crediting it against a P0 the score reports would be guessing in the merge
    direction, so it clears its own block without vouching for the P0."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=1))],
        review_data=(
            [],
            [_finding_thread_body("Security vulnerability", resolved=True, total=2)],
        ),
    )
    assert status["accepted"] is False
    assert "only 0 disposed P0" in (status["detail"] or "")


# --- score corruption is bounded at BOTH ends -------------------------------


@pytest.mark.parametrize("score", [0, -1, -5])
def test_scores_below_the_rubric_are_rejected(gh_comments: Any, score: int) -> None:
    """`confidence_score` emits 1-5; abstain is `None`, never 0. Replacing the
    old `score != 5` equality with an upper bound alone would newly admit 0 and
    negatives, which then read as "a bad score the disposition check can clear"
    rather than as the impossible markers they are — and with one disposed
    P0/P1 thread present they would have been accepted."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=score))],
        review_data=([], [_finding_thread("P1", resolved=True, total=2)]),
    )
    assert status["accepted"] is False
    assert "outside the rubric" in (status["detail"] or "")


# --- finding threads must be OURS, not merely marker-shaped ------------------


def _foreign_finding_thread(severity: str, *, author: str) -> dict[str, Any]:
    """A thread that looks exactly like one of our findings but was written by
    somebody else — the marker is a label, not a signature."""
    body = f"{smc._AI_REVIEW_FINDING_MARKER}\n🛑 **{severity}** — forged"
    return {
        "isResolved": True,
        "comments": {
            "totalCount": 2,
            "nodes": [{"author": {"login": author}, "body": body}],
        },
    }


def test_forged_finding_thread_does_not_dispose_a_claimed_p0(
    gh_comments: Any,
) -> None:
    """Anyone with write access can paste the finding marker and `**P0**` into a
    review thread, resolve it and reply once. Counting that as a disposition
    hands the recall guard a forged answer for a P0 that was never addressed —
    so a thread not authored by our reviewer is not one of our findings."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=1))],
        review_data=([], [_foreign_finding_thread("P0", author="mallory")]),
    )
    assert status["accepted"] is False
    assert "only 0 disposed P0" in (status["detail"] or "")


def test_our_own_finding_thread_still_counts(gh_comments: Any) -> None:
    """Negative control for the author check: the same thread from the reviewer
    itself disposes the P0 exactly as before."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=1))],
        review_data=([], [_foreign_finding_thread("P0", author=AUTHOR)]),
    )
    assert status["accepted"] is True


def test_forged_open_finding_thread_does_not_block_either(gh_comments: Any) -> None:
    """The check cuts both ways and must not become a griefing vector: a forged
    *unresolved* P0 is not our finding, so it cannot wedge the AI-review path.
    (It is still an unresolved thread to the human-thread check, which is where
    a stranger's review comment belongs.)"""
    thread = _foreign_finding_thread("P0", author="mallory")
    thread["isResolved"] = False
    status = _status(
        gh_comments,
        [_comment(_marker(score=5))],
        review_data=([], [thread]),
    )
    assert status["accepted"] is True


# --- a PRESENT `findings` key is authoritative, even empty or unreadable -----


def test_empty_findings_list_does_not_fall_back_to_the_score_guard(
    gh_comments: Any,
) -> None:
    """`findings: []` with `score: 1` is a self-contradictory marker. Reading
    the empty list as "key absent" drops to the score-only guard, which accepts
    any disposed P0 thread — so a stale, already-disposed P0 would clear a head
    whose own P0 was never addressed. Presence is the signal, not truthiness."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=1, findings=[]))],
        review_data=([], [_finding_thread("P0", resolved=True, total=2)]),
    )
    assert status["accepted"] is False
    assert "publishes 0 P0 finding(s)" in (status["detail"] or "")


def test_findings_entry_without_a_fingerprint_fails_closed(gh_comments: Any) -> None:
    """Silently skipping an unreadable entry shrinks the set of dispositions
    demanded — the fail-open direction. An entry we cannot read is refused."""
    status = _status(
        gh_comments,
        [_comment(_marker(score=1, findings=[{"severity": "P0"}]))],
        review_data=([], [_finding_thread("P0", resolved=True, total=2)]),
    )
    assert status["accepted"] is False
    assert "cannot read" in (status["detail"] or "")


def test_findings_must_account_for_the_score(gh_comments: Any) -> None:
    """A score of 2 means two or more P1s; publishing one P1 entry contradicts
    it, so the marker is refused rather than half-believed."""
    fp = "aaaabbbbcccc"
    status = _status(
        gh_comments,
        [_comment(_marker(score=2, findings=[{"fp": fp, "severity": "P1"}]))],
        # The one published finding IS disposed, so this isolates the score
        # check from the per-fingerprint one.
        review_data=(
            [],
            [
                _finding_thread_body(
                    "\u274c **P1** \u2014 the hash ignores .state",
                    fp=fp,
                    resolved=True,
                    total=2,
                )
            ],
        ),
    )
    assert status["accepted"] is False
    assert "publishes 1 P1 finding(s), not 2" in (status["detail"] or "")


def test_missing_findings_key_still_uses_the_legacy_score_guard(
    gh_comments: Any,
) -> None:
    """Negative control: markers written before `findings` existed must keep
    working, or the gate breaks on every PR reviewed by an older reviewer."""
    marker = _marker(score=3)
    assert "findings" not in marker
    status = _status(
        gh_comments,
        [_comment(marker)],
        review_data=([], [_finding_thread("P1", resolved=True, total=2)]),
    )
    assert status["accepted"] is True


def test_disposed_p1_thread_does_not_satisfy_a_p0_findings_entry(
    gh_comments: Any,
) -> None:
    """A fingerprint outlives a severity. The reviewer can re-raise the same
    finding at a higher severity on a later head while the old, already-disposed
    thread still renders the OLD severity — and matching on fingerprint alone
    then credits a P0 entry to a disposed P1 thread. That is reachable exactly
    when the re-raised P0 could not be anchored to a diff line, i.e. when this
    guard is the only thing still checking."""
    fp = "deadbeef1234"
    status = _status(
        gh_comments,
        [_comment(_marker(score=1, findings=[{"fp": fp, "severity": "P0"}]))],
        review_data=(
            [],
            [
                _finding_thread_body(
                    "❌ **P1** — the hash ignores .state",
                    fp=fp,
                    resolved=True,
                    total=2,
                )
            ],
        ),
    )
    assert status["accepted"] is False
    assert "1 P0" in (status["detail"] or "")


def test_matching_severity_still_disposes(gh_comments: Any) -> None:
    """Negative control: the same fingerprint with the severity the marker
    actually claims disposes it, so the tightening costs nothing legitimate."""
    fp = "deadbeef1234"
    status = _status(
        gh_comments,
        [_comment(_marker(score=1, findings=[{"fp": fp, "severity": "P0"}]))],
        review_data=(
            [],
            [
                _finding_thread_body(
                    "🛑 **P0** — the hash ignores .state",
                    fp=fp,
                    resolved=True,
                    total=2,
                )
            ],
        ),
    )
    assert status["accepted"] is True


# --- P2 deferred fixes (raised on #1393, landed separately) ---


def test_agreement_threshold_exceeding_requested_passes_is_rejected(
    gh_comments: Any,
) -> None:
    """min_agreement > requested is internally impossible and must be rejected.

    FULL_CONSENSUS has requested=3; a marker with min_agreement=5 passes the
    clamping guard (applied == asked, so not clamped) while being semantically
    incoherent — 5 agreeing passes cannot arise from 3 requested passes.  Our
    reviewer clamps the threshold to ≤ requested, so this is only reachable via
    a corrupted or foreign marker; the author check already blocks foreign
    markers, but internal consistency must be rejected uniformly.
    """
    consensus = dict(FULL_CONSENSUS, min_agreement=5, min_agreement_requested=5)
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "exceeds requested pass count" in (status["detail"] or "")


def test_agreement_threshold_exceeding_requested_agreement_is_rejected(
    gh_comments: Any,
) -> None:
    """min_agreement > min_agreement_requested inflates the bar without authorization.

    FULL_CONSENSUS has requested=3 and min_agreement_requested=2.  A marker
    with min_agreement=3 passes the existing clamping guard (applied == asked
    is False because 3 > 2, i.e. it wasn't clamped *down*) and also passes the
    pass-count guard (3 is not > 3).  But it is claiming stronger consensus than
    was ever requested — a corrupted marker could use this to appear to meet a
    higher bar than the review was calibrated for, potentially letting a
    degraded review pass as if it had stronger evidence.
    """
    consensus = dict(FULL_CONSENSUS, min_agreement=3, min_agreement_requested=2)
    status = _status(gh_comments, [_comment(_marker(consensus=consensus))])
    assert status["accepted"] is False
    assert "exceeds requested agreement" in (status["detail"] or "")


def test_marker_lookup_failure_is_surfaced_as_distinct_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient API failure must not silently look like 'no marker posted'.

    The old code called ``_fetch_ai_review_marker``, which collapsed
    ``MARKER_LOOKUP_FAILED`` to ``None``.  So a timeout or rate-limited call
    looked identical to a PR our reviewer never posted on — both produced
    ``{"accepted": False, "detail": None}`` and the gate said "Greptile review
    not found" with nothing explaining why the AI fallback did not apply.
    """
    monkeypatch.setattr(smc, "run_gh_checked", lambda *a, **k: None)
    monkeypatch.setattr(smc, "run_gh", lambda *a, **k: "")
    status = smc.fetch_ai_review_status(
        "gptme/gptme-contrib", 1382, head_sha=HEAD_SHA, expected_author=AUTHOR
    )
    assert status["accepted"] is False
    assert "lookup failed" in (status["detail"] or "")
