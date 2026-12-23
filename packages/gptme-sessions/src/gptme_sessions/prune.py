"""Free raw transcripts whose exact bytes sit in a verified bundle on this host.

Nothing is removed unless every member of every given bundle re-reads to its
manifest sha256, the raw file still is that member, the index will keep the
session, and all names of the file's inode are known (removing only some hard
links frees nothing).
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import archived_rows, sealed_bundles, session_index
from .sealed_bundles import ArchiveError, Member, SealedMember

Inode = tuple[int, int]


@dataclass
class PruneResult:
    applied: bool = False
    bundles: int = 0
    sessions: int = 0
    files: int = 0  # names removed, hard links included
    freed_bytes: int = 0  # allocated blocks, each inode once
    already_gone: int = 0
    kept: dict[str, str] = field(default_factory=dict)  # path -> why it stays


@dataclass(frozen=True)
class _Unit:
    """One indexed session: its transcript, plus the companion for a native agy log."""

    path: str
    members: tuple[Member, ...]


def _bundle_of(path: Path) -> tuple[Path, Path]:
    """``(bundle, manifest)`` for either of the two files."""
    path = path.resolve()
    for suffix in (sealed_bundles.MANIFEST_SUFFIX, sealed_bundles.BUNDLE_SUFFIX):
        if path.name.endswith(suffix):
            stem = path.name[: -len(suffix)]
            return (
                path.with_name(stem + sealed_bundles.BUNDLE_SUFFIX),
                path.with_name(stem + sealed_bundles.MANIFEST_SUFFIX),
            )
    raise ArchiveError(f"{path}: not a sealed bundle or its manifest")


def _verified_members(bundles: Iterable[Path]) -> dict[str, list[SealedMember]]:
    """Members of *bundles* by original path; raises unless every one verifies."""
    found: dict[str, list[SealedMember]] = {}
    for bundle, manifest in dict.fromkeys(_bundle_of(b) for b in bundles):
        members = sealed_bundles.read_manifest(manifest)
        expected = {m.arcname: m.sha256 for m in members}
        bad = expected.keys() - sealed_bundles.verify_members(bundle, expected)
        if bad or len(expected) != len(members):
            raise ArchiveError(
                f"{bundle}: {len(bad)} of {len(members)} members do not match the manifest; "
                "nothing was removed"
            )
        for member in members:
            found.setdefault(member.path, []).append(SealedMember(bundle, member))
    return found


def _is_member(path: str, member: Member) -> os.stat_result | None:
    """The file's stat if it still is the sealed file by size, mtime and inode."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    same = (st.st_size, st.st_mtime_ns, st.st_ino) == (member.size, member.mtime_ns, member.ino)
    return st if same and stat.S_ISREG(st.st_mode) else None


