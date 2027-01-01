"""Regression: two distinct defects in one function must not become one finding.

gptme-contrib#2437: the review pass on ``81e6cab3b55c`` reported a new P1 (an
explicit ``BEGIN IMMEDIATE`` inside an already-open transaction) that inherited
the fingerprint and inline thread of an earlier, different P1 about a
stale-snapshot read in the same function. The two bodies share much of their
content words because they discuss the same code, which is enough for
``_same_defect``'s overlap coefficient to call them the same defect.

The bodies below are the real ones from that PR (marker stripped). Marker
recognition must not use a few shared API names to hide the second finding.
"""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from gptme_review import core, writer

FILE = "packages/gptme-wisdom-mcp/src/gptme_wisdom_mcp/indexer.py"

# Inline thread from the earlier pass: the stale-snapshot read.
STALE_SNAPSHOT: dict[str, Any] = {
    "file": FILE,
    "line": 115,
    "body": "❌ **P1** — The stale-snapshot read lets two overlapping indexer runs corrupt the contentless FTS index. `_upsert()` reads the stored `title`/`content`/`summary` with a bare SELECT under `with self.conn:`. Python's `sqlite3` with the default `isolation_level` opens an implicit transaction only before INSERT/UPDATE/DELETE, and `with conn:` does not begin one. So the SELECT runs in autocommit, and the write transaction starts later at the FTS `'delete'` INSERT. Suppose two `index_all_sessions` runs overlap, which is plausible with the cron usage the README recommends and the 50k-log gptme pass. Both read old values O for a grown session, and A deletes O, updates to X and inserts X. B then issues `'delete'` with O, which is no longer indexed, and inserts X a second time. For a contentless FTS5 table a delete with non-indexed values corrupts posting lists and doc counts, and the rowid now carries X twice. Every later `'delete'` built from the `sessions` row no longer matches, so BM25 ranks drift and stale terms keep matching permanently until `purge_paths_matching` rebuilds. The PR's concurrency note only covers the new-path IntegrityError race.",
}

# New finding from the next pass: `BEGIN IMMEDIATE` inside a transaction.
BEGIN_IMMEDIATE: dict[str, Any] = {
    "file": FILE,
    "line": 117,
    "body": "`_upsert()` now issues an explicit `BEGIN IMMEDIATE` inside `with self.conn:`.\n\n**Old behaviour:** `add()` ran a plain `INSERT` followed by `self.conn.commit()`. That joined any transaction already open on the shared `idx.conn` and committed it.\n\n**New behaviour:** if a transaction is already open, `BEGIN IMMEDIATE` raises `sqlite3.OperationalError: cannot start a transaction within a transaction`. `add()` does not catch this, since it only catches `IntegrityError`. The `with self.conn` exit then calls `rollback()`, which discards the caller's pending work.\n\n**Concrete trigger:** with the default legacy isolation level, any DML on `idx.conn` opens an implicit transaction. The new tests do exactly this with `idx.conn.execute(\"INSERT INTO sessions_fts ... 'integrity-check' ...\")`. Running `idx.add(doc)` after such a statement (or with a connection set to `autocommit=False` on 3.12+) now crashes.\n\n**Impact:** `_parse_and_add` does not guard `index.add`, so the whole `index_all_sessions` run aborts. It previously succeeded.",
}


def test_distinct_defects_in_one_function_do_not_share_a_finding():
    """A stored entry for the stale-snapshot read must not capture the new P1."""
    entry = core.suppression_entry(STALE_SNAPSHOT)
    assert not core.matches_entry(BEGIN_IMMEDIATE, entry)
    assert core.finding_fingerprint(BEGIN_IMMEDIATE) != entry["fp"]


