"""Free raw transcripts that exist elsewhere, without losing them from the index.

Two proofs that a copy exists are accepted: a sealed bundle on this host whose
members all re-read to their manifest sha256, or a receipt file written by
something outside gptme-sessions. Either way a file goes only if its content
still hashes to the listed sha256, the index will keep the session, and all
names of its inode are known (removing only some hard links frees nothing).

This module never writes a receipt.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import archive, archived_rows, session_index
from .agy import full_companion_path
from .archive import ArchiveError, Member, SealedMember
from .discovery import is_eval_run

Inode = tuple[int, int]
RECEIPT_VERSION = 1

logger = logging.getLogger(__name__)


@dataclass
class PruneResult:
    applied: bool = False
    bundles: int = 0  # bundles verified (--local-bundle) or removed (--receipt)
    sessions: int = 0
    files: int = 0  # names removed, hard links included
    freed_bytes: int = 0  # allocated blocks, each inode once
    already_gone: int = 0
    kept: dict[str, str] = field(default_factory=dict)  # path -> why it stays
    evals: int = 0  # sealed eval runs that stay, because the index leaves them out


@dataclass(frozen=True)
class _Unit:
    """Files that go together: an indexed transcript, with the companion of a
    native agy log, or a single bundle.
    """

    path: str
    files: dict[str, os.stat_result]
    is_session: bool = True


def _bundle_of(path: Path) -> tuple[Path, Path]:
    """``(bundle, manifest)`` for either of the two files."""
    path = path.resolve()
    for suffix in (archive.MANIFEST_SUFFIX, archive.BUNDLE_SUFFIX):
        if path.name.endswith(suffix):
            stem = path.name[: -len(suffix)]
            return (
                path.with_name(stem + archive.BUNDLE_SUFFIX),
                path.with_name(stem + archive.MANIFEST_SUFFIX),
            )
    raise ArchiveError(f"{path}: not a sealed bundle or its manifest")


def _verified_members(bundles: Iterable[Path]) -> dict[str, list[SealedMember]]:
    """Members of *bundles* by original path; raises unless every one verifies."""
    found: dict[str, list[SealedMember]] = {}
    for bundle, manifest in dict.fromkeys(_bundle_of(b) for b in bundles):
        members = archive.read_manifest(manifest)
        expected = {m.arcname: m.sha256 for m in members}
        bad = expected.keys() - archive.verify_members(bundle, expected)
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
    removed: set[str] = field(default_factory=set)  # names unlinked so far


Known = dict[str, archived_rows.Fingerprint]


def _indexed(index: Path) -> Known:
    with closing(session_index.open_reader(index)) as conn:
        return _fingerprints(conn)


def _fingerprints(conn: sqlite3.Connection) -> Known:
    return {
        path: (size, token, file_id)
        for path, size, token, file_id in conn.execute(
            "SELECT f.path, f.size, f.mtime_ns, f.file_id"
            " FROM files f JOIN sessions s ON s.path = f.path WHERE f.error IS NULL"
        )
    }


def _sealed_units(
    known: Known, sealed: dict[str, list[SealedMember]], result: PruneResult
) -> list[_Unit]:
    """Sessions whose raw files still are the members the index read."""
    units: list[_Unit] = []
    covered: set[str] = set()
    for path in sorted(sealed):
        if path not in known or not os.path.lexists(path):
            continue
        match = archived_rows.sealed_as(path, known[path], sealed)
        if match is None:
            continue
        files: dict[str, os.stat_result] = {}
        for m in (entry.member for entry in match):
            covered.add(m.path)
            st = _is_member(m.path, m)
            if st is not None and _sha256(m.path) == m.sha256:
                files[m.path] = st
        if len(files) != len(match):
            result.kept[path] = "changed since it was sealed"
        elif not _index_is_current(path, known[path]):
            # Such as an agy companion that appeared after the index read the log.
            result.kept[path] = "changed since it was indexed; run 'gptme-sessions index' first"
        else:
            units.append(_Unit(path, files))
    for path in sealed:
        if path in covered:
            continue
        if not os.path.lexists(path):
            result.already_gone += 1
        elif path not in known and is_eval_run(os.path.basename(os.path.dirname(path))):
            result.evals += 1
        else:
            result.kept[path] = (
                "the indexed version is not in the given bundles; run 'gptme-sessions index'"
                " or name the bundle that holds it"
                if path in known
                else "not indexed; run 'gptme-sessions index' first"
            )
    return units


def read_receipt(receipt: Path) -> dict[str, tuple[int, str]]:
    """``{path: (size, sha256)}`` from ``{"version": 1, "files": [...]}``.

    Strict on purpose: a file this tool wrote itself, such as a bundle
    manifest, must not pass for proof of a copy elsewhere.
    """
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
        if type(data["version"]) is not int or data["version"] != RECEIPT_VERSION:
            raise ArchiveError(f"{receipt}: unsupported receipt version {data['version']!r}")
        found: dict[str, tuple[int, str]] = {}
        for entry in data["files"]:
            path, size, sha256 = entry["path"], entry["size"], entry["sha256"].lower()
            if type(size) is not int or len(bytes.fromhex(sha256)) != 32:
                raise ValueError(f"bad size or sha256 for {path!r}")
            if not os.path.isabs(path):
                raise ValueError(f"not an absolute path: {path!r}")
            # Resolve the directory only: a listed symlink vouches for the link, not
            # for the file it points to.
            path = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
            if found.setdefault(path, (size, sha256)) != (size, sha256):
                raise ValueError(f"listed twice with different content: {path!r}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ArchiveError(f"{receipt}: unusable receipt: {exc!r}") from exc
    return found


def _receipt_units(
    known: Known,
    receipt: dict[str, tuple[int, str]],
    result: PruneResult,
    cutoff_ns: int,
) -> list[_Unit]:
    """Listed transcripts the index is up to date with, and listed bundles.

    A transcript written after *cutoff_ns* stays: the receipt may come from a
    backup that copies sessions still running, and a harness that appends after
    its file is unlinked loses those turns. Bundles are never appended to.
    """
    units: list[_Unit] = []
    companions: set[str] = set()
    for path in receipt:
        if not os.path.lexists(path):
            result.already_gone += 1
        elif os.path.islink(path):
            result.kept[path] = "a symlink; the receipt must list the file it points to"
    present = [p for p in sorted(receipt) if os.path.lexists(p) and not os.path.islink(p)]
    for path in present:
        if path not in known:
            continue
        parts = [path]
        if "|" in (known[path][2] or ""):
            companion = str(full_companion_path(Path(path)))
            parts.append(companion)
            companions.add(companion)
        if not _index_is_current(path, known[path]):
            result.kept[path] = "changed since it was indexed; run 'gptme-sessions index' first"
        elif any(p not in receipt for p in parts):
            result.kept[path] = "its full-log companion is not in the receipt"
        else:
            files = {p: st for p in parts if (st := _matches(p, *receipt[p])) is not None}
            if (
                len(files) == len(parts)
                and max(st.st_mtime_ns for st in files.values()) > cutoff_ns
            ):
                result.kept[path] = "written recently, so the session may still be running"
            elif len(files) == len(parts):
                units.append(_Unit(path, files))
            else:
                result.kept[path] = "size or sha256 differs from the receipt"
    in_units = {p for u in units for p in u.files}
    for companion in sorted(companions & set(present)):
        if companion not in in_units:
            result.kept.setdefault(companion, "the transcript it goes with stays")
    for path in present:
        if path in known or path in companions:
            continue
        if not _is_bundle(path, receipt[path][1]):
            result.kept[path] = "neither an indexed transcript nor a sealed bundle"
        elif (st := _matches(path, *receipt[path])) is not None:
            units.append(_Unit(path, {path: st}, is_session=False))
        else:
            result.kept[path] = "size or sha256 differs from the receipt"
    return units


def _is_bundle(path: str, sha256: str) -> bool:
    """A ``.tar.xz`` with a sibling manifest that is readable and vouches for it.

    A foreign ``X.tar.xz`` next to some other ``X.manifest.json`` must not pass
    here, or the dry run counts it and ``--apply`` aborts in ``_mark_gone``.
    """
    if not path.endswith(archive.BUNDLE_SUFFIX):
        return False
    manifest = _bundle_of(Path(path))[1]
    try:
        archive.read_manifest(manifest)
        recorded = json.loads(manifest.read_text(encoding="utf-8")).get("bundle_sha256")
    except (ArchiveError, OSError, ValueError):
        return False
    return bool(recorded == sha256)


def _index_is_current(path: str, stored: archived_rows.Fingerprint) -> bool:
    source = Path(path)
    try:
        now = (
            *session_index.source_fingerprint(source),
            session_index._source_identity(source),
        )
    except OSError:
        return False
    return now == stored or session_index._only_device_changed(source, stored)


def _matches(path: str, size: int, sha256: str) -> os.stat_result | None:
    """The file's stat if its content is the listed one."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size != size or _sha256(path) != sha256:
        return None
    return st


