"""Follow every live trajectory on this host and turn new lines into events.

Discovery is by location, not by process: each :class:`Source` names a harness,
a root directory and glob patterns. Files that already exist at startup are
followed from their current end, so only new activity is reported (pass
``from_start`` to replay recent files). Files that appear later are read from
the beginning and announce themselves with a ``session_start`` event.

Hosts accumulate tens of thousands of old trajectories, so discovery is
tiered. A quick scan (every ``rescan_interval``) lists only the roots and
"warm" directories: those modified within ``warm_horizon`` or newly appeared.
A quick scan re-lists a directory only if its
mtime changed (new entries). A full sweep (every ``full_scan_interval``) walks everything, re-checks idle
files so a resumed session is picked up, and recomputes which directories are
warm. Only files active within ``active_window`` are kept open for polling;
idle ones are kept as a compact (offset, inode) record. An idle file with a tool
call still open also keeps its extractor, for up to ``warm_horizon``, so the
result of a long silent call is still paired with it. Every retired file keeps
its session id and working directory, so a session that resumes after going
idle (Codex writes its id only at the top of the rollout) keeps its identity. A
rollout first followed from the middle has its identity read from the part skipped.

Files that appear after startup are read from the start. The follower drops
events older than the discovery window to avoid replaying moved or copied
history. That window is normally ``discovery_slack``, but a file first seen
by a full sweep gets at least ``full_scan_interval`` so cold-directory
pruning does not drop the start of a live session.

The follower polls with ``stat`` only, so it needs no inotify and works the same
on Linux and macOS. It copes with the ways harnesses write their logs:

- partial trailing lines wait in a buffer until the newline arrives;
- a file replaced or truncated in place (gptme rewrites ``conversation.jsonl``
  through a temporary file after compaction) is re-read from the start, and
  events not newer than the last one already reported are skipped.
"""

from __future__ import annotations

import fnmatch as _fnmatch
import json
import os
import re
import stat as _stat
import time
from collections.abc import Callable, Iterator, MutableMapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .event import AgentEvent
from .extractors import EXTRACTORS, Extractor
from .gitwatch import GitWatcher, _git

HARNESSES = tuple(EXTRACTORS)

#: How long a reported commit stays deduplicated. A tool result can lag its
#: reflog entry by a slow push or a pre-push hook running a full suite, well
#: past two minutes; entries are tiny, so keep them long enough to cover that.
GIT_EMITTED_RETENTION = 1800.0

_GLOB_META = frozenset("*?[")


def _compile_part_matcher(pattern: str) -> Callable[[str], bool] | None:
    """Return a fast predicate for a single path segment, or None for ``*``."""
    if pattern == "*":
        return None
    if not any(ch in _GLOB_META for ch in pattern):
        return pattern.__eq__
    if pattern.startswith("*") and not any(ch in _GLOB_META for ch in pattern[1:]):
        suffix = pattern[1:]

        def _match_suffix(name: str) -> bool:
            return name.endswith(suffix)

        return _match_suffix
    rx = re.compile(_fnmatch.translate(pattern))

    def _match_regex(name: str) -> bool:
        return rx.match(name) is not None

    return _match_regex


def _is_literal(pattern: str) -> bool:
    return not any(ch in _GLOB_META for ch in pattern)


@dataclass
class _TrieNode:
    """Merged pattern trie node so sibling patterns share one scandir per dir."""

    key: tuple[str, ...]
    file_literals: list[str]
    file_matchers: list[Callable[[str], bool] | None]
    dir_literals: dict[str, _TrieNode]
    dir_wildcards: list[tuple[Callable[[str], bool] | None, _TrieNode]]

    @property
    def needs_scandir(self) -> bool:
        return bool(self.file_matchers or self.dir_wildcards)

    @property
    def has_subdirs(self) -> bool:
        return bool(self.dir_literals or self.dir_wildcards)


def _build_pattern_trie(patterns: tuple[str, ...]) -> _TrieNode:
    """Compile a source's glob patterns into a merged prefix trie."""

    def _build(seqs: list[tuple[str, ...]]) -> _TrieNode:
        file_lits: list[str] = []
        file_matchers: list[Callable[[str], bool] | None] = []
        dir_groups: dict[str, list[tuple[str, ...]]] = {}
        for seq in seqs:
            if len(seq) == 1:
                seg = seq[0]
                if _is_literal(seg):
                    if seg not in file_lits:
                        file_lits.append(seg)
                else:
                    file_matchers.append(_compile_part_matcher(seg))
            else:
                dir_groups.setdefault(seq[0], []).append(seq[1:])
        dir_lits: dict[str, _TrieNode] = {}
        dir_wilds: list[tuple[Callable[[str], bool] | None, _TrieNode]] = []
        for seg, sub_seqs in dir_groups.items():
            child = _build(sub_seqs)
            if _is_literal(seg):
                dir_lits[seg] = child
            else:
                dir_wilds.append((_compile_part_matcher(seg), child))
        key = tuple(sorted("/".join(s) for s in seqs))
        return _TrieNode(
            key=key,
            file_literals=file_lits,
            file_matchers=file_matchers,
            dir_literals=dir_lits,
            dir_wildcards=dir_wilds,
        )

    return _build([Path(p).parts for p in patterns])


