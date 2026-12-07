"""Regression tests: symlinked block and breaker-state files (gptme-contrib#2851).

The lock name and the ``os.replace`` target both derived from the unresolved
path, so a caller using a symlink and one using its target took different
locks, and the first write through the link replaced the link with a regular
file — after which the two names reported different deadlines / breaker state.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from gptme_block_registry import clear_block, read_block_until, write_block
from gptme_block_registry.slot_circuit_breaker import (
    AUTH_DEATH,
    NEUTRAL,
    decide_respawn,
)

T1 = datetime(2030, 1, 1, tzinfo=timezone.utc)
T2 = datetime(2031, 1, 1, tzinfo=timezone.utc)


def _lock_files(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir() if p.name.endswith(".lock"))


def test_write_through_symlink_keeps_link_and_shares_lock(tmp_path: Path) -> None:
    real = tmp_path / "real-until.txt"
    link = tmp_path / "link-until.txt"
    write_block(real, T1)
    link.symlink_to(real)

    assert write_block(link, T2) == link

    assert link.is_symlink()
    assert read_block_until(real) == T2
    assert read_block_until(link) == T2
    assert _lock_files(tmp_path) == ["real-until.txt.lock"]


def test_never_shorten_holds_across_aliases(tmp_path: Path) -> None:
    real = tmp_path / "real-until.txt"
    link = tmp_path / "link-until.txt"
    write_block(real, T2)
    link.symlink_to(real)

    write_block(link, T1)  # shorter: must not win through the alias

    assert link.is_symlink()
    assert read_block_until(real) == T2


def test_relative_symlink_resolves_to_target(tmp_path: Path) -> None:
    sub = tmp_path / "state"
    sub.mkdir()
    real = sub / "real-until.txt"
    link = tmp_path / "link-until.txt"
    link.symlink_to(Path("state") / "real-until.txt")

    write_block(link, T1)

    assert link.is_symlink()
    assert read_block_until(real) == T1


def test_write_through_dangling_symlink_creates_target(tmp_path: Path) -> None:
    real = tmp_path / "real-until.txt"
    link = tmp_path / "link-until.txt"
    link.symlink_to(real)

    write_block(link, T1)

    assert link.is_symlink()
    assert read_block_until(real) == T1


def test_clear_through_symlink_clears_for_every_alias(tmp_path: Path) -> None:
    real = tmp_path / "real-until.txt"
    link = tmp_path / "link-until.txt"
    write_block(real, T1)
    link.symlink_to(real)

    assert clear_block(link) is True

    assert read_block_until(real) is None
    assert read_block_until(link) is None
    assert clear_block(link) is False  # idempotent through the alias too


def test_breaker_state_through_symlink_keeps_link_and_shares_lock(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real.json"
    link = tmp_path / "link.json"
    decide_respawn(state_file=real, slot="bob", verdict=AUTH_DEATH, threshold=2)
    link.symlink_to(real)

    decide_respawn(state_file=link, slot="bob", verdict=AUTH_DEATH, threshold=2)

    assert link.is_symlink()
    assert _lock_files(tmp_path) == ["real.json.lock"]
    # Both failures landed in the one shared state, so the breaker tripped for
    # callers on either name.
    assert json.loads(real.read_text()) == json.loads(link.read_text())
    suppress, state = decide_respawn(
        state_file=real, slot="bob", verdict=NEUTRAL, threshold=2
    )
    assert suppress is True
    assert state == "OPEN"
