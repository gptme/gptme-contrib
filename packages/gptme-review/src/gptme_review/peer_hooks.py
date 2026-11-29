"""Neutral defaults for the host-specific hooks ``review_main`` calls.

Bob's host (``scripts/github/ai-review.py``) supplies the real implementations
of the round cap, decision context, test-finding demotion, shape advisories and
the run ledger. A peer host that runs ``gptme_review`` alone gets these no-ops
so the shared pipeline still works without those Bob-only features.
"""

from __future__ import annotations

from dataclasses import dataclass, field

REVIEW_ROUND_CAP = 4
ROUND_CAP_REASON = "review_round_cap"
TEST_FINDING_ROUND_CAP_REASON = "test_finding_round_cap"


def blocking_round_streak(history: list[dict], head_sha: str) -> list[int]:
    """No history tracking in a peer host: the round cap never trips."""
    return []


def explicit_review_pending(
    repo: str, number: int, existing: dict | None, state: dict
) -> bool:
    return False


def record_round_cap(
    repo: str,
    number: int,
    head_sha: str,
    existing: dict | None,
    state: dict,
    streak: list[int],
) -> bool:
    return True


@dataclass
class DecisionContext:
    text: str = ""
    reason: str = ""
    task_files: list[str] = field(default_factory=list)
    policy_included: bool = False


def build_decision_context(
    *, pr_body: str, pr_author: str, diff: str
) -> DecisionContext:
    return DecisionContext()


def record_decision_context(
    repo: str, number: int, head_ref: object, decision_context: DecisionContext
) -> None:
    return None


def demote_test_findings_after_round_one(
    findings: list[dict], history: list[dict], head_sha: str
) -> tuple[list[dict], list[dict]]:
    return findings, []


def collect_shape_findings(
    diff: str, contents: dict[str, str], fully_preloaded: set[str]
) -> list[dict]:
    return []


def log_agent_run(
    args: object,
    full_head_sha: str,
    model: str,
    findings: list[dict],
    wall_s: float,
    *,
    error: str | None = None,
) -> None:
    return None
