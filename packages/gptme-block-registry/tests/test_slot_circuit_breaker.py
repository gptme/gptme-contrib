"""Tests for the slot circuit breaker (cross-process credential-survival layer)."""

from __future__ import annotations

import fcntl
import json
import time
from pathlib import Path
from typing import Any

import pytest
from gptme_block_registry.slot_circuit_breaker import (
    AUTH_DEATH,
    NEUTRAL,
    PRODUCTIVE,
    CircuitState,
    _apply_verdict,
    _load_breaker,
    _save_breaker,
    _SlotBreaker,
    decide_respawn,
)

# ---------------------------------------------------------------------------
# Unit tests for the in-process circuit-breaker state machine
# ---------------------------------------------------------------------------


class TestSlotBreaker:
    def _breaker(self, threshold: int = 3, cooldown: float = 300.0) -> _SlotBreaker:
        return _SlotBreaker(failure_threshold=threshold, cooldown=cooldown)

    def test_starts_closed(self) -> None:
        b = self._breaker()
        assert b.state == CircuitState.CLOSED
        assert b.failure_count == 0
        assert b.is_open(time.time()) is False

    def test_trips_on_threshold(self) -> None:
        b = self._breaker(threshold=3)
        now = time.time()
        b.record_failure(now)
        b.record_failure(now)
        assert b.state == CircuitState.CLOSED  # 2 failures, threshold=3
        b.record_failure(now)
        assert b.state == CircuitState.OPEN

    def test_open_suppresses(self) -> None:
        b = self._breaker(threshold=1)
        now = time.time()
        b.record_failure(now)
        assert b.is_open(now) is True

    def test_cooldown_transitions_to_half_open(self) -> None:
        b = self._breaker(threshold=1, cooldown=10.0)
        now = time.time()
        b.record_failure(now)
        assert b.is_open(now) is True
        # After cooldown, next is_open call transitions to HALF_OPEN and allows probe
        assert b.is_open(now + 11.0) is False
        assert b.state == CircuitState.HALF_OPEN

    def test_half_open_allows_exactly_one_probe(self) -> None:
        """Only one probe must pass through HALF_OPEN; all subsequent calls suppress."""
        b = self._breaker(threshold=1, cooldown=10.0)
        now = time.time()
        b.record_failure(now)
        # Transition to HALF_OPEN on first call after cooldown
        assert b.is_open(now + 11.0) is False  # first call: probe allowed
        # Subsequent calls must be suppressed until a verdict arrives
        assert b.is_open(now + 11.1) is True
        assert b.is_open(now + 11.2) is True

    def test_lost_probe_is_not_regranted_on_the_cooldown(self) -> None:
        """A slow probe must not overlap its own replacement.

        Re-granting on the (shorter) cooldown put two attempts on one slot; only
        silence past ``probe_timeout`` counts as a lost probe.
        """
        b = self._breaker(threshold=1, cooldown=10.0)
        now = time.time()
        b.record_failure(now)
        assert b.is_open(now + 11.0) is False  # probe granted
        # Well past the cooldown, still inside probe_timeout: suppressed.
        assert b.is_open(now + 11.0 + 600.0) is True
        # Past the default probe timeout the probe counts as lost and is re-granted.
        assert b.is_open(now + 11.0 + 1801.0) is False

    def test_half_open_probe_failure_reopens(self) -> None:
        b = self._breaker(threshold=1, cooldown=10.0)
        now = time.time()
        b.record_failure(now)
        b.is_open(now + 11.0)  # → HALF_OPEN
        b.record_failure(now + 12.0)
        assert b.state == CircuitState.OPEN
        assert b._probe_started_at is None
        assert b._probe_requires_timestamp is False

    def test_successful_run_closes_breaker(self) -> None:
        b = self._breaker(threshold=2)
        now = time.time()
        b.record_failure(now)
        b.record_failure(now)
        assert b.state == CircuitState.OPEN
        # After cooldown: HALF_OPEN, then success closes it
        b.is_open(now + 400.0)
        assert b.state == CircuitState.HALF_OPEN
        b.record_success()
        assert b.state == CircuitState.CLOSED
        assert b.failure_count == 0

    def test_success_resets_closed_breaker(self) -> None:
        b = self._breaker(threshold=3)
        now = time.time()
        b.record_failure(now)
        b.record_success()
        assert b.failure_count == 0
        assert b.state == CircuitState.CLOSED


