"""Seal finished session transcripts into immutable compressed bundles.

A bundle is an xz-compressed tar archive with a JSON manifest beside it. The
manifest lists every member's original path, size, sha256 and inode identity,
so a later step can verify the bundle and decide what raw files it may free.
Transcripts are its ``members``. What the harness kept with them, such as subagent
transcripts and tool output, is listed apart as ``session_files``: the index and prune
act on ``members`` only.
Sealing never deletes or modifies a transcript.

Bundles and manifests are written once and made read-only, in a directory the
caller chooses, so an external backup can copy them as plain files.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import lzma
import os
import stat
import tarfile
import time
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

from .agy import native_full_companion

MANIFEST_SUFFIX = ".manifest.json"
BUNDLE_SUFFIX = ".tar.xz"
RETIRED_SUFFIX = ".removed"  # appended to the manifest of a bundle that prune removed
MANIFEST_VERSION = 1
DEFAULT_MAX_BUNDLE_BYTES = 1 << 30
_CHUNK = 1 << 20
# tarfile lets a mid-stream LZMAError through.
_BUNDLE_ERRORS = (OSError, EOFError, tarfile.TarError, lzma.LZMAError)


class ArchiveError(Exception):
    """A bundle could not be written or read."""


@dataclass(frozen=True)
class Member:
    path: str
    arcname: str
    size: int
    sha256: str
    mtime_ns: int
    dev: int
    ino: int
    nlink: int


@dataclass
class SealCounts:
    sealed: int = 0
    sealed_bytes: int = 0
    already_sealed: int = 0
    too_recent: int = 0
    changed: int = 0
    unreadable: int = 0


@dataclass
class SealResult(SealCounts):
    """Counts of transcripts, and apart from them of the files kept beside them."""

    bundles: list[Path] = field(default_factory=list)
    session_files: SealCounts = field(default_factory=SealCounts)


def sealed_versions(out_dir: Path) -> set[tuple[str, int, int, int]]:
    """``(path, size, mtime_ns, ino)`` of every member listed in a manifest in *out_dir*.

    A transcript that was appended to after sealing has a new size or mtime, so
    it is no longer covered and is sealed again. So is one copied back to the
    same path with its mtime kept (``rsync -a``, a restore): the index reads it
    under a new inode, and only a member with that inode can archive its rows.
    """
    found: set[tuple[str, int, int, int]] = set()
    if not out_dir.is_dir():
        return found
    for manifest in sorted(out_dir.glob(f"*{MANIFEST_SUFFIX}")):
        for key in ("members", "session_files"):
            found.update((m.path, m.size, m.mtime_ns, m.ino) for m in read_manifest(manifest, key))
    return found


def _files_beside(transcripts: Iterable[Path], counts: SealCounts) -> set[Path]:
    """Files harnesses keep with the sessions of *transcripts* that discovery does not list.

    - Claude Code: ``<session-id>/`` beside ``<session-id>.jsonl``, with subagent
      and workflow transcripts and large tool results.
    - gptme: the rest of the session directory, except its ``workspace``. A
      subagent is a session of its own.

    Symlinks are not followed: they lead out of the session. What cannot be
    read is counted, so that a run does not look complete when it is not.
    """

    def failed(exc: OSError) -> None:
        # Most Claude Code sessions have no directory of their own.
        if not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            counts.unreadable += 1

    dirs = {
        path.parent if path.name == "conversation.jsonl" else path.with_suffix("")
        for path in transcripts
    }
    found: set[Path] = set()
    for directory in dirs:
        if directory.is_symlink():
            continue
        for parent, subdirs, names in os.walk(directory, onerror=failed):
            if Path(parent) == directory and "workspace" in subdirs:
                subdirs.remove("workspace")
            for name in names:
                file = Path(parent, name)
                try:
                    st = file.lstat()
                except OSError as exc:
                    failed(exc)
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_size:
                    found.add(file)
    return found


def _groups(paths: Iterable[Path], result: SealResult) -> list[tuple[Path, ...]]:
    """Resolved transcript paths, each with its agy full-log companion (if any).

    The companion is part of the transcript: fields the compact log truncates
    are restored from it. So the two are sealed together, in one bundle, or
    not at all. A path that cannot be examined is counted and left out.
    """
    found: dict[Path, tuple[Path, ...]] = {}
    for listed in set(paths):
        try:
            path = listed.resolve()
            full = _companion(path)
        except (OSError, RuntimeError):  # RuntimeError: a symlink loop before Python 3.13
            result.unreadable += 1
            continue
        found[path] = (path, full) if full else (path,)
    companions = {group[1] for group in found.values() if len(group) == 2}
    return [found[path] for path in sorted(found.keys() - companions)]


def _companion(path: Path) -> Path | None:
    """The resolved agy full log of *path*, if there is one beside it."""
    companion = native_full_companion(path)
    if companion is None:
        return None
    try:
        is_file = stat.S_ISREG(companion.stat().st_mode)
    except FileNotFoundError:
        return None
    full = companion.resolve()
    return full if is_file and full != path else None


def read_manifest(manifest: Path, key: str = "members") -> list[Member]:
    """The transcripts in *manifest*, or with ``key="session_files"`` what was sealed beside them."""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if data.get("version") != MANIFEST_VERSION:
            raise ArchiveError(f"{manifest}: unsupported manifest version {data.get('version')!r}")
        # Manifests written before whole sessions were sealed have no "session_files".
        listed = data["members"] if key == "members" else data.get(key, [])
        return [Member(**m) for m in listed]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ArchiveError(f"{manifest}: unreadable manifest: {exc}") from exc


@dataclass(frozen=True)
class SealedMember:
    """A manifest member together with the bundle that holds its bytes."""

    bundle: Path
    member: Member


def load_sealed(dirs: Iterable[Path]) -> dict[str, list[SealedMember]]:
    """``{original path: sealed versions}`` over every manifest in *dirs*.

    A transcript that grew after it was sealed is sealed again, so a path can
    have several versions. An unreadable manifest raises :class:`ArchiveError`: dropping it silently
    would make the sessions it covers look unbundled.
    """
    found: dict[str, list[SealedMember]] = {}
    for out_dir in dirs:
        if not out_dir.is_dir():
            raise ArchiveError(f"{out_dir}: not a directory")
        for manifest in sorted(out_dir.glob(f"*{MANIFEST_SUFFIX}")):
            bundle = manifest.with_name(manifest.name[: -len(MANIFEST_SUFFIX)] + BUNDLE_SUFFIX)
            for member in read_manifest(manifest):
                found.setdefault(member.path, []).append(SealedMember(bundle, member))
    return found


def empty_dirs(dirs: Iterable[Path]) -> list[Path]:
    """The directories in *dirs* that hold no manifest, such as an unmounted drive's mount point.

    A retired manifest counts: it shows the drive is mounted.
    """
    names = (f"*{MANIFEST_SUFFIX}", f"*{MANIFEST_SUFFIX}{RETIRED_SUFFIX}")
    return [d for d in dirs if not any(any(d.glob(name)) for name in names)]


def verify_members(bundle: Path, expected: Mapping[str, str]) -> set[str]:
    """Arcnames in *bundle* whose bytes hash to the sha256 in *expected*.

    One sequential pass over the bundle, however many members are asked for.
    A damaged bundle yields the members verified before the damage.
    """
    ok: set[str] = set()
    try:
        with tarfile.open(bundle, "r:xz") as tar:
            for info in tar:
                want = expected.get(info.name)
                handle = tar.extractfile(info) if want is not None else None
                if handle is None:
                    continue
                digest = hashlib.sha256()
                while chunk := handle.read(_CHUNK):
                    digest.update(chunk)
                if digest.hexdigest() == want:
                    ok.add(info.name)
                if len(ok) == len(expected):
                    break
    except _BUNDLE_ERRORS:
        pass
    return ok


def iter_verified(bundle: Path, expected: Mapping[str, str]) -> Iterator[tuple[str, bytes]]:
    """``(arcname, bytes)`` for each requested member whose sha256 verifies.

    One sequential pass over the bundle. A damaged bundle ends the iteration
    after the members that were fine.
    """
    seen = 0
    try:
        with tarfile.open(bundle, "r:xz") as tar:
            for info in tar:
                want = expected.get(info.name)
                handle = tar.extractfile(info) if want is not None else None
                if handle is None:
                    continue
                data = handle.read()
                if hashlib.sha256(data).hexdigest() == want:
                    yield info.name, data
                seen += 1
                if seen == len(expected):
                    break
    except _BUNDLE_ERRORS:
        return


def read_member(bundle: Path, arcname: str) -> bytes:
    """Bytes of one sealed transcript."""
    try:
        with tarfile.open(bundle, "r:xz") as tar:
            handle = tar.extractfile(arcname)
            if handle is None:
                raise ArchiveError(f"{bundle}: {arcname} is not a regular member")
            return handle.read()
    except (*_BUNDLE_ERRORS, KeyError) as exc:
        raise ArchiveError(f"{bundle}: cannot read {arcname}: {exc}") from exc


def seal(
    paths: Iterable[Path],
    out_dir: Path,
    *,
    older_than_days: float,
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES,
    now: float | None = None,
    dry_run: bool = False,
) -> SealResult:
    """Pack finished transcripts not yet in a manifest under *out_dir*.

    A transcript is finished when its mtime is older than *older_than_days*.
    A file that changes while it is being read is left out of the bundle.
    The files kept beside a transcript are sealed too, each by its own age.
    """
    if older_than_days < 0:
        raise ValueError("older_than_days must be >= 0")
    if max_bundle_bytes <= 0:
        raise ValueError("max_bundle_bytes must be > 0")
    cutoff_ns = int(((time.time() if now is None else now) - older_than_days * 86400) * 1e9)
    out_dir = out_dir.resolve()
    result = SealResult()
    if dry_run:
        _seal(paths, out_dir, result, cutoff_ns, max_bundle_bytes, dry_run=True)
        return result
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)  # transcript text: owner only
    with _seal_lock(out_dir):
        for leftover in out_dir.glob(".sessions-*.tmp"):
            leftover.unlink()  # a killed run; never published, so nothing refers to it
        _seal(paths, out_dir, result, cutoff_ns, max_bundle_bytes, dry_run=False)
    return result


@contextmanager
def _seal_lock(out_dir: Path) -> Iterator[None]:
    fd = os.open(out_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ArchiveError(f"another seal run is writing to {out_dir}") from exc
        yield
    finally:
        os.close(fd)


def _seal(
    paths: Iterable[Path],
    out_dir: Path,
    result: SealResult,
    cutoff_ns: int,
    max_bundle_bytes: int,
    *,
    dry_run: bool,
) -> None:
    done = sealed_versions(out_dir)
    batch: list[tuple[Path, ...]] = []
    batch_bytes = 0
    groups = _groups(paths, result)
    transcripts = {path for group in groups for path in group}
    beside = _files_beside(transcripts, result.session_files) - transcripts
    for group in [*groups, *((path,) for path in sorted(beside))]:
        counts = result.session_files if group[0] in beside else result
        try:
            stats = [path.stat() for path in group]
        except OSError:
            counts.unreadable += len(group)
            continue
        if all(
            (str(p), st.st_size, st.st_mtime_ns, st.st_ino) in done for p, st in zip(group, stats)
        ):
            counts.already_sealed += len(group)
            continue
        if max(st.st_mtime_ns for st in stats) >= cutoff_ns:
            counts.too_recent += len(group)
            continue
        size = sum(st.st_size for st in stats)
        if batch and batch_bytes + size > max_bundle_bytes:
            _flush(batch, beside, out_dir, result, dry_run, cutoff_ns)
            batch, batch_bytes = [], 0
        batch.append(group)
        batch_bytes += size
    if batch:
        _flush(batch, beside, out_dir, result, dry_run, cutoff_ns)


def _flush(
    batch: Sequence[tuple[Path, ...]],
    beside: Collection[Path],
    out_dir: Path,
    result: SealResult,
    dry_run: bool,
    cutoff_ns: int,
) -> None:
    if dry_run:
        for path in (p for group in batch for p in group):
            counts = result.session_files if path in beside else result
            try:
                counts.sealed_bytes += path.stat().st_size
                counts.sealed += 1
            except OSError:
                counts.unreadable += 1
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"sessions-{stamp}"
    bundle = out_dir / f"{name}{BUNDLE_SUFFIX}"
    manifest = out_dir / f"{name}{MANIFEST_SUFFIX}"
    if bundle.exists() or manifest.exists():
        raise ArchiveError(f"refusing to overwrite an existing bundle: {bundle}")
    tmp = out_dir / f".{name}{BUNDLE_SUFFIX}.tmp"
    members: list[Member] = []
    files: list[Member] = []
    manifest_tmp = out_dir / f".{manifest.name}.tmp"
    published = False
    try:
        with _open_private(tmp, "xb") as raw, tarfile.open(fileobj=raw, mode="w:xz") as tar:
            for group in batch:
                read = [_read(path, cutoff_ns) for path in group]
                good = [r for r in read if isinstance(r, tuple)]
                if len(good) < len(group):
                    counts = result.session_files if group[0] in beside else result
                    if any(isinstance(r, OSError) for r in read):
                        counts.unreadable += len(group)
                    else:
                        counts.changed += len(group)
                    continue
                for path, (st, data) in zip(group, good):
                    arcname = f"{len(members) + len(files):06d}-{path.name}"
                    member = _add(tar, path, arcname, st, data)
                    (files if path in beside else members).append(member)
            tar.close()
            raw.flush()
            os.fsync(raw.fileno())
        if not members and not files:
            tmp.unlink()
            return
        os.chmod(tmp, 0o400)
        bundle_sha256 = _sha256_file(tmp)
        manifest_text = json.dumps(
            {
                "version": MANIFEST_VERSION,
                "bundle": bundle.name,
                "bundle_sha256": bundle_sha256,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "members": [asdict(m) for m in members],
                # Not "files": prune would take a manifest for a receipt.
                "session_files": [asdict(m) for m in files],
            },
            indent=1,
        )
        _write_synced(manifest_tmp, manifest_text)
        # Two renames back to back: a kill between them can only waste space.
        os.rename(tmp, bundle)
        published = True
        os.rename(manifest_tmp, manifest)
        published = False  # the manifest owns the bundle from here on
        _fsync_dir(out_dir)
    except BaseException:
        tmp.unlink(missing_ok=True)
        manifest_tmp.unlink(missing_ok=True)
        if published:
            # A bundle with no manifest is invisible to ``sealed_versions``, so
            # the next run would pack the same files again; drop it instead.
            bundle.unlink(missing_ok=True)
        raise
    result.bundles.append(bundle)
    for counts, added in ((result, members), (result.session_files, files)):
        counts.sealed += len(added)
        counts.sealed_bytes += sum(m.size for m in added)


def _read(path: Path, cutoff_ns: int) -> tuple[os.stat_result, bytes] | OSError | None:
    """The file's stat and bytes; None if it changed while being read, or if it
    was written after the recency check that admitted it to the batch."""
    try:
        with open(path, "rb") as f:
            before = os.fstat(f.fileno())
            data = f.read()
            after = os.fstat(f.fileno())
    except OSError as exc:
        return exc
    if before.st_mtime_ns >= cutoff_ns:
        return None
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(
        data
    ) != before.st_size:
        return None
    return before, data


def _add(
    tar: tarfile.TarFile, path: Path, arcname: str, before: os.stat_result, data: bytes
) -> Member:
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    info.mtime = before.st_mtime_ns // 1_000_000_000
    info.mode = 0o444
    tar.addfile(info, io.BytesIO(data))
    return Member(
        path=str(path),
        arcname=arcname,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        mtime_ns=before.st_mtime_ns,
        dev=before.st_dev,
        ino=before.st_ino,
        nlink=before.st_nlink,
    )


def _open_private(path: Path, mode: str, **kwargs: Any) -> IO[Any]:
    """Create ``path`` exclusively with mode 0600 from the first byte.

    A plain ``open(path, "x")`` uses the umask (usually 0644), so another local
    user could read a transcript from an existing world-traversable ``--out``
    directory while the bundle is still being written.
    """
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        return os.fdopen(fd, mode.replace("x", "w"), **kwargs)
    except BaseException:
        os.close(fd)
        raise


def _write_synced(path: Path, text: str) -> None:
    with _open_private(path, "x", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path, 0o400)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
