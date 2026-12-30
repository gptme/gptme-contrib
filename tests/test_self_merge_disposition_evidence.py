"""Exercise the consuming merge predicate with recorded disposition replies."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from gptme_review.disposition_evidence import github_fix_verifier

spec = importlib.util.spec_from_file_location(
    "self_merge_disposition_evidence",
    Path(__file__).resolve().parents[1] / "scripts/github/self-merge-check.py",
)
assert spec and spec.loader
gate = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = gate
spec.loader.exec_module(gate)

FP = "abc123abc123"
REVIEWED, FIX, HEAD = "c" * 40, "a" * 40, "b" * 40


def thread(stamp):
    body = (
        f"{gate._AI_REVIEW_FINDING_MARKER}\n**P1** broken\n"
        f'<!-- bob-ai-review-fp {{"fp":"{FP}"}} -->'
    )
    reply = (
        "Fixed in aaaaaaa."
        if stamp is None
        else (
            "Evidence claim.\n<!-- bob-ai-review-disposition "
            + json.dumps(stamp)
            + " -->"
        )
    )
    return {
        "isResolved": True,
        "isOutdated": False,
        "comments": {
            "totalCount": 2,
            "nodes": [
                {
                    "author": {"login": "TimeToBuildBob"},
                    "body": body,
                    "originalCommit": {"oid": REVIEWED},
                },
                {"author": {"login": "TimeToBuildBob"}, "body": reply},
            ],
        },
    }


def shortfall(stamp, verify_fix=None):
    return gate._ai_review_disposition_shortfall(
        ([], [thread(stamp)]),
        marker={"sha": HEAD, "score": 3, "findings": [{"fp": FP, "severity": "P1"}]},
        score=3,
        head_sha=HEAD,
        expected_author="TimeToBuildBob",
        verify_fix=verify_fix,
    )


@pytest.mark.parametrize(
    "stamp",
    [
        None,
        {"fp": FP, "reason": "fixed", "sha": FIX, "verified": True},
        {"fp": FP, "reason": "fixed"},
        {"fp": FP, "reason": "rejected", "disputes": "Some arbitrary argument."},
        {"fp": FP, "reason": "other"},
    ],
)
def test_direct_api_claims_cannot_release_the_merge_gate(stamp):
    assert shortfall(stamp)


@pytest.mark.parametrize("branch_status", ["ahead", "identical", "behind", "diverged"])
@pytest.mark.parametrize("repair_status", ["ahead", "identical", "behind", "diverged"])
def test_live_branch_and_post_review_ancestry_are_both_required(
    branch_status, repair_status
):
    def api(args):
        endpoint = args[1]
        if endpoint.endswith("pulls/42"):
            return {"head": {"sha": HEAD, "repo": {"full_name": "fork/repo"}}}
        if "/commits/" in endpoint:
            sha = endpoint.rsplit("/", 1)[1]
            return {"sha": FIX if sha == FIX[:7] else sha}
        if endpoint.endswith(f"{FIX}...{HEAD}"):
            return {"status": branch_status, "merge_base_commit": {"sha": FIX}}
        assert endpoint.endswith(f"{REVIEWED}...{FIX}")
        return {"status": repair_status, "merge_base_commit": {"sha": REVIEWED}}

    verifier = github_fix_verifier("org/repo", 42, HEAD, api)
    stamp = {"fp": FP, "reason": "fixed", "sha": FIX[:7]}
    assert (shortfall(stamp, verifier) is None) is (
        branch_status in ("ahead", "identical") and repair_status == "ahead"
    )


def test_deliberate_tradeoff_remains_a_decision_not_a_proof_of_fix():
    assert shortfall({"fp": FP, "reason": "accepted-tradeoff"}) is None


@pytest.mark.parametrize("reason", ["accepted-tradeoff", "fixed"])
@pytest.mark.parametrize(
    ("trailing", "is_decision"),
    [
        ("", True),
        ("\n  ", True),
        ("\n<!-- host signature -->", True),
        (
            '\n<!-- bob-ai-review-disposition {"fp":"another","reason":"other"} -->',
            True,
        ),
        (" This is not my decision.", False),
        ("\nThis is not my decision.\n<!-- host signature -->", False),
        ("\n```", False),
    ],
)
def test_only_terminal_stamps_authorize_a_resolved_finding(
    reason, trailing, is_decision
):
    """Feed the real GitHub reply shape into the consuming merge predicate."""
    stamped = thread({"fp": FP, "reason": reason, "sha": FIX})
    reply = stamped["comments"]["nodes"][1]
    reply["body"] = "Example: " + reply["body"] + trailing
    result = gate._ai_review_disposition_shortfall(
        ([], [stamped]),
        marker={"sha": HEAD, "score": 3, "findings": [{"fp": FP, "severity": "P1"}]},
        score=3,
        head_sha=HEAD,
        expected_author="TimeToBuildBob",
        verify_fix=lambda sha, reviewed: sha == FIX and reviewed == REVIEWED,
    )
    assert (result is None) is is_decision


@pytest.mark.parametrize(
    "stamp", [{"fp": FP, "reason": "fixed"}, {"fp": FP, "reason": "fixed", "sha": FIX}]
)
def test_superseded_finding_does_not_require_legacy_fix_verification(stamp):
    retired = thread(stamp)
    retired["isOutdated"] = True
    assert (
        gate._ai_review_disposition_shortfall(
            ([], [retired]),
            marker={"sha": HEAD, "score": 5, "findings": [], "auto_resolved": [FP]},
            score=5,
            head_sha=HEAD,
            expected_author="TimeToBuildBob",
        )
        is None
    )


@pytest.mark.parametrize("actor", [None, "TimeToBuildBob", "timetobuildbob"])
@pytest.mark.parametrize("retired", [False, True])
def test_disposition_author_identity_is_case_insensitive(actor, retired):
    stamped = thread({"fp": FP, "reason": "accepted-tradeoff"})
    stamped["comments"]["nodes"][1]["author"]["login"] = "timetobuildbob"
    marker = {"sha": HEAD, "score": 3, "findings": [{"fp": FP, "severity": "P1"}]}
    if retired:
        marker["auto_resolved"] = [FP]
    assert (
        gate._ai_review_disposition_shortfall(
            ([], [stamped]),
            marker=marker,
            score=3,
            head_sha=HEAD,
            expected_author="TimeToBuildBob",
            actor_login=actor,
        )
        is None
    )


def test_carried_retirement_cannot_bless_an_invalid_fix_for_a_current_finding():
    stamp = {"fp": FP, "reason": "fixed", "sha": FIX}
    carried = thread(stamp)
    carried["isOutdated"] = True
    assert (
        gate._ai_review_disposition_shortfall(
            ([], [carried]),
            marker={
                "sha": HEAD,
                "score": 3,
                "auto_resolved": [FP],
                "findings": [{"fp": FP, "severity": "P1"}],
            },
            score=3,
            head_sha=HEAD,
            expected_author="TimeToBuildBob",
        )
        is not None
    )


@pytest.mark.parametrize("outdated", [False, True])
@pytest.mark.parametrize("still_reported", [False, True])
@pytest.mark.parametrize("held", [False, True])
def test_rereview_can_retire_a_resolved_fix_after_history_rewrite(
    outdated, still_reported, held
):
    """Use publication reconciliation output as the consuming gate's ledger."""
    from types import SimpleNamespace

    from gptme_review import core, writer

    publisher = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="bob-ai-review"))
    finding = {
        "file": "app.py",
        "body": "Drops saved state on restart",
        "severity": "P1",
    }
    fp = core.finding_fingerprint(finding)
    stamp = {"fp": fp, "reason": "fixed", "sha": FIX}
    carried = thread(stamp)
    carried["isOutdated"] = outdated
    root_body = carried["comments"]["nodes"][0]["body"].replace(FP, fp)
    carried["comments"]["nodes"][0]["body"] = root_body
    findings = [finding] if still_reported else []
    threads = [
        {
            "id": "PRRT_rebased_fix",
            "body": root_body,
            "isResolved": True,
            "isOutdated": outdated,
        }
    ]
    _, retired = publisher.reconcile_inline_threads(
        findings, threads, held_fps={fp} if held else set()
    )
    assert bool(retired) is (outdated and not still_reported and not held)
    fp_by_thread = {
        t["id"]: str(t["entry"]["fp"])
        for t in publisher.open_finding_threads(threads, include_resolved_outdated=True)
        if t["entry"]
    }
    marker = {
        "sha": HEAD,
        "score": 3 if still_reported else 5,
        "findings": [{"fp": fp, "severity": "P1"}] if still_reported else [],
        "auto_resolved": [fp_by_thread[t] for t in retired if t in fp_by_thread],
    }
    result = gate._ai_review_disposition_shortfall(
        ([], [carried]),
        marker=marker,
        score=marker["score"],
        head_sha=HEAD,
        expected_author="TimeToBuildBob",
        verify_fix=lambda sha, reviewed: False,  # pre-rebase commits diverged
    )
    assert (result is None) is (outdated and not still_reported and not held)


@pytest.mark.parametrize("severity", ["P0", "P1", "P2"])
@pytest.mark.parametrize("resolved", [False, True])
@pytest.mark.parametrize("reply_present", [False, True])
def test_invalid_fix_stamp_preserves_the_lower_severity_thread_rule(
    severity, resolved, reply_present
):
    """The consuming gate must treat a stamped P2 like the same plain reply."""
    stamped = thread({"fp": FP, "reason": "fixed", "sha": FIX})
    stamped["isResolved"] = resolved
    stamped["comments"]["nodes"][0]["body"] = stamped["comments"]["nodes"][0][
        "body"
    ].replace("**P1**", f"**{severity}**")
    if not reply_present:
        stamped["comments"]["nodes"].pop()
        stamped["comments"]["totalCount"] = 1
    result = gate._ai_review_disposition_shortfall(
        ([], [stamped]),
        marker={
            "sha": HEAD,
            "score": 4,
            "findings": [{"fp": FP, "severity": severity}],
        },
        score=4,
        head_sha=HEAD,
        expected_author="TimeToBuildBob",
        verify_fix=lambda sha, reviewed: False,
    )
    assert (result is None) is (severity == "P2" and resolved and reply_present)
