#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Check a worker's saved file or receive it from stdin without overwriting."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO


def receipt(path: Path, job: str) -> tuple[int, str]:
    """Use only the expected job's terminal receipt. Never take paths from it."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular receipt file.")
    with path.open("rb") as source:
        raw = source.read(65_537)
    if len(raw) > 65_536:
        raise ValueError("Receipt exceeds 64 KiB.")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Expected a JSON receipt.") from exc
    if not job.strip() or not isinstance(data, dict) or data.get("id") != job:
        raise ValueError("Wrong job ID.")
    if data.get("status") != "succeeded":
        raise ValueError("Check the original job for completion.")
    size, digest = data.get("bytes"), data.get("sha256")
    if type(size) is not int or size < 0:
        raise ValueError("Expected a nonnegative byte count.")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-fA-F]{64}", digest):
        raise ValueError("Expected a SHA-256 hex digest.")
    return size, digest.lower()


def verify(
    source: BinaryIO,
    size: int,
    digest: str,
    write: Callable[[bytes], int] | None = None,
) -> None:
    remaining = size
    actual = hashlib.sha256()
    # Read one byte past the claimed size to detect an overlong stream.
    while chunk := source.read(min(remaining + 1, 64 * 1024)):
        remaining -= len(chunk)
        if remaining < 0:
            raise ValueError("Output exceeds the expected size.")
        actual.update(chunk)
        if write is not None and write(chunk) != len(chunk):
            raise ValueError("Incomplete write. Check available space.")
    if remaining or actual.hexdigest() != digest:
        raise ValueError("Output does not match the receipt.")


def receive(path: Path, size: int, digest: str, save: bool) -> str:
    if save:
        if sys.stdin.isatty():
            raise ValueError("Pipe the worker's output into --save.")
        with NamedTemporaryFile(dir=path.parent, prefix=".job-output-") as tmp:
            verify(sys.stdin.buffer, size, digest, tmp.write)
            tmp.flush()
            try:
                # Same filesystem, atomic creation. Never replace another writer.
                os.link(tmp.name, path)
                return "saved"
            except FileExistsError:
                pass  # A retry is successful only if the existing bytes match.

    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("Expected a regular output file.")
        with path.open("rb") as source:
            verify(source, size, digest)
    except FileNotFoundError as exc:
        raise ValueError(
            "File missing. Retrieve it from the same job with --save."
        ) from exc
    return "verified"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "receipt", type=Path, help="trusted JSON with id, status, bytes and sha256"
    )
    parser.add_argument("output", type=Path, help="local file to check")
    parser.add_argument("--id", required=True, help="expected job ID")
    parser.add_argument(
        "--save", action="store_true", help="save verified stdin if the file is missing"
    )
    args = parser.parse_args()
    try:
        size, digest = receipt(args.receipt, args.id)
        result = receive(args.output, size, digest, args.save)
    except (OSError, ValueError) as exc:
        print(exc.strerror if isinstance(exc, OSError) else exc, file=sys.stderr)
        return 1
    print(json.dumps({"result": result, "bytes": size}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
