"""Merge-gate verdict on a review's consensus record.

Split out of ``scripts/github/self-merge-check.py`` (file-size ratchet); that
script loads this module by path.
"""

from __future__ import annotations

from typing import Any


def consensus_shortfall(consensus: Any, sharded: Any = None) -> str | None:
    """Why a review's consensus is not trustworthy evidence, or None if it is.

    Rejects incomplete answered passes, a *clamped* agreement threshold and a
    run where nothing at all answered. A wholly lost pass is a refusal when the
    agreement threshold is >= 2 (the surviving passes become a stricter
    "2-of-N-1" filter than the one requested, so a finding seen by one surviving
    pass is dropped); at threshold 1 no finding is filtered by agreement, so the
    complete answered passes are evidence (Erik, 2026-11-24):

    - lost jobs: a pass counts as "answered" when any single one of its aspect
      jobs returns, so a wave can lose two thirds of its jobs and still report
      every pass answered. Shards must each establish complete answered passes;
      the merged min(pass counts)/sum(job counts) cannot establish that.
    - clamped agreement: the filter that ran is weaker than the filter asked for.
    - zero answered: every call failed, so there are no findings, so the score
      computes to a clean 5/5 off an empty result. That is the exact recall
      failure this whole function exists to catch.
    """
    if not isinstance(consensus, dict):
        # Absent or malformed. The reviewer's contract is explicit that a missing
        # record means "no consensus stage ran" (single-pass sweep review, or the
        # agent engine) and must be read as unknown -- never as full consensus.
        return "no consensus record (single-pass or agent review)"

    def _int(key: str) -> int | None:
        value = consensus.get(key)
        # bool is an int subclass in Python, but it is never a valid count.
        return value if type(value) is int else None

    requested, answered = _int("requested"), _int("answered")
    jobs_requested, jobs_answered = _int("jobs_requested"), _int("jobs_answered")
    if requested is None or answered is None:
        return "consensus record is missing pass counts"
    if jobs_requested is None or jobs_answered is None:
        return "consensus record is missing job counts"

    if (
        isinstance(sharded, dict)
        and type(sharded.get("shards")) is int
        and sharded["shards"] > 1
    ):
        shards = sharded.get("consensus")
        if isinstance(shards, list) and len(shards) == sharded["shards"]:
            for index, state in enumerate(shards, 1):
                if shortfall := consensus_shortfall(state):
                    return f"shard {index}: {shortfall}"
            # The top-level counts are min(pass counts) / sum(job counts);
            # a record that disagrees with its own shards is incoherent.
            for key, agg in (
                ("answered", min),
                ("requested", min),
                ("jobs_answered", sum),
                ("jobs_requested", sum),
            ):
                values = [st.get(key) for st in shards]
                if any(type(v) is not int for v in values):
                    return f"shard consensus is missing {key}"
                if agg(values) != _int(key):
                    return f"consensus {key} disagrees with its shards"
            return None
        if answered < requested:
            return "lost pass in sharded review without per-shard consensus evidence"

    # A complete single pass (1/1 passes and jobs, agreement 1/1) is evidence:
    # Erik, 2026-11-24, a clean single Claude review counts wherever a DeepSeek
    # review does. A second pass run only to satisfy a count is not evidence.
    # What is still refused is a pass that did not fully answer, below.
    if answered < 1 or jobs_answered < 1:
        return "no consensus pass answered"
    if answered > requested:
        return f"consensus has invalid pass counts ({answered}/{requested} answered)"
    if answered < requested:
        # Narrow reading of the 2026-11-24 rule: a lost pass is accepted only
        # when agreement filters nothing (threshold 1); at >= 2 the survivors
        # filter 2-of-(N-1), which needs Erik's decision. Job counts aggregate
        # across passes: expect the answered passes' share, else refuse.
        thresholds = (_int("min_agreement"), _int("min_agreement_requested"))
        if None in thresholds or max((t for t in thresholds if t), default=0) > 1:
            return (
                f"consensus degraded ({answered}/{requested} passes answered, "
                f"agreement threshold above 1 filters findings)"
            )
        if jobs_requested % requested != 0:
            return (
                f"consensus degraded ({answered}/{requested} passes answered, "
                f"job share not derivable from {jobs_requested} jobs)"
            )
        jobs_needed = jobs_requested // requested * answered
    else:
        jobs_needed = jobs_requested
    if jobs_answered < jobs_needed:
        return f"consensus degraded ({jobs_answered}/{jobs_needed} jobs answered)"
    if jobs_answered > jobs_requested:
        return (
            f"consensus has invalid job counts "
            f"({jobs_answered}/{jobs_requested} answered)"
        )

    applied, asked = _int("min_agreement"), _int("min_agreement_requested")
    if applied is None or asked is None:
        return "consensus record is missing agreement thresholds"
    # A threshold below 1 is not a weaker consensus, it is *no* consensus: a
    # finding surviving on zero agreeing passes is exactly what a single pass
    # already produces. Checking only `applied < asked` misses it, because a
    # record with min_agreement 0 AND min_agreement_requested 0 is unclamped and
    # would read as full consensus — while `answered >= 1` above is satisfied by
    # one pass. That combination hands the gate a single-pass review dressed as
    # consensus, gutting the recall guard this whole path exists to enforce.
    # Negatives are rejected by the same test rather than a separate one; both
    # mean "no agreement was required".
    if applied < 1 or asked < 1:
        return (
            f"consensus agreement threshold below 1 "
            f"(applied {applied}, requested {asked})"
        )
    if applied < asked:
        return f"consensus agreement clamped to {applied} (requested {asked})"
    # A marker that claims a stronger agreement bar than was requested is
    # incoherent: if the reviewer was asked for min_agreement=2, a marker
    # carrying min_agreement=3 is inflating the bar without authorization.
    # A corrupted or foreign marker could carry this and would otherwise slip
    # through both the clamping guard (applied == asked would satisfy it) and
    # the pass-count guard below.  Both directions of drift must be rejected.
    if applied > asked:
        return (
            f"consensus agreement threshold {applied} exceeds requested agreement "
            f"{asked}"
        )
    # An agreement threshold higher than the requested pass count is internally
    # impossible: you cannot have 5 agreeing passes when only 3 were requested.
    # This is not emitted by our reviewer (it clamps threshold ≤ requested), but
    # a corrupted or foreign marker could carry it. Treating it as valid would let
    # a marker escape the clamping guard while still being semantically incoherent.
    if applied > requested:
        return (
            f"consensus agreement threshold {applied} exceeds requested pass count "
            f"{requested}"
        )
    return None