@pytest.mark.parametrize(
    "original,fresh",
    [(STALE_SNAPSHOT, BEGIN_IMMEDIATE), (BEGIN_IMMEDIATE, STALE_SNAPSHOT)],
)
def test_distinct_finding_gets_its_own_thread(original, fresh):
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="test-review"))
    entry = core.suppression_entry(original)
    thread = {
        "id": "old-defect",
        "isResolved": False,
        "body": (
            f"{w.inline_finding_marker()}\n"
            f"<!-- test-review-fp {json.dumps(entry)} -->\n"
            f"❌ **P1** — {original['body']}"
        ),
    }
    kept, stale = w.reconcile_inline_threads([fresh], [thread])
    assert kept == {}  # The publication path posts findings absent from kept.
    assert stale == ["old-defect"]
    state = w.build_marker_state(
        head_sha="new-head", score=3, engine="test", findings=[fresh], kept=kept
    )
    assert state["findings"][0]["fp"] == core.finding_fingerprint(fresh)


_1387_CORRECTNESS = {
    "body": "The 'Zero checks (webhook dropped)?' section treats an empty `gh pr checks` as proof of a dropped webhook and directs the agent to close+reopen the PR, but empty output also occurs for PRs that legitimately have no applicable checks or whose head-commit runs have not been created yet. The prompt should first make the agent verify no runs actually exist via `gh run list`.",
    "file": "packages/gptme_runloops/prompt_templates.py",
    "line": 557,
    "severity": "P2",
    "aspect": "correctness",
}


_1387_SECURITY = {
    "body": "The `_CI_FAILURE_ARM` remediation block asserts that when `gh pr checks` returns no results no workflow run exists, and regenerates the pull_request event by closing+reopening. That inference is false: a workflow still queued or throttled by a concurrency limit yields an empty check table while a real run is about to appear. There is no `gh run list` confirmation before the destructive close+reopen.",
    "file": "packages/gptme_runloops/prompt_templates.py",
    "line": 557,
    "severity": "P2",
    "security": True,
    "verification": "Checked the arm at lines 557-563.",
    "aspect": "security",
}


_1387_NEARBY = {
    "body": "The new line in `_PR_UPDATE_ARM` unconditionally instructs the agent to run retrigger-pr-checks.sh, which closes and reopens the PR, whenever `gh pr checks` prints nothing. Empty output is not specific to a dropped webhook. There is no step to confirm a run truly is absent via `gh run list`.",
    "file": "packages/gptme_runloops/prompt_templates.py",
    "line": 523,
    "severity": "P2",
    "security": True,
    "aspect": "security",
}


@pytest.mark.parametrize(
    "left,right,same",
    [
        (_1387_CORRECTNESS, _1387_SECURITY, True),
        # A true repeat 34 lines away in other words. Different defects in one
        # function look the same to the matcher, so it stays a separate finding.
        (_1387_CORRECTNESS, _1387_NEARBY, False),
        (_1387_SECURITY, _1387_NEARBY, False),
    ],
)
def test_original_fanout_paraphrases_merge_only_at_the_same_place(left, right, same):
    assert core.same_defect(left, right) is same
    assert core.same_defect(right, left) is same


def test_marker_keeps_a_reworded_response_leak_on_its_thread():
    original = {
        "file": "retry.py",
        "line": 10,
        "body": "the retry loop never closes the response handle so sockets leak",
    }
    fresh = {
        **original,
        "body": "sockets leak because the response handle is never closed in retry",
    }
    entry = core.suppression_entry(original)
    assert entry["fp"] != core.finding_fingerprint(fresh)
    assert core.matches_entry(fresh, entry)
    assert core.matches_entry(original, core.suppression_entry(fresh))


@pytest.mark.parametrize("file,line", [("other.py", 10), ("retry.py", 200)])
def test_fuzzy_marker_match_still_checks_location(file, line):
    original = {
        "file": "retry.py",
        "line": 10,
        "body": "the retry loop never closes the response handle so sockets leak",
    }
    fresh = {
        "file": file,
        "line": line,
        "body": "sockets leak because the response handle is never closed in retry",
    }
    assert not core.matches_entry(fresh, core.suppression_entry(original))


