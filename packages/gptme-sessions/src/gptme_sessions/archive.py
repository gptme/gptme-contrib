"""Seal finished session transcripts into immutable compressed bundles.

A bundle is an xz-compressed tar archive with a JSON manifest beside it. The
manifest lists every member's original path, size, sha256 and inode identity,
so a later step can verify the bundle and decide what raw files it may free.
Sealing never deletes or modifies a transcript.

Bundles and manifests are written once and made read-only, in a directory the
caller chooses, so an external backup can copy them as plain files.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import time
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .agy import native_full_companion

MANIFEST_SUFFIX = ".manifest.json"
BUNDLE_SUFFIX = ".tar.xz"
MANIFEST_VERSION = 1
DEFAULT_MAX_BUNDLE_BYTES = 1 << 30
_CHUNK = 1 << 20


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
class SealResult:
    bundles: list[Path] = field(default_factory=list)
    sealed: int = 0
    sealed_bytes: int = 0
    already_sealed: int = 0
    too_recent: int = 0
    changed: int = 0
    unreadable: int = 0


def sealed_versions(out_dir: Path) -> set[tuple[str, int, int]]:
    """``(path, size, mtime_ns)`` of every member listed in a manifest in *out_dir*.

    A transcript that was appended to after sealing has a new size or mtime, so
    it is no longer covered and is sealed again.
    """
    found: set[tuple[str, int, int]] = set()
    if not out_dir.is_dir():
        return found
    for manifest in sorted(out_dir.glob(f"*{MANIFEST_SUFFIX}")):
        found.update((m.path, m.size, m.mtime_ns) for m in read_manifest(manifest))
    return found


def _with_companions(paths: Iterable[Path]) -> dict[Path, Path | None]:
    """Resolved transcript paths, each with its agy full-log companion (if any).

    The companion is part of the transcript: fields the compact log truncates
    are restored from it, so a bundle without it loses data.
    """
    found: dict[Path, Path | None] = {}
    for path in {p.resolve() for p in paths}:
        try:
            companion = native_full_companion(path)
        except OSError:
            companion = None
        found[path] = companion.resolve() if companion and companion.is_file() else None
    for companion in [c for c in found.values() if c is not None]:
        found.setdefault(companion, None)
    return found


def read_manifest(manifest: Path) -> list[Member]:
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if data.get("version") != MANIFEST_VERSION:
            raise ArchiveError(f"{manifest}: unsupported manifest version {data.get('version')!r}")
        return [Member(**m) for m in data["members"]]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ArchiveError(f"{manifest}: unreadable manifest: {exc}") from exc


def read_member(bundle: Path, arcname: str) -> bytes:
    """Bytes of one sealed transcript."""
    try:
        with tarfile.open(bundle, "r:xz") as tar:
            handle = tar.extractfile(arcname)
            if handle is None:
                raise ArchiveError(f"{bundle}: {arcname} is not a regular member")
            return handle.read()
    except (OSError, tarfile.TarError, KeyError) as exc:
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
    """
    if older_than_days < 0:
        raise ValueError("older_than_days must be >= 0")
    if max_bundle_bytes <= 0:
        raise ValueError("max_bundle_bytes must be > 0")
    cutoff_ns = int(((time.time() if now is None else now) - older_than_days * 86400) * 1e9)
    out_dir = out_dir.resolve()
    result = SealResult()
    done = sealed_versions(out_dir)
    batch: list[Path] = []
    batch_bytes = 0
    companions = _with_companions(paths)
    for path in sorted(companions):
        try:
            st = path.stat()
        except OSError:
            result.unreadable += 1
            continue
        if (str(path), st.st_size, st.st_mtime_ns) in done:
            result.already_sealed += 1
            continue
        newest_ns = st.st_mtime_ns
        companion = companions[path]
        if companion is not None:
            try:
                newest_ns = max(newest_ns, companion.stat().st_mtime_ns)
            except OSError:
                pass
        if newest_ns >= cutoff_ns:
            result.too_recent += 1
            continue
        if batch and batch_bytes + st.st_size > max_bundle_bytes:
            _flush(batch, out_dir, result, dry_run)
            batch, batch_bytes = [], 0
        batch.append(path)
        batch_bytes += st.st_size
    if batch:
        _flush(batch, out_dir, result, dry_run)
    return result


def _flush(batch: Sequence[Path], out_dir: Path, result: SealResult, dry_run: bool) -> None:
    if dry_run:
        for path in batch:
            try:
                result.sealed_bytes += path.stat().st_size
                result.sealed += 1
            except OSError:
                result.unreadable += 1
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"sessions-{stamp}"
    bundle = out_dir / f"{name}{BUNDLE_SUFFIX}"
    manifest = out_dir / f"{name}{MANIFEST_SUFFIX}"
    if bundle.exists() or manifest.exists():
        raise ArchiveError(f"refusing to overwrite an existing bundle: {bundle}")
    tmp = out_dir / f".{name}{BUNDLE_SUFFIX}.tmp"
    members: list[Member] = []
    published = False
    try:
        with open(tmp, "xb") as raw, tarfile.open(fileobj=raw, mode="w:xz") as tar:
            for i, path in enumerate(batch):
                member = _add(tar, path, f"{i:06d}-{path.name}")
                if member is None:
                    result.changed += 1
                elif isinstance(member, OSError):
                    result.unreadable += 1
                else:
                    members.append(member)
            tar.close()
            raw.flush()
            os.fsync(raw.fileno())
        if not members:
            tmp.unlink()
            return
        os.chmod(tmp, 0o444)
        bundle_sha256 = _sha256_file(tmp)
        manifest_text = json.dumps(
            {
                "version": MANIFEST_VERSION,
                "bundle": bundle.name,
                "bundle_sha256": bundle_sha256,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "members": [asdict(m) for m in members],
            },
            indent=1,
        )
        os.rename(tmp, bundle)
        published = True
        _write_once(manifest, manifest_text)
        published = False  # the manifest owns the bundle from here on
        _fsync_dir(out_dir)
    except BaseException:
        tmp.unlink(missing_ok=True)
        if published:
            # A bundle with no manifest is invisible to ``sealed_versions``, so
            # the next run would pack the same files again; drop it instead.
            bundle.unlink(missing_ok=True)
        raise
    result.bundles.append(bundle)
    result.sealed += len(members)
    result.sealed_bytes += sum(m.size for m in members)


def _add(tar: tarfile.TarFile, path: Path, arcname: str) -> Member | OSError | None:
    """Add *path* to *tar*; None if it changed while being read."""
    try:
        with open(path, "rb") as f:
            before = os.fstat(f.fileno())
            data = f.read()
            after = os.fstat(f.fileno())
    except OSError as exc:
        return exc
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(
        data
    ) != before.st_size:
        return None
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


def _write_once(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with open(tmp, "x", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o444)
        os.rename(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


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
