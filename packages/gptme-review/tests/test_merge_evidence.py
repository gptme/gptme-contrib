"""A finding's verification text must be about that finding.

The bodies are shortened from the review of gptme/gptme-contrib#4475 at
1af9f6801620: one pass reported the noise floor, another the drop branch 50
lines below, and the published P1 carried the drop branch's verification.
"""

from __future__ import annotations

import pytest
from gptme_review import core

NOISE_FLOOR = {
    "severity": "P1",
    "file": "live_client.py",
    "line": 540,
    "body": "`_on_caller_audio` raises `_noise_rms` for caller speech, so a long "
    "caller turn is learned as noise and the hold releases the reply.",
    "verification": "Computed the noise estimate after 12.7 s of speech.",
    "suggestion": "Exclude speech from the noise estimate.",
}
DROP_BRANCH = {
    "severity": "P2",
    "file": "live_client.py",
    "line": 541,  # 590 in the review; next door here, so any matcher groups them
    "body": "The drop branch in `_hold_speech` treats late words of the answered "
    "caller turn as a new turn and deletes the held reply.",
    "verification": "Traced `_on_user_text`, which resets `_words_quiet` on any "
    "non-blank delta, and the drop condition, which does not check the turn.",
    "suggestion": "Remember whether the words opened a new caller turn before "
    "dropping what is held.",
}


def _merge_by_consensus(a: dict, b: dict) -> dict:
    kept, _ = core.consensus_findings([[a], [b]], min_agreement=2)
    merged: dict = kept[0]
    return merged


def _merge_by_dedup(a: dict, b: dict) -> dict:
    merged: dict = core.deduplicate_findings([a, b])[0]
    return merged


def _merge_by_union(a: dict, b: dict) -> dict:
    merged: dict = core.union_finding_groups([a], [b])[0][0]
    return merged


merges = pytest.mark.parametrize(
    "merge", [_merge_by_consensus, _merge_by_dedup, _merge_by_union]
)


@merges
@pytest.mark.parametrize("field", ["verification", "suggestion"])
@pytest.mark.parametrize("blank", [False, True])
def test_text_of_another_finding_is_not_shown(merge, field, blank):
    # The matcher groups these two; the test is about what happens then.
    assert core._same_defect(NOISE_FLOOR, DROP_BRANCH)
    own = "" if blank else NOISE_FLOOR[field]
    merged = merge({**NOISE_FLOOR, field: own}, dict(DROP_BRANCH))
    assert merged["body"] == NOISE_FLOOR["body"]
    assert merged[field] == own


@merges
@pytest.mark.parametrize("own_security", [False, True])
def test_security_of_another_finding_is_not_copied(merge, own_security):
    merged = merge(
        {**NOISE_FLOOR, "security": own_security},
        {**DROP_BRANCH, "security": True},
    )
    assert merged["body"] == NOISE_FLOOR["body"]
    assert merged["security"] is own_security


@merges
@pytest.mark.parametrize("own_security", [None, False, True])
def test_security_is_preserved_for_the_same_claim(merge, own_security):
    own = dict(NOISE_FLOOR)
    if own_security is not None:
        own["security"] = own_security
    merged = merge(own, {**NOISE_FLOOR, "security": True})
    assert merged["security"] is True


@merges
def test_blank_is_filled_from_the_same_claim(merge):
    other = {**NOISE_FLOOR, "line": 543, "body": f"{NOISE_FLOOR['body']} Seen live."}
    merged = merge({**NOISE_FLOOR, "verification": ""}, other)
    assert merged["verification"] == NOISE_FLOOR["verification"]


def test_rejected_finding_leaves_the_accepted_one_alone():
    """One finding both passes agree on, one that only a single pass raised."""
    far = {**DROP_BRANCH, "line": 900}
    kept, rejected = core.consensus_findings(
        [[dict(NOISE_FLOOR)], [dict(NOISE_FLOOR), far]], min_agreement=2
    )
    assert [f["verification"] for f in kept] == [NOISE_FLOOR["verification"]]
    assert [f["verification"] for f in rejected] == [DROP_BRANCH["verification"]]
