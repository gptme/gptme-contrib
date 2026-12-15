"""POSIX receipt storage anchored to a verified directory descriptor."""

from __future__ import annotations

import json
import os
import re
import stat
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any


def open_receipt_directory(path: Path) -> int:
    """Walk without following links; reject replaceable ancestor directories.

    Root-owned sticky directories such as /tmp are safe ancestors: other users
    cannot rename our entries there. Never chmod ancestors. The final directory
    must belong to this uid and is tightened to 0700, preserving legacy receipts.
    """
    path = Path(os.path.abspath(path))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for index, name in enumerate(path.parts[1:]):
            parent = os.fstat(fd)
            if parent.st_uid not in (0, os.getuid()) or (
                parent.st_mode & 0o022
                and not (parent.st_uid == 0 and parent.st_mode & stat.S_ISVTX)
            ):
                raise PermissionError(f"unsafe receipt ancestor of {path}")
            try:
                os.mkdir(name, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if index == len(path.parts) - 2:
                info = os.fstat(fd)
                if info.st_uid != os.getuid():
                    raise PermissionError(
                        f"receipt directory {path} is not owned by this user"
                    )
                os.fchmod(fd, 0o700)
        if path == Path("/"):
            raise PermissionError("root is not a receipt directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_receipts(
    fd: int, *, skip_non_objects: bool = False
) -> Iterator[dict[str, Any]]:
    """Ignore links, special files, foreign owners and writable receipt files."""
    for name in sorted(os.listdir(fd)):
        if not (name.startswith("req-") and name.endswith(".json")):
            continue
        try:
            file_fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=fd,
            )
            try:
                handle = os.fdopen(file_fd, "r", encoding="utf-8")
            except BaseException:
                # fdopen does not take ownership when construction fails (for
                # example for a directory named req-*.json).
                os.close(file_fd)
                raise
            with handle:
                info = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o022
                    or info.st_nlink != 1
                ):
                    continue
                loaded = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(loaded, dict):
            if skip_non_objects:
                continue
            raise ValueError("receipt must be a JSON object")
        yield loaded


def validate_request_id(request_id: str) -> None:
    """Require a single filename component before admission or disk access."""
    if (
        not request_id
        or Path(request_id).name != request_id
        or request_id in (".", "..")
        or "\x00" in request_id
    ):
        raise ValueError("invalid receipt request id")


def write_receipt(fd: int, request_id: str, payload: str) -> None:
    """Atomically replace a receipt, entirely relative to the anchored fd."""
    validate_request_id(request_id)
    write_receipt_file(fd, f"{request_id}.json", payload)


def write_receipt_file(fd: int, name: str, payload: str) -> None:
    """Atomically replace *name* (a validated single component) under *fd*."""
    tmp = f".{name}.{uuid.uuid4().hex}.tmp"
    file_fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=fd,
    )
    try:
        with os.fdopen(file_fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        try:
            os.unlink(tmp, dir_fd=fd)
        except FileNotFoundError:
            pass


_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def write_snapshot(fd: int, sha256_hex: str, text: str) -> bool:
    """Write ``<sha>.md`` once, relative to the anchored fd; False if present.

    The name is the sha256 of the content, so an existing regular file owned
    by this user already holds the same text and is kept as-is.
    """
    if not _SHA256_HEX.fullmatch(sha256_hex):
        raise ValueError("invalid snapshot sha256")
    name = f"{sha256_hex}.md"
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
            return False
    write_receipt_file(fd, name, text)
    return True
