"""Tests for the event queue (Phase 1: schema + ingest)."""

from __future__ import annotations

from dataclasses import replace

import pytest
from gptme_coordination.db import CoordinationDB
from gptme_coordination.events import (
    AGE_BOOST_CAP,
    AGE_BOOST_RATE,
    PRIORITY_DEFAULTS,
    EventQueue,
    QueueStats,
)


@pytest.fixture
def db(tmp_path):
    db_file = tmp_path / "test_events.db"
    with CoordinationDB(db_file) as db:
        yield db


@pytest.fixture
def queue(db):
    return EventQueue(db)


class TestIngest:
    def test_ingest_creates_pending_event(self, queue):
        ev = queue.ingest("pr_update_general", "github", "gptme/gptme:100")
        assert ev is not None
        assert ev.id is not None
        assert ev.state == "pending"
        assert ev.trigger_type == "pr_update_general"
        assert ev.source == "github"
        assert ev.thread_key == "gptme/gptme:100"
        assert ev.retry_count == 0
        assert ev.max_retries == 3

    def test_ingest_default_priority_from_trigger_type(self, queue):
        ev = queue.ingest("ci_failure_master", "github", "gptme/gptme:master")
        assert ev is not None
        assert ev.priority == PRIORITY_DEFAULTS["ci_failure_master"]

    def test_ingest_override_priority(self, queue):
        ev = queue.ingest("pr_update_general", "github", "gptme/gptme:100", priority=99)
        assert ev is not None
        assert ev.priority == 99

    def test_ingest_unknown_trigger_type_defaults_zero(self, queue):
        ev = queue.ingest("exotic_custom_type", "custom", "custom:key")
        assert ev is not None
        assert ev.priority == 0

    def test_ingest_with_metadata(self, queue):
        ev = queue.ingest(
            "pr_update_review",
            "github",
            "gptme/gptme-contrib:50",
            repo="gptme/gptme-contrib",
            number=50,
            title="fix: some bug",
            url="https://github.com/gptme/gptme-contrib/pull/50",
            payload={"action": "submitted", "state": "changes_requested"},
        )
        assert ev is not None
        assert ev.repo == "gptme/gptme-contrib"
        assert ev.number == 50
        assert ev.title == "fix: some bug"
        assert ev.url == "https://github.com/gptme/gptme-contrib/pull/50"
        assert ev.payload["action"] == "submitted"

    def test_ingest_deduplicates_within_window(self, queue):
        ev1 = queue.ingest("pr_update_general", "github", "gptme/gptme:100")
        ev2 = queue.ingest("pr_update_general", "github", "gptme/gptme:100")
        assert ev1 is not None
        assert ev2 is None  # deduplicated

    def test_ingest_different_thread_keys_not_deduplicated(self, queue):
        ev1 = queue.ingest("pr_update_general", "github", "gptme/gptme:100")
        ev2 = queue.ingest("pr_update_general", "github", "gptme/gptme:101")
        assert ev1 is not None
        assert ev2 is not None
        assert ev1.id != ev2.id

    def test_ingest_allows_retry_after_completion(self, queue):
        ev = queue.ingest("pr_update_general", "github", "gptme/gptme:200")
        assert ev is not None
        # Must claim before completing
        claimed = queue.claim_next("agent-1")
        assert claimed is not None
        queue.complete(ev.id, result="success")
        # After completion, new event on same thread should be allowed
        ev2 = queue.ingest("pr_update_general", "github", "gptme/gptme:200")
        assert ev2 is not None