def test_exact_marker_identity_survives_a_line_move():
    assert core.matches_entry(
        {**STALE_SNAPSHOT, "line": 900}, core.suppression_entry(STALE_SNAPSHOT)
    )


def test_weak_marker_evidence_favors_a_new_thread():
    # Previously asymmetric: correctness -> nearby matched, the reverse did not.
    # The compact summaries share only 2/12 identifying words. Full-body fanout
    # above still merges them; a legacy marker cannot supply that missing body.
    assert not core.matches_entry(
        _1387_NEARBY, core.suppression_entry(_1387_CORRECTNESS)
    )
    assert not core.matches_entry(
        _1387_CORRECTNESS, core.suppression_entry(_1387_NEARBY)
    )


_CLOUD_1712_FILE = "supabase/tests/platform_mail_sender_binding.test.sql"

# Real line-110 P2 from gptme/gptme-cloud#1712 (fp 4b6af3cd9b77).
_CLOUD_1712_OUTBOUND: dict[str, Any] = {
    "file": _CLOUD_1712_FILE,
    "line": 110,
    "severity": "P2",
    "body": (
        "The 'refused outbound stores nothing' assertion adds no independent "
        "signal. pgTAP's `throws_ok` executes its query inside a PL/pgSQL block "
        "with an EXCEPTION handler, so when `send_to('m1', ...)` or "
        "`send_to('m2', ...)` raises, every write made by "
        "`enqueue_platform_mail` in that call is rolled back before this count "
        "runs. If both `throws_ok` checks pass, the count is 0 even if enqueue "
        "inserted the message or charged quota before raising. It can only be "
        "nonzero when a send did not raise, which `throws_ok` already reports. "
        "The section comment also says no quota is left behind, but this query "
        "reads only `platform_mail_messages`. A reader therefore gets a green "
        "result that appears to show enqueue refuses before writing, when it "
        "only reflects the subtransaction rollback."
    ),
}

# Line-85 P2 raised on re-review at 797a5faa after line 110 was removed.
_CLOUD_1712_INBOUND: dict[str, Any] = {
    "file": _CLOUD_1712_FILE,
    "line": 85,
    "severity": "P2",
    "body": (
        "The inbound 'a refused delivery stores nothing' assertion adds no "
        "independent signal. pgTAP's `throws_ok` executes its query inside a "
        "PL/pgSQL block with an EXCEPTION handler, so when `deliver(...)` "
        "raises, every write to `platform_mail_messages` in that call is "
        "rolled back before this count runs. A reader therefore gets a green "
        "result that only reflects the subtransaction rollback."
    ),
}


def test_outdated_thread_does_not_capture_new_finding_or_inherit_disposition():
    """gptme/gptme-cloud#1712: an outdated thread at line 110 must not absorb a
    new P2 at line 85 or let line 110's `fixed` disposition clear line 85."""
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="test-review"))
    entry_110 = core.suppression_entry(_CLOUD_1712_OUTBOUND)
    thread_110 = {
        "id": "thread-110",
        "isResolved": False,
        "isOutdated": True,
        "replyCount": 0,
        "body": (
            f"{w.inline_finding_marker()}\n"
            f"<!-- test-review-fp {json.dumps(entry_110)} -->\n"
            f"⚠️ **P2** — {_CLOUD_1712_OUTBOUND['body']}"
        ),
    }

    kept, stale = w.reconcile_inline_threads([_CLOUD_1712_INBOUND], [thread_110])
    assert kept == {}
    assert stale == ["thread-110"]

    state = w.build_marker_state(
        head_sha="797a5faa",
        score=4,
        engine="panel",
        findings=[_CLOUD_1712_INBOUND],
        kept=kept,
    )
    fp_85 = state["findings"][0]["fp"]
    assert fp_85 != entry_110["fp"]

    # Author disposes and resolves the outdated line-110 thread.
    thread_110_disposed = {**thread_110, "isResolved": True, "replyCount": 1}
    dispositions = {
        entry_110["fp"]: {"fp": entry_110["fp"], "reason": "fixed", "sha": "797a5faa"}
    }
    rows = w.build_disposition_rows(
        [thread_110_disposed], dispositions, state["findings"]
    )
    assert core.disposition_verdict(rows) == "Not safe to merge — 1 P2 open"
    open_rows = [r for r in rows if r["blocking"]]
    assert len(open_rows) == 1
    assert open_rows[0]["fp"] == fp_85


