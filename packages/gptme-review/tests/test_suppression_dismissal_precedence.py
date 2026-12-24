"""An explicit dismissal beats an earlier `resolved` entry (gptme-contrib#3573)."""

from __future__ import annotations

from gptme_review.core import filter_suppressed, suppression_entry
from gptme_review.suppressions import merge_suppressions, select_suppression
from gptme_review.writer import guarded_filter_suppressed

FINDING = {
    "file": "counter.py",
    "line": 4,
    "severity": "P1",
    "title": "off-by-one in the counter loop",
    "body": "The loop stops one element early.",
}


# Rewrites FINDING's anchor line (counter.py:4) in the old-side coordinates.
DIFF_REWRITES_LINE_4 = """diff --git a/counter.py b/counter.py
--- a/counter.py
+++ b/counter.py
@@ -3,2 +3,2 @@
 x = 1
-y = 2
+y = 3
"""


def _e(why: str) -> dict:
    return suppression_entry(FINDING, why=why)


def test_select_suppression_prefers_the_dismissal():
    resolved, dismissed = _e("resolved"), _e("dismissed")
    assert select_suppression(FINDING, [resolved, dismissed]) is dismissed
    assert select_suppression(FINDING, [dismissed, resolved]) is dismissed
    assert select_suppression(FINDING, [resolved]) is resolved
    assert select_suppression(FINDING, []) is None


def test_select_suppression_prefers_an_exact_fingerprint_over_a_fuzzy_dismissal():
    """A fuzzy-matched dismissal must not beat an exact resolved entry (#3610)."""
    exact_resolved = _e("resolved")
    other = {
        "file": "counter.py",
        "line": 4,
        "body": (
            "The loop stops one element early and also skips the last item "
            "in the buffer."
        ),
    }
    fuzzy_dismissed = suppression_entry(other, why="dismissed")
    assert exact_resolved["fp"] != fuzzy_dismissed["fp"]
    assert (
        select_suppression(FINDING, [exact_resolved, fuzzy_dismissed]) is exact_resolved
    )
    assert (
        select_suppression(FINDING, [fuzzy_dismissed, exact_resolved]) is exact_resolved
    )
    assert select_suppression(FINDING, [fuzzy_dismissed]) is fuzzy_dismissed


def test_diff_guard_anchors_on_the_dismissal_not_the_resolved_entry():
    """The guard must use the entry that actually muted the finding (#3610)."""
    resolved = _e("resolved")  # resolution_dismissals never stamps a head
    dismissed = {**_e("dismissed"), "head": "bbbbbbb"}
    seen: list[str] = []

    def diff_for(base: str) -> str | None:
        seen.append(base)
        return DIFF_REWRITES_LINE_4 if base == "bbbbbbb" else None

    kept, muted = guarded_filter_suppressed(
        [FINDING],
        [resolved, dismissed],
        repo="gptme/gptme-contrib",
        head_sha="ccccccc",
        diff_for=diff_for,
    )
    assert seen == ["bbbbbbb"]
    assert (len(kept), len(muted)) == (1, 0)


def test_unordered_different_heads_keep_the_standing_dismissal():
    """Neither entry has anchor_at and the heads differ: keep the standing one."""
    standing = {**_e("dismissed"), "head": "aaaaaaa"}
    replayed = {**_e("dismissed"), "head": "bbbbbbb"}
    merged, added = merge_suppressions([standing], [replayed])
    assert merged == [standing]
    assert added == []


def test_same_head_re_dismissal_is_not_re_persisted():
    """Callers re-derive stamped dismissals every sweep; an identical one is a no-op."""
    standing = {**_e("dismissed"), "head": "bbbbbbb"}
    again = {**_e("dismissed"), "head": "bbbbbbb"}
    merged, added = merge_suppressions([standing], [again])
    assert merged == [standing]
    assert added == []


def test_replayed_older_dismissal_does_not_replace_a_newer_one():
    """The ledger must survive a newer thread that is no longer readable (#3610).

    `dismissed_findings` replays every historical rejecting thread on each
    sweep. With the ledger holding the dismissal at head B, a replayed rejection
    on the finding's original thread at head A is older and must not overwrite
    it, or the diff guard checks A again and revives the finding.
    """
    newer = {
        **_e("dismissed"),
        "head": "bbbbbbb",
        "anchor_at": "2026-12-22T01:40:00Z",
    }
    older = {
        **_e("dismissed"),
        "head": "aaaaaaa",
        "anchor_at": "2026-12-20T10:00:00Z",
    }
    merged, added = merge_suppressions([newer], [older])
    assert merged == [newer]
    assert added == []


