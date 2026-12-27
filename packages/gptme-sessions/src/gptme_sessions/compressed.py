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
import signal
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, TextIO

COMPRESSED_SUFFIX = ".zst"

#: Globs for a Codex rollout, plain and compressed.
CODEX_ROLLOUT_PATTERNS = ("*.jsonl", "*.jsonl.zst")


class DecompressorUnavailable(RuntimeError):
    """Raised when no decompressor is available or decompression fails."""


def is_compressed(path: Path) -> bool:
    """Whether *path* is a zstd-compressed session file."""
    return path.name.endswith(COMPRESSED_SUFFIX)


def other_form(path: str) -> str:
    """The path the same rollout has in its other form, compressed or plain.

    Codex replaces ``X.jsonl`` by ``X.jsonl.zst`` when it is old, and writes the
    plain file again, dropping the compressed one, to resume the session.
    """
    plain = path.removesuffix(COMPRESSED_SUFFIX)
    return plain if plain != path else path + COMPRESSED_SUFFIX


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
    try:
        with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(data)) as reader:
            return bytes(reader.read())
    except zstandard.ZstdError as exc:
        raise DecompressorUnavailable(f"zstd failed to decompress session data: {exc}") from exc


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
    with _open_compressed(path) as reader:
        head = bytearray()
        while len(head) < limit:
            chunk = reader.read(limit - len(head))
            if not chunk:
                break
            head.extend(chunk)
        return bytes(head)


@contextmanager
def _open_compressed(path: Path) -> Iterator[IO[bytes]]:
    """Stream a compressed file; closing early must also reap the CLI child."""
    try:
        import zstandard
    except ImportError:
        executable = shutil.which("zstd")
        if executable is None:
            raise DecompressorUnavailable(
                "cannot read a .jsonl.zst session: install the 'zstandard' package or the 'zstd' CLI"
            ) from None
        # A file for stderr avoids a full pipe deadlocking a reader of stdout.
        with path.open("rb") as source, tempfile.TemporaryFile() as errors:
            with subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                [executable, "-dc"], stdin=source, stdout=subprocess.PIPE, stderr=errors
            ) as process:
                assert process.stdout is not None
                try:
                    yield process.stdout
                finally:
                    # Early metadata returns close the pipe, unblocking the writer.
                    process.stdout.close()
                    code = process.wait()
                if code not in (0, -getattr(signal, "SIGPIPE", 13)):
                    errors.seek(0)
                    raise DecompressorUnavailable(
                        f"zstd failed to decompress session data: {errors.read().decode('utf-8', 'replace').strip()}"
                    )
        return
    try:
        with path.open("rb") as source:
            with zstandard.ZstdDecompressor().stream_reader(source) as reader:
                yield reader
    except zstandard.ZstdError as exc:
        raise DecompressorUnavailable(f"zstd failed to decompress session data: {exc}") from exc


@contextmanager
def open_session_text(path: Path) -> Iterator[TextIO]:
    """Open a session file as text, decompressing it when it is ``.jsonl.zst``."""
    if not is_compressed(path):
        with path.open(encoding="utf-8") as fh:
            yield fh
        return
    with _open_compressed(path) as reader:
        with io.TextIOWrapper(reader, encoding="utf-8") as fh:
            yield fh
