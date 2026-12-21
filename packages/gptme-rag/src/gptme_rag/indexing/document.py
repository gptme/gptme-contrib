import errno
import hashlib
import os
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .document_processor import DocumentProcessor


class PathEscapedRootsError(OSError):
    """The file that was opened is not inside any allowed root."""


def _read_within_roots(path: Path, allowed_roots: Sequence[Path]) -> tuple[bytes, float]:
    """Read ``path`` and its mtime, checking the opened file against the roots.

    The check binds to the descriptor, not the name, so a link swapped in
    after an earlier path check cannot redirect the read: the leaf is opened
    with ``O_NOFOLLOW``, and where ``/proc/self/fd`` exists the descriptor's
    real path is compared against ``allowed_roots`` (catching a swapped
    parent directory too).
    """
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as e:
        # FreeBSD reports EMLINK, not ELOOP, for O_NOFOLLOW on a symlink.
        if e.errno in (errno.ELOOP, errno.EMLINK):
            raise PathEscapedRootsError(e.errno, "path became a symlink", str(path)) from e
        raise
    with os.fdopen(fd, "rb") as f:
        fd_link = Path(f"/proc/self/fd/{fd}")
        if fd_link.exists():
            opened = Path(os.readlink(fd_link))
            if not any(opened.is_relative_to(root) for root in allowed_roots):
                raise PathEscapedRootsError(
                    errno.EXDEV, f"opened file resolves to {opened}", str(path)
                )
        mtime = os.fstat(f.fileno()).st_mtime
        return f.read(), mtime


def xml_file(lang: str, code: str) -> str:
    return f"<file lang='{lang}'>\n{code}\n</file>"


def md_codeblock(lang: str, code: str) -> str:
    """Format a code block for Markdown."""
    return f"```{lang}\n{code}\n```"


@dataclass
class Document:
    """Represents a document to be indexed."""

    content: str
    metadata: dict[str, Any]
    source_path: Path | None = None
    doc_id: str | None = None
    embedding: list[float] | None = None
    last_modified: datetime | None = None
    chunk_index: int | None = None

    @classmethod
    def from_file(
        cls,
        path: Path,
        processor: DocumentProcessor | None = None,
        allowed_roots: Sequence[Path] | None = None,
    ) -> Generator["Document", None, None]:
        """Create Document(s) from a file.

        Args:
            path: Path to the file
            processor: Optional DocumentProcessor for chunking
            allowed_roots: When given, the opened file must lie inside one of
                these resolved directories, else ``PathEscapedRootsError``.

        Yields:
            Document instances, either a single document or multiple chunks
        """
        # Content hash is the primary change-detection key: it survives mtime-only
        # rewrites (git restore/checkout, worktree churn) that would otherwise force
        # a full re-embed of an unchanged file. Falls back to mtime in cli.py when a
        # stored document predates this field.
        # Read once so the stored hash and the indexed text cannot diverge if the
        # file is rewritten between a hash pass and a later content read.
        if allowed_roots is None:
            mtime = path.stat().st_mtime
            file_bytes = path.read_bytes()
        else:
            file_bytes, mtime = _read_within_roots(path, allowed_roots)
        last_modified = datetime.fromtimestamp(mtime)
        content_hash = hashlib.sha256(file_bytes).hexdigest()
        base_metadata = {
            "source": str(path),
            "filename": path.name,
            "extension": path.suffix,
            "last_modified": last_modified.isoformat(),
            "content_hash": content_hash,
        }

        if processor is None:
            # If no processor provided, create single document
            content = file_bytes.decode()
            yield cls(
                content=content,
                metadata=base_metadata.copy(),
                source_path=path,
                last_modified=last_modified,
            )
        else:
            # Skip the same files process_file would skip, but judge and chunk the
            # bytes we already hashed instead of re-reading the path: a failed
            # re-read would count as binary and drop the chunks of a good file.
            content = ""
            if not processor.is_binary_content(path, file_bytes):
                try:
                    content = file_bytes.decode()
                except UnicodeDecodeError:
                    pass
            if not content.strip():
                # Yield a tombstone so index can delete leftover chunks for a
                # file that used to have content and is now empty, binary or
                # undecodable. process_text would skip this too; without a
                # document, cli.py never sees the source and stale search hits
                # remain.
                yield cls(
                    content="",
                    metadata=base_metadata.copy(),
                    source_path=path,
                    last_modified=last_modified,
                )
                return
            # Process file in chunks. Include the source generation in each ID so
            # replacement chunks can be added before stale chunks are removed; this
            # keeps the previous generation queryable if embedding the replacement
            # fails partway through.
            base_id = f"{path.absolute()}@{content_hash}"
            file_metadata = {
                "filename": path.name,
                "file_path": str(path.absolute()),
                "file_type": path.suffix.lstrip("."),
            }
            for chunk in processor.process_text(content, file_metadata):
                # Ensure unique chunk IDs by using both index and position
                chunk_id = f"{base_id}#chunk{chunk['metadata']['chunk_index']}-{chunk['metadata']['chunk_start']}"
                # Create chunk metadata with chunk-specific fields
                chunk_metadata = {
                    **base_metadata,
                    **chunk["metadata"],
                    "is_chunk": True,  # Explicitly mark as chunk
                }
                yield cls(
                    content=chunk["text"],
                    metadata=chunk_metadata,
                    source_path=path,
                    doc_id=chunk_id,
                    last_modified=last_modified,
                    chunk_index=chunk["metadata"]["chunk_index"],
                )

    @property
    def is_chunk(self) -> bool:
        """Check if this document is a chunk of a larger document.

        Returns:
            True if this is a chunk, False otherwise
        """
        return self.chunk_index is not None or self.metadata.get("is_chunk", False)

    def get_chunk_info(self) -> tuple[int, int]:
        """Get information about the chunk.

        Returns:
            Tuple of (chunk_index, total_chunks) if this is a chunk,
            otherwise (0, 1)
        """
        if not self.is_chunk or self.chunk_index is None:
            return (0, 1)
        chunk_index = self.chunk_index  # Now we know it's not None
        total_chunks = self.metadata.get("total_chunks", chunk_index + 1)
        return (chunk_index, total_chunks)

    def format_xml(self) -> str:
        """Format the document as an XML object."""
        source = self.metadata.get("source", "unknown")
        return xml_file(source, self.content)

    def format_md(self) -> str:
        """Format the document as a Markdown code block."""
        source = self.metadata.get("source", "unknown")
        return md_codeblock(source, self.content)