class TestClaimAndComplete:
    def test_claim_next_returns_highest_priority(self, queue):
        queue.ingest("pr_update_general", "github", "key1", priority=10)
        queue.ingest("ci_failure_master", "github", "key2", priority=100)
        queue.ingest("mention", "github", "key3", priority=50)

        ev = queue.claim_next("agent-1")
        assert ev is not None
        assert ev.priority == 100
        assert ev.state == "claimed"
        assert ev.claimed_by == "agent-1"

    def _backdate(self, queue, event_id: int, hours: float) -> None:
        queue.db.conn.execute(
            "UPDATE events SET created_at = datetime('now', ?) WHERE id = ?",
            (f"-{int(hours * 60)} minutes", event_id),
        )
        queue.db.conn.commit()

    def test_age_boost_cap_covers_priority_spread(self):
        # A pending event must be able to overtake a fresh top-priority
        # event within ~6 h across the default range, including unknown types.
        lowest = min(0, *PRIORITY_DEFAULTS.values())
        highest = max(PRIORITY_DEFAULTS.values())
        assert AGE_BOOST_CAP > highest - lowest
        assert lowest + min(6 * AGE_BOOST_RATE, AGE_BOOST_CAP) > highest

    @pytest.mark.parametrize("priority", [0, 10, 20, 30, 35])
    def test_claim_next_old_low_priority_overtakes_fresh_top_priority(
        self, queue, priority
    ):
        old = queue.ingest("completion_followup", "probe", "old", priority=priority)
        assert old is not None and old.id is not None
        self._backdate(queue, old.id, hours=6)
        fresh = queue.ingest("ci_failure_pr", "github", "fresh", priority=100)
        assert fresh is not None

        ev = queue.claim_next("agent-1")
        assert ev is not None
        assert ev.id == old.id
        assert ev.effective_priority > 100

    def test_claim_next_old_unknown_trigger_overtakes_fresh_top_priority(self, queue):
        old = queue.ingest("exotic_custom_type", "custom", "old")
        assert old is not None and old.id is not None
        assert old.priority == 0
        self._backdate(queue, old.id, hours=6)
        fresh = queue.ingest("ci_failure_master", "github", "fresh")
        assert fresh is not None

        ev = queue.claim_next("agent-1")
        assert ev is not None
        assert ev.id == old.id
        assert ev.effective_priority > fresh.effective_priority

    def test_claim_next_recent_low_priority_does_not_overtake(self, queue):
        recent = queue.ingest("completion_followup", "probe", "recent", priority=35)
        assert recent is not None and recent.id is not None
        self._backdate(queue, recent.id, hours=1)
        fresh = queue.ingest("ci_failure_pr", "github", "fresh", priority=100)
        assert fresh is not None

        ev = queue.claim_next("agent-1")
        assert ev is not None
        assert ev.id == fresh.id

    def test_age_boost_is_capped(self, queue):
        # An event aged well past cap/rate hours must not exceed priority + AGE_BOOST_CAP.
        old = queue.ingest("completion_followup", "probe", "old", priority=0)
        assert old is not None and old.id is not None
        # 12h >> 105/18 ≈ 5.83h; without the cap this would be 0 + 18*12 = 216.
        self._backdate(queue, old.id, hours=12)
        ev = queue.claim_next("agent-1")
        assert ev is not None
        assert ev.effective_priority == 0 + AGE_BOOST_CAP

    def test_claim_next_empty_queue_returns_none(self, queue):
        assert queue.claim_next("agent-1") is None

    def test_complete_marks_event_done(self, queue):
        ev = queue.ingest("pr_update_general", "github", "key1")
        assert ev is not None
        queue.claim_next("agent-1")
        ok = queue.complete(ev.id, result="success", detail="session completed")
        assert ok
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert fetched.state == "completed"
        assert fetched.result == "success"
        assert fetched.result_detail == "session completed"

    def test_complete_unclaimed_event_fails(self, queue):
        ev = queue.ingest("pr_update_general", "github", "key1")
        assert ev is not None
        ok = queue.complete(ev.id, result="success")
        assert not ok


