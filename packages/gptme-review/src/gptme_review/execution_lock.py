"""Host-local exclusion shared by sweep, immediate and peer review callers."""

from __future__ import annotations

import fcntl
import hashlib
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def execution_lock(repo: str, number: int) -> Iterator[bool]:
    """Try once, without queuing a stale head decision behind another review.

    Lock files must remain on disk: unlinking a held inode would allow another
    caller to lock a different inode at the same path. The kernel releases the
    lock on process exit, including crashes. Reviewer identity, engine and head
    are deliberately absent from the key so every caller on this host agrees.
    """
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    directory = runtime / f"gptme-review-execution-{os.getuid()}"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(f"{repo.casefold()}#{number}".encode()).hexdigest()
    with (directory / f"{key}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
