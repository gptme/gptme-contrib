"""On-disk metadata cache for ``load_tasks``.

An entry is fresh when ``(st_dev, st_ino, st_mtime_ns, st_size, st_ctime_ns)``
matches and the file's mtime is older than the moment that file was stat'd by
``RACY_WINDOW_NS``. The clock is the per-entry observation, not the cache
file's mtime: the cache is written after the whole directory is parsed, which
can be seconds later. The window is the coarse tick of FAT and SMB, where a
same-length rewrite (``state: todo`` → ``state: done``) leaves mtime, size and
ctime unchanged and an in-place write keeps the inode. Device and inode catch
an atomic replace whose timestamps were copied.

The payload stores a fingerprint of the gptodo package source. ``~/.cache``
outlives a package upgrade, and an editable install (the normal dev setup)
leaves the version string unchanged, so only the source can say whether the
code that fills a cached ``TaskInfo`` has moved.
"""

from __future__ import annotations

import functools
import hashlib
import os
import pickle
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from gptodo.utils import TaskInfo

CACHE_VERSION = 2
# FAT and SMB advance timestamps in 1–2s steps. A file touched inside that
# tick can be rewritten without mtime, size, ctime or inode moving.
RACY_WINDOW_NS = 2_000_000_000
# (dev, ino, mtime_ns, size, ctime_ns, observed_at_ns, task, include_subtasks, multi_dep)
_ENTRY_LEN = 9
CacheEntry = tuple[int, int, int, int, int, int, "TaskInfo", bool, list[str]]
CacheMap = dict[str, CacheEntry]


def cache_path_for(tasks_dir: Path, recursive: bool) -> Path:
    cache_root = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "gptodo"
    key_material = f"{tasks_dir.resolve()}:{int(recursive)}".encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()[:16]
    return cache_root / f"load-tasks-v{CACHE_VERSION}-{digest}.pkl"