class TestRetryAndDeadLetter:
    def test_fail_schedules_retry_when_retries_remain(self, queue):
        ev = queue.ingest("pr_update_general", "github", "key1", max_retries=3)
        assert ev is not None
        queue.claim_next("agent-1")
        ok = queue.fail(ev.id, detail="timeout")
        assert ok
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert fetched.state == "pending"
        assert fetched.retry_count == 1

    def test_fail_moves_to_dead_letter_when_retries_exhausted(self, queue):
        ev = queue.ingest("pr_update_general", "github", "key1", max_retries=1)
        assert ev is not None
        # Fail once → retry
        queue.claim_next("agent-1")
        queue.fail(ev.id)
        # Fail again → dead_letter
        queue.claim_next("agent-1")
        ok = queue.fail(ev.id)
        assert ok
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert fetched.state == "dead_letter"

    def test_retry_resets_dead_lettered_event(self, queue):
        ev = queue.ingest("pr_update_general", "github", "key1", max_retries=0)
        assert ev is not None
        queue.claim_next("agent-1")
        queue.fail(ev.id)
        # Should be dead_letter now
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert fetched.state == "dead_letter"
        # Manual retry
        ok = queue.retry(ev.id)
        assert ok
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert fetched.state == "pending"
        assert fetched.retry_count == 0

    def test_discard_removes_event_from_active_queue(self, queue):
        ev = queue.ingest("pr_update_general", "github", "key1")
        assert ev is not None
        ok = queue.discard(ev.id)
        assert ok
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert fetched.state == "completed"
        assert fetched.result == "discarded"


class TestListAndStats:
    def test_list_all_events(self, queue):
        queue.ingest("pr_update_general", "github", "key1")
        queue.ingest("ci_failure_pr", "github", "key2")
        events = queue.list_events()
        assert len(events) == 2

    def test_list_filter_by_state(self, queue):
        ev1 = queue.ingest("pr_update_general", "github", "key1")
        ev2 = queue.ingest("ci_failure_pr", "github", "key2")
        assert ev1 is not None
        assert ev2 is not None
        queue.claim_next("agent-1")
        pending = queue.list_events(state="pending")
        claimed = queue.list_events(state="claimed")
        assert len(pending) == 1
        assert len(claimed) == 1

    def test_list_filter_by_repo(self, queue):
        queue.ingest(
            "pr_update_general", "github", "gptme/gptme:100", repo="gptme/gptme"
        )
        queue.ingest(
            "pr_update_general",
            "github",
            "gptme/gptme-contrib:50",
            repo="gptme/gptme-contrib",
        )
        events = queue.list_events(repo="gptme/gptme")
        assert len(events) == 1
        assert events[0].repo == "gptme/gptme"

    def test_stats_empty_queue(self, queue):
        stats = queue.stats()
        assert isinstance(stats, QueueStats)
        assert stats.pending == 0
        assert stats.claimed == 0
        assert stats.completed == 0
        assert stats.dead_letter == 0
        assert stats.oldest_pending_seconds is None

    def test_stats_with_events(self, queue):
        queue.ingest("pr_update_general", "github", "key1")
        queue.ingest("ci_failure_pr", "github", "key2")
        ev = queue.claim_next("agent-1")
        assert ev is not None
        queue.complete(ev.id)

        stats = queue.stats()
        assert stats.pending == 1
        assert stats.claimed == 0
        assert stats.completed == 1


