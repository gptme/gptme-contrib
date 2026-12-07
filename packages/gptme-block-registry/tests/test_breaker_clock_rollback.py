"""Wall-clock corrections must not bypass breaker timing windows."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from gptme_block_registry.slot_circuit_breaker import (
    AUTH_DEATH,
    DEFAULT_COOLDOWN,
    DEFAULT_PROBE_TIMEOUT,
    PRODUCTIVE,
    decide_respawn,
)


@pytest.mark.parametrize("rollback", [2.0, 86_400.0])
def test_open_rollback_restarts_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollback: float
) -> None:
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=1)
    now[0] -= rollback
    corrected = now[0]
    assert decide_respawn(state_file=sf, slot="bob") == (True, "OPEN")
    assert json.loads(sf.read_text())["bob"]["opened_at"] == corrected
    now[0] += DEFAULT_COOLDOWN - 1
    assert decide_respawn(state_file=sf, slot="bob") == (True, "OPEN")
    now[0] += 1
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")


@pytest.mark.parametrize("verdict", [None, PRODUCTIVE, AUTH_DEATH])
def test_probe_rollback_preserves_one_probe_and_its_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str | None
) -> None:
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=1)
    now[0] += DEFAULT_COOLDOWN
    grant = now[0]
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    now[0] -= 2 if verdict is not None else 86_400
    corrected = now[0]
    assert decide_respawn(state_file=sf, slot="bob") == (True, "HALF_OPEN")
    # Persist the corrected window so each reload does not restart it again.
    saved = json.loads(sf.read_text())["bob"]
    assert saved["probe_started_at"] == grant
    assert saved["probe_timeout_started_at"] == corrected
    now[0] += 1
    assert decide_respawn(state_file=sf, slot="bob") == (True, "HALF_OPEN")
    if verdict is not None:
        # The public API rejects future attempt timestamps. Once the clock
        # catches up, the original probe can still settle the breaker.
        now[0] = grant + 1
        assert decide_respawn(
            state_file=sf, slot="bob", verdict=verdict, verdict_started_at=grant
        ) == ((False, "CLOSED") if verdict == PRODUCTIVE else (True, "OPEN"))
    else:
        now[0] = corrected + DEFAULT_PROBE_TIMEOUT - 1
        assert decide_respawn(state_file=sf, slot="bob") == (True, "HALF_OPEN")
        now[0] += 1
        assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")


def test_rollback_does_not_admit_a_pre_probe_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=1)
    now[0] = 100_300.0
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    now[0] = 99_900.0
    assert decide_respawn(state_file=sf, slot="bob") == (True, "HALF_OPEN")
    now[0] = 99_960.0
    assert decide_respawn(
        state_file=sf, slot="bob", verdict=PRODUCTIVE, verdict_started_at=99_950.0
    ) == (True, "HALF_OPEN")


def test_recovery_watermark_does_not_disable_failures_after_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=1)
    now[0] = 100_300.0
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    now[0] += 1
    assert decide_respawn(
        state_file=sf, slot="bob", verdict=PRODUCTIVE, verdict_started_at=100_300.0
    ) == (False, "CLOSED")
    now[0] = 13_900.0
    for started in (13_901.0, 13_902.0, 13_903.0):
        now[0] = started + 1
        result = decide_respawn(
            state_file=sf, slot="bob", verdict=AUTH_DEATH, verdict_started_at=started
        )
    assert result == (True, "OPEN")
    assert json.loads(sf.read_text())["bob"]["failure_count"] == 3


def test_abandoned_probe_verdict_cannot_settle_its_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rollback longer than probe_timeout re-grants the probe; the abandoned
    attempt's verdict must stay stale even after the wall clock catches up."""
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=1)
    now[0] += DEFAULT_COOLDOWN
    grant = now[0]
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    # Clock correction far below the grant: the probe looks timed out.
    now[0] = 0.0
    assert decide_respawn(state_file=sf, slot="bob") == (True, "HALF_OPEN")
    now[0] = DEFAULT_PROBE_TIMEOUT
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    assert json.loads(sf.read_text())["bob"]["probe_abandoned_at"] == grant
    # Clock catches back up past the abandoned grant. Its late verdict must
    # not close the breaker in place of the replacement probe.
    now[0] = grant + 1
    _, state = decide_respawn(
        state_file=sf, slot="bob", verdict=PRODUCTIVE, verdict_started_at=grant
    )
    assert state == "HALF_OPEN", "the abandoned probe's verdict must not close it"
    # The current probe's own verdict still settles it.
    assert decide_respawn(
        state_file=sf,
        slot="bob",
        verdict=PRODUCTIVE,
        verdict_started_at=now[0],
    ) == (False, "CLOSED")