@functools.lru_cache(maxsize=1)
def parser_fingerprint() -> str:
    """Identity of the code that fills a cached ``TaskInfo``.

    Every module in the package is hashed, not a list of names. A cached entry
    depends on ``validate_gate`` (``gate``), ``parse_wait`` and ``_as_list``
    (``utils``), ``parse_waiting_for`` (``waiting``) and frontmatter parsing
    (``frontmatter_compat``) as much as on ``count_subtasks``; a list of names
    is exactly what goes stale when a field starts consulting a new helper. A
    hand-bumped ``CACHE_VERSION`` is not enough either: the cache survives an
    upgrade, and an editable install leaves the version string unchanged.

    Hashing the whole package over-invalidates on an edit that cannot change a
    ``TaskInfo`` (``cli.py``), which costs one cold parse. That is cheaper than
    serving results from code that no longer exists. An unreadable source file
    raises, so the caller treats the cache as stale rather than trusting it.
    """
    import gptodo

    package_dir = Path(gptodo.__file__).resolve().parent
    hasher = hashlib.sha256()
    for path in sorted(package_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        hasher.update(path.relative_to(package_dir).as_posix().encode())
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()[:32]


def tz_identity() -> str:
    """Zone that ``fromtimestamp`` uses, not merely today's UTC offset.

    UTC and Europe/London share a winter offset and disagree in summer, so a
    cache built in one must not be read in the other. CPython's local
    ``tzinfo`` is a ``datetime.timezone`` with no IANA key — London in January
    is just ``GMT`` — so the ``TZ`` variable is what distinguishes them. A
    missing ``TZ`` falls back to a zone key, then the tzinfo repr, which
    over-invalidates rather than colliding.
    """
    from datetime import datetime

    configured = os.environ.get("TZ")
    if configured:
        return configured
    tz = datetime.now().astimezone().tzinfo
    key = getattr(tz, "key", None)
    if isinstance(key, str) and key:
        return key
    return repr(tz)


def stamp() -> int:
    """Clock at the ``stat`` call, before parsing. Parsing can outlast one tick."""
    return time.time_ns()


def read_cache(cache_path: Path) -> CacheMap:
    """Return entries, or ``{}`` when missing, stale, or not ours.

    The pickled bytes come from the fd that was ownership-checked, never from a
    fresh path lookup: ``stat`` then ``read_bytes`` is a TOCTOU window in which
    another user can swap in their own pickle, which ``pickle.loads`` would run.
    """
    # Pickle is executable: only use it where fd ownership can be checked.
    # Same-uid processes are the trust boundary, not the payload fingerprint.
    if not hasattr(os, "getuid"):
        return {}
    try:
        fd = os.open(cache_path, os.O_RDONLY)
    except OSError:
        return {}
    try:
        stats = os.fstat(fd)
        if stats.st_uid != os.getuid() or stats.st_mode & 0o022:
            return {}
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read()
    except OSError:
        return {}
    finally:
        os.close(fd)
    try:
        payload = pickle.loads(data)
        if (
            isinstance(payload, dict)
            and payload.get("version") == CACHE_VERSION
            and payload.get("fingerprint") == parser_fingerprint()
            and payload.get("tz") == tz_identity()
            and isinstance(payload.get("entries"), dict)
        ):
            return cast(CacheMap, payload["entries"])
    except Exception:
        return {}
    return {}


def _identity(stats: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        stats.st_dev,
        stats.st_ino,
        stats.st_mtime_ns,
        stats.st_size,
        stats.st_ctime_ns,
    )


def fresh_hit(
    cached: object,
    stats: os.stat_result,
    *,
    include_subtasks: bool,
) -> tuple[CacheEntry, TaskInfo, bool, list[str]] | None:
    """Return the stored entry when its file identity is current and not racy.

    Raciness uses the timestamp stored when this file was stat'd. Comparing
    against the cache file's mtime treats an entry as settled just because
    later files took a long time to parse.

    A request for subtask counts misses when the entry was stored without them.
    A malformed entry misses too, so ``load_tasks`` reparses instead of dropping
    the file.
    """
    from gptodo.utils import TaskInfo

    try:
        if not isinstance(cached, tuple) or len(cached) != _ENTRY_LEN:
            return None
        (
            c_dev,
            c_ino,
            c_mtime,
            c_size,
            c_ctime,
            c_observed,
            c_task,
            c_has_subtasks,
            c_multi_dep,
        ) = cached
        if (c_dev, c_ino, c_mtime, c_size, c_ctime) != _identity(stats):
            return None
        if stats.st_mtime_ns >= c_observed - RACY_WINDOW_NS:
            return None
        if include_subtasks and not c_has_subtasks:
            return None
        if (
            not isinstance(c_task, TaskInfo)
            or not isinstance(c_has_subtasks, bool)
            or not isinstance(c_multi_dep, list)
        ):
            return None
    except (TypeError, ValueError):
        return None
    return cached, c_task, bool(c_has_subtasks), c_multi_dep


def make_entry(
    stats: os.stat_result,
    task: TaskInfo,
    include_subtasks: bool,
    multi_dep: list[str],
    observed_at_ns: int,
) -> CacheEntry:
    dev, ino, mtime_ns, size, ctime_ns = _identity(stats)
    return (
        dev,
        ino,
        mtime_ns,
        size,
        ctime_ns,
        observed_at_ns,
        task,
        include_subtasks,
        multi_dep,
    )


def write_cache(cache_path: Path, entries: CacheMap) -> None:
    """Best-effort. A pickling or IO failure must not break ``load_tasks``."""
    tmp_name: str | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": CACHE_VERSION,
            "fingerprint": parser_fingerprint(),
            "tz": tz_identity(),
            "entries": entries,
        }
        with tempfile.NamedTemporaryFile(
            dir=cache_path.parent,
            prefix=".load-tasks-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            pickle.dump(payload, tmp, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp_name, cache_path)
        tmp_name = None
    except Exception:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
