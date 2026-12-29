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
