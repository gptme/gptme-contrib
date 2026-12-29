"""``rewrite()`` shares unchanged blocks with the old file, and never at the cost of content."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from gptme_sessions import store as store_module
from gptme_sessions.store import _SHARE_BLOCK, _write_sharing_blocks

pytestmark = pytest.mark.skipif(
    not hasattr(os, "copy_file_range"), reason="needs os.copy_file_range"
)

LINES = [f"row {i} \udcff\n" + "x" * 1000 + "\n" for i in range(1000)]  # about 8 blocks


def _bytes(lines: list[str]) -> bytes:
    return "".join(lines).encode("utf-8", errors="surrogateescape")


@pytest.fixture
def copied(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Offsets of the blocks handed to the kernel."""
    offsets: list[int] = []
    real = os.copy_file_range

    def spy(src: int, dst: int, count: int, offset_src: int, offset_dst: int) -> int:
        assert offset_src == offset_dst
        offsets.append(offset_src)
        return real(src, dst, count, offset_src, offset_dst)

    monkeypatch.setattr(store_module.os, "copy_file_range", spy)
    return offsets


@pytest.mark.parametrize(
    ("row", "text", "shared"),
    [
        (999, "changed and longer\n" * 3, 7),  # the usual case: only the tail differs
        (500, LINES[500].replace("x", "y"), 6),  # same length: one block differs
        (0, "shifts every later row\n", 0),
    ],
)
def test_only_changed_blocks_are_written(
    tmp_path: Path, copied: list[int], row: int, text: str, shared: int
) -> None:
    old = tmp_path / "old"
    old.write_bytes(_bytes(LINES))
    lines = [*LINES]
    lines[row] = text

    _write_sharing_blocks(tmp_path / "new", lines, old)

    assert (tmp_path / "new").read_bytes() == _bytes(lines)
    assert old.read_bytes() == _bytes(LINES)
    assert len(copied) == shared


@pytest.mark.parametrize("old_rows", [None, 0, 300, 1000])
def test_missing_or_shorter_old_file(tmp_path: Path, old_rows: int | None) -> None:
    old = tmp_path / "old"
    if old_rows is not None:
        old.write_bytes(_bytes(LINES[:old_rows]))
    _write_sharing_blocks(tmp_path / "new", LINES, old)
    assert (tmp_path / "new").read_bytes() == _bytes(LINES)


@pytest.mark.parametrize("failure", ["error", "short"])
def test_failed_or_short_copy_is_written_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    real = os.copy_file_range

    def broken(src: int, dst: int, count: int, offset_src: int, offset_dst: int) -> int:
        if failure == "error" or offset_src == _SHARE_BLOCK:
            raise OSError("not supported")
        return real(src, dst, count // 3, offset_src, offset_dst)

    monkeypatch.setattr(store_module.os, "copy_file_range", broken)
    old = tmp_path / "old"
    old.write_bytes(_bytes(LINES))
    _write_sharing_blocks(tmp_path / "new", LINES, old)
    assert (tmp_path / "new").read_bytes() == _bytes(LINES)
