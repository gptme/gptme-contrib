"""Streaming document processor for efficient handling of large documents."""

import logging
from pathlib import Path
from collections.abc import Generator

import tiktoken

logger = logging.getLogger(__name__)


def check_chunk_config(chunk_size: int, chunk_overlap: int) -> None:
    """Raise ValueError unless ``0 <= chunk_overlap < chunk_size``.

    A negative overlap would skip text between chunks.
    """
    if chunk_size <= 0:
        raise ValueError(f"Chunk size must be positive (got {chunk_size})")
    if chunk_overlap < 0:
        raise ValueError(f"Chunk overlap must not be negative (got {chunk_overlap})")
    if chunk_overlap >= chunk_size:
        raise ValueError(
            f"Chunk overlap must be less than chunk size (got overlap {chunk_overlap}, size {chunk_size})"
        )


class DocumentProcessor:
    """Process documents in a streaming fashion to manage memory efficiently."""

    def __init__(
        self,
        chunk_size: int = 1000,
        chunk_overlap: int = 200,
        max_chunks: int | None = None,
        encoding_name: str = "cl100k_base",
    ):
        """Initialize the document processor.

        Args:
            chunk_size: Maximum number of tokens per chunk
            chunk_overlap: Number of tokens to overlap between chunks
            max_chunks: Maximum number of chunks to process (None for unlimited)
            encoding_name: Name of the tiktoken encoding to use
        """
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.max_chunks = max_chunks
        self.encoding = tiktoken.get_encoding(encoding_name)

    def process_text(
        self,
        text: str,
        metadata: dict | None = None,
    ) -> Generator[dict, None, None]:
        """Process text into chunks with metadata.

        Args:
            text: Text to process
            metadata: Optional metadata to include with each chunk

        Yields:
            Dict containing chunk text and metadata
        """
        # Skip empty text
        if not text.strip():
            return

        # Outside the try: a bad configuration is the caller's error, not a
        # reason to fall back to one chunk holding the whole text.
        check_chunk_config(self.chunk_size, self.chunk_overlap)

        try:
            # Encode text to tokens. Special tokens such as "<|endoftext|>" are
            # ordinary text in a document; by default tiktoken raises on them.
            tokens = self.encoding.encode(text, disallowed_special=())

            # If text is short enough, yield as single chunk
            if len(tokens) <= self.chunk_size:
                yield {
                    "text": text,
                    "metadata": {
                        **(metadata or {}),
                        "chunk_index": 0,
                        "token_count": len(tokens),
                        "total_chunks": 1,
                        "chunk_start": 0,
                        "chunk_end": len(tokens),
                    },
                }
                return

            # Compute every chunk span first: the final chunk stops at the end
            # of the text and boundary adjustments move the cut points, so
            # total_chunks is only known once all spans are chosen.
            spans: list[tuple[int, int]] = []
            chunk_start = 0

            def at_char_boundary(i: int) -> bool:
                # A byte-level BPE token can end partway through a multi-byte
                # UTF-8 character. Position i is safe to cut at when token i
                # does not start with a continuation byte (0b10xxxxxx).
                if i <= 0 or i >= len(tokens):
                    return True
                first = self.encoding.decode_single_token_bytes(tokens[i])[:1]
                return not first or (first[0] & 0xC0) != 0x80

            while chunk_start < len(tokens):
                # Calculate chunk end, pulled back to a character boundary
                # (unless that would leave the chunk empty).
                chunk_end = min(chunk_start + self.chunk_size, len(tokens))
                end = chunk_end
                while end > chunk_start + 1 and not at_char_boundary(end):
                    end -= 1
                if at_char_boundary(end):
                    chunk_end = end
                else:
                    # A single character spans more than the chunk: extend.
                    while chunk_end < len(tokens) and not at_char_boundary(chunk_end):
                        chunk_end += 1

                spans.append((chunk_start, chunk_end))

                # Calculate next chunk start
                if chunk_end == len(tokens):
                    # If we've reached the end, we're done
                    break

                # Move forward by at least one token, considering overlap
                next_start = chunk_start + max(1, self.chunk_size - self.chunk_overlap)
                next_start = min(next_start, chunk_end)
                # Start on a character boundary: step back into the overlap,
                # or forward if that would not make progress.
                start = next_start
                while start > chunk_start + 1 and not at_char_boundary(start):
                    start -= 1
                if not at_char_boundary(start):
                    start = next_start
                    while start < chunk_end and not at_char_boundary(start):
                        start += 1
                chunk_start = min(start, len(tokens) - 1)

                # Check max chunks limit
                if self.max_chunks and len(spans) >= self.max_chunks:
                    break

            for chunk_index, (span_start, span_end) in enumerate(spans):
                chunk_tokens = tokens[span_start:span_end]
                chunk_text = self.encoding.decode(chunk_tokens)

                logger.debug(
                    f"Creating chunk {chunk_index} with {len(chunk_tokens)} tokens, "
                    f"{len(chunk_text)} chars, {chunk_text[:50]}..."
                )

                yield {
                    "text": chunk_text,
                    "metadata": {
                        **(metadata or {}),
                        "chunk_index": chunk_index,
                        "token_count": len(chunk_tokens),
                        "total_chunks": len(spans),
                        "chunk_start": span_start,
                        "chunk_end": span_end,
                        "is_chunk": True,
                    },
                }

        except Exception as e:
            logger.error(f"Error processing text: {e}")
            # Yield the entire text as a single chunk if processing fails
            yield {
                "text": text,
                "metadata": {
                    **(metadata or {}),
                    "chunk_index": 0,
                    "token_count": len(text),
                    "total_chunks": 1,
                    "chunk_start": 0,
                    "chunk_end": len(text),
                    "error": str(e),
                },
            }

    def is_binary_file(self, file_path: Path) -> bool:
        """Check if a file is binary.

        Args:
            file_path: Path to the file

        Returns:
            True if the file appears to be binary
        """
        # Check file extension first
        if self.is_binary_content(file_path, b""):
            return True

        # Read first chunk and check for null bytes
        try:
            with open(file_path, "rb") as f:
                return self.is_binary_content(file_path, f.read(1024))
        except OSError:
            return True

    @staticmethod
    def is_binary_content(file_path: Path, data: bytes) -> bool:
        """Like ``is_binary_file``, for a file whose bytes were already read."""
        binary_extensions = {".db", ".sqlite3", ".bin", ".pyc", ".so", ".dll", ".exe"}
        return file_path.suffix.lower() in binary_extensions or b"\x00" in data[:1024]

    def process_file(
        self,
        file_path: str | Path,
        metadata: dict | None = None,
        encoding: str = "utf-8",
    ) -> Generator[dict, None, None]:
        """Process a file in chunks.

        Args:
            file_path: Path to the file
            metadata: Optional metadata to include with each chunk
            encoding: File encoding

        Yields:
            Dict containing chunk text and metadata
        """
        path = Path(file_path)

        # Skip binary files
        if self.is_binary_file(path):
            return

        file_metadata = {
            "filename": path.name,
            "file_path": str(path.absolute()),
            "file_type": path.suffix.lstrip("."),
            **(metadata or {}),
        }

        try:
            # Read the entire file content
            content = path.read_text(encoding=encoding)

            # Skip empty files
            if not content.strip():
                return

            # Process the content
            yield from self.process_text(content, file_metadata)
        except UnicodeDecodeError:
            # Skip files that can't be decoded as text
            return

    def estimate_token_count(self, text: str) -> int:
        """Estimate the number of tokens in a text.

        Args:
            text: Text to estimate

        Returns:
            Estimated number of tokens
        """
        return len(self.encoding.encode(text, disallowed_special=()))

    def estimate_chunks(self, token_count: int) -> int:
        """Estimate the number of chunks for a given token count.

        Args:
            token_count: Number of tokens

        Returns:
            Estimated number of chunks
        """
        check_chunk_config(self.chunk_size, self.chunk_overlap)

        effective_chunk_size = self.chunk_size - self.chunk_overlap
        chunks = (token_count + effective_chunk_size - 1) // effective_chunk_size

        if self.max_chunks:
            chunks = min(chunks, self.max_chunks)

        return chunks

    def get_optimal_chunk_size(
        self,
        target_chunks: int,
        token_count: int,
        min_chunk_size: int = 100,
    ) -> int:
        """Calculate optimal chunk size to achieve target number of chunks.

        Args:
            target_chunks: Desired number of chunks
            token_count: Total number of tokens
            min_chunk_size: Minimum chunk size

        Returns:
            Optimal chunk size
        """
        if target_chunks <= 0:
            raise ValueError("Target chunks must be positive")

        # Calculate base chunk size
        base_size = token_count // target_chunks

        # Adjust for overlap
        if self.chunk_overlap > 0:
            # Solve: (token_count) / (chunk_size - overlap) = target_chunks
            adjusted_size = (token_count // target_chunks) + self.chunk_overlap
        else:
            adjusted_size = base_size

        # Ensure minimum size
        return max(adjusted_size, min_chunk_size)