class TestStaleClaims:
    def test_release_stale_claims(self, queue):
        ev = queue.ingest("pr_update_general", "github", "key1")
        assert ev is not None
        queue.claim_next("agent-1")
        # Force the claimed_at to be in the past
        queue.db.conn.execute(
            "UPDATE events SET claimed_at = datetime('now', '-3 hours') WHERE id = ?",
            (ev.id,),
        )
        released = queue.release_stale_claims(older_than_minutes=120)
        assert released == 1
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert fetched.state == "pending"
        assert fetched.retry_count == 1  # retry_count is bumped on stale release

    def test_stale_release_dead_letters_when_retries_exhausted(self, queue):
        """Crash-looping processor: stale release dead-letters directly when
        retry_count + 1 >= max_retries, without needing an explicit fail()."""
        ev = queue.ingest("pr_update_general", "github", "key1", max_retries=1)
        assert ev is not None
        # First stale release: retry_count 0→1, which meets max_retries=1 → dead_letter directly
        queue.claim_next("agent-1")
        queue.db.conn.execute(
            "UPDATE events SET claimed_at = datetime('now', '-3 hours') WHERE id = ?",
            (ev.id,),
        )
        released = queue.release_stale_claims(older_than_minutes=120)
        assert released == 1
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert (
            fetched.state == "dead_letter"
        )  # dead-lettered directly, no fail() needed
        assert fetched.retry_count == 1

    def test_stale_release_retries_before_exhaustion(self, queue):
        """Stale release resets to pending while retries remain."""
        ev = queue.ingest("pr_update_general", "github", "key1", max_retries=3)
        assert ev is not None
        # First stale release: retry_count 0→1, still below max_retries=3 → pending
        queue.claim_next("agent-1")
        queue.db.conn.execute(
            "UPDATE events SET claimed_at = datetime('now', '-3 hours') WHERE id = ?",
            (ev.id,),
        )
        queue.release_stale_claims(older_than_minutes=120)
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert fetched.state == "pending"
        assert fetched.retry_count == 1
        # Two more stale releases: retry_count 1→2→3, hits max_retries=3 on the last
        for _ in range(2):
            queue.claim_next("agent-1")
            queue.db.conn.execute(
                "UPDATE events SET claimed_at = datetime('now', '-3 hours') WHERE id = ?",
                (ev.id,),
            )
            queue.release_stale_claims(older_than_minutes=120)
        fetched = queue.get(ev.id)
        assert fetched is not None
        assert fetched.state == "dead_letter"
        assert fetched.retry_count == 3


