"""Read session files that a harness may have compressed.

Codex CLI stores older rollouts as ``rollout-*.jsonl.zst``. Discovery,
transcript reads and the index all go through this module, so a compressed
rollout behaves like a plain one and keeps its identity when Codex rewrites it
from ``.jsonl`` to ``.jsonl.zst``.

Decompression prefers the ``zstandard`` package and falls back to the ``zstd``
CLI. When neither is available, :func:`decompressor_available` reports it so
callers can say how many sessions were skipped instead of dropping them
silently.
"""

from __future__ import annotations

import io
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

COMPRESSED_SUFFIX = ".zst"

#: Globs for a Codex rollout, plain and compressed.
CODEX_ROLLOUT_PATTERNS = ("*.jsonl", "*.jsonl.zst")


class DecompressorUnavailable(RuntimeError):
    """Raised when a compressed session cannot be read for lack of a decompressor."""


def is_compressed(path: Path) -> bool:
    """Whether *path* is a zstd-compressed session file."""
    return path.name.endswith(COMPRESSED_SUFFIX)


def session_stem(path: Path) -> str:
    """The session stem without the compression suffix.

    ``rollout-...-<id>.jsonl.zst`` yields the same stem as the plain file, so a
    session keeps its name after Codex compresses it.
    """
    name = path.name[: -len(COMPRESSED_SUFFIX)] if is_compressed(path) else path.name
    return Path(name).stem


def _decompress_with_cli(data: bytes) -> bytes:
    if shutil.which("zstd") is None:
        raise DecompressorUnavailable(
            "cannot read a .jsonl.zst session: install the 'zstandard' package or the 'zstd' CLI"
        )
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["zstd", "-dc"],
        input=data,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise DecompressorUnavailable(
            f"zstd failed to decompress session data: {result.stderr.decode('utf-8', 'replace').strip()}"
        )
    return result.stdout


def decompress(data: bytes) -> bytes:
    """Decompress zstd *data*, preferring the Python package over the CLI."""
    try:
        import zstandard
    except ImportError:
        return _decompress_with_cli(data)
    with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data)) as reader:
        return reader.read()


def decompressor_available() -> bool:
    """Whether a compressed session can be decompressed on this host."""
    try:
        import zstandard  # noqa: F401
    except ImportError:
        return shutil.which("zstd") is not None
    return True


def read_session_bytes(path: Path) -> bytes:
    """Read a session file, decompressing it when it is ``.jsonl.zst``."""
    data = path.read_bytes()
    return decompress(data) if is_compressed(path) else data


def read_session_head(path: Path, limit: int) -> bytes:
    """Read at most *limit* bytes from the start of a session file.

    A plain rollout is read with a bounded read, so a huge file costs one
    buffer of *limit*. A compressed one is decompressed from the front and cut
    at *limit*, so the decompressed bytes beyond the bound are never held.
    """
    if not is_compressed(path):
        with path.open("rb") as fh:
            return fh.read(limit)
    try:
        import zstandard
    except ImportError:
        return _decompress_with_cli(path.read_bytes())[:limit]
    with path.open("rb") as fh:
        with zstandard.ZstdDecompressor().stream_reader(fh) as reader:
            return reader.read(limit)


@contextmanager
def open_session_text(path: Path) -> Iterator[TextIO]:
    """Open a session file as text, decompressing it when it is ``.jsonl.zst``."""
    if not is_compressed(path):
        with path.open(encoding="utf-8") as fh:
            yield fh
        return
    data = read_session_bytes(path)
    with io.StringIO(data.decode("utf-8")) as fh:
        yield fh
