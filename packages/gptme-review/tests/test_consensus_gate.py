"""Edge cases of the consensus verdict that the gate tests do not reach."""

from gptme_review.consensus_gate import consensus_shortfall


def test_lost_pass_with_both_agreement_thresholds_zero_refuses_not_raises() -> None:
    """2/3 passes, thresholds 0/0: no non-zero threshold to compare, so it must refuse.

    ``max()`` over the empty set of non-zero thresholds used to raise ValueError.
    """
    consensus = {
        "requested": 3,
        "answered": 2,
        "jobs_requested": 9,
        "jobs_answered": 6,
        "min_agreement": 0,
        "min_agreement_requested": 0,
    }
    assert "threshold below 1" in (consensus_shortfall(consensus) or "")
