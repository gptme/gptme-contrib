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

    XDG paths are deliberately not used: shell profiles and systemd environments
    can set them differently from cron. An explicit override must be absolute
    and configured identically for every caller.
    """
    override = os.environ.get("GPTME_REVIEW_LOCK_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "state" / "gptme-review" / "locks"


@contextmanager
def execution_lock(repo: str, number: int) -> Iterator[bool]:
    """Try once, without queuing a stale head decision behind another review.

    Lock files must remain on disk: unlinking a held inode would allow another
    caller to lock a different inode at the same path. The kernel releases the
    lock on process exit, including crashes. Reviewer identity, engine and head
    are deliberately absent from the key so every caller on this host agrees.
    """
    directory = lock_directory()
    # mkdir(exist_ok=True) does not secure an existing path: another user can
    # pre-create a predictable directory in a shared location. Defer rather than
    # fail the review; the message names the path so the operator can fix it.
    try:
        if not directory.is_absolute():
            raise PermissionError("lock directory must be absolute")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise PermissionError("lock directory must be private and user-owned")
        key = hashlib.sha256(f"{repo.casefold()}#{number}".encode()).hexdigest()
        lock = (directory / f"{key}.lock").open("a", encoding="utf-8")
    except OSError:
        print(
            f"unsafe review execution lock directory, deferring: {directory}",
            file=sys.stderr,
        )
        yield False
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
