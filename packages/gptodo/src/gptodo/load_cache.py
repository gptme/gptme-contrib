"""On-disk metadata cache for ``load_tasks``.

Every lookup hashes the bytes that will be parsed on a miss. Timestamps alone
cannot identify content on coarse-tick filesystems or an SMB server whose clock
is behind the client. The mtime and ctime remain part of the key only because
TaskInfo uses them as fallback dates, not as evidence that content is unchanged.

The payload stores a fingerprint of the gptodo package source. ``~/.cache``
outlives a package upgrade, and an editable install (the normal dev setup)
leaves the version string unchanged, so only the source can say whether the
code that fills a cached ``TaskInfo`` has moved.

The cache is never needed for a correct answer: whenever it cannot be located,
trusted or matched, ``load_tasks`` parses the files instead.
"""

from __future__ import annotations

import functools
import hashlib
import io
import os
import pickle
import tempfile
import time

from datetime import date, datetime, timedelta, timezone
from datetime import time as time_of_day
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from gptodo.utils import TaskInfo

CACHE_VERSION = 3
CacheIdentity = tuple[bytes, int, int]
# (content identity, task, include_subtasks, multi_dep)
_ENTRY_LEN = 4
CacheEntry = tuple[CacheIdentity, "TaskInfo", bool, list[str]]
CacheMap = dict[str, CacheEntry]

# Every task directory ever loaded gets a file, also the temporary ones of a
# test run. See prune_cache.
MAX_CACHE_FILES = 64
MAX_CACHE_AGE = 30 * 24 * 3600
MAX_TMP_AGE = 24 * 3600

# tz_identity looks for clock changes from 1970 to 2100, one week at a time. No
# tzdata zone has gone back to its old offset within a week; a hand-written TZ
# rule can, so the text of such a rule is hashed as well.
ZONE_STEP = 7 * 24 * 3600
ZONE_END = 4102444800


def cache_path_for(tasks_dir: Path, recursive: bool) -> Path | None:
    """Cache file of this directory, or ``None`` when there is no place for one.

    A container running as a uid without a passwd entry has no home directory.
    """
    try:
        cache_root = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "gptodo"
        # fsencode: a POSIX directory name need not be valid UTF-8.
        key_material = os.fsencode(tasks_dir.resolve()) + f":{int(recursive)}".encode()
    except (OSError, RuntimeError):
        return None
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


def tz_identity() -> str | None:
    """Every clock change in the local time this process uses, as a hash.

    UTC and Europe/London share a winter offset and disagree in summer, so a
    cache built in one must not be read in the other. Neither ``TZ`` nor the
    zone file can say which rules apply: the C library loads them once, and the
    file may have been replaced since. So ask for the offsets themselves, from
    the same conversion that fills a cached ``TaskInfo``.

    ``None`` means the C library cannot tell: don't cache.
    """

    def offset(when: int) -> int:
        return time.localtime(when).tm_gmtoff

    try:
        # A rule written out in TZ ("GMT0BST,M3.5.0/1,M3.5.0/3") can hold summer
        # time for two hours, which no weekly sample lands in. Its text is the
        # rule itself. A zone name has no comma and is told apart by its offsets.
        tz = os.environ.get("TZ", "")
        rules: list[Any] = [tz if "," in tz else "", offset(0)]
        for end in range(ZONE_STEP, ZONE_END, ZONE_STEP):
            changed = offset(end)
            if changed == rules[-1]:
                continue
            before, after = end - ZONE_STEP, end
            while after - before > 1:
                middle = (before + after) // 2
                if offset(middle) == rules[-1]:
                    before = middle
                else:
                    after = middle
            rules += [after, changed]
    except (OSError, OverflowError, ValueError):
        return None
    return hashlib.sha256(repr(rules).encode()).hexdigest()


@functools.lru_cache(maxsize=1)
def _allowed_classes() -> dict[tuple[str, str], type]:
    """Everything a cached ``TaskInfo`` is made of, besides pickle's own types."""
    from gptodo.frontmatter_compat import Post
    from gptodo.utils import SubtaskCount, TaskInfo

    classes: tuple[type, ...] = (
        TaskInfo,
        SubtaskCount,
        Post,
        type(Path()),
        date,
        datetime,
        time_of_day,
        timedelta,
        timezone,
    )
    return {(cls.__module__, cls.__qualname__): cls for cls in classes}


