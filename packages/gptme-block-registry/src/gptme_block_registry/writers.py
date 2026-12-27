"""Write-side helpers: the same never-shorten rule every writer must obey.

A single writer that shortens a block re-opens an arm that another detector
deliberately closed. All cooperating writers must use the same resolved target
and sibling lock; external writers that bypass this protocol are not serialized.

Paths and their symlink targets must be in directories trusted by the caller.
Writes replace the resolved target, and clears unlink it, not the symlink.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import tempfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from .contract import format_timestamp, is_canonical_timestamp, parse_until


def _resolve(path: Path) -> Path:
    """Resolve symlinks so every alias of a block file shares one lock and target.

    The lock name and the ``os.replace`` target both derive from the path. Left
    unresolved, a symlinked block file gets a second lock (``link.lock`` vs
    ``real.lock``), and the first write through the link replaces the link
    itself with a regular file, so the two names silently diverge. Resolving a
    dangling link yields its intended target, so a write through it creates the
    target rather than replacing the link.
    """
    return Path(os.path.realpath(path))


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Serialize writers to ``path`` via an advisory POSIX lock on a sibling file.

    Without this, two concurrent writers can both read the same stale existing
    deadline, both decide their own value should win, and the later `os.replace`
    silently overwrites the other — the never-shorten guarantee only holds
    within a single writer otherwise. POSIX-only (`fcntl`). A cooperating shell
    writer must resolve the target first and hold an exclusive ``flock`` on
    ``<resolved-target>.lock`` throughout its read-compare-write operation.
    """
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def write_block(path: Path | str, until: datetime) -> Path:
    """Write a block deadline, never shortening an existing canonical one.

    Returns the path. If the file already holds a canonical, later deadline, the
    file is left untouched and the existing deadline wins. A non-canonical (or
    unparseable) existing value is treated as unknown and overwritten.

    The read-compare-write is serialized by an advisory lock, and the write
    itself is atomic (temp file + rename) so a concurrent reader never observes
    a truncated or partial timestamp.
    """
    given = Path(path)
    path = _resolve(given)
    path.parent.mkdir(parents=True, exist_ok=True)
    new_raw = format_timestamp(until)

    with _locked(path):
        if path.is_dir():
            raise IsADirectoryError(
                f"block path {path} is a directory, not a file — misconfigured state dir"
            )
        if path.is_file():
            try:
                existing_raw = path.read_text(errors="replace", encoding="utf-8")
            except OSError:
                existing_raw = ""
            if is_canonical_timestamp(existing_raw):
                existing = parse_until(existing_raw)
                new = parse_until(new_raw)
                if existing is not None and new is not None and existing > new:
                    return given  # existing block outlasts the new one; keep it

        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w") as tmp_file:
                tmp_file.write(new_raw + "\n")
            os.replace(tmp_name, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    return given


def clear_block(path: Path | str) -> bool:
    """Remove a block file. Returns True if a file was removed.

    Takes the same lock as ``write_block`` so a clear and a concurrent write
    cannot interleave — otherwise a write's temp-file rename could resurrect a
    block right after it was cleared, or a clear could remove a block a writer
    just placed, with either outcome depending on scheduling.

    A symlinked block file is cleared at its target, so every alias stops
    reporting the block; removing only the link would leave it active for
    callers using the real path.
    """
    path = _resolve(Path(path))
    with _locked(path):
        if path.is_dir():
            raise IsADirectoryError(
                f"block path {path} is a directory, not a file — misconfigured state dir"
            )
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True


def read_block_until(path: Path | str) -> datetime | None:
    """Read a deadline; ``None`` when absent, unreadable, or garbled."""
    path = Path(path)
    try:
        raw = path.read_text(errors="replace", encoding="utf-8")
    except OSError:
        return None
    return parse_until(raw)