def _plan(
    units: list[_Unit],
    known: Known,
    listed: Collection[str],
    why_listed: str,
    link_dirs: Sequence[Path],
    result: PruneResult,
) -> _Plan:
    """Keep only units whose inodes can go entirely, and collect all their names."""
    names: dict[Inode, set[str]] = {}
    stats: dict[Inode, os.stat_result] = {}
    for unit in units:
        for path, st in unit.files.items():
            names.setdefault((st.st_dev, st.st_ino), set()).add(path)
            stats[(st.st_dev, st.st_ino)] = st
    linked = {inode for inode, st in stats.items() if st.st_nlink > len(names[inode])}
    for inode, more in _links(linked, link_dirs).items():
        names[inode] |= more

    # A name may only go if its own session is going too, or if no session is
    # indexed under it. Dropping one unit can strand an inode it shares.
    while True:
        going = {p for u in units for p in u.files}
        stay = {
            inode: "it has other hard links; pass their directory with --link-dir"
            for inode, st in stats.items()
            if len(names[inode]) != st.st_nlink
        }
        for inode, paths in names.items():
            if any(p not in going and p in known for p in paths):
                stay.setdefault(inode, "a hard link belongs to a session that stays")
            elif any(p not in going and p in listed for p in paths):
                stay.setdefault(inode, f"a hard link is {why_listed} but stays")
        blocked = {
            u.path: stay[inode]
            for u in units
            for st in u.files.values()
            if (inode := _inode(st)) in stay
        }
        if not blocked:
            break
        result.kept.update(blocked)
        units = [u for u in units if u.path not in blocked]
    going = {p for u in units for p in u.files}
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
    result = PruneResult(applied=apply, bundles=len({_bundle_of(b) for b in bundles}))
    index = _index_file(index)
    sealed = _verified_members(bundles)
    return _prune(
        index,
        result,
        sealed,
        "sealed in a bundle but not indexed (run 'gptme-sessions index' so it can go too)",
        lambda known: _sealed_units(known, sealed, result),
        link_dirs,
        apply,
    )


