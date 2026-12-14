"""Per-shard evidence must survive mixed min(pass)/sum(job) accounting."""

import sys
from pathlib import Path
from typing import Any

import pytest
from gptme_review.core import consensus_state
from gptme_review.shard import Shard, merge_shard_usage

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_self_merge_ai_review_gate import (  # type: ignore[import-not-found]  # noqa: E402
    FULL_CONSENSUS,
    _comment,
    _marker,
    _status,
    gh_comments,
)

# Reuse the gate's fixture so these also exercise the published marker path.
__all__ = ["gh_comments"]


@pytest.mark.parametrize(
    ("first_jobs", "second_passes", "second_jobs", "agreement", "accepted"),
    [
        (6, 2, 6, 1, False),
        (9, 2, 6, 1, True),
        (9, 0, 0, 1, False),
        (9, 2, 6, 2, False),
    ],
)
def test_sharded_lost_pass_checks_each_shard(
    gh_comments: Any,
    first_jobs: int,
    second_passes: int,
    second_jobs: int,
    agreement: int,
    accepted: bool,
) -> None:
    """Use the producer's actual mixed min/sum accounting, not hand-built counts."""

    def usage(passes: int, jobs: int) -> dict[str, int]:
        return {
            "consensus_requested_passes": 3,
            "consensus_passes": passes,
            "consensus_requested_jobs": 9,
            "consensus_answered_jobs": jobs,
            "consensus_min_agreement_requested": agreement,
            "consensus_min_agreement": agreement,
        }

    merged = merge_shard_usage(
        [usage(3, first_jobs), usage(second_passes, second_jobs)],
        [Shard(1), Shard(2)],
    )
    status = _status(
        gh_comments,
        [
            _comment(
                _marker(consensus=consensus_state(merged), sharded=merged["sharded"])
            )
        ],
    )
    assert status["accepted"] is accepted
    if not accepted:
        assert "shard" in status["detail"]


def test_legacy_sharded_lost_pass_without_shard_evidence_is_rejected(
    gh_comments: Any,
) -> None:
    consensus = dict(FULL_CONSENSUS, answered=2, jobs_requested=18, jobs_answered=12)
    status = _status(
        gh_comments,
        [_comment(_marker(consensus=consensus, sharded={"shards": 2}))],
    )
    assert status["accepted"] is False
    assert "shard" in status["detail"]


def test_sharded_aggregate_must_match_its_shards(gh_comments: Any) -> None:
    """The top-level counts are min(passes)/sum(jobs); a forged total is refused."""
    shard = {
        "requested": 3,
        "answered": 3,
        "jobs_requested": 9,
        "jobs_answered": 9,
        "min_agreement": 2,
        "min_agreement_requested": 2,
    }
    consensus = dict(FULL_CONSENSUS, jobs_requested=18, jobs_answered=18)
    ok = _status(
        gh_comments,
        [
            _comment(
                _marker(
                    consensus=consensus,
                    sharded={"shards": 2, "consensus": [shard, shard]},
                )
            )
        ],
    )
    assert ok["accepted"] is True
    forged = dict(consensus, jobs_answered=17)
    bad = _status(
        gh_comments,
        [
            _comment(
                _marker(
                    consensus=forged,
                    sharded={"shards": 2, "consensus": [shard, shard]},
                )
            )
        ],
    )
    assert bad["accepted"] is False
    assert "disagrees with its shards" in bad["detail"]