# ---------------------------------------------------------------------------
# Persistence round-trip
# ---------------------------------------------------------------------------


class TestPersistence:
    def _breaker(self, **kw: Any) -> _SlotBreaker:
        return _SlotBreaker(failure_threshold=3, cooldown=300.0, **kw)

    def test_closed_roundtrip(self) -> None:
        b = self._breaker()
        d = _save_breaker(b)
        b2 = _load_breaker(d, threshold=3, cooldown=300.0)
        assert b2.state == CircuitState.CLOSED
        assert b2.failure_count == 0
        assert b2._opened_at is None

    def test_open_roundtrip_preserves_opened_at(self) -> None:
        b = self._breaker()
        now = 1700000000.0
        b.record_failure(now)
        b.record_failure(now)
        b.record_failure(now)  # trips
        assert b.state == CircuitState.OPEN
        d = _save_breaker(b)
        b2 = _load_breaker(d, threshold=3, cooldown=300.0)
        assert b2.state == CircuitState.OPEN
        assert b2._opened_at == pytest.approx(now)

    def test_garbled_state_defaults_to_closed(self) -> None:
        b = _load_breaker({"state": "INVALID_STATE", "failure_count": 2}, 3, 300.0)
        assert b.state == CircuitState.CLOSED

    def test_missing_state_defaults_to_closed(self) -> None:
        b = _load_breaker({}, 3, 300.0)
        assert b.state == CircuitState.CLOSED
        assert b.failure_count == 0

    def test_malformed_failure_count_resets_to_closed(self) -> None:
        """A non-int failure_count (e.g. 'invalid') must reset the slot, not raise."""
        b = _load_breaker({"failure_count": "invalid", "state": "OPEN"}, 3, 300.0)
        assert b.state == CircuitState.CLOSED
        assert b.failure_count == 0

    @pytest.mark.parametrize("value", [-999995, -1, 2.9, True, "2"])
    def test_invalid_failure_count_resets_slot(self, value: Any) -> None:
        """A negative, float, bool or string count resets like other corrupt fields.

        A negative count kept the slot CLOSED through any number of deaths
        (gptme/gptme-contrib#2853).
        """
        b = _load_breaker({"failure_count": value, "state": "CLOSED"}, 3, 300.0)
        assert b.state == CircuitState.CLOSED
        assert b.failure_count == 0
        for _ in range(3):
            b.record_failure(1700000000.0)
        assert b.state == CircuitState.OPEN

    def test_valid_failure_count_is_kept(self) -> None:
        b = _load_breaker({"failure_count": 2, "state": "CLOSED"}, 3, 300.0)
        assert b.failure_count == 2

    def test_malformed_slot_value_resets_to_closed(self) -> None:
        """A slot value that isn't a dict (e.g. bare int) must reset, not raise."""
        # _load_breaker receives only the slot-level dict; upstream parse already
        # resets a non-dict top-level. But the outer try/except in _load_breaker
        # also covers any AttributeError / TypeError from a bad slot payload.
        b = _load_breaker({"opened_at": "not-a-float", "state": "OPEN"}, 3, 300.0)
        # OPEN without a usable opened_at could never cool down: reset the slot.
        assert b.state == CircuitState.CLOSED
        assert b._opened_at is None

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
    def test_nonfinite_probe_timestamp_cannot_accept_stale_outcome(
        self,
        value: float,
    ) -> None:
        b = _load_breaker(
            {
                "state": "HALF_OPEN",
                "probe_started_at": value,
                "probe_requires_timestamp": True,
            },
            3,
            300.0,
        )
        assert b._probe_started_at is None
        # The stale success grants a replacement probe; it cannot close it.
        assert _apply_verdict(b, PRODUCTIVE, 402.0, 90.0) is False
        assert b.state == CircuitState.HALF_OPEN
        assert b._probe_started_at == 402.0
        assert _apply_verdict(b, PRODUCTIVE, 403.0, 90.0) is True
        assert b.state == CircuitState.HALF_OPEN

    def test_non_bool_probe_pending_resets_to_closed(self) -> None:
        """A string like "false" is truthy under bool(); the field must be
        type-checked, not coerced, or a corrupt state file could silently
        grant an extra half-open probe (P1 regression)."""
        b = _load_breaker(
            {"state": "HALF_OPEN", "probe_pending": "false", "opened_at": 1.0},
            3,
            300.0,
        )
        assert b.state == CircuitState.CLOSED
        assert b._probe_pending is False