def _same_commit_prefix(a: str, b: str) -> bool:
    """Whether two hex commit ids agree on their whole common prefix.

    Used only when at least one side could not be resolved by git (ambiguous
    abbreviation or a transient failure). A commit hash is at least 7 hex
    digits, so agreement across the shorter of the two is sound evidence that
    both name the same commit.
    """
    a, b = a.lower(), b.lower()
    n = min(len(a), len(b))
    return n >= 7 and a[:n] == b[:n]


def _join_norm(dir_str: str, name: str) -> str:
    """Join ``dir_str`` and ``name`` using the same normalized spelling as ``Path``."""
    if dir_str == ".":
        return name
    if dir_str == "/":
        return f"/{name}"
    return f"{dir_str}/{name}"


def _path_str(key: Path | str) -> str:
    """Match ``Path``'s spelling (strips ``./`` and trailing ``/``) without collapsing ``..``."""
    return os.fspath(key) if isinstance(key, Path) else os.fspath(Path(key))


class _PathKeyDict(MutableMapping[Path, tuple[int, int]]):
    """Compact path-keyed dict storing ``Path``-normalized ``str`` keys internally to avoid
    retaining tens of thousands of ``Path`` objects for cold trajectories."""

    __slots__ = ("_data",)

    def __init__(self) -> None:
        self._data: dict[str, tuple[int, int]] = {}

    def __getitem__(self, key: Path | str) -> tuple[int, int]:
        return self._data[_path_str(key)]

    def __setitem__(self, key: Path | str, value: tuple[int, int]) -> None:
        self._data[_path_str(key)] = value

    def __delitem__(self, key: Path | str) -> None:
        del self._data[_path_str(key)]

    def __contains__(self, key: object) -> bool:
        if isinstance(key, Path):
            return os.fspath(key) in self._data
        if isinstance(key, (str, os.PathLike)):
            return os.fspath(Path(key)) in self._data
        return False

    def __iter__(self) -> Iterator[Path]:
        for k in self._data:
            yield Path(k)

    def __len__(self) -> int:
        return len(self._data)

    def get_str(self, key: str) -> tuple[int, int] | None:
        return self._data.get(key)

    def set_str(self, key: str, value: tuple[int, int]) -> None:
        self._data[key] = value

    def pop_str(self, key: str) -> tuple[int, int] | None:
        return self._data.pop(key, None)

    def has_str(self, key: str) -> bool:
        return key in self._data

    def prune_unseen(self, seen: set[str]) -> None:
        if len(seen) < len(self._data):
            self._data = {k: v for k, v in self._data.items() if k in seen}
        else:
            for k in [k for k in self._data if k not in seen]:
                del self._data[k]


@dataclass(frozen=True)
class Source:
    harness: str
    root: Path
    patterns: tuple[str, ...]


def _expand_path(value: str | Path) -> Path:
    path = Path(value)
    try:
        return path.expanduser()
    except RuntimeError:
        return path


def claude_code_source(root: Path | None = None) -> Source:
    base = _expand_path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return Source("claude-code", root or base / "projects", ("*/*.jsonl", "*/*/subagents/*.jsonl"))


def gptme_source(root: Path | None = None) -> Source:
    base = os.environ.get("GPTME_LOGS_HOME") or Path.home() / ".local/share/gptme/logs"
    # Agent workspaces may nest per-session log homes one level deeper.
    return Source(
        "gptme",
        root or _expand_path(base),
        ("*/conversation.jsonl", "*/*/conversation.jsonl"),
    )


def codex_source(root: Path | None = None) -> Source:
    base = _expand_path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return Source("codex", root or base / "sessions", ("*/*/*/*.jsonl",))


SOURCE_FACTORIES: dict[str, Callable[[Path | None], Source]] = {
    "claude-code": claude_code_source,
    "gptme": gptme_source,
    "codex": codex_source,
}


def default_sources() -> list[Source]:
    return [factory(None) for factory in SOURCE_FACTORIES.values()]


def session_name(harness: str, path: Path) -> str:
    """Fallback session id from the path (extractors refine it from content)."""
    return path.parent.name if harness == "gptme" else path.stem


def gptme_workspace(logdir: Path) -> str | None:
    """A gptme conversation's workspace: the ``workspace`` link, else config.toml."""
    link = logdir / "workspace"
    if link.is_symlink() or link.is_dir():
        return os.path.realpath(link)
    try:
        for line in (logdir / "config.toml").read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == "workspace":
                return os.path.expanduser(value.strip().strip("\"'"))
    except OSError:
        pass
    return None