def test_replayed_newer_dismissal_replaces_the_older_one():
    older = {
        **_e("dismissed"),
        "head": "aaaaaaa",
        "anchor_at": "2026-12-20T10:00:00Z",
    }
    newer = {
        **_e("dismissed"),
        "head": "bbbbbbb",
        "anchor_at": "2026-12-22T01:40:00Z",
    }
    merged, added = merge_suppressions([older], [newer])
    assert merged == [newer]
    assert added == [newer]


def test_replayed_older_dismissal_keeps_a_legacy_standing_entry():
    """An unordered standing dismissal is kept, not replaced (#3610 P2).

    Every ledger persisted before anchor_at existed is unordered. Replacing it
    with a replayed older anchor moves the diff guard onto lines that were
    already rewritten and revives a dismissal a human made later.
    """
    legacy = {**_e("dismissed"), "head": "bbbbbbb"}
    older = {
        **_e("dismissed"),
        "head": "aaaaaaa",
        "anchor_at": "2026-12-20T10:00:00Z",
    }
    merged, added = merge_suppressions([legacy], [older])
    assert merged == [legacy]
    assert added == []


def test_same_head_replay_learns_the_anchor_for_a_legacy_entry():
    """A ledger entry without anchor_at gains it on the next sweep (#3610).

    Without the metadata the entry stays unordered, and a later replayed
    dismissal from an older anchor would replace it.
    """
    legacy = {**_e("dismissed"), "head": "bbbbbbb"}
    replayed = {
        **_e("dismissed"),
        "head": "bbbbbbb",
        "anchor_at": "2026-12-22T01:40:00Z",
    }
    merged, added = merge_suppressions([legacy], [replayed])
    assert merged[0]["anchor_at"] == "2026-12-22T01:40:00Z"
    assert added == []


def test_late_reply_on_an_old_thread_does_not_replace_the_newer_thread():
    """Ordering follows the finding's anchor, not the reply time (#3610 P2)."""
    newer_thread = {
        **_e("dismissed"),
        "head": "bbbbbbb",
        "anchor_at": "2026-12-22T01:40:00Z",
    }
    old_thread_replied_late = {
        **_e("dismissed"),
        "head": "aaaaaaa",
        "anchor_at": "2026-12-20T10:00:00Z",
        "dismissed_at": "2026-12-22T02:30:00Z",
    }
    merged, added = merge_suppressions([newer_thread], [old_thread_replied_late])
    assert merged == [newer_thread]
    assert added == []


def test_unstamped_re_dismissal_keeps_the_stamped_anchor():
    stamped = {**_e("dismissed"), "head": "bbbbbbb"}
    merged, added = merge_suppressions([stamped], [_e("dismissed")])
    assert [e.get("head") for e in merged] == ["bbbbbbb"]
    assert added == []


def test_diff_guard_anchors_on_the_newest_dismissal():
    """An older dismissal's rewritten lines must not revive a re-dismissed finding."""
    old = {**_e("dismissed"), "head": "aaaaaaa"}
    new = {**_e("dismissed"), "head": "bbbbbbb"}
    seen: list[str] = []

    def diff_for(base: str) -> str | None:
        seen.append(base)
        # Only the OLD anchor's lines were rewritten; the new dismissal's were not.
        return (
            DIFF_REWRITES_LINE_4
            if base == "aaaaaaa"
            else "diff --git a/other.py b/other.py"
        )

    kept, muted = guarded_filter_suppressed(
        [FINDING],
        [old, new],
        repo="gptme/gptme-contrib",
        head_sha="ccccccc",
        diff_for=diff_for,
    )
    assert seen == ["bbbbbbb"]
    assert (len(kept), len(muted)) == (0, 1)


def test_dismissal_after_resolved_still_mutes():
    kept, muted = filter_suppressed([FINDING], [_e("resolved"), _e("dismissed")])
    assert (len(kept), len(muted)) == (0, 1)


def test_resolved_alone_never_mutes():
    kept, muted = filter_suppressed([FINDING], [_e("resolved")])
    assert (len(kept), len(muted)) == (1, 0)


def test_dismissal_at_a_then_resolved_at_b_keeps_the_dismissal():
    """A later resolve must not downgrade a standing dismissal, even at a new head."""
    dismissed = {
        **_e("dismissed"),
        "head": "aaaaaaa",
        "anchor_at": "2026-12-20T10:00:00Z",
    }
    resolved = {
        **_e("resolved"),
        "head": "bbbbbbb",
        "anchor_at": "2026-12-22T01:40:00Z",
    }
    merged, added = merge_suppressions([dismissed], [resolved])
    assert merged == [dismissed]
    assert added == []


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