# ---------------------------------------------------------------------------
# _apply_verdict unit tests
# ---------------------------------------------------------------------------


class TestApplyVerdict:
    def _closed(self, threshold: int = 3) -> _SlotBreaker:
        return _SlotBreaker(failure_threshold=threshold, cooldown=300.0)

    def _open(self) -> _SlotBreaker:
        b = _SlotBreaker(failure_threshold=1, cooldown=300.0)
        b.record_failure(time.time())
        return b

    def test_neutral_closed_no_change(self) -> None:
        b = self._closed()
        now = time.time()
        suppress = _apply_verdict(b, NEUTRAL, now)
        assert suppress is False
        assert b.state == CircuitState.CLOSED
        assert b.failure_count == 0

    def test_neutral_open_suppresses_without_recording(self) -> None:
        b = self._open()
        now = time.time()
        before_count = b.failure_count
        suppress = _apply_verdict(b, NEUTRAL, now)
        assert suppress is True
        assert b.failure_count == before_count  # unchanged

    def test_auth_death_increments_failure(self) -> None:
        b = self._closed(threshold=3)
        suppress = _apply_verdict(b, AUTH_DEATH, time.time())
        assert suppress is False
        assert b.failure_count == 1

    def test_auth_death_trips_on_threshold(self) -> None:
        b = _SlotBreaker(failure_threshold=2, cooldown=300.0)
        now = time.time()
        _apply_verdict(b, AUTH_DEATH, now)
        suppress = _apply_verdict(b, AUTH_DEATH, now)
        assert suppress is True
        assert b.state == CircuitState.OPEN

    def test_auth_death_while_open_suppresses(self) -> None:
        b = self._open()
        suppress = _apply_verdict(b, AUTH_DEATH, time.time())
        assert suppress is True

    def test_productive_on_closed_resets(self) -> None:
        b = self._closed()
        now = time.time()
        _apply_verdict(b, AUTH_DEATH, now)
        suppress = _apply_verdict(b, PRODUCTIVE, now)
        assert suppress is False
        assert b.failure_count == 0

    def test_productive_while_open_suppresses(self) -> None:
        # Breaker open, but the "productive" run happened before this decision
        b = self._open()
        suppress = _apply_verdict(b, PRODUCTIVE, time.time())
        assert suppress is True
        assert b.state == CircuitState.OPEN  # not closed prematurely

    def _half_open_probe_sent(self) -> _SlotBreaker:
        """Breaker in HALF_OPEN with the single probe already consumed."""
        b = _SlotBreaker(failure_threshold=1, cooldown=0.0)
        b.record_failure(0.0)
        # cooldown=0 → is_open transitions OPEN→HALF_OPEN and consumes the probe
        # in one call (the OPEN branch sets _probe_pending then falls through to
        # the HALF_OPEN branch, which clears it and returns False).
        assert b.is_open(time.time()) is False  # probe allowed
        assert b._state == CircuitState.HALF_OPEN
        assert not b._probe_pending
        return b

    def test_productive_probe_outcome_closes_breaker(self) -> None:
        """PRODUCTIVE after probe was sent must close the breaker."""
        b = self._half_open_probe_sent()
        suppress = _apply_verdict(b, PRODUCTIVE, time.time())
        assert suppress is False
        assert b.state == CircuitState.CLOSED

    def test_auth_death_probe_outcome_reopens_breaker(self) -> None:
        """AUTH_DEATH after probe was sent must re-open the breaker."""
        b = self._half_open_probe_sent()
        suppress = _apply_verdict(b, AUTH_DEATH, time.time())
        assert suppress is True
        assert b.state == CircuitState.OPEN

    def test_stale_productive_after_cooldown_probes_without_closing(self) -> None:
        """A stale PRODUCTIVE after cooldown is the probe, not proof of recovery."""
        b = _SlotBreaker(failure_threshold=1, cooldown=0.0)
        b.record_failure(0.0)
        suppress = _apply_verdict(b, PRODUCTIVE, time.time())
        assert suppress is False  # the call itself is the single probe
        assert b.state == CircuitState.HALF_OPEN  # must not close without a probe
        assert not b._probe_pending
        # The probe's own (fresh) outcome decides: PRODUCTIVE now closes.
        assert _apply_verdict(b, PRODUCTIVE, time.time()) is False
        assert b.state == CircuitState.CLOSED

    def test_stale_auth_death_after_cooldown_probes_without_recording(self) -> None:
        """A stale AUTH_DEATH after cooldown consumes the probe, records nothing."""
        b = _SlotBreaker(failure_threshold=1, cooldown=0.0)
        b.record_failure(0.0)
        count = b.failure_count
        suppress = _apply_verdict(b, AUTH_DEATH, time.time())
        assert suppress is False
        assert b.state == CircuitState.HALF_OPEN
        assert b.failure_count == count
        # Probe is now sent, so the next PRODUCTIVE is its outcome and closes.
        assert _apply_verdict(b, PRODUCTIVE, time.time()) is False
        assert b.state == CircuitState.CLOSED


