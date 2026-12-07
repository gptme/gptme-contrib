"""An unwritable breaker state file must not raise out of decide_respawn (#2852)."""

from __future__ import annotations

import errno
import json
import os
import stat
import time
from pathlib import Path

import pytest
from gptme_block_registry import slot_circuit_breaker
from gptme_block_registry.slot_circuit_breaker import (
    AUTH_DEATH,
    NEUTRAL,
    decide_respawn,
)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_read_only_state_dir_returns_in_memory_decision(tmp_path: Path) -> None:
    sf = tmp_path / "cb.json"
    decide_respawn(state_file=sf, slot="s", verdict=AUTH_DEATH, threshold=1)
    before = sf.read_text()
    os.chmod(tmp_path, stat.S_IRUSR | stat.S_IXUSR)
    try:
        result = decide_respawn(state_file=sf, slot="s", verdict=NEUTRAL)
    finally:
        os.chmod(tmp_path, stat.S_IRWXU)
    assert result == (True, "OPEN")
    assert sf.read_text() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cb.json", "cb.json.lock"]


def test_disk_full_keeps_decision_and_cleans_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sf = tmp_path / "cb.json"

    def full(*_args: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(slot_circuit_breaker.os, "replace", full)
    result = decide_respawn(state_file=sf, slot="s", verdict=AUTH_DEATH, threshold=1)
    assert result == (True, "OPEN")
    assert not sf.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cb.json.lock"]
    assert "cannot persist" in caplog.text


def test_non_os_error_during_write_still_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sf = tmp_path / "cb.json"
    sf.write_text(json.dumps({}))

    def boom(*_args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(slot_circuit_breaker.os, "replace", boom)
    with pytest.raises(KeyboardInterrupt):
        decide_respawn(state_file=sf, slot="s", verdict=AUTH_DEATH)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cb.json", "cb.json.lock"]


def test_unrecordable_probe_grant_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OPEN slot past cooldown must not grant a fresh probe on every call."""
    clock = [100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    sf = tmp_path / "cb.json"
    decide_respawn(
        state_file=sf, slot="s", verdict=AUTH_DEATH, threshold=1, cooldown=10
    )
    assert json.loads(sf.read_text())["s"]["state"] == "OPEN"
    clock[0] = 200.0

    def full(*_args: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(slot_circuit_breaker.os, "replace", full)
    for _ in range(3):
        suppress, _state = decide_respawn(
            state_file=sf, slot="s", verdict=NEUTRAL, threshold=1, cooldown=10
        )
        assert suppress is True
    assert json.loads(sf.read_text())["s"]["state"] == "OPEN"