def prune_by_receipt(
    receipt: Path,
    *,
    index: Path | None = None,
    link_dirs: Sequence[Path] = (),
    apply: bool = False,
    older_than_days: float = 7.0,
    now: float | None = None,
) -> PruneResult:
    """Remove transcripts and bundles listed in *receipt*; without *apply*, only count.

    An entry counts only if its size and sha256 match the file now, and a
    transcript only if it has had no write for *older_than_days* (as in ``seal``).
    A pruned
    session keeps its rows in the index. With no bundle left they can no longer
    be re-read, so an index version change carries them across as they are. A
    removed bundle's manifest is renamed to ``*.manifest.json.removed``: the
    record of what it held, no longer read as a seal.
    """
    if older_than_days < 0:
        raise ValueError("older_than_days must be >= 0")
    index = _index_file(index)
    listed = read_receipt(receipt)
    result = PruneResult(applied=apply)
    cutoff_ns = int(((time.time() if now is None else now) - older_than_days * 86400) * 1e9)
    return _prune(
        index,
        result,
        listed,
        "listed in the receipt",
        lambda known: _receipt_units(known, listed, result, cutoff_ns),
        link_dirs,
        apply,
    )


def _index_file(index: Path | None) -> Path:
    index = (index or session_index.default_index_path()).resolve()
    if not index.is_file():
        raise session_index.IndexMissing(
            f"no session index at {index}; run 'gptme-sessions index' first"
        )
    return index