# ---------------------------------------------------------------------------
# Integration: decide_respawn with a real state file
# ---------------------------------------------------------------------------


class TestDecideRespawn:
    def test_new_item_proceeds(self, tmp_path: Path) -> None:
        sf = tmp_path / "cb.json"
        suppress, state = decide_respawn(state_file=sf, slot="alice", verdict=NEUTRAL)
        assert suppress is False
        assert state == "CLOSED"

    def test_consecutive_auth_deaths_trip_breaker(self, tmp_path: Path) -> None:
        sf = tmp_path / "cb.json"
        for _ in range(3):
            decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=3)
        suppress, state = decide_respawn(
            state_file=sf, slot="bob", verdict=NEUTRAL, threshold=3
        )
        assert suppress is True
        assert state == "OPEN"

    def test_productive_closes_after_cooldown(self, tmp_path: Path) -> None:
        sf = tmp_path / "cb.json"
        # Trip the breaker
        for _ in range(3):
            decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=3)
        # Without cooldown elapsed, PRODUCTIVE while OPEN still suppresses
        suppress, state = decide_respawn(
            state_file=sf, slot="bob", verdict=PRODUCTIVE, threshold=3
        )
        assert suppress is True

    def test_retry_only_queue_recovers_after_cooldown(self, tmp_path: Path) -> None:
        """Every item carries a prior verdict (no NEUTRAL): cooldown must still probe."""
        sf = tmp_path / "cb.json"
        for _ in range(2):
            decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=2)
        data = json.loads(sf.read_text())
        data["bob"]["opened_at"] = time.time() - 999.0
        sf.write_text(json.dumps(data))
        suppress, state = decide_respawn(
            state_file=sf, slot="bob", verdict=PRODUCTIVE, threshold=2
        )
        assert (suppress, state) == (False, "HALF_OPEN")
        # Probe outcome arrives as the item's next verdict.
        suppress, state = decide_respawn(
            state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=2
        )
        assert (suppress, state) == (True, "OPEN")

    @pytest.mark.parametrize("stale_verdict", [PRODUCTIVE, AUTH_DEATH])
    @pytest.mark.parametrize("probe_verdict", [PRODUCTIVE, AUTH_DEATH])
    def test_only_post_probe_attempt_can_settle_half_open(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        stale_verdict: str,
        probe_verdict: str,
    ) -> None:
        sf = tmp_path / "cb.json"
        clock = [100.0]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=AUTH_DEATH,
            threshold=3,
        ) == (False, "CLOSED")
        for _ in range(2):
            decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=3)
        clock[0] = 401.0
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=stale_verdict,
            verdict_started_at=90.0,
        ) == (False, "HALF_OPEN")
        # Another retry carries old evidence, even if it FINISHED after the grant.
        clock[0] = 402.0
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=stale_verdict,
            verdict_started_at=99.0,
        ) == (True, "HALF_OPEN")
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=NEUTRAL,
        ) == (True, "HALF_OPEN")
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=PRODUCTIVE,
        ) == (True, "HALF_OPEN")  # missing evidence cannot downgrade a tagged probe
        clock[0] = 403.0
        expected = (False, "CLOSED") if probe_verdict == PRODUCTIVE else (True, "OPEN")
        assert (
            decide_respawn(
                state_file=sf,
                slot="bob",
                verdict=probe_verdict,
                verdict_started_at=401.5,
            )
            == expected
        )

    def test_neutral_grant_and_next_cooldown_keep_timestamp_protection(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sf = tmp_path / "cb.json"
        clock = [100.0]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=1)
        clock[0] = 401.0
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=NEUTRAL,
            verdict_started_at=401.0,
        ) == (False, "HALF_OPEN")
        clock[0] = 402.0
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=AUTH_DEATH,
            verdict_started_at=401.0,
        ) == (True, "OPEN")
        clock[0] = 703.0
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=AUTH_DEATH,
            verdict_started_at=401.0,
        ) == (False, "HALF_OPEN")
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=PRODUCTIVE,
            verdict_started_at=401.0,
        ) == (True, "HALF_OPEN")
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=PRODUCTIVE,
            verdict_started_at=703.0,
        ) == (False, "CLOSED")

    def test_probe_grant_clock_is_sampled_after_lock_acquisition(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sf = tmp_path / "cb.json"
        clock = [100.0]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=1)
        real_flock = fcntl.flock

        def delayed_lock(fd: int, operation: int) -> None:
            real_flock(fd, operation)
            if operation == fcntl.LOCK_EX:
                clock[0] = 402.0  # time spent waiting for the exclusive lock

        monkeypatch.setattr(fcntl, "flock", delayed_lock)
        clock[0] = 401.0
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=PRODUCTIVE,
            verdict_started_at=90.0,
        ) == (False, "HALF_OPEN")
        assert json.loads(sf.read_text())["bob"]["probe_started_at"] == 402.0
        assert decide_respawn(
            state_file=sf,
            slot="bob",
            verdict=PRODUCTIVE,
            verdict_started_at=401.5,
        ) == (True, "HALF_OPEN")

    @pytest.mark.parametrize("started_at", [float("nan"), float("inf"), 101.0])
    def test_invalid_verdict_timestamp_rejected(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        started_at: float,
    ) -> None:
        monkeypatch.setattr(time, "time", lambda: 100.0)
        with pytest.raises(ValueError, match="verdict_started_at"):
            decide_respawn(
                state_file=tmp_path / "cb.json",
                slot="bob",
                verdict=PRODUCTIVE,
                verdict_started_at=started_at,
            )

    def test_cooldown_allows_half_open_probe(self, tmp_path: Path) -> None:
        sf = tmp_path / "cb.json"
        # Trip the breaker
        for _ in range(2):
            decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=2)
        # Manually backdate opened_at to simulate elapsed cooldown
        data = json.loads(sf.read_text())
        data["bob"]["opened_at"] = time.time() - 999.0
        sf.write_text(json.dumps(data))
        suppress, state = decide_respawn(
            state_file=sf, slot="bob", verdict=NEUTRAL, threshold=2
        )
        assert suppress is False
        assert state == "HALF_OPEN"

    def test_slots_are_independent(self, tmp_path: Path) -> None:
        sf = tmp_path / "cb.json"
        for _ in range(3):
            decide_respawn(state_file=sf, slot="alice", verdict=AUTH_DEATH, threshold=3)
        # bob's slot should be unaffected
        suppress, _ = decide_respawn(
            state_file=sf, slot="bob", verdict=NEUTRAL, threshold=3
        )
        assert suppress is False

    def test_neutral_does_not_reset_death_run(self, tmp_path: Path) -> None:
        sf = tmp_path / "cb.json"
        decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=3)
        decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=3)
        # NEUTRAL (new work item) must not reset the consecutive-death count
        decide_respawn(state_file=sf, slot="bob", verdict=NEUTRAL, threshold=3)
        # Third death should still trip
        suppress, state = decide_respawn(
            state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=3
        )
        assert suppress is True
        assert state == "OPEN"

    def test_invalid_verdict_raises(self, tmp_path: Path) -> None:
        sf = tmp_path / "cb.json"
        with pytest.raises(ValueError, match="unknown verdict"):
            decide_respawn(state_file=sf, slot="bob", verdict="invalid")

    def test_state_file_replaced_atomically_not_truncated_in_place(
        self, tmp_path: Path
    ) -> None:
        """The state file must be replaced via temp+rename (new inode), not
        truncated and rewritten in place — a reader that opens it without the
        lock must never observe a truncated/partial file (P1 regression)."""
        sf = tmp_path / "cb.json"
        decide_respawn(state_file=sf, slot="alice", verdict=AUTH_DEATH)
        inode_before = sf.stat().st_ino
        decide_respawn(state_file=sf, slot="alice", verdict=AUTH_DEATH)
        assert sf.stat().st_ino != inode_before
        # The lock is a sibling file, not the state file itself.
        assert (tmp_path / "cb.json.lock").exists()