@dataclass
class _File:
    harness: str
    path: Path
    offset: int
    inode: int
    mtime: float
    announce: bool = False  # emit session_start before the first kept event
    not_before: str = ""  # drop events older than this (files found after startup)
    buf: bytes = b""
    last_ts: str = ""
    skip_until: str = ""
    extractor: Extractor | None = None


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds")


class Follower:
    def __init__(
        self,
        sources: list[Source],
        agent: str = "",
        *,
        active_window: float = 600.0,
        rescan_interval: float = 5.0,
        full_scan_interval: float = 300.0,
        warm_horizon: float = 86400.0,
        discovery_slack: float = 120.0,
        from_start: bool = False,
        git: GitWatcher | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.sources = sources
        self.git = git
        self._session_harness: dict[str, str] = {}
        # Tool results can arrive a poll after the corresponding reflog entry.
        self._git_shell: list[tuple[float, Path, AgentEvent]] = []
        self._git_pending: list[tuple[float, Path, AgentEvent]] = []
        # Reflog pushes released without a shell push, while they can still be a rival.
        self._git_unpaired: list[tuple[float, Path, AgentEvent]] = []
        # Resolved commit hashes are immutable; memoized for one _with_git call so
        # the pairwise tip comparison forks `git rev-parse` once per sha, not per pair.
        self._sha_memo: dict[tuple[Path, str], str] = {}
        # Recently reported commits (time, common dir, full sha), from the
        # reflog or from shell evidence alone: the other side arriving later,
        # or a second shell report of the same commit, is a duplicate.
        self._git_emitted: list[tuple[float, Path, str, str, bool, frozenset[str]]] = []
        self.agent = agent
        self.active_window = active_window
        self.rescan_interval = rescan_interval
        self.full_scan_interval = full_scan_interval
        self.warm_horizon = warm_horizon
        self.discovery_slack = discovery_slack
        self.from_start = from_start
        self.clock = clock
        self._files: dict[Path, _File] = {}  # followed (recently active)
        self._files_by_str: set[str] = set()  # fast O(1) str lookup mirror of _files
        self._cold: _PathKeyDict = _PathKeyDict()  # idle: str(path) -> (offset, inode)
        # (mtime, extractor) of idle files with open tool calls: the result of a
        # long call can arrive after the file went idle.
        self._cold_extractors: dict[Path, tuple[float, Extractor]] = {}
        # (session, cwd) of idle files: a fresh extractor would fall back to the
        # filename stem and lose the cwd until the session re-states them.
        self._cold_identity: dict[Path, tuple[str, str | None]] = {}
        # matching subdirectory names at the last listing, per (directory, remaining
        # pattern) for non-leaf directories. Two trie nodes can reach one directory
        # (a literal and a wildcard both matching it) and each filters the listing
        # differently, so keying by directory alone let the last node's names
        # overwrite the other's and re-warm unchanged subdirectories. Only non-empty
        # sets are stored so tens of thousands of leaf/project dirs don't hold empty
        # sets in memory.
        self._children: dict[tuple[str, tuple[str, ...]], set[str]] = {}
        self._warm_str: set[str] = set()  # directories quick scans descend into
        self._warm_by_parent: dict[str, set[str]] = {}  # parent str -> warm child strs
        # directory mtime at its last listing, per remaining pattern (roots + warm dirs only)
        self._listed_mtime_str: dict[tuple[str, tuple[str, ...]], float] = {}
        self._full_listed: set[str] | None = None  # dir strs listed by the running full scan
        self._root_strs: set[str] = set()  # source roots (kept in _listed_mtime_str)
        # Pre-compiled merged pattern trie per source so sibling patterns share
        # one scandir per directory and literal segments use direct stat().
        self._compiled_sources: list[tuple[str, str, _TrieNode]] = [
            (src.harness, _path_str(src.root), _build_pattern_trie(src.patterns)) for src in sources
        ]
        self._last_scan: float | None = None
        self._last_full: float | None = None

    def _add_warm(self, sub_str: str, parent_str: str) -> None:
        if sub_str not in self._warm_str:
            self._warm_str.add(sub_str)
            self._warm_by_parent.setdefault(parent_str, set()).add(sub_str)

    def _discard_warm(self, sub_str: str, parent_str: str) -> None:
        if sub_str in self._warm_str:
            self._warm_str.discard(sub_str)
            siblings = self._warm_by_parent.get(parent_str)
            if siblings is not None:
                siblings.discard(sub_str)
                if not siblings:
                    del self._warm_by_parent[parent_str]

    def _set_listed_mtime(
        self,
        dir_str: str,
        node_key: tuple[str, ...],
        mtime: float,
        *,
        is_root: bool,
    ) -> None:
        # Quick scans only ever visit source roots and warm directories, so
        # retaining mtime entries for tens of thousands of cold dirs wastes RAM.
        if is_root or dir_str in self._warm_str:
            self._listed_mtime_str[(dir_str, node_key)] = mtime

    # -- discovery ---------------------------------------------------------

    def _walk(
        self,
        dir_str: str,
        node: _TrieNode,
        full: bool,
        now: float,
        *,
        is_root: bool = False,
        known_mtime: float | None = None,
    ) -> Iterator[tuple[str, os.stat_result | None, os.DirEntry[str] | None]]:
        """Yield ``(path_str, stat_result_or_none, DirEntry_or_none)`` matching ``node``."""
        if known_mtime is not None:
            mtime = known_mtime
        else:
            try:
                mtime = os.stat(dir_str).st_mtime  # before listing: a racing add re-lists next time
            except OSError:
                return

        key_str = (dir_str, node.key)
        if not full and self.rescan_interval > 0 and self._listed_mtime_str.get(key_str) == mtime:
            if node.has_subdirs:
                warm_children = self._warm_by_parent.get(dir_str)
                if warm_children:
                    for sub_str in list(warm_children):
                        name = os.path.basename(sub_str)
                        lit_child = node.dir_literals.get(name)
                        if lit_child is not None:
                            yield from self._walk(sub_str, lit_child, full, now)
                        for matcher, wild_child in node.dir_wildcards:
                            if matcher is None or matcher(name):
                                yield from self._walk(sub_str, wild_child, full, now)
            return

        # Fast path: literal-only node (e.g. `subagents` or `conversation.jsonl`).
        # Probe exact child paths via stat() without opening/scanning the directory.
        if not node.needs_scandir:
            self._set_listed_mtime(dir_str, node.key, mtime, is_root=is_root)
            if self._full_listed is not None:
                self._full_listed.add(dir_str)
            for fname in node.file_literals:
                fpath = _join_norm(dir_str, fname)
                try:
                    st = os.stat(fpath)
                except OSError:
                    continue
                if _stat.S_ISREG(st.st_mode):
                    yield fpath, st, None
            if node.dir_literals:
                found_sub_names: set[str] = set()
                children_key = (
                    (dir_str, node.key) if (is_root or dir_str in self._warm_str) else None
                )
                known = self._children.get(children_key) if children_key is not None else None
                warm_cutoff = now - self.warm_horizon
                for dname, child_node in node.dir_literals.items():
                    sub_str = _join_norm(dir_str, dname)
                    try:
                        st = os.stat(sub_str)
                    except OSError:
                        continue
                    if not _stat.S_ISDIR(st.st_mode):
                        continue
                    found_sub_names.add(dname)
                    if full:
                        if st.st_mtime >= warm_cutoff:
                            self._add_warm(sub_str, dir_str)
                        else:
                            self._discard_warm(sub_str, dir_str)
                    elif known is None or dname not in known:
                        self._add_warm(sub_str, dir_str)
                    if full or sub_str in self._warm_str:
                        yield from self._walk(
                            sub_str, child_node, full, now, known_mtime=st.st_mtime
                        )
                if children_key is not None:
                    if found_sub_names:
                        self._children[children_key] = found_sub_names
                    else:
                        self._children.pop(children_key, None)
            return

        try:
            with os.scandir(dir_str) as it:
                entries = list(it)
        except OSError:
            return

        self._set_listed_mtime(dir_str, node.key, mtime, is_root=is_root)
        if self._full_listed is not None:
            self._full_listed.add(dir_str)

        file_lit_set = set(node.file_literals) if node.file_literals else None
        matched_subdirs: list[tuple[os.DirEntry[str], list[_TrieNode]]] = []

        for e in entries:
            name = e.name
            # is_dir() and is_file() follow symlinks, and raise on a loop or an
            # unreadable target: skip that entry, not the whole listing.
            try:
                is_dir = node.has_subdirs and e.is_dir()
            except OSError:
                continue
            if is_dir:
                targets: list[_TrieNode] = []
                lit_child = node.dir_literals.get(name)
                if lit_child is not None:
                    targets.append(lit_child)
                for matcher, wild_child in node.dir_wildcards:
                    if matcher is None or matcher(name):
                        targets.append(wild_child)
                if targets:
                    matched_subdirs.append((e, targets))
                continue
            if (file_lit_set is not None and name in file_lit_set) or any(
                m is None or m(name) for m in node.file_matchers
            ):
                try:
                    is_file = e.is_file()
                except OSError:
                    continue
                if is_file:
                    yield _join_norm(dir_str, name), None, e

        if not node.has_subdirs:
            return

        children_key = (dir_str, node.key) if (is_root or dir_str in self._warm_str) else None
        known = self._children.get(children_key) if children_key is not None else None
        if children_key is not None:
            if matched_subdirs:
                self._children[children_key] = {e.name for e, _ in matched_subdirs}
            else:
                self._children.pop(children_key, None)

        # Drop entries list before recursing so memory stays O(depth), not O(tree).
        del entries
        warm_cutoff = now - self.warm_horizon
        for e, targets in matched_subdirs:
            sub_str = _join_norm(dir_str, e.name)
            sub_mtime: float | None = None
            if full:
                try:
                    sub_mtime = e.stat().st_mtime
                except OSError:
                    continue
                if sub_mtime >= warm_cutoff:
                    self._add_warm(sub_str, dir_str)
                else:
                    self._discard_warm(sub_str, dir_str)
            elif known is None or e.name not in known:
                self._add_warm(sub_str, dir_str)  # appeared since the last listing
            if full or sub_str in self._warm_str:
                for child_node in targets:
                    yield from self._walk(sub_str, child_node, full, now, known_mtime=sub_mtime)

    def _scan(self, full: bool) -> None:
        now = self.clock()
        first = self._last_full is None
        self._last_scan = now
        if full:
            self._last_full = now
        seen: set[str] | None = set() if full else None
        self._full_listed = set() if full else None
        try:
            self._root_strs.clear()
            for harness, root_str, root_node in self._compiled_sources:
                if not os.path.isdir(root_str):
                    continue
                self._root_strs.add(root_str)
                for path_str, st, entry in self._walk(root_str, root_node, full, now, is_root=True):
                    if seen is not None:
                        seen.add(path_str)
                    self._consider(harness, path_str, st, entry, full, first, now)
            listed = self._full_listed
        finally:
            self._full_listed = None
        if listed is not None:
            # A full scan lists every directory it can reach; forget deleted or
            # cold directories from _listed_mtime_str/_children/_warm_str instead of
            # keeping them forever.
            keep_dirs = listed & (self._warm_str | self._root_strs)
            self._listed_mtime_str = {
                k: m for k, m in self._listed_mtime_str.items() if k[0] in keep_dirs
            }
            self._children = {k: c for k, c in self._children.items() if k[0] in keep_dirs}
            gone_warm = self._warm_str - listed
            if gone_warm:
                for sub_str in gone_warm:
                    parent_str = os.path.dirname(sub_str) or "."
                    self._discard_warm(sub_str, parent_str)
            assert seen is not None
            self._cold.prune_unseen(seen)
            # A session killed mid-call never gets its result; don't keep it forever.
            self._cold_extractors = {
                p: (mtime, ex)
                for p, (mtime, ex) in self._cold_extractors.items()
                if p in self._cold and now - mtime <= self.warm_horizon
            }
            self._cold_identity = {p: v for p, v in self._cold_identity.items() if p in self._cold}

    def _consider(
        self,
        harness: str,
        path_str: str,
        st: os.stat_result | None,
        entry: os.DirEntry[str] | None,
        full: bool,
        first: bool,
        now: float,
    ) -> None:
        if path_str in self._files_by_str:
            return
        cold_rec = self._cold.get_str(path_str)
        if cold_rec is not None and not full:
            return  # followed files are polled; idle ones are re-checked on full sweeps
        if st is None:
            try:
                st = entry.stat() if entry is not None else os.stat(path_str)
            except OSError:
                return
        if cold_rec is not None:
            offset, inode = cold_rec
            if st.st_ino == inode and st.st_size == offset:
                return
            self._cold.pop_str(path_str)
            path = Path(path_str)
            _, extractor = self._cold_extractors.pop(path, (0.0, None))
            identity = self._cold_identity.pop(path, None)
            appended = st.st_ino == inode and st.st_size > offset
            if appended and extractor is None and identity is not None:
                extractor = self._new_extractor(harness, path)
                extractor.session, extractor.cwd = identity
                if harness == "gptme":
                    extractor.cwd = gptme_workspace(path.parent) or extractor.cwd
            self._files[path] = _File(
                harness,
                path,
                offset=offset if appended else 0,
                inode=st.st_ino,
                mtime=st.st_mtime,
                not_before="" if appended else _iso(now - self.discovery_slack),
                extractor=extractor if appended else None,  # a rewrite is re-read whole
            )
            self._files_by_str.add(path_str)
            return
        if first:
            if now - st.st_mtime > self.active_window:
                self._cold.set_str(path_str, (st.st_size, st.st_ino))
                return
            path = Path(path_str)
            if self.from_start:
                self._files[path] = _File(harness, path, 0, st.st_ino, st.st_mtime)
                self._files_by_str.add(path_str)
                return
            # Tailed from the end: nothing is reported yet, so a rewrite before
            # the first new event would replay everything. The bytes skipped
            # here existed by the file's mtime, so treat that as the last event
            # already reported.
            self._files[path] = _File(
                harness,
                path,
                st.st_size,
                st.st_ino,
                st.st_mtime,
                last_ts=_iso(st.st_mtime),
            )
            self._files_by_str.add(path_str)
            return
        # Appeared after startup: a new session, or history moved into place.
        # Quick scans prune cold dirs, so a first sighting on a full sweep
        # may be a whole interval late. Keep the lookback bounded, even if a
        # suspended or stalled follower missed multiple sweeps.
        lookback = (
            max(self.discovery_slack, self.full_scan_interval) if full else self.discovery_slack
        )
        path = Path(path_str)
        self._files[path] = _File(
            harness,
            path,
            offset=0,
            inode=st.st_ino,
            mtime=st.st_mtime,
            announce="subagents" not in path.parts,  # subagents belong to their parent
            not_before=_iso(now - lookback),
        )
        self._files_by_str.add(path_str)

    # -- reading -----------------------------------------------------------

    def _new_extractor(self, harness: str, path: Path) -> Extractor:
        return EXTRACTORS[harness](
            session_name(harness, path),
            agent=self.agent,
            subagent="subagents" in path.parts,
        )

    def _extractor(self, f: _File) -> Extractor:
        if f.extractor is None:
            ex = self._new_extractor(f.harness, f.path)
            if f.harness == "gptme":
                ex.cwd = gptme_workspace(f.path.parent)
            elif f.harness == "codex" and f.offset:
                self._seed_codex_identity(ex, f.path, f.offset)
            f.extractor = ex  # only once seeded, so a failed read is retried
        return f.extractor

    @staticmethod
    def _seed_codex_identity(ex: Extractor, path: Path, end: int) -> None:
        """Feed the identity records before ``end``: Codex does not restate them.

        Raises OSError if the file cannot be read.
        """
        with open(path, "rb") as fh:
            while fh.tell() < end and (line := fh.readline()):
                # Cheap filter: most bytes are tool output, not worth parsing.
                if b'"session_meta"' not in line and b'"turn_context"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("type") in ("session_meta", "turn_context"):
                    ex.feed(rec)

    def _read(self, f: _File) -> list[AgentEvent]:
        try:
            st = f.path.stat()
        except OSError:
            del self._files[f.path]
            self._files_by_str.discard(os.fspath(f.path))
            return []
        f.mtime = st.st_mtime
        if st.st_ino != f.inode or st.st_size < f.offset:
            # Replaced or truncated: re-read, but only report what is newer.
            f.inode, f.offset, f.buf, f.skip_until = st.st_ino, 0, b"", f.last_ts
        if st.st_size == f.offset:
            return []
        try:
            ex = self._extractor(f)  # before the offset moves: it may read what was skipped
            with open(f.path, "rb") as fh:
                fh.seek(f.offset)
                chunk = fh.read(st.st_size - f.offset)
        except OSError:
            return []
        f.offset += len(chunk)
        lines = (f.buf + chunk).split(b"\n")
        f.buf = lines.pop()

        events: list[AgentEvent] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                events += ex.feed(rec)

        if f.skip_until:
            events = [e for e in events if e.ts > f.skip_until]
        if f.not_before:
            events = [e for e in events if e.ts >= f.not_before]
        if events:
            f.skip_until = ""
            f.last_ts = max(f.last_ts, *(e.ts for e in events))
            if f.announce:
                f.announce = False
                start = AgentEvent(
                    kind="session_start",
                    ts=events[0].ts,
                    harness=f.harness,
                    session=ex.session,
                    agent=self.agent,
                )
                events.insert(0, start)
        return events

    def poll(self, final: bool = False) -> list[AgentEvent]:
        """One pass: scan if due, read new lines from followed files, retire idle ones.

        Commit and push evidence normally waits a few seconds for its counterpart
        (reflog or shell output) to arrive in a later pass. ``final`` says there
        is no later pass, as with ``tail --once``: pair what is here and release
        the rest instead of holding it back.
        """
        now = self.clock()
        full_scanned = False
        if self._last_full is None or now - self._last_full >= self.full_scan_interval:
            self._scan(full=True)
            full_scanned = True
        elif self._last_scan is None or now - self._last_scan >= self.rescan_interval:
            self._scan(full=False)
        events: list[AgentEvent] = []
        for f in list(self._files.values()):
            events += self._read(f)
            if f.path in self._files and now - f.mtime > self.active_window:
                del self._files[f.path]
                path_str = os.fspath(f.path)
                self._files_by_str.discard(path_str)
                self._cold.set_str(path_str, (f.offset - len(f.buf), f.inode))
                if f.extractor is not None:
                    self._cold_identity[f.path] = (f.extractor.session, f.extractor.cwd)
                    if f.extractor.has_open_calls:
                        self._cold_extractors[f.path] = (f.mtime, f.extractor)
        for e in events:
            self._session_harness[e.session] = e.harness
        if self.git is not None:
            events = self._with_git(events, rediscover=full_scanned, final=final)
        return events

    def _with_git(
        self, events: list[AgentEvent], rediscover: bool, final: bool = False
    ) -> list[AgentEvent]:
        """Use git's reflogs as the source of truth for commits and pushes."""
        assert self.git is not None
        hold = 0.0 if final else 5.0
        self._sha_memo.clear()
        for e in events:
            for key in ("dir", "cwd"):
                if isinstance(e.detail.get(key), str):
                    self.git.watch(e.detail[key])
        now = self.clock()
        self._git_shell = [item for item in self._git_shell if now - item[0] <= 120]
        self._git_unpaired = [item for item in self._git_unpaired if now - item[0] <= 120]
        self._git_emitted = [
            item for item in self._git_emitted if now - item[0] <= GIT_EMITTED_RETENTION
        ]
        kept = []
        for e in events:
            directory = str(e.detail.get("dir") or e.detail.get("cwd") or "")
            common = self.git.common_dir(directory) if e.kind in ("commit", "push") else None
            if common is not None and self._emitted(common, e):
                continue  # this commit was already reported
            if common is not None and self.git.watches(directory):
                self._git_shell.append((now, common, e))
            else:
                kept.append(e)
        for e in self.git.poll(rediscover=rediscover):
            self._git_pending.append((now, Path(e.detail["dir"]), e))
        pending = []
        # Count from the original batch, not the shrinking list as matches are
        # consumed: proximity alone must be unique in both directions.
        batch = list(self._git_pending)
        queue = list(batch)
        for turn, (seen, common, e) in enumerate(queue):
            if self._emitted(common, e):
                continue  # already reported from shell evidence alone
            matches = []
            for item in self._git_shell:
                when, repo, shell = item
                if repo != common or shell.kind != e.kind:
                    continue
                if e.kind == "push" and not self._push_may_pair(e, shell):
                    continue
                sha = str(shell.detail.get("sha") or "")
                # A resolved hash is stronger evidence than proximity, for commits
                # and for pushes that printed their `old..new` range.
                if sha and (
                    e.kind == "commit"
                    or (e.kind == "push" and self._same_push_destination(e, shell))
                ):
                    if not self._same_tip(common, e, shell):
                        continue
                else:
                    # Without a single shared ref, proximity decides; a printed
                    # pushed tip still vetoes a reflog push of another commit.
                    if e.kind == "push" and sha and not self._same_tip(common, e, shell):
                        continue
                    if e.session and shell.session != e.session:
                        continue
                    if abs(when - seen) > 5:
                        continue
                    possible = [
                        other
                        for stamp, repo, other in batch
                        if repo == common
                        and other.kind == shell.kind
                        and (
                            other.kind != "push"
                            or (
                                self._push_may_pair(other, shell)
                                and (not sha or self._same_tip(common, other, shell))
                            )
                        )
                        and abs(when - stamp) <= 5
                        and (not other.session or other.session == shell.session)
                    ]
                    if len(possible) != 1:
                        continue
                matches.append(item)
            if not matches and e.kind == "push" and e.session and now - seen >= hold:
                # Its own session's result had its chance; e would be released now.
                # Take these last, so that every push has met its own session first.
                if turn < len(batch):
                    queue.append((seen, common, e))
                    continue
                matches = self._push_by_other_session(seen, common, e)
            if len(matches) == 1:
                item = matches[0]
                shell = item[2]
                # A push belongs to whoever ran it. The reflog only knows the
                # tip's trailer, which names the author (they differ after a rebase).
                if not e.session or e.kind == "push":
                    e.session, e.harness = shell.session, shell.harness
                    e.tool, e.subagent = shell.tool, shell.subagent
                self._git_shell.remove(item)
                # Settled, so no longer a rival for the remaining shell pushes.
                self._git_pending = [p for p in self._git_pending if p[2] is not e]
            elif now - seen < hold:
                pending.append((seen, common, e))
                continue
            e.harness = self._session_harness.get(e.session, e.harness)
            # A paired push has already consumed both sources. Only unmatched
            # pushes need a receipt for a late counterpart.
            if e.kind != "push" or len(matches) != 1:
                self._mark_emitted(now, common, e)
                self._git_unpaired.append((seen, common, e))
            kept.append(e)
        self._git_pending = pending
        # If no reflog exists (e.g. core.logAllRefUpdates=false), retain the
        # shell evidence rather than silently losing the event altogether.
        waiting = []
        for seen, common, e in self._git_shell:
            if self._emitted(common, e):
                continue  # a duplicate shell report, or the reflog already won
            # A reflog push still waiting for its own session may need this one.
            wanted = any(self._pushes_may_meet(item, (seen, common, e)) for item in pending)
            if now - seen >= hold and not wanted:
                self._mark_emitted(now, common, e)
                kept.append(e)
            else:
                waiting.append((seen, common, e))
        self._git_shell = waiting
        return kept

    def _push_by_other_session(
        self, seen: float, common: Path, e: AgentEvent
    ) -> list[tuple[float, Path, AgentEvent]]:
        """The shell push behind a reflog push whose tip another session authored.

        Without the session to tell pushes apart, repo and time must single out
        one push on each side; otherwise nothing is paired.
        """
        shells = [
            item for item in self._git_shell if self._pushes_may_meet((seen, common, e), item)
        ]
        if len(shells) != 1:
            return []
        rivals = [
            item
            for item in (*self._git_pending, *self._git_unpaired)
            if item[2] is not e and self._pushes_may_meet(item, shells[0])
        ]
        return [] if rivals else shells

    def _pushes_may_meet(
        self,
        reflog: tuple[float, Path, AgentEvent],
        shell: tuple[float, Path, AgentEvent],
    ) -> bool:
        """Whether both can be one push, judged by repo, time, ref and tip alone."""
        seen, common, e = reflog
        when, repo, other = shell
        return (
            repo == common
            and e.kind == other.kind == "push"
            and abs(when - seen) <= 5
            and self._push_may_pair(e, other)
            and (not other.detail.get("sha") or self._same_tip(common, e, other))
        )

    def _same_tip(self, common: Path, e: AgentEvent, shell: AgentEvent) -> bool:
        """Whether a reflog event and a shell event name the same commit."""
        git_sha = self._commit_sha(common, e)
        shell_sha = self._commit_sha(common, shell)
        if git_sha is not None and shell_sha is not None:
            return git_sha == shell_sha
        # Either hash may be unresolvable (ambiguous prefix, transient git
        # failure). The reflog sha is authoritative: agreement on the common hex
        # prefix is still sound evidence of the same commit.
        return _same_commit_prefix(
            git_sha or str(e.detail.get("sha") or ""),
            shell_sha or str(shell.detail.get("sha") or ""),
        )

    def _commit_sha(self, common: Path, e: AgentEvent) -> str | None:
        """Resolve only unambiguous commit hashes, never arbitrary revision syntax.

        A push's ``sha`` is the pushed tip, so the same resolution applies.
        """
        sha = str(e.detail.get("sha") or "") if e.kind in ("commit", "push") else ""
        if not 7 <= len(sha) <= 64 or any(c not in "0123456789abcdefABCDEF" for c in sha):
            return None
        key = (common, sha)
        resolved = self._sha_memo.get(key)
        if resolved is None:
            resolved = _git(
                ["--git-dir", str(common), "rev-parse", "--verify", "-q", f"{sha}^{{commit}}"]
            )
            if resolved is not None:
                self._sha_memo[key] = resolved
        return resolved

    def _mark_emitted(self, now: float, common: Path, e: AgentEvent) -> None:
        resolved = self._commit_sha(common, e)
        if resolved is not None:
            self._git_emitted.append(
                (
                    now,
                    common,
                    e.kind,
                    resolved,
                    e.detail.get("source") == "git",
                    self._push_refs(e),
                )
            )

    @staticmethod
    def _push_refs(e: AgentEvent) -> frozenset[str]:
        """The refs a push may have updated: its ref, else its candidates."""
        ref = e.detail.get("ref")
        if ref:
            return frozenset([str(ref)])
        refs = e.detail.get("refs")
        return frozenset(refs.split()) if isinstance(refs, str) else frozenset()

    @classmethod
    def _push_may_pair(cls, git_push: AgentEvent, shell: AgentEvent) -> bool:
        """Whether a reflog push can be this shell push's destination.

        A single printed ref must match. Candidate refs (a URL several remotes
        share) must overlap; only a shell push with neither pairs on proximity.
        """
        if "ref" in shell.detail:
            return cls._same_push_destination(git_push, shell)
        candidates = cls._push_refs(shell)
        return not candidates or bool(candidates & cls._push_refs(git_push))

    @staticmethod
    def _same_push_destination(a: AgentEvent, b: AgentEvent) -> bool:
        """Unknown destinations are not evidence of the same push."""
        return bool(a.detail.get("ref")) and a.detail.get("ref") == b.detail.get("ref")

    def _emitted(self, common: Path, e: AgentEvent) -> bool:
        """Match commits by identity, pushes one-to-one across sources.

        A tip alone is not a push identity: multiple refs/remotes may receive
        it. Never suppress another reflog push (or another shell push) by sha.
        Consume one unmatched opposite-source receipt for each late push.
        """
        sha = self._commit_sha(common, e)
        if sha is None:
            return False
        from_git = e.detail.get("source") == "git"
        refs = self._push_refs(e)
        for i, (_, repo, kind, done, was_git, done_refs) in enumerate(self._git_emitted):
            if repo != common or kind != e.kind or done != sha:
                continue
            if e.kind == "push":
                # One side may be a shell push to a URL several remotes share:
                # it matches a reflog push to any one of those remotes.
                if from_git == was_git or not refs & done_refs:
                    continue
                del self._git_emitted[i]
            return True
        return False

    def run(self, interval: float = 0.5) -> Iterator[AgentEvent]:
        while True:
            yield from self.poll()
            time.sleep(interval)