def test_shared_fingerprint_does_not_inherit_disposition_from_outdated_thread():
    """Even on an exact fingerprint collision at a different line, a disposed
    outdated thread must not clear a fresh finding or an unreplied open thread."""
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="test-review"))
    entry_110 = core.suppression_entry(_CLOUD_1712_OUTBOUND)
    shared_fp = entry_110["fp"]
    thread_110_disposed = {
        "id": "thread-110",
        "isResolved": True,
        "isOutdated": True,
        "replyCount": 1,
        "body": (
            f"{w.inline_finding_marker()}\n"
            f"<!-- test-review-fp {json.dumps(entry_110)} -->\n"
            f"⚠️ **P2** — {_CLOUD_1712_OUTBOUND['body']}"
        ),
    }
    dispositions = {shared_fp: {"fp": shared_fp, "reason": "fixed", "sha": "797a5faa"}}
    # Production shape: the marker's findings carry only fp/severity (no line).
    current_85 = w.build_marker_state(
        head_sha="797a5faa",
        score=4,
        engine="panel",
        findings=[_CLOUD_1712_INBOUND],
        kept={0: {"fp": shared_fp, "severity": "P2"}},
    )["findings"]
    assert all("line" not in f for f in current_85)

    # Case 1: unanchored fresh finding at line 85 sharing fp with disposed line 110.
    rows = w.build_disposition_rows([thread_110_disposed], dispositions, current_85)
    assert core.disposition_verdict(rows) == "Not safe to merge — 1 P2 open"
    assert any(r["blocking"] and r["unanchored"] for r in rows)

    # Case 2: open, unreplied thread at line 85 sharing fp with disposed line 110.
    entry_85 = {**entry_110, "line": 85}
    thread_85_open = {
        "id": "thread-85",
        "isResolved": False,
        "isOutdated": False,
        "replyCount": 0,
        "body": (
            f"{w.inline_finding_marker()}\n"
            f"<!-- test-review-fp {json.dumps(entry_85)} -->\n"
            f"⚠️ **P2** — {_CLOUD_1712_INBOUND['body']}"
        ),
    }
    rows_open = w.build_disposition_rows(
        [thread_110_disposed, thread_85_open], dispositions, current_85
    )
    assert core.disposition_verdict(rows_open) == "Not safe to merge — 1 P2 open"
    assert any(r["blocking"] and r["line"] == 85 for r in rows_open)


def test_reopened_hold_disposed_on_outdated_thread_stays_covered():
    """A reopened hold (fp in auto_resolved) that is then disposed and resolved
    on a thread whose lines changed is the finding's own anchor, not a collision."""
    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="test-review"))
    entry = core.suppression_entry(_CLOUD_1712_OUTBOUND)
    fp = entry["fp"]
    thread = {
        "id": "thread-110",
        "isResolved": True,
        "isOutdated": True,
        "replyCount": 1,
        "body": (
            f"{w.inline_finding_marker()}\n"
            f"<!-- test-review-fp {json.dumps(entry)} -->\n"
            f"⚠️ **P2** — {_CLOUD_1712_OUTBOUND['body']}"
        ),
    }
    dispositions = {fp: {"fp": fp, "reason": "fixed", "sha": "797a5faa"}}
    rows = w.build_disposition_rows(
        [thread],
        dispositions,
        [{"fp": fp, "severity": "P2"}],
        auto_resolved={fp},
    )
    assert len(rows) == 1
    assert not rows[0]["blocking"]
    assert rows[0]["disposition"] == dispositions[fp]


