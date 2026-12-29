"""Commits and pushes from git itself, attributed to sessions by trailer.

Shell output is a weak signal for "did a commit land": wrapper scripts, hooks
and ``| tail`` hide the ``[branch sha]`` line, unattended scripts commit without
any agent tool call, and a commit can be undone a second later. Git's reflogs
record every HEAD movement and every push, so this module tails them:

- ``<common>/logs/HEAD`` and ``<common>/worktrees/*/logs/HEAD``: entries whose
  message starts with ``commit`` become ``commit`` events;
- ``<common>/logs/refs/remotes/**``: ``update by push`` entries become ``push``
  events. A repo can have thousands of remote-tracking refs, so only the
  ``refs/remotes`` directories are stat'ed each poll: git updates a ref by
  renaming a lock file into place, which bumps its directory's mtime, and only
  reflogs under changed directories are read.

Each commit is attributed to a session through its ``Git-Session-Id`` trailer
(the fleet's session-lineage convention). A push is attributed through the
trailer of the commit it pushed. Events carry ``harness="git"`` and
``detail.source="git"``; the follower relabels the harness when it knows the
session.

Repositories are watched once something points at them: :meth:`GitWatcher.watch`
takes any directory inside a work tree (the follower passes every event's cwd
and every commit's directory). The first read of a reflog keeps only entries
from shortly before the repository was registered, so watching a repository
never replays its history.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .event import AgentEvent, normalize_ts
from .remote import github_remote_slug

_REFLOG_RE = re.compile(r"^([0-9a-f]{40}) ([0-9a-f]{40}) .*? (\d+) ([+-]\d{2})(\d{2})\t(.*)$")


def _git(args: list[str], timeout: float = 5) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args], check=False, capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _reflog_ts(epoch: str, tz_h: str, tz_m: str) -> str:
    sign = -1 if tz_h.startswith("-") else 1
    offset = timedelta(hours=abs(int(tz_h)), minutes=int(tz_m)) * sign
    dt = datetime.fromtimestamp(int(epoch), timezone(offset))
    return normalize_ts(dt.isoformat())


def _is_gone(path: str | Path, directory: bool = False) -> bool:
    """True if ``path`` was removed, not if it only cannot be read right now.

    ``Path.exists()`` and ``is_dir()`` cannot tell the two apart from Python 3.14
    on: they answer ``False`` for every ``OSError``. Before that they raise.
    With ``directory``, something else in its place counts as removed too.
    """
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return directory and not stat.S_ISDIR(mode)


class GitWatcher:
    def __init__(
        self,
        agent: str = "",
        *,
        slack: float = 120.0,
        tail_bytes: int = 256 * 1024,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.agent = agent
        self.slack = slack
        self.tail_bytes = tail_bytes
        self.clock = clock
        self._common: dict[str, Path] = {}  # successful directory -> common git dir
        self._repos: dict[Path, tuple[str | None, float]] = {}  # common -> (slug, since)
        self._logs: dict[Path, tuple[int, int]] = {}  # reflog -> (offset, inode)
        self._reported: dict[Path, tuple[int, set[str]]] = {}  # epoch + lines at that second
        # Guards of reflogs removed in the current sweep, for a renamed remote to adopt.
        self._pruned: dict[Path, tuple[int, set[str]]] = {}
        # File name -> logs with a guard, so a new log is compared with its namesakes only.
        self._guarded: dict[str, dict[Path, None]] = {}
        self._log_lists: dict[Path, list[Path]] = {}  # common -> HEAD/worktree reflogs
        self._worktrees_sig: dict[
            Path, tuple[tuple[str, int], ...] | None
        ] = {}  # sorted (name, inode)
        self._ref_dirs: dict[Path, dict[Path, int]] = {}  # common -> refs/remotes dirs -> mtime_ns
        self._swept: dict[Path, float] = {}  # common -> clock() at the last full remote sweep
        self._retry: set[Path] = set()  # failed remote reflogs/subtrees only
        self._remote_root: Path | None = None  # current repo's remote reflog root

    # -- registration --------------------------------------------------------

    def common_dir(self, directory: str) -> Path | None:
        """The shared ``.git`` dir of the repo containing ``directory`` (cached)."""
        if directory in self._common:
            return self._common[directory]
        common: Path | None = None
        if os.path.isabs(directory) and os.path.isdir(directory):
            out = _git(["-C", directory, "rev-parse", "--path-format=absolute", "--git-common-dir"])
            if out and os.path.isdir(out):
                common = Path(out)
        if common is not None:
            self._common[directory] = common
        return common

    def watch(self, directory: str) -> Path | None:
        """Start watching the repo containing ``directory``; returns its common dir."""
        already_known = directory in self._common
        common = self.common_dir(directory)
        if common is not None:
            if common not in self._repos:
                url = _git(["--git-dir", str(common), "config", "--get", "remote.origin.url"])
                self._repos[common] = (github_remote_slug(url or ""), self.clock())
            elif not already_known:
                # A newly seen directory inside an already-watched repo may be a
                # freshly added worktree whose HEAD reflog wasn't in _log_lists yet.
                self._log_lists.pop(common, None)
        return common

    def has_head_reflog(self, directory: str) -> bool:
        """Whether git records commits of the checkout at ``directory``."""
        log = _git(["-C", directory, "rev-parse", "--git-path", "logs/HEAD"])
        return bool(log) and os.path.isfile(os.path.join(directory, log or ""))

    def watches(self, directory: str) -> bool:
        common = self.common_dir(directory)
        return common is not None and common in self._repos

    # -- reading -------------------------------------------------------------

    def _reflogs(self, common: Path) -> list[Path]:
        logs = [common / "logs" / "HEAD"]
        wt_root = common / "worktrees"
        try:
            entries = sorted(wt_root.iterdir())
        except OSError:
            return logs
        # Include each worktree's expected logs/HEAD path even before checkout
        # finishes creating it: _new_lines() safely ignores missing files and
        # picks up the first commit on the next poll without needing another
        # worktrees-dir mtime bump.
        for wt in entries:
            try:
                if wt.is_dir():
                    logs.append(wt / "logs" / "HEAD")
            except OSError:
                continue
        return logs

    def _read_error(self, error: OSError, path: Path) -> None:
        # HEAD logs are read every poll anyway. Retry only failed remote paths,
        # not healthy siblings: a persistent error must not pin the repo floor.
        if (
            not isinstance(error, FileNotFoundError)
            and self._remote_root is not None
            and path.is_relative_to(self._remote_root)
        ):
            self._retry.add(path)

    def _remote_reflogs(self, common: Path, since: float, rediscover: bool = False) -> list[Path]:
        """Reflogs of remote-tracking refs whose directory changed since last poll."""
        refs_root = common / "refs" / "remotes"
        logs_root = common / "logs" / "refs" / "remotes"
        dirs = self._ref_dirs.get(common)
        if dirs is None or rediscover:
            # Full sweep: re-read recently touched remote reflogs. A ref update renames a
            # lock file into place; if that lands in the same timestamp tick as
            # the previous update of its directory, the directory mtime does not
            # change and a hot poll cannot see it. Reflogs persist, so the push
            # is then reported (late) by this sweep instead of only by the next
            # update of the same directory.
            # First pass: remember every directory; ones touched around
            # registration count as changed (the push may precede the event).
            first = dirs is None
            previous_sweep = self._swept.get(common, since)
            # The first pass reads only loose-ref dirs, so packed refs pushed
            # since registration are left for the next sweep: floor it at since.
            self._swept[common] = since if first else self.clock()
            known = dirs or {}
            dirs = self._ref_dirs[common] = {}
            for root, _subdirs, _files in os.walk(refs_root):
                try:
                    dirs[Path(root)] = Path(root).stat().st_mtime_ns
                except OSError:
                    continue
            # Keep what is only unreadable for now. A forgotten directory would
            # look new to a later hot poll, and so would all of its logs.
            dirs.update(
                {
                    d: m
                    for d, m in known.items()
                    if d not in dirs and not _is_gone(d, directory=True)
                }
            )
            if first:
                changed = [d for d, m in dirs.items() if m >= (since - self.slack) * 1e9]
            else:
                # Packed refs may have no loose-ref directory left, but their
                # reflogs still carry pushes missed by hot polls. A missed push
                # appended to its reflog after the previous sweep began, so
                # older reflogs hold nothing new. Returning them anyway put
                # every remote branch of every repo into ``_logs`` and
                # ``_reported`` (34k entries, +126 MB RSS on a large agent host).
                floor_ns = (previous_sweep - self.slack) * 1e9
                retry = {p for p in self._retry if p.is_relative_to(logs_root)}
                self._retry.difference_update(retry)
                recent: list[Path] = []

                def walk_error(error: OSError) -> None:
                    self._read_error(error, Path(error.filename) if error.filename else logs_root)

                for root, _subdirs, files in os.walk(logs_root, onerror=walk_error):
                    for name in files:
                        path = os.path.join(root, name)
                        try:
                            st = os.stat(path)
                        except OSError as error:
                            self._read_error(error, Path(path))
                            continue
                        tracked = self._logs.get(Path(path))
                        if (
                            st.st_mtime_ns >= floor_ns
                            # mtime can come from a filesystem whose clock lags
                            # this process (NFS/sshfs/9p, a stepped-back host
                            # clock), so a push appended after the previous
                            # sweep can look older than the floor. A tracked
                            # reflog that grew past its stored offset carries
                            # new content whatever its mtime says.
                            or (
                                tracked is not None
                                and (st.st_size != tracked[0] or st.st_ino != tracked[1])
                            )
                            # Unknown logs have no offset to compare. Check their
                            # bounded tail using reflog event time, without
                            # retaining a cursor for cold historical branches.
                            or (tracked is None and self._recent_remote_tail(Path(path), since))
                            or (
                                retry
                                and (
                                    Path(path) in retry
                                    or any(parent in retry for parent in Path(path).parents)
                                )
                            )
                        ):
                            recent.append(Path(path))
                return recent
        else:
            changed = []
            if refs_root not in dirs and os.path.isdir(refs_root):
                dirs[refs_root] = 0  # appeared with the first fetch or push
            for d, old in list(dirs.items()):
                try:
                    mtime = d.stat().st_mtime_ns
                except OSError:
                    if _is_gone(d):
                        del dirs[d]
                    continue
                if mtime == old:
                    continue
                dirs[d] = mtime
                changed.append(d)
                # New branch namespaces (e.g. origin/ itself on the first push)
                # are new directories: take them in now, recursively.
                stack = [d]
                while stack:
                    try:
                        entries = list(os.scandir(stack.pop()))
                    except OSError:
                        continue
                    for entry in entries:
                        sub = Path(entry.path)
                        try:
                            # is_dir() raises on a symlink loop, as stat() does
                            if not entry.is_dir() or sub in dirs:
                                continue
                            dirs[sub] = sub.stat().st_mtime_ns
                        except OSError:
                            continue
                        changed.append(sub)
                        stack.append(sub)
        logs: list[Path] = []
        for d in changed:
            log_dir = logs_root / d.relative_to(refs_root)
            try:
                entries = list(os.scandir(log_dir))
            except OSError as error:
                self._read_error(error, log_dir)
                continue
            for entry in entries:
                try:
                    if entry.is_file():
                        logs.append(Path(entry.path))
                except OSError as error:  # one bad entry must not hide its siblings
                    self._read_error(error, Path(entry.path))
        return logs

    def _recent_remote_tail(self, log: Path, since: float) -> bool:
        """Detect recent pushes in an untracked log despite an old filesystem mtime."""
        try:
            with open(log, "rb") as fh:
                size = fh.seek(0, os.SEEK_END)
                start = max(0, size - self.tail_bytes)
                fh.seek(start)
                data = fh.read(size - start)
        except OSError as error:
            self._read_error(error, log)
            return False
        lines = data[: data.rfind(b"\n") + 1].decode("utf-8", "replace").splitlines()
        if start > 0 and lines:
            lines = lines[1:]
        floor = since - self.slack
        return any(
            match is not None
            and int(match.group(3)) >= floor
            and match.group(6) == "update by push"
            for match in (_REFLOG_RE.match(line) for line in lines)
        )

    def _new_lines(self, log: Path, since: float) -> list[str]:
        try:
            st = log.stat()
        except OSError as error:
            self._read_error(error, log)
            return []
        known = self._logs.get(log)
        if known is None:
            self._adopt_renamed(log)
        if known is None or known[1] != st.st_ino or st.st_size < known[0]:
            # First sight or rewritten (reflog expire): read the tail, keep only
            # entries from around registration onward.
            start = max(0, st.st_size - self.tail_bytes)
            first, floor = True, since - self.slack
        else:
            # A truncate-to-empty reset must keep its replay guard when bytes
            # arrive on a later poll.
            start, first, floor = known[0], known[0] == 0, since - self.slack
        if st.st_size == start and not first:
            return []
        try:
            with open(log, "rb") as fh:
                fh.seek(start)
                data = fh.read(st.st_size - start)
        except OSError as error:
            self._read_error(error, log)
            return []
        complete = data.rfind(b"\n") + 1
        self._logs[log] = (start + complete, st.st_ino)
        lines = data[:complete].decode("utf-8", "replace").splitlines()
        if first and start > 0 and lines:
            lines = lines[1:]  # partial line at the cut
        last_epoch, reported = self._reported.get(log, (0, set()))
        kept = []
        for line in lines:
            m = _REFLOG_RE.match(line)
            if not m:
                continue
            epoch = int(m.group(3))
            # `reflog delete --rewrite` changes the old SHA of surviving
            # entries. Their new SHA, timestamp and action remain stable.
            identity = " ".join(m.group(i) for i in (2, 3, 4, 5, 6))
            if first and (epoch < max(floor, last_epoch) or identity in reported):
                continue
            kept.append(line)
            if epoch > last_epoch:
                last_epoch, reported = epoch, set()
            if epoch == last_epoch:
                reported.add(identity)
        self._guard(log, last_epoch, reported)
        return kept

    def _guard(self, log: Path, epoch: int, seen: set[str]) -> None:
        self._reported[log] = (epoch, seen)
        self._guarded.setdefault(log.name, {})[log] = None

    def _adopt_renamed(self, log: Path) -> None:
        """Carry the replay guard over when ``git remote rename`` moved a reflog.

        The entries keep their old timestamps, so without the guard every push
        since registration would be reported again under the new remote name.
        """
        root = self._remote_root
        if root is None or not log.is_relative_to(root) or log in self._reported:
            return
        branch = log.relative_to(root).parts[1:]
        for old in tuple(self._guarded.get(log.name, ())):
            guard = self._reported.get(old) or self._pruned.get(old)
            if guard is None:
                continue
            epoch, seen = guard
            if not old.is_relative_to(root) or old.relative_to(root).parts[1:] != branch:
                continue
            if epoch >= self._reported.get(log, (0, set()))[0] and _is_gone(old):
                self._guard(log, epoch, set(seen))

    def _session_of(self, common: Path, sha: str) -> str:
        out = _git(
            [
                "--git-dir",
                str(common),
                "log",
                "-1",
                "--format=%(trailers:key=Git-Session-Id,valueonly,separator=%x2C)",
                sha,
            ]
        )
        return (out or "").split(",")[0].strip()

    def _worktrees_changed(self, common: Path) -> bool:
        """True if ``<common>/worktrees`` appeared, disappeared, or its set of worktrees changed."""
        # Signature is the set of (name, inode) of the worktree admin dirs, not
        # (mtime_ns, nlink): removing one worktree and adding another keeps nlink
        # and, within one timestamp tick, mtime_ns unchanged, and the new
        # worktree's commits would be missed (lost for good if it is removed
        # again before the next full sweep). Listing a handful of entries is
        # cheap, and a recreated worktree with the same name gets a new inode.
        wt_dir = common / "worktrees"
        entries: list[tuple[str, int]] = []
        try:
            with os.scandir(wt_dir) as it:
                for e in it:
                    try:
                        if e.is_dir():
                            entries.append((e.name, e.stat().st_ino))
                    except OSError:
                        continue
            sig: tuple[tuple[str, int], ...] | None = tuple(sorted(entries))
        except OSError:
            sig = None
        if common not in self._worktrees_sig or self._worktrees_sig[common] != sig:
            self._worktrees_sig[common] = sig
            return True
        return False

    def poll(self, rediscover: bool = False) -> list[AgentEvent]:
        """New commits/pushes. ``rediscover`` prunes removed logs/repos and refreshes reflogs."""
        if rediscover:
            # Drop offsets and replay guards for removed reflogs on the full
            # scan. The hot poll still reads only the changed remote refs.
            for log in tuple(self._logs):
                if _is_gone(log):  # retain cursors when temporarily unreadable
                    del self._logs[log]
                    if log in self._reported:
                        self._pruned[log] = self._reported.pop(log)
            for common in tuple(self._repos):
                if _is_gone(common, directory=True):
                    del self._repos[common]
                    self._log_lists.pop(common, None)
                    self._worktrees_sig.pop(common, None)
                    self._ref_dirs.pop(common, None)
                    self._swept.pop(common, None)
                    self._retry = {p for p in self._retry if not p.is_relative_to(common)}
            for directory, common in tuple(self._common.items()):
                if _is_gone(directory, directory=True) or _is_gone(common, directory=True):
                    del self._common[directory]

        events: list[AgentEvent] = []
        for common, (slug, since) in list(self._repos.items()):
            self._remote_root = common / "logs" / "refs" / "remotes"
            if rediscover or common not in self._log_lists or self._worktrees_changed(common):
                self._log_lists[common] = self._reflogs(common)
            for log in self._log_lists[common] + self._remote_reflogs(common, since, rediscover):
                is_remote = "remotes" in log.relative_to(common).parts
                for line in self._new_lines(log, since):
                    m = _REFLOG_RE.match(line)
                    if not m:
                        continue
                    new, epoch, tz_h, tz_m, message = (m.group(i) for i in (2, 3, 4, 5, 6))
                    if is_remote:
                        if message != "update by push":
                            continue
                        kind = "push"
                    elif message.startswith("commit"):
                        kind = "commit"
                    else:
                        continue
                    detail: dict[str, str] = {"sha": new[:12], "source": "git", "dir": str(common)}
                    event_slug = slug
                    if is_remote:
                        ref = log.relative_to(common / "logs" / "refs" / "remotes")
                        detail["ref"] = str(ref)
                        # Reflogs record the remote name, not its historical URL.
                        # Current config cannot authorize public push details: a
                        # private destination may have been replaced since the push.
                        event_slug = None
                    if event_slug:
                        detail["repo"] = event_slug
                    events.append(
                        AgentEvent(
                            kind=kind,
                            ts=_reflog_ts(epoch, tz_h, tz_m),
                            harness="git",
                            session=self._session_of(common, new),
                            agent=self.agent,
                            detail=detail,
                        )
                    )
        self._remote_root = None
        for log in self._pruned:
            if log not in self._reported:
                self._guarded[log.name].pop(log, None)
        self._pruned = {}
        return events