def _prune(
    index: Path,
    result: PruneResult,
    listed: Collection[str],
    why_listed: str,
    find_units: Callable[[Known], list[_Unit]],
    link_dirs: Sequence[Path],
    apply: bool,
) -> PruneResult:
    def plan() -> _Plan:
        known = _indexed(index)
        return _plan(find_units(known), known, listed, why_listed, link_dirs, result)

    if not apply:
        todo = plan()
        _count(result, todo.units)
        result.files = sum(map(len, todo.names.values()))
        result.freed_bytes = sum(st.st_blocks * 512 for st in todo.stats.values())
        return result
    # The lock keeps an index run from seeing files gone before they are marked.
    with session_index._writer_lock(index):
        todo = plan()
        sessions = [u.path for u in todo.units if u.is_session]
        # A seal run reads the manifests of its --out once, then writes under this
        # lock; removing a bundle meanwhile would leave what it skipped uncovered.
        out_dirs = sorted(
            {str(_bundle_of(Path(u.path))[1].parent) for u in todo.units if not u.is_session}
        )
        with ExitStack() as locks, closing(session_index._open_writer(index, False)) as conn:
            for out_dir in out_dirs:
                locks.enter_context(archive._seal_lock(Path(out_dir)))
            # The marks must be on disk before the first unlink. Under NORMAL a
            # commit is not, and a reader can block the checkpoint that syncs it.
            conn.execute("PRAGMA synchronous=FULL")
            _mark_gone(conn, [Path(u.path) for u in todo.units if not u.is_session])
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            previous = {
                p: conn.execute(
                    "SELECT archived_at, archived_prefix FROM sessions WHERE path = ?", (p,)
                ).fetchone()
                for p in sessions
            }
            conn.executemany(
                "UPDATE sessions SET archived_at = COALESCE(archived_at, ?),"
                " prune_prefix = CASE WHEN archived_prefix > 0 THEN turn_count ELSE NULL END"
                " WHERE path = ?",
                [(now, p) for p in sessions],
            )
            conn.commit()
            try:
                retired = _set_aside_manifests(todo, result)
                _remove(todo, result)
                _restore_manifests(retired)
            finally:
                # Also on an error: a mark left on a file that stays would archive
                # its live turns. A path we unlinked may be back already, with only
                # the new turns of a resumed session, so existence alone is no proof.
                gone = {p for p in sessions if p in todo.removed or not os.path.lexists(p)}
                conn.executemany(
                    "UPDATE sessions SET archived_prefix = turn_count, prune_prefix = NULL"
                    " WHERE path = ? AND archived_prefix > 0",
                    [(p,) for p in gone],
                )
                conn.executemany(
                    "UPDATE sessions SET archived_at = ?, archived_prefix = ?, prune_prefix = NULL"
                    " WHERE path = ?",
                    [(*previous[p], p) for p in sessions if p not in gone],
                )
                conn.commit()
    _count(
        result,
        [u for u in todo.units if u.path in todo.removed or not os.path.lexists(u.path)],
    )
    return result


def _mark_gone(conn: sqlite3.Connection, bundles: Sequence[Path]) -> None:
    """Archive sessions that already lost their transcript, while the bundle that
    vouches for them is still there. Afterwards nothing on this host could.
    """
    sealed: dict[str, list[SealedMember]] = {}
    for bundle in bundles:
        for member in archive.read_manifest(_bundle_of(bundle)[1]):
            sealed.setdefault(member.path, []).append(SealedMember(bundle, member))
    if sealed:
        known = _fingerprints(conn)
        gone = [p for p in sealed if p in known and not os.path.lexists(p)]
        archived_rows.archive_gone(conn, gone, known, sealed)