def test_non_ascii_bodies_do_not_share_a_fingerprint():
    """An ASCII-only tokenizer emptied the token list for non-English bodies,
    so every such finding in a file shared one fingerprint and a single
    dismissal silenced the rest (#3571)."""
    dismissed = {
        "file": "src/auth.py",
        "line": 10,
        "body": "查询函数中存在注入风险，用户输入未经转义。",
    }
    unrelated = {
        "file": "src/auth.py",
        "line": 400,
        "body": "缺少授权检查，任何用户都可以读取他人数据。",
    }
    assert core.finding_fingerprint(dismissed) != core.finding_fingerprint(unrelated)
    assert not core.matches_entry(unrelated, core.suppression_entry(dismissed))


@pytest.mark.parametrize(
    "identifiers", ["`query()`", "`query(user_input, account_id, database)`"]
)
@pytest.mark.parametrize("line", [10, 400])
def test_mixed_script_claims_do_not_share_identity(identifiers, line):
    dismissed = {
        "file": "src/auth.py",
        "line": 10,
        "body": f"{identifiers} 中存在注入风险，用户输入未经转义。",
    }
    unrelated = {
        **dismissed,
        "line": line,
        "body": f"{identifiers} 缺少授权检查，任何用户都可以读取他人数据。",
    }
    assert core.finding_fingerprint(dismissed) != core.finding_fingerprint(unrelated)
    # Persist through the marker's JSON boundary, not just a transient hash.
    entry = json.loads(json.dumps(core.suppression_entry(dismissed)))
    assert not core.matches_entry(unrelated, entry)
    assert core.matches_entry({**dismissed, "line": 900}, entry)

    w = writer.bind_io(SimpleNamespace(MARKER_NAMESPACE="test-review"))
    thread = {
        "id": "dismissed-mixed-script",
        "isResolved": True,
        "body": (
            f"{w.inline_finding_marker()}\n"
            f"<!-- test-review-fp {json.dumps(entry)} -->\n"
            f"❌ **P1** — {dismissed['body']}"
        ),
    }
    kept, _ = w.reconcile_inline_threads([unrelated], [thread])
    assert kept == {}  # The unrelated claim must get a new thread.

    # Old markers retained ASCII identifier tokens; they must not capture
    # fresh mixed-script claims via the fuzzy fallback either.
    legacy = {
        **entry,
        "fp": "old-ascii-hash",
        "tokens": sorted(core._claim_tokens(str(dismissed["body"]))),
    }
    assert not core.matches_entry(unrelated, legacy)


def test_mixed_script_identity_normalizes_case_and_whitespace():
    finding = {
        "file": "src/auth.py",
        "line": 10,
        "body": "`QUERY()` 中存在注入风险，用户输入未经转义。",
    }
    fresh = {
        **finding,
        "line": 900,
        "body": "  `query()`\n中存在注入风险，用户输入未经转义。  ",
    }
    assert core.matches_entry(fresh, core.suppression_entry(finding))


def test_ascii_fingerprint_keeps_its_existing_payload():
    import hashlib

    tokens = core._fingerprint_tokens(STALE_SNAPSHOT["body"])
    payload = f"{FILE}|{' '.join(tokens)}"
    assert (
        core.finding_fingerprint(STALE_SNAPSHOT)
        == hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    )


def test_non_ascii_fingerprint_is_stable_for_the_same_body():
    finding = {
        "file": "src/auth.py",
        "line": 10,
        "body": "查询函数中存在注入风险，用户输入未经转义。",
    }
    assert core.matches_entry({**finding, "line": 42}, core.suppression_entry(finding))
