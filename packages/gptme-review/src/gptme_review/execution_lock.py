"""Host-local exclusion shared by sweep, immediate and peer review callers."""

from __future__ import annotations

import fcntl
import hashlib
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def lock_directory() -> Path:
    """One fixed per-user path, so cron, ssh and systemd callers all agree.

    ``XDG_RUNTIME_DIR`` is deliberately not used: it exists for a systemd unit but
    not for a cron or ssh caller, which would fall back to a different folder and
    never exclude the unit.
    """
    override = os.environ.get("GPTME_REVIEW_LOCK_DIR")
    if override:
        return Path(override).expanduser()
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "gptme-review" / "locks"


@contextmanager
def execution_lock(repo: str, number: int) -> Iterator[bool]:
    """Try once, without queuing a stale head decision behind another review.

    Lock files must remain on disk: unlinking a held inode would allow another
    caller to lock a different inode at the same path. The kernel releases the
    lock on process exit, including crashes. Reviewer identity, engine and head
    are deliberately absent from the key so every caller on this host agrees.
    """
    directory = lock_directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkdir(exist_ok=True) does not secure an existing path: another user can
    # pre-create a predictable directory in a shared location. Defer rather than
    # fail the review; the message names the path so the operator can fix it.
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        print(
            f"unsafe review execution lock directory, deferring: {directory}",
            file=sys.stderr,
        )
        yield False
        return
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
