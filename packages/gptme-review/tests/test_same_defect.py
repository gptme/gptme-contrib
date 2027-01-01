"""When two review findings count as one defect.

The bodies are made up. They copy the shape of hand-labelled pairs from real
reviews: two defects in one function share its vocabulary, and one defect
reported by two passes sits on the same line in different words.
"""

from typing import Any

import pytest
from gptme_review import core

RETRY_LEAK = (
    "`upload_batch()` opens `session` before the retry loop and never closes it "
    "when `send_chunk` raises, so each failed upload leaks a socket."
)
# The same defect, reported by another pass in its own words.
RETRY_LEAK_REWORDED = (
    "If `send_chunk` raises inside `upload_batch()`, the exception skips "
    "cleanup and the connection held by `session` stays open forever."
)
# Another defect in the same function: shares its names, not its claim.
CHECKPOINT_LOST = (
    "`upload_batch()` records the checkpoint before `send_chunk` confirms, so a "
    "crash between them marks unsent rows as uploaded and they are skipped."
)


def finding(body: str, line: int | None, **extra: Any) -> dict[str, Any]:
    return {"file": "a.py", "line": line, "severity": "P1", "body": body, **extra}


def similarity(a: str, b: str) -> float:
    ta, tb = core._claim_tokens(a), core._claim_tokens(b)
    return len(ta & tb) / min(len(ta), len(tb))


def test_examples_are_in_the_range_where_only_the_line_decides():
    for other in (RETRY_LEAK_REWORDED, CHECKPOINT_LOST):
        shared = core._claim_tokens(RETRY_LEAK) & core._claim_tokens(other)
        assert len(shared) >= core.DEDUP_MIN_SHARED
        assert (
            core.DEDUP_SIMILARITY
            <= similarity(RETRY_LEAK, other)
            < core.DEDUP_FAR_SIMILARITY
        )


@pytest.mark.parametrize(
    ("line", "same"), [(40, True), (41, True), (39, True), (42, False), (70, False)]
)
def test_reworded_finding_matches_only_at_the_same_place(line, same):
    a, b = finding(RETRY_LEAK, 40), finding(RETRY_LEAK_REWORDED, line)
    assert core.same_defect(a, b) is same
    assert core.same_defect(b, a) is same


@pytest.mark.parametrize(("line", "same"), [(75, True), (100, True), (101, False)])
def test_mostly_the_same_words_match_anywhere_in_the_window(line, same):
    repeat = RETRY_LEAK.replace("each failed upload", "every failure")
    assert similarity(RETRY_LEAK, repeat) >= core.DEDUP_FAR_SIMILARITY
    assert core.same_defect(finding(RETRY_LEAK, 40), finding(repeat, line)) is same


def test_findings_without_a_line_need_mostly_the_same_words():
    a = finding(RETRY_LEAK, None)
    assert not core.same_defect(a, finding(CHECKPOINT_LOST, None))
    assert core.same_defect(a, finding(RETRY_LEAK + " Close it.", None))


def test_a_different_defect_nearby_is_not_a_second_vote():
    kept, rejected = core.consensus_findings(
        [[finding(RETRY_LEAK, 40)], [finding(CHECKPOINT_LOST, 58)]], min_agreement=2
    )
    assert kept == []
    assert [f["agreement"] for f in rejected] == [1, 1]


def test_a_reworded_repeat_at_the_same_place_still_is_a_second_vote():
    kept, rejected = core.consensus_findings(
        [[finding(RETRY_LEAK, 40)], [finding(RETRY_LEAK_REWORDED, 41)]],
        min_agreement=2,
    )
    assert [f["agreement"] for f in kept] == [2]
    assert rejected == []


def test_one_pass_keeps_both_of_its_nearby_defects():
    found = [finding(RETRY_LEAK, 40), finding(CHECKPOINT_LOST, 58)]
    assert len(core.deduplicate_findings(found)) == 2


def test_a_stored_finding_is_still_recognised_after_its_line_moved():
    entry = core.suppression_entry(finding(RETRY_LEAK, 40))
    moved = finding(RETRY_LEAK + " Use a `with` block.", 75)
    assert core.matches_entry(moved, entry)