def test_replacement_granted_exactly_at_abandoned_grant_stays_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second rollback that lands the re-grant exactly on the abandoned grant
    must not let the old epoch's verdict through: the identity comparison is
    strict, so equality does not reject it on its own."""
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=1)
    now[0] += DEFAULT_COOLDOWN
    grant = now[0]
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    # First rollback: the in-flight probe looks timed out, so it is abandoned
    # and a replacement is granted below the abandoned grant.
    now[0] = 0.0
    assert decide_respawn(state_file=sf, slot="bob") == (True, "HALF_OPEN")
    now[0] = DEFAULT_PROBE_TIMEOUT
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    # Second rollback, then the clock jumps straight back to the original
    # grant: the re-grant lands exactly on the abandoned grant.
    now[0] = 0.0
    assert decide_respawn(state_file=sf, slot="bob") == (True, "HALF_OPEN")
    now[0] = grant
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    # The abandoned probe's verdict is stamped at exactly the new identity, so
    # the strict identity check alone would accept it.
    _, state = decide_respawn(
        state_file=sf, slot="bob", verdict=PRODUCTIVE, verdict_started_at=grant
    )
    assert state == "HALF_OPEN", "an equal-stamp verdict must not settle the probe"


def _close_via_replacement_after_rollback(
    sf: Path, now: list[float], threshold: int
) -> float:
    """Open the slot, abandon its probe via a big backward clock step, and let
    the replacement probe close it. Return the abandoned probe's grant."""
    for _ in range(threshold):
        decide_respawn(
            state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=threshold
        )
    now[0] += DEFAULT_COOLDOWN
    grant = now[0]
    assert decide_respawn(state_file=sf, slot="bob", threshold=threshold) == (
        False,
        "HALF_OPEN",
    )
    now[0] = 0.0
    assert decide_respawn(state_file=sf, slot="bob", threshold=threshold) == (
        True,
        "HALF_OPEN",
    )
    now[0] = DEFAULT_PROBE_TIMEOUT
    repl = now[0]
    assert decide_respawn(state_file=sf, slot="bob", threshold=threshold) == (
        False,
        "HALF_OPEN",
    )
    now[0] = repl + 10
    assert decide_respawn(
        state_file=sf,
        slot="bob",
        verdict=PRODUCTIVE,
        verdict_started_at=repl,
        threshold=threshold,
    ) == (False, "CLOSED")
    return grant


@pytest.mark.parametrize("stamp_offset", [0.0, 5.0])
def test_abandoned_probe_late_failure_cannot_reopen_recovered_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stamp_offset: float
) -> None:
    """gptme/gptme-contrib#2849: once the replacement closes the breaker, the
    abandoned probe's late AUTH_DEATH is still old-epoch evidence. A real caller
    stamps its own start just after the grant, hence the offset."""
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    grant = _close_via_replacement_after_rollback(sf, now, threshold=1)
    now[0] = grant + stamp_offset + 1
    assert decide_respawn(
        state_file=sf,
        slot="bob",
        verdict=AUTH_DEATH,
        verdict_started_at=grant + stamp_offset,
        threshold=1,
    ) == (False, "CLOSED")
    assert json.loads(sf.read_text())["bob"]["failure_count"] == 0


def test_abandoned_probe_late_failure_does_not_count_toward_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    grant = _close_via_replacement_after_rollback(sf, now, threshold=3)
    now[0] = grant + 1
    assert decide_respawn(
        state_file=sf, slot="bob", verdict=AUTH_DEATH, verdict_started_at=grant
    ) == (False, "CLOSED")
    assert json.loads(sf.read_text())["bob"]["failure_count"] == 0


def test_failures_past_the_abandoned_window_still_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale window is bounded, so new-epoch attempts that start once the
    clock is well past the abandoned grant still open the breaker."""
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    grant = _close_via_replacement_after_rollback(sf, now, threshold=1)
    started = grant + DEFAULT_PROBE_TIMEOUT
    now[0] = started + 1
    assert decide_respawn(
        state_file=sf,
        slot="bob",
        verdict=AUTH_DEATH,
        verdict_started_at=started,
        threshold=1,
    ) == (True, "OPEN")


def test_abandoned_probe_cannot_settle_probe_after_replacement_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sibling path: the replacement fails and re-opens the breaker. The next
    probe is granted in the new epoch, still below the abandoned grant, so the
    abandoned probe's late verdict must not settle it either."""
    now = [100_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sf = tmp_path / "breaker.json"
    decide_respawn(state_file=sf, slot="bob", verdict=AUTH_DEATH, threshold=1)
    now[0] += DEFAULT_COOLDOWN
    grant = now[0]
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    now[0] = 0.0
    assert decide_respawn(state_file=sf, slot="bob") == (True, "HALF_OPEN")
    now[0] = DEFAULT_PROBE_TIMEOUT
    repl = now[0]
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    now[0] = repl + 10
    assert decide_respawn(
        state_file=sf, slot="bob", verdict=AUTH_DEATH, verdict_started_at=repl
    ) == (True, "OPEN")
    now[0] += DEFAULT_COOLDOWN
    assert decide_respawn(state_file=sf, slot="bob") == (False, "HALF_OPEN")
    assert now[0] < grant
    now[0] = grant + 1
    _, state = decide_respawn(
        state_file=sf, slot="bob", verdict=PRODUCTIVE, verdict_started_at=grant
    )
    assert state == "HALF_OPEN", "the abandoned probe's verdict must not close it"