def _set_aside_manifests(plan: _Plan, result: PruneResult) -> list[tuple[Path, Path]]:
    """Set aside the manifest of every bundle about to go, before its unlink.

    Left in place a manifest would keep vouching for members whose raw transcript
    still exists: they would never be sealed again, and once deleted they would
    stay unverified for good. Renamed, it is still the record of what the bundle
    held, but no manifest scan sees it. Done first, a crash or failure leaves a
    bundle nothing vouches for (seal packs its members again), never a manifest
    vouching for a bundle that is gone. A bundle whose manifest cannot be set
    aside stays.
    """
    done: list[tuple[Path, Path]] = []
    keep: set[str] = set()
    for unit in plan.units:
        if unit.is_session:
            continue
        manifest = _bundle_of(Path(unit.path))[1]
        aside = manifest.with_name(manifest.name + archive.RETIRED_SUFFIX)
        try:
            os.rename(manifest, aside)
        except OSError as exc:
            result.kept[unit.path] = f"cannot retire its manifest: {exc.strerror}"
            keep.add(unit.path)
        else:
            done.append((manifest, aside))
    plan.units = [u for u in plan.units if u.path not in keep]
    return done


def _restore_manifests(retired: Sequence[tuple[Path, Path]]) -> None:
    """Put back the manifest of a bundle that was not removed after all."""
    for manifest, aside in retired:
        if not os.path.lexists(_bundle_of(manifest)[0]):
            continue
        try:
            os.rename(aside, manifest)
        except OSError as exc:
            logger.warning(
                "%s: bundle stays but its manifest is set aside: %s", aside, exc.strerror
            )


def _count(result: PruneResult, units: Sequence[_Unit]) -> None:
    result.sessions = sum(u.is_session for u in units)
    result.bundles += len(units) - result.sessions


def _inode(st: os.stat_result) -> Inode:
    return (st.st_dev, st.st_ino)


def _remove(plan: _Plan, result: PruneResult) -> None:
    """Remove a unit's files primary first, or none: its companion alone is not
    recoverable from this host once the transcript it belongs to stays behind.
    Adds every name it unlinked to ``plan.removed``, as it goes.
    """
    order = {
        u.path: [_inode(st) for _, st in sorted(u.files.items(), key=lambda f: f[0] != u.path)]
        for u in plan.units
    }
    held = {
        inode
        for inode, paths in plan.names.items()
        if not all(_unchanged(p, plan.stats[inode]) for p in paths)
    }
    changed = set(held)
    # Checked for every name before the first unlink, so hard links go together.
    writable = {
        d: os.access(d, os.W_OK | os.X_OK)
        for d in {os.path.dirname(p) for paths in plan.names.values() for p in paths}
    }
    locked = {
        inode
        for inode, paths in plan.names.items()
        if not all(writable[os.path.dirname(p)] for p in paths)
    }
    held |= locked
    while grown := {i for ins in order.values() if held.intersection(ins) for i in ins} - held:
        held |= grown
    for inode in held:
        if inode in changed:
            why = "changed while pruning"
        elif inode in locked:
            why = "cannot remove: a directory that holds it or a hard link is not writable"
        else:
            why = "a file it goes with stays"
        result.kept.update(dict.fromkeys(plan.names[inode], why))

    done: set[Inode] = set()
    for unit_inodes in order.values():
        # Again, right before the unlink: a large prune takes a while, and a session
        # resumed meanwhile has turns that exist nowhere else.
        pending = [i for i in unit_inodes if i not in held and i not in done]
        if not all(_unchanged(p, plan.stats[i]) for i in pending for p in plan.names[i]):
            for inode in pending:
                result.kept.update(dict.fromkeys(plan.names[inode], "changed while pruning"))
            continue
        broken = False
        for inode in unit_inodes:
            if inode in held or inode in done:
                continue
            paths = plan.names[inode]
            if broken:
                reason = "an earlier file of its session could not be removed"
                result.kept.update(dict.fromkeys(paths, reason))
                continue
            done.add(inode)
            removed = 0
            for path in sorted(paths):
                try:
                    os.unlink(path)
                    plan.removed.add(path)
                    removed += 1
                except OSError as exc:
                    result.kept[path] = f"cannot remove: {exc.strerror}"
            result.files += removed
            if removed == len(paths):
                result.freed_bytes += plan.stats[inode].st_blocks * 512
            else:
                broken = True
