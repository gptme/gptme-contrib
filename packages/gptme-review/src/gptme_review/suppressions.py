"""Suppression-ledger bookkeeping: which entry decides a finding.

Split out of :mod:`gptme_review.core` to keep that module from growing past the
file-size ratchet. The rules here are the #3573 fix: an explicit dismissal must
beat an earlier ``why="resolved"`` entry, and both the muting decision and the
diff guard must select through the same function.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

from gptme_review.core import finding_fingerprint, matches_entry
from gptme_review.sweep import TRUSTED_ASSOCIATIONS, TrustedAccount, is_trusted_author


def merge_suppressions(
    suppressed: Sequence[dict], new_entries: Iterable[dict]
) -> tuple[list[dict], list[dict]]:
    """Add *new_entries* to the ledger, one per fingerprint; return (ledger, added).

    A known fingerprint is skipped, except that an explicit dismissal replaces
    an earlier ``why="resolved"`` entry (#3573), and a *stamped* re-dismissal
    whose ``anchor_at`` is later than the standing one's refreshes its anchor
    (see `_supersedes_standing`) — otherwise a human re-dismissing
    the same finding at a newer head could never stop the diff guard from
    reviving it. An unstamped re-dismissal only loses information, so it is
    skipped, and a re-dismissal stamped at the *same* head the ledger already
    holds is a no-op: the callers re-derive one stamped dismissal per rejected
    thread on every sweep, so re-persisting it would report and reorder every
    long-settled dismissal each round.

    A replayed thread may also be *older* than the standing dismissal: the
    ledger holds head B while the sweep re-derives a rejection on the finding's
    original thread at head A, which happens when the newer thread is no longer
    readable. Entries carry ``anchor_at`` for exactly this ordering, and an
    older one never replaces a newer standing dismissal (#3610).

    ``added`` mirrors ``merged``: an entry replaced later in the same batch is
    dropped from both, so callers never log a suppression that was not
    persisted.
    """
    merged = list(suppressed)
    added: list[dict] = []
    for entry in new_entries:
        fp = entry.get("fp")
        existing = [e for e in merged if e.get("fp") == fp]
        if existing:
            if entry.get("why") == "resolved":
                continue
            standing = any(e.get("why") != "resolved" for e in existing)
            if standing and not entry.get("head"):
                continue
            if any(
                e.get("why") != "resolved"
                and e.get("head")
                and e.get("head") == entry.get("head")
                and (e.get("why") or "dismissed") == (entry.get("why") or "dismissed")
                for e in existing
            ):
                merged = _stamp_same_head_entries(merged, fp, entry)
                continue
            if not _supersedes_standing(entry, existing):
                continue
            merged = [e for e in merged if e.get("fp") != fp]
            added = [e for e in added if e.get("fp") != fp]
        merged.append(entry)
        added.append(entry)
    return merged, added


def _stamp_same_head_entries(
    merged: list[dict], fp: object, entry: Mapping[str, object]
) -> list[dict]:
    """Persist a newly learned ``anchor_at`` on same-head standing entries.

    Ledgers written before #3610 hold dismissals without the timestamp. The
    sweep re-derives the entry with it, so the same-head no-op must still keep
    the metadata — otherwise the entry stays unordered and a later replayed
    dismissal from an older anchor replaces it.
    """
    anchor_at = str(entry.get("anchor_at") or "")
    if not anchor_at:
        return merged
    out: list[dict] = []
    for e in merged:
        if (
            e.get("fp") == fp
            and e.get("why") != "resolved"
            and e.get("head") == entry.get("head")
            and not e.get("anchor_at")
        ):
            e = {**e, "anchor_at": anchor_at}
        out.append(e)
    return out


def _supersedes_standing(
    entry: Mapping[str, object], existing: Sequence[Mapping[str, object]]
) -> bool:
    """Whether *entry* is newer than every standing dismissal it would replace.

    ``dismissed_findings`` replays historical rejecting threads on every sweep,
    so a batch can carry an older dismissal of a finding whose newer dismissal
    the ledger already holds. ``anchor_at`` (when the dismissed *finding* was
    posted) is the right order: a re-raised finding is a new thread with a newer
    anchor, while a late rejection reply on an old thread keeps the old anchor
    and must not outrank the newer thread's dismissal. A new entry without a
    timestamp is unordered: it never replaces a standing dismissal. When neither
    side has ``anchor_at`` and the heads differ, the standing (older) entry is
    kept. A standing entry without a timestamp is likewise kept. Replacing
    either with a replayed different-head entry would move the diff guard onto
    lines that may already have been rewritten.
    """
    standing = [e for e in existing if e.get("why") != "resolved"]
    if not standing:
        return True
    standing_at = [str(e.get("anchor_at") or "") for e in standing]
    old_at = max(standing_at, default="")
    new_at = str(entry.get("anchor_at") or "")
    if not new_at:
        return False
    if not old_at:
        # A standing dismissal persisted before anchor_at existed is unordered,
        # not old. Keep it (the base behavior for a known fingerprint): replacing
        # it with a replayed older anchor would move the diff guard onto lines
        # that were already rewritten, reviving a dismissal a human made later.
        return False
    return new_at > old_at


def select_suppression(
    finding: Mapping[str, object],
    suppressed: Sequence[Mapping[str, object]],
) -> Mapping[str, object] | None:
    """Pick the entry that decides *finding*, or None if nothing matches.

    The strongest match wins: an explicit dismissal must not be shadowed by an
    earlier ``why="resolved"`` entry for the same finding (#3573). Among several
    non-resolved entries the last one wins, so the diff guard anchors on the
    dismissal a human made most recently rather than an older, superseded one.
    Exact-fingerprint matches outrank fuzzy ``_same_defect`` matches: a
    dismissal of a different fingerprint must not beat an exact ``resolved``
    entry.

    Both the muting decision (``filter_suppressed``) and the diff guard
    (``guarded_filter_suppressed``) must select through this helper: if they
    disagree, the guard checks an anchor the suppression never used.
    """
    exact_chosen: Mapping[str, object] | None = None
    exact_fallback: Mapping[str, object] | None = None
    fuzzy_chosen: Mapping[str, object] | None = None
    fuzzy_fallback: Mapping[str, object] | None = None
    fp = finding_fingerprint(finding)
    for entry in suppressed:
        if not matches_entry(finding, entry):
            continue
        exact = entry.get("fp") == fp
        if entry.get("why") == "resolved":
            if exact:
                if exact_fallback is None:
                    exact_fallback = entry
            elif fuzzy_fallback is None:
                fuzzy_fallback = entry
            continue
        if exact:
            exact_chosen = entry
        else:
            fuzzy_chosen = entry
    return exact_chosen or exact_fallback or fuzzy_chosen or fuzzy_fallback


def is_trusted_replier(
    comment: Mapping[str, object],
    *,
    is_reviewer: Callable[[Mapping[str, object]], bool],
    trusted_associations: Collection[str] = TRUSTED_ASSOCIATIONS,
    trusted_accounts: Collection[TrustedAccount] = (),
) -> bool:
    """Whether *comment* may settle a finding: the reviewer or a trusted author.

    The one rule behind both a rejecting reply and a disposition stamp, so the
    two cannot drift apart. *trusted_associations* is the host's set (the same
    one it uses to let a commenter trigger a review), defaulting to the shared
    constant. *trusted_accounts* adds people trusted by login and id (see
    :class:`~gptme_review.sweep.TrustedAccount`).
    """
    return is_reviewer(comment) or is_trusted_author(
        comment, trusted_associations, trusted_accounts
    )


def trusted_reply_bodies(
    comments: Sequence[Mapping[str, object]],
    *,
    is_reviewer: Callable[[Mapping[str, object]], bool],
    is_machine: Callable[[str], bool],
    trusted_associations: Collection[str] = TRUSTED_ASSOCIATIONS,
    trusted_accounts: Collection[TrustedAccount] = (),
) -> dict[int, list[str]]:
    """``{root comment id: reply bodies}``, counting only trusted repliers.

    A rejecting reply mutes a finding on every later round, so it must come
    from the reviewer login or from a trusted ``author_association`` (OWNER,
    MEMBER or COLLABORATOR, the same set that may trigger a review). That is
    an organisation-level signal, not a per-repository permission check: an
    org member without write access on this repo still counts. Without this
    gate, any commenter, including a contributor PR's author, could dismiss a
    reviewer finding by replying "not a bug" under it (#3610 follow-up).

    The gate applies when dismissals are derived. A standing ledger entry that
    an untrusted replier caused before this gate existed is not revoked here:
    entries do not record who replied.

    This does not separate the PR author from the reviewer on PRs the reviewer
    login itself authored: there the two are the same account, and only a
    distinct reviewer identity can tell them apart.
    """
    replies: dict[int, list[str]] = {}
    for c in comments:
        parent = c.get("in_reply_to_id")
        body = str(c.get("body") or "")
        if not isinstance(parent, int) or is_machine(body):
            continue
        if is_trusted_replier(
            c,
            is_reviewer=is_reviewer,
            trusted_associations=trusted_associations,
            trusted_accounts=trusted_accounts,
        ):
            replies.setdefault(parent, []).append(body)
    return replies
