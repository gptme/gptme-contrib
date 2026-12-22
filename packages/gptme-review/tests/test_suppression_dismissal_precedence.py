"""An explicit dismissal beats an earlier `resolved` entry (gptme-contrib#3573)."""

from __future__ import annotations

from gptme_review.core import filter_suppressed, merge_suppressions, suppression_entry

FINDING = {
    "file": "counter.py",
    "line": 4,
    "severity": "P1",
    "title": "off-by-one in the counter loop",
    "body": "The loop stops one element early.",
}


def _e(why: str) -> dict:
    return suppression_entry(FINDING, why=why)


def test_dismissal_after_resolved_still_mutes():
    kept, muted = filter_suppressed([FINDING], [_e("resolved"), _e("dismissed")])
    assert (len(kept), len(muted)) == (0, 1)


def test_resolved_alone_never_mutes():
    kept, muted = filter_suppressed([FINDING], [_e("resolved")])
    assert (len(kept), len(muted)) == (1, 0)


def test_ledger_upgrades_resolved_entry_to_dismissal():
    merged, added = merge_suppressions([_e("resolved")], [_e("dismissed")])
    assert [e["why"] for e in merged] == ["dismissed"]
    assert added == [merged[0]]
    kept, _ = filter_suppressed([FINDING], merged)
    assert kept == []


def test_replaced_entry_is_not_reported_as_added():
    """A resolve-then-dismiss batch logs only the entry that was persisted."""
    merged, added = merge_suppressions([], [_e("resolved"), _e("dismissed")])
    assert [e["why"] for e in merged] == ["dismissed"]
    assert added == [merged[0]]


def test_ledger_keeps_one_entry_per_fingerprint():
    merged, added = merge_suppressions(
        [_e("dismissed")], [_e("resolved"), _e("dismissed")]
    )
    assert [e["why"] for e in merged] == ["dismissed"]
    assert added == []
    merged, added = merge_suppressions([], [_e("resolved"), _e("resolved")])
    assert [e["why"] for e in merged] == ["resolved"]
    assert len(added) == 1
