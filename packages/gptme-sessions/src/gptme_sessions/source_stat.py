"""Tell from a transcript's file stats whether it changed since it was indexed."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable
from pathlib import Path

from .agy import native_full_companion


def source_fingerprint(source: Path) -> tuple[int, int]:
    """Return ``(size, metadata_token)``, including native log companions.

    The token includes timestamps and file identities; it is not an mtime.
    Compare for equality only and retain the whole tuple as a read receipt.

    Call only after authorizing the source path; companion detection may inspect
    the source. Filesystem errors propagate to the caller.
    """
    return _source_fingerprint(source)


def _source_fingerprint(source: Path) -> tuple[int, int]:
    """Size and opaque metadata token, including atomic-replacement identity.

    A native agy log is read together with its full companion, so a rewrite of
    the companion alone must invalidate the indexed transcript.
    """
    stats = _source_stats(source)
    return sum(st.st_size for st in stats), _metadata_token(stats, map(_stat_id, stats))


def _source_stats(source: Path) -> list[os.stat_result]:
    """Stat of the source, then of its agy companion if it has a readable one."""
    stats = [source.stat()]
    companion = native_full_companion(source)
    if companion is not None:
        try:
            stats.append(companion.stat())
        except OSError:
            pass
    return stats


def _metadata_token(stats: Iterable[os.stat_result], ids: Iterable[str]) -> int:
    # Keep the two-integer receipt shape, but bind it to file identity too.
    # Otherwise an old receipt becomes valid again after an atomic rewrite and
    # rebuild with the same size/mtime, silently changing citation coordinates.
    return _stamp_token(":".join(f"{st.st_mtime_ns}:{file_id}" for st, file_id in zip(stats, ids)))


def _stamp_token(stamp: str) -> int:
    return int.from_bytes(hashlib.blake2b(stamp.encode(), digest_size=8).digest(), "big") >> 1


def _stat_id(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}"


def _source_identity(source: Path) -> str:
    """Device and inode of the source (and its agy companion), as ``dev:ino[|dev:ino]``.

    Trajectories are appended in place, which keeps the inode, but gptme
    rewrites conversation.jsonl on undo, edit and fork through a temp file and
    ``os.replace``, which installs a new inode. A same-size rewrite in the same
    timestamp tick keeps (size, mtime_ns), so the inode is what reveals it.
    Fingerprint receipts also include this identity in their metadata token.
    """
    return "|".join(map(_stat_id, _source_stats(source)))


def _only_device_changed(source: Path, stored: tuple[int, int, str | None]) -> bool:
    """Whether a stored ``(size, token, file_id)`` differs only in device number.

    Device numbers are assigned at mount time, so a reboot can renumber a whole
    filesystem. Recomputing the token with the stored device numbers proves that
    the size, mtime and inode still match.
    """
    size, token, file_id = stored
    if file_id is None:
        return False
    try:
        stats = _source_stats(source)
    except OSError:
        return False
    ids = file_id.split("|")
    return (
        [i.rpartition(":")[2] for i in ids] == [str(st.st_ino) for st in stats]
        and size == sum(st.st_size for st in stats)
        and token == _metadata_token(stats, ids)
    )