class _TaskUnpickler(pickle.Unpickler):
    """Build cached tasks and nothing else.

    A plain ``pickle.loads`` imports and calls whatever the file names, so a
    planted cache file could run code. This one cannot name any other callable.
    """

    def find_class(self, module: str, name: str) -> Any:
        try:
            return _allowed_classes()[module, name]
        except KeyError:
            raise pickle.UnpicklingError(f"not part of a task: {module}.{name}") from None


def read_cache(cache_path: Path, zone: str | None) -> CacheMap:
    """Return entries, or ``{}`` when missing, stale, or not ours.

    ``zone`` is the caller's ``tz_identity()``. The pickled bytes come from the
    fd that was ownership-checked, never from a fresh path lookup: ``stat`` then
    ``read_bytes`` is a TOCTOU window in which another user can swap in their
    own file.
    """
    # The unpickler cannot run code, but forged tasks would still be believed:
    # only read a cache whose ownership can be checked. Processes of the same
    # user are trusted; the fingerprint is a compatibility check, not a signature.
    if zone is None or not hasattr(os, "getuid"):
        return {}
    try:
        with open(cache_path, "rb") as handle:
            stats = os.fstat(handle.fileno())
            if stats.st_uid != os.getuid() or stats.st_mode & 0o022:
                return {}
            payload = _TaskUnpickler(io.BytesIO(handle.read())).load()
            if (
                isinstance(payload, dict)
                and payload.get("version") == CACHE_VERSION
                and payload.get("fingerprint") == parser_fingerprint()
                and payload.get("tz") == zone
                and isinstance(payload.get("entries"), dict)
            ):
                _mark_used(handle.fileno(), stats.st_mtime)
                return cast(CacheMap, payload["entries"])
    except Exception:
        return {}
    return {}


def _mark_used(fd: int, mtime: float) -> None:
    """Keep a cache that is only ever read from looking old to ``prune_cache``.

    Takes the open file: the path may name another one by now.
    """
    if time.time() - mtime > MAX_TMP_AGE and os.utime in os.supports_fd:
        try:
            os.utime(fd)
        except OSError:
            pass


def content_identity(content: bytes, stats: os.stat_result) -> CacheIdentity:
    return hashlib.sha256(content).digest(), stats.st_mtime_ns, stats.st_ctime_ns


def fresh_hit(
    cached: object,
    identity: CacheIdentity,
    *,
    include_subtasks: bool,
) -> tuple[CacheEntry, TaskInfo, bool, list[str]] | None:
    """Return the stored entry when its content and fallback dates match.

    A request for subtask counts misses when the entry was stored without them.
    A malformed entry misses too, so ``load_tasks`` reparses instead of dropping
    the file.
    """
    from gptodo.utils import TaskInfo

    try:
        if not isinstance(cached, tuple) or len(cached) != _ENTRY_LEN:
            return None
        c_identity, c_task, c_has_subtasks, c_multi_dep = cached
        if c_identity != identity:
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
    identity: CacheIdentity,
    task: TaskInfo,
    include_subtasks: bool,
    multi_dep: list[str],
) -> CacheEntry:
    return identity, task, include_subtasks, multi_dep


def write_cache(cache_path: Path, entries: CacheMap, zone: str | None) -> None:
    """Best-effort; persist only with the zone captured before parsing began."""
    tmp_name: str | None = None
    try:
        if zone is None or zone != tz_identity():
            return
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": CACHE_VERSION,
            "fingerprint": parser_fingerprint(),
            "tz": zone,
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
        is_new = not cache_path.exists()
        os.replace(tmp_name, cache_path)
        tmp_name = None
        if is_new:
            prune_cache(cache_path)
    except Exception:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def prune_cache(keep: Path) -> None:
    """Drop old cache files when a directory gets its first one.

    Keeps ``keep`` and the most recently used other files of the last
    ``MAX_CACHE_AGE`` seconds, ``MAX_CACHE_FILES`` files in all. Removing a file another
    process still wants costs that process one parse, so no lock is needed.
    """
    now = time.time()
    caches: list[tuple[float, Path]] = []
    for pattern in ("load-tasks-*.pkl", ".load-tasks-*.tmp"):
        for path in keep.parent.glob(pattern):
            try:
                mtime = path.stat().st_mtime
                if path == keep:
                    continue
                if path.suffix == ".pkl":
                    caches.append((mtime, path))
                elif now - mtime > MAX_TMP_AGE:  # left by a killed writer
                    path.unlink()
            except OSError:
                continue
    caches.sort(reverse=True)
    for position, (mtime, path) in enumerate(caches, start=1):
        if position >= MAX_CACHE_FILES or now - mtime > MAX_CACHE_AGE:
            try:
                path.unlink()
            except OSError:
                continue