class TestClaimFence:
    """complete()/fail() with ``claim`` act only while that claim still holds
    (gptme/gptme-contrib#3508)."""

    def _stale_reclaim(self, db, queue, agent_b="proc-B"):
        """A claims, goes stale and is released; B then claims the event."""
        queue.ingest(trigger_type="mention", source="github", thread_key="t#1")
        claim_a = queue.claim_next("proc-A")
        db.conn.execute(
            "UPDATE events SET claimed_at = datetime('now', '-3 hours') WHERE id = ?",
            (claim_a.id,),
        )
        claim_a = queue.get(claim_a.id)
        assert queue.release_stale_claims() == 1
        claim_b = queue.claim_next(agent_b)
        assert claim_b is not None and claim_b.id == claim_a.id
        return claim_a, claim_b

    def test_stale_fail_does_not_requeue_new_holders_event(self, db, queue):
        claim_a, claim_b = self._stale_reclaim(db, queue)

        assert queue.fail(claim_a.id, detail="late", claim=claim_a) is False
        event = queue.get(claim_a.id)
        assert event.state == "claimed"
        assert event.claimed_by == "proc-B"
        assert queue.claim_next("proc-C") is None

    def test_stale_complete_does_not_finish_new_holders_event(self, db, queue):
        claim_a, claim_b = self._stale_reclaim(db, queue)

        assert queue.complete(claim_a.id, result="A done", claim=claim_a) is False
        assert queue.get(claim_a.id).state == "claimed"
        assert queue.complete(claim_b.id, result="B done", claim=claim_b) is True
        assert queue.get(claim_b.id).result == "B done"

    def test_same_agent_id_is_fenced_by_claim_time(self, db, queue):
        claim_a, claim_b = self._stale_reclaim(db, queue, agent_b="proc-A")

        assert queue.complete(claim_a.id, claim=claim_a) is False
        assert queue.fail(claim_b.id, detail="retry", claim=claim_b) is True
        assert queue.get(claim_b.id).state == "pending"

    def test_unclaimed_snapshot_matches_nothing(self, queue):
        snapshot = queue.ingest(
            trigger_type="mention", source="github", thread_key="t#2"
        )
        claimed = queue.claim_next("proc-A")

        assert queue.complete(claimed.id, claim=snapshot) is False
        assert queue.fail(claimed.id, claim=snapshot) is False
        assert queue.get(claimed.id).state == "claimed"

    def test_fence_matches_stored_claim_time_text(self, db, queue):
        """The fence argument is exactly the text SQLite stored, so a live
        claim is never rejected by a rendering mismatch."""
        from gptme_coordination.events import _claim_fence

        queue.ingest(trigger_type="mention", source="github", thread_key="t#3")
        claimed = queue.claim_next("proc-A")
        stored = db.conn.execute(
            "SELECT claimed_at FROM events WHERE id = ?", (claimed.id,)
        ).fetchone()[0]

        _, (_, _, claimed_by, claimed_at) = _claim_fence(claimed)

        assert claimed_by == "proc-A"
        assert claimed_at == stored  # 'YYYY-MM-DD HH:MM:SS', no fraction/offset
        assert queue.complete(claimed.id, claim=claimed) is True

    def test_stale_reclaim_has_a_distinct_claim_time(self, db, queue):
        """The same-agent test relies on the stale claim's time differing from
        the new one; assert it so the fence is really exercised."""
        claim_a, claim_b = self._stale_reclaim(db, queue, agent_b="proc-A")

        assert claim_a.claimed_by == claim_b.claimed_by
        assert claim_a.claimed_at != claim_b.claimed_at

    def test_claim_with_claimer_but_no_claim_time_matches_nothing(self, queue):
        queue.ingest(trigger_type="mention", source="github", thread_key="t#4")
        claimed = queue.claim_next("proc-A")
        partial = replace(claimed, claimed_at=None)

        assert queue.complete(claimed.id, claim=partial) is False
        assert queue.fail(claimed.id, claim=partial) is False
        assert queue.get(claimed.id).state == "claimed"

    def test_unfenced_calls_keep_existing_behaviour(self, db, queue):
        claim_a, _ = self._stale_reclaim(db, queue)

        assert queue.complete(claim_a.id, result="unfenced") is True

    def test_claim_taken_on_another_event_matches_nothing(self, queue):
        """Same agent, same second: another event's claim must not finish this one."""
        queue.ingest(trigger_type="mention", source="github", thread_key="t#5")
        queue.ingest(trigger_type="mention", source="github", thread_key="t#6")
        claim_x = queue.claim_next("proc-A")
        claim_y = queue.claim_next("proc-A")
        assert claim_x.id != claim_y.id

        # Force the identical (claimed_by, claimed_at) pair the race produces.
        wrong = replace(claim_y, claimed_at=claim_x.claimed_at)
        assert queue.complete(claim_x.id, claim=wrong) is False
        assert queue.fail(claim_x.id, claim=wrong) is False
        assert queue.get(claim_x.id).state == "claimed"
        assert queue.complete(claim_x.id, claim=claim_x) is True

    def test_same_agent_reclaim_in_the_same_second_is_fenced(self, db, queue):
        """fail() then an immediate re-claim by the same agent shares the claim
        time to the second; the retry count still tells the claims apart."""
        queue.ingest(trigger_type="mention", source="github", thread_key="t#7")
        first = queue.claim_next("proc-A")
        assert queue.fail(first.id, detail="retry", claim=first) is True
        queue.claim_next("proc-A")
        # Pin the re-claim to the first claim's time, as a same-second reclaim has.
        db.conn.execute(
            "UPDATE events SET claimed_at = ? WHERE id = ?",
            (first.claimed_at.isoformat(sep=" "), first.id),
        )
        second = queue.get(first.id)
        assert second.claimed_at == first.claimed_at
        assert second.retry_count == first.retry_count + 1

        assert queue.complete(first.id, claim=first) is False
        assert queue.fail(first.id, claim=first) is False
        assert queue.get(first.id).state == "claimed"
        assert queue.complete(second.id, claim=second) is True