def _sha256(path: str) -> str | None:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _links(inodes: set[Inode], link_dirs: Sequence[Path]) -> dict[Inode, set[str]]:
    """Every name under *link_dirs* of the given inodes."""
    found: dict[Inode, set[str]] = {}

    def fail(exc: OSError) -> None:
        raise ArchiveError(f"cannot search for hard links: {exc}") from exc

    for top in link_dirs if inodes else ():
        for parent, _dirs, names in os.walk(top.resolve(), onerror=fail):
            for name in names:
                path = os.path.join(parent, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if (st.st_dev, st.st_ino) in inodes and stat.S_ISREG(st.st_mode):
                    found.setdefault((st.st_dev, st.st_ino), set()).add(path)
    return found


@dataclass
class _Plan:
    units: list[_Unit]
    names: dict[Inode, set[str]]
    stats: dict[Inode, os.stat_result]


def _plan(
    index: Path,
    sealed: dict[str, list[SealedMember]],
    link_dirs: Sequence[Path],
    result: PruneResult,
) -> _Plan:
    with closing(session_index.open_reader(index)) as conn:
        known = {
            path: (size, token, file_id)
            for path, size, token, file_id in conn.execute(
                "SELECT f.path, f.size, f.mtime_ns, f.file_id"
                " FROM files f JOIN sessions s ON s.path = f.path WHERE f.error IS NULL"
            )
        }
    units: list[_Unit] = []
    covered: set[str] = set()
    names: dict[Inode, set[str]] = {}
    stats: dict[Inode, os.stat_result] = {}
    for path in sorted(sealed):
        if path not in known or not os.path.lexists(path):
            continue
        match = archived_rows.sealed_as(path, known[path], sealed)
        if match is None:
            continue
        members = tuple(m.member for m in match)
        covered.update(m.path for m in members)
        checked = [(m, _is_member(m.path, m)) for m in members]
        if any(st is None or _sha256(m.path) != m.sha256 for m, st in checked):
            result.kept[path] = "changed since it was sealed"
            continue
        units.append(_Unit(path, members))
        for m, st in checked:
            assert st is not None
            names.setdefault((st.st_dev, st.st_ino), set()).add(m.path)
            stats[(st.st_dev, st.st_ino)] = st
    for path in sealed:
        if path in covered:
            continue
        if not os.path.lexists(path):
            result.already_gone += 1
        else:
            result.kept[path] = (
                "the indexed version is not in the given bundles; run 'gptme-sessions index'"
                " or name the bundle that holds it"
                if path in known
                else "not indexed; run 'gptme-sessions index' first"
            )

    linked = {inode for inode, st in stats.items() if st.st_nlink > len(names[inode])}
    for inode, more in _links(linked, link_dirs).items():
        names[inode] |= more

    # A name may only go if its own session is going too, or if no session is
    # indexed under it. Dropping one unit can strand an inode it shares.
    while True:
        going = {m.path for u in units for m in u.members}
        stay = {
            inode: "it has hard links outside the bundle; pass their directory with --link-dir"
            for inode, st in stats.items()
            if len(names[inode]) != st.st_nlink
        }
        for inode, paths in names.items():
            if any(p not in going and (p in known or p in sealed) for p in paths):
                stay.setdefault(inode, "a hard link belongs to a session that stays")
        blocked = {
            u.path: stay[inode]
            for u in units
            for inode, paths in names.items()
            if inode in stay and any(m.path in paths for m in u.members)
        }
        if not blocked:
            break
        result.kept.update(blocked)
        units = [u for u in units if u.path not in blocked]
    going = {m.path for u in units for m in u.members}
    live = {inode for inode, paths in names.items() if paths & going}
    return _Plan(units, {i: names[i] for i in live}, {i: stats[i] for i in live})


def _unchanged(path: str, then: os.stat_result) -> bool:
    try:
        now = os.lstat(path)
    except OSError:
        return False
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_nlink")
    return all(getattr(now, f) == getattr(then, f) for f in fields)


def prune_local_bundles(
    bundles: Sequence[Path],
    *,
    index: Path | None = None,
    link_dirs: Sequence[Path] = (),
    apply: bool = False,
) -> PruneResult:
    """Remove raw transcripts replaced by *bundles*; without *apply*, only count.

    Raises :class:`ArchiveError` before removing anything if any bundle fails
    verification. Sessions are marked archived in the index before their files
    go, so a run that stops half way loses no rows.
    """
    index = (index or session_index.default_index_path()).resolve()
    result = PruneResult(applied=apply, bundles=len({_bundle_of(b) for b in bundles}))
    if not index.is_file():
        raise session_index.IndexMissing(
            f"no session index at {index}; run 'gptme-sessions index' first"
        )
    sealed = _verified_members(bundles)
    if not apply:
        plan = _plan(index, sealed, link_dirs, result)
        result.sessions = len(plan.units)
        result.files = sum(map(len, plan.names.values()))
        result.freed_bytes = sum(st.st_blocks * 512 for st in plan.stats.values())
        return result
    # The lock keeps an index run from seeing files gone before they are marked.
    with session_index._writer_lock(index):
        plan = _plan(index, sealed, link_dirs, result)
        with closing(session_index._open_writer(index, False)) as conn:
            # The marks must be on disk before the first unlink. Under NORMAL a
            # commit is not, and a reader can block the checkpoint that syncs it.
            conn.execute("PRAGMA synchronous=FULL")
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            conn.executemany(
                "UPDATE sessions SET archived_at = ? WHERE path = ? AND archived_at IS NULL",
                [(now, u.path) for u in plan.units],
            )
            conn.commit()
            _remove(plan, result)
            # Judged by the transcript itself: a native agy unit whose companion
            # alone survived is still archived, its raw transcript is gone.
            left = [u.path for u in plan.units if os.path.lexists(u.path)]
            conn.executemany(
                "UPDATE sessions SET archived_at = NULL WHERE path = ?", [(p,) for p in left]
            )
            conn.commit()
        result.sessions = len(plan.units) - len(left)
    return result


def _changed_while_pruning(plan: _Plan) -> set[Inode]:
    """Inodes that stay: one that changed, plus every other inode of a unit it belongs to.

    A unit goes whole or not at all. Removing a native agy transcript but not
    its companion (or the reverse) leaves a session the index can no longer
    rebuild from either the disk or the bundle.
    """
    stay = {
        inode
        for inode, paths in plan.names.items()
        if not all(_unchanged(p, plan.stats[inode]) for p in paths)
    }
    unit_inodes = [
        {inode for inode, paths in plan.names.items() if any(m.path in paths for m in u.members)}
        for u in plan.units
    ]
    grown = True
    while grown:
        grown = False
        for inodes in unit_inodes:
            if inodes & stay and not inodes <= stay:
                stay |= inodes
                grown = True
    return stay


def _remove(plan: _Plan, result: PruneResult) -> None:
    """Unlink unit by unit, the transcript first.

    If the transcript cannot go, its companion stays too and the session stays
    unarchived. If only the companion fails, the transcript is already gone and
    the session stays archived: the bundle still holds both files, so the index
    loses nothing.
    """
    stay = _changed_while_pruning(plan)
    done: set[Inode] = set()
    for unit in plan.units:
        inodes = sorted(
            (
                inode
                for inode, paths in plan.names.items()
                if any(m.path in paths for m in unit.members)
            ),
            key=lambda inode: unit.path not in plan.names[inode],
        )
        blocked = False
        for inode in inodes:
            if inode in done:
                continue
            done.add(inode)
            paths = plan.names[inode]
            if inode in stay:
                result.kept.update(dict.fromkeys(paths, "changed while pruning"))
                continue
            if blocked:
                result.kept.update(dict.fromkeys(paths, "kept: another file of its session stays"))
                continue
            removed = 0
            for path in sorted(paths):
                try:
                    os.unlink(path)
                    removed += 1
                except OSError as exc:
                    result.kept[path] = f"cannot remove: {exc.strerror}"
            result.files += removed
            if removed == len(paths):
                result.freed_bytes += plan.stats[inode].st_blocks * 512
            else:
                blocked = True
