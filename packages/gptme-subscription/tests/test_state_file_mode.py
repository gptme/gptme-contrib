"""A new state file gets the mode open() would give it, without os.umask()."""

import os
from pathlib import Path

import pytest
from gptme_subscription.state import atomic_write_text


def test_new_state_file_does_not_touch_the_process_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain"
    plain.touch()
    calls: list[int] = []

    def record(mask: int) -> int:
        calls.append(mask)
        return 0o022

    monkeypatch.setattr(os, "umask", record)
    state = tmp_path / "state" / "s.json"
    atomic_write_text(state, "{}\n")

    assert calls == []
    assert state.stat().st_mode & 0o777 == plain.stat().st_mode & 0o777
    assert [p.name for p in state.parent.iterdir()] == ["s.json"]


def test_rewrite_keeps_the_mode(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    state.write_text("old")
    state.chmod(0o640)
    atomic_write_text(state, "new")
    assert state.stat().st_mode & 0o777 == 0o640
