import hashlib
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from logging import Filter
from pathlib import Path
from threading import RLock, local
from typing import Any, TypeVar, cast

import chromadb
from chromadb import Collection
from chromadb.api import ClientAPI
from chromadb.api.types import QueryResult
from chromadb.config import Settings
from chromadb.errors import NotFoundError
from pathspec import GitIgnoreSpec
from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

from .._install import install_hint
from ..cache import SmartRAGCache, CacheKey, CacheEntry
from ..embeddings import (
    GenericSentenceTransformerEmbedding,
    ModernBERTEmbedding,
    ONNXMiniLMEmbedding,
    OpenRouterEmbedding,
    onnx_chunks,
    sentence_transformer_chunks,
    require_same_model,
    stored_model_error,
)
from .document import Document, PathEscapedRootsError
from .document_processor import DocumentProcessor, check_chunk_config
from .gc import _WRITER_LOCK_NAME, index_writer_lock
from .search_cache import (
    invalidate as invalidate_search_cache,
    put_if_current as put_search_cache_if_current,
    snapshot as search_cache_generation,
)


def _glob_match_path(path: str, pattern: str) -> bool:
    """Match a POSIX-style path with full git-wildmatch glob semantics."""
    return GitIgnoreSpecPattern(pattern).match_file(path) is not None


# Max entries per collection read/delete call.
_PAGE_SIZE = 1000

# Chroma's nonpersistent clients share the process-wide ephemeral system.
# Their replacement operations need one lock even across Indexer instances.
_EPHEMERAL_WRITER_LOCK = RLock()

# HuggingFace namespaces used for sentence-transformer / embedding models.
# Model names in these namespaces contain a slash but are NOT OpenRouter model names.
# Used by _looks_like_openrouter_model() as a fallback heuristic for legacy
# collections that were indexed before the embedding_backend metadata field was
# introduced (all new collections carry that field and bypass this heuristic).
#
# Includes the most common HF embedding model families so that legacy collections
# with BAAI/bge-*, intfloat/e5-*, thenlper/gte-*, etc. are not misrouted to the
# OpenRouter backend when OPENROUTER_API_KEY happens to be set.
_SENTENCE_TRANSFORMER_NAMESPACES = frozenset(
    {
        "sentence-transformers/",  # e.g. all-MiniLM-L6-v2, paraphrase-multilingual-*
        "BAAI/",  # e.g. bge-large-en-v1.5, bge-m3
        "intfloat/",  # e.g. e5-large-v2, multilingual-e5-large
        "thenlper/",  # e.g. gte-base, gte-large
        "mixedbread-ai/",  # e.g. mxbai-embed-large-v1
        "Alibaba-NLP/",  # e.g. gte-large-en-v1.5
        "hkunlp/",  # e.g. instructor-xl, instructor-base
        "jinaai/",  # e.g. jina-embeddings-v2-base-en, jina-embeddings-v3
        "nomic-ai/",  # e.g. nomic-embed-text-v1, nomic-embed-text-v1.5
        "Snowflake/",  # e.g. snowflake-arctic-embed-l, snowflake-arctic-embed-m (capital S as on HF)
        "Salesforce/",  # e.g. SFR-Embedding-Mistral, SFR-Embedding-2_R
        "WhereIsAI/",  # e.g. UAE-Large-V1
        "TaylorAI/",  # e.g. bge-micro-v2, gte-tiny
        "princeton-nlp/",  # e.g. sup-simcse-roberta-large
    }
)


def _looks_like_openrouter_model(model_name: str) -> bool:
    """Heuristic: OpenRouter model names follow 'org/model' format.

    Returns False for known sentence-transformer / HuggingFace embedding namespaces
    so that legacy collections (without embedding_backend metadata) are not misrouted
    to the OpenRouter backend when their stored model name contains a slash.

    This heuristic is only exercised for legacy collections (pre-PR code) that
    lack the ``embedding_backend`` metadata field. New collections set that field
    on every index run, so the auto-detect path picks the correct backend without
    needing this heuristic.
    """
    if "/" not in model_name:
        return False
    return not any(model_name.startswith(ns) for ns in _SENTENCE_TRANSFORMER_NAMESPACES)


@lru_cache(maxsize=256)
def _class_matcher(body: str) -> re.Pattern[str] | None:
    """Compile the body of a ``[...]`` glob class, or ``None`` if invalid.

    Mirrors ``fnmatch``: a leading ``!`` negates, a leading ``^`` or ``[`` is a
    literal, and a body the regex engine rejects makes ``fnmatch`` treat the
    ``[`` literally instead of raising.
    """
    if body.startswith("!"):
        body = "^" + body[1:]
    elif body[:1] in ("^", "["):
        body = "\\" + body
    try:
        return re.compile("[" + body + "]")
    except re.error:
        return None


def _class_end(pattern: str, start: int) -> int:
    """Index of the ``]`` closing the class opened at ``start``, or ``-1``."""
    n = len(pattern)
    j = start + 1
    if j < n and pattern[j] == "!":
        j += 1
    if j < n and pattern[j] == "]":
        # A ']' right after '[' or '[!' is a literal member (fnmatch rule).
        j += 1
    while j < n and pattern[j] != "]":
        j += 1
    return j if j < n else -1


def _segment_token_match(pattern: str, pos: int, char: str) -> int | None:
    """Match the pattern token at ``pos`` against ``char``; return the next pos."""
    token = pattern[pos]
    if token == "?":
        return pos + 1
    if token == "[":
        end = _class_end(pattern, pos)
        if end < 0:
            return pos + 1 if char == "[" else None
        matcher = _class_matcher(pattern[pos + 1 : end].replace("\\", "\\\\"))
        if matcher is None:
            return pos + 1 if char == "[" else None
        return end + 1 if matcher.match(char) else None
    return pos + 1 if token == char else None


def _segment_match(pattern: str, text: str) -> bool:
    """Match one path segment against ``*``, ``?`` and ``[...]``.

    Greedy two-pointer matching, so a pathological pattern cannot trigger the
    exponential backtracking a translated regex would.
    """
    p = t = 0
    star = -1
    mark = 0
    while t < len(text):
        if p < len(pattern) and pattern[p] == "*":
            star = p
            mark = t
            p += 1
            continue
        advanced = _segment_token_match(pattern, p, text[t]) if p < len(pattern) else None
        if advanced is not None:
            p = advanced
            t += 1
        elif star >= 0:
            mark += 1
            t = mark
            p = star + 1
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def _split_segments(pattern: str) -> list[str]:
    """Split a glob on ``/``, leaving separators inside ``[...]`` alone."""
    parts: list[str] = []
    start = i = 0
    while i < len(pattern):
        if pattern[i] == "[":
            end = _class_end(pattern, i)
            i = end + 1 if end >= 0 else i + 1
            continue
        if pattern[i] == "/":
            parts.append(pattern[start:i])
            start = i + 1
        i += 1
    parts.append(pattern[start:])
    return parts


def _segment_glob_match(path: str, pattern: str) -> bool:
    """Match ``path`` against a glob whose ``*``/``?`` stay in one segment.

    ``**`` as a whole segment matches zero or more directories, ``[...]`` is a
    character class (``[!...]`` negated), and unlike ``fnmatch``,
    ``src/*.py`` does not match ``src/sub/x.py``.
    """
    if pattern.endswith("/") and not path.endswith("/"):
        return False
    pattern_parts = _split_segments(pattern)
    path_parts = path.split("/")
    i = j = 0
    star_j = -1
    star_i = 0
    while i < len(path_parts):
        if j < len(pattern_parts) and pattern_parts[j] == "**":
            star_j = j
            star_i = i
            j += 1
        elif j < len(pattern_parts) and _segment_match(pattern_parts[j], path_parts[i]):
            i += 1
            j += 1
        elif star_j >= 0:
            star_i += 1
            i = star_i
            j = star_j + 1
        else:
            return False
    while j < len(pattern_parts) and pattern_parts[j] == "**":
        j += 1
    return j == len(pattern_parts)


class ChromaDBFilter(Filter):
    """Filter out expected ChromaDB warnings about existing IDs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.WARNING:
            # Filter out specific ChromaDB warnings about existing IDs
            if record.name.startswith("chromadb.segment.impl"):
                msg = record.getMessage()
                if "existing embedding ID" in msg:
                    return False
        return True


# Add filter to ChromaDB loggers
for logger_name in [
    "chromadb.segment.impl.metadata.sqlite",
    "chromadb.segment.impl.vector.local_persistent_hnsw",
]:
    logging.getLogger(logger_name).addFilter(ChromaDBFilter())


logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Patterns always ignored when falling back to .gitignore in a non-git directory.
# Kept separate from the global/ancestor rules so no negation can re-include them.
_ALWAYS_IGNORED = GitIgnoreSpec.from_lines([".git", "*.sqlite3", "*.db"])


def _compile_ignore_lines(lines: list[str], source: Path) -> GitIgnoreSpec:
    """Compile ignore rules, skipping lines pathspec rejects, as git does."""
    valid: list[str] = []
    for line in lines:
        # pathspec collapses ``abc/**/`` to ``abc/``, excluding abc itself.
        # Git means directories *below* abc; require one descendant component.
        if line.endswith("/**/"):
            line = line[:-1] + "/*/"
        try:
            GitIgnoreSpec.from_lines([line])
        except (ValueError, re.error) as e:
            logger.warning(f"Skipping invalid ignore pattern {line!r} in {source}: {e}")
        else:
            valid.append(line)
    return GitIgnoreSpec.from_lines(valid)


QueryEmbeddings = list[Sequence[float]]


def get_client(settings: Settings | None = None) -> ClientAPI:
    """Create a new ChromaDB client with the given settings."""
    if settings is None:
        settings = Settings(
            allow_reset=True,
            is_persistent=False,
            anonymized_telemetry=False,
        )
    return chromadb.Client(settings)


def get_collection(client: ClientAPI, name: str, embedding_function=None) -> Collection:
    """Get or create a collection with consistent ID."""
    try:
        # Try to get existing collection
        return client.get_collection(name=name, embedding_function=embedding_function)
    except (ValueError, NotFoundError):
        # Create if it doesn't exist (chromadb 1.x may raise NotFoundError)
        return client.create_collection(
            name=name,
            metadata={"hnsw:space": "cosine"},
            embedding_function=embedding_function,
        )


def _overlap_near(left: str, right: str, expected: int) -> str:
    """Suffix of ``left`` that prefixes ``right``, closest to ``expected`` chars.

    Repetitive text matches at many lengths, so the longest match can swallow a
    whole chunk. Only lengths up to twice the expected overlap are considered,
    and never all of ``right`` (every chunk adds new text). With no match,
    nothing is dropped.
    """
    limit = min(len(left), len(right) - 1, 2 * expected)
    for size in sorted(range(1, limit + 1), key=lambda n: (abs(n - expected), n)):
        if left.endswith(right[:size]):
            return right[:size]
    return ""


def _int_or_none(value: Any) -> int | None:
    # bool is an int subclass but never a valid position.
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _chunk_start(chunk: Document) -> int | None:
    """Token offset where ``chunk`` starts.

    Recorded as ``chunk_start`` metadata, and also encoded in the chunk id
    ("<base_id>#chunk<i>-<start>") for entries whose metadata lacks it.
    """
    start = _int_or_none(chunk.metadata.get("chunk_start"))
    if start is not None:
        return start
    match = re.search(r"#chunk\d+-(\d+)$", chunk.doc_id or "")
    return int(match.group(1)) if match else None


def _is_tombstone(doc: Document) -> bool:
    """True for the content-less marker from_file yields for a file with no text."""
    return not doc.is_chunk and not (doc.content or "").strip()


def _utf8_representable_paths(paths: Iterable[Path]) -> list[Path]:
    """Drop paths that cannot round-trip through UTF-8.

    ``os.fsdecode`` maps undecodable bytes to lone surrogates, which Chroma
    rejects as a metadata filter value. Callers skip those files instead of
    aborting the whole directory.
    """
    kept = []
    for path in paths:
        try:
            str(path).encode("utf-8")
        except UnicodeEncodeError:
            logger.warning("Skipping file with a non-UTF-8 name: %r", str(path))
            continue
        kept.append(path)
    return kept


class Indexer:
    """Handles document indexing and embedding storage."""

    processor: DocumentProcessor
    is_persistent: bool = False
    persist_directory: Path | None
    embedding_function: Any
    cache: SmartRAGCache
    # Bumped by search_cache.invalidate; class default keeps ``object.__new__`` instances valid.
    _search_cache_generation: int = 0
    # Sentence to show the user when __init__ deleted and recreated the collection.
    recreated_reason: str | None = None

    def __init__(
        self,
        persist_directory: Path | None = None,
        collection_name: str = "default",
        chunk_size: int | None = None,
        chunk_overlap: int | None = None,
        enable_persist: bool = False,  # Default to False due to multi-threading issues
        scoring_weights: dict | None = None,
        embedding_function: str = "auto",
        device: str = "cpu",
        force_recreate: bool = False,  # Force recreation of collection
        allow_recreate: bool = True,  # If False, never delete an existing collection (safe for read-only commands)
    ):
        """Initialize the indexer.

        Args:
            persist_directory: Directory to persist the index
            collection_name: Name of the collection
            chunk_size: Size of document chunks
            chunk_overlap: Overlap between chunks
            enable_persist: Whether to persist the index
            scoring_weights: Custom weights for scoring
            embedding_function: Which embedding function to use
                ("auto", "modernbert", "minilm", "mpnet", "openrouter", or "default").
                "auto" (default) reads the stored model from an existing collection and
                uses that, preventing silent data loss when a collection was indexed with
                a different embedding model than the default.
            device: Device to run embeddings on ("cuda" or "cpu")
            allow_recreate: Whether the indexer is allowed to delete and recreate the
                collection on a model mismatch. Set to False for read-only commands
                (search, status) to prevent accidental data loss when an explicit
                --embedding-function differs from the stored model.
        """
        # flock is not reentrant across separately opened descriptors. Keep
        # nested batch/sweep locks inside one thread-owned outer file lock.
        self._writer_thread_lock = RLock()
        self._writer_lock_state = local()
        self.collection_name = collection_name
        # Populated by auto-detect when the stored model cannot be re-loaded
        # (API key absent for OpenRouter, weights missing for sentence-transformers).
        # Kept separate from embedding_function so None stays unambiguous:
        # None+_stored_model_name=None => chroma-default; None+_stored_model_name=X => load failed.
        self._stored_model_name: str | None = None

        # Set default chunk sizes based on model type
        default_chunk_size = 1000
        default_chunk_overlap = 200

        # Set to True when --embedding-function openrouter was requested but no API key
        # is configured.  The fallback to ModernBERT is safe for fresh indexes, but must
        # NOT silently destroy an existing collection that was indexed with OpenRouter.
        # Initialized here so the mismatch guard below can safely reference it.
        _openrouter_fallback = False

        # Initialize embedding function.
        # "auto" is fully deferred: we peek at the stored collection metadata below
        # (after client init) and rebind the right backend then.  We do NOT
        # load ModernBERT here for "auto" because the collection may not need it
        # (e.g. it was indexed with OpenRouter), and SentenceTransformer loads a
        # ~80 MB model on construction — wasted and potentially broken offline.
        if embedding_function == "modernbert":
            self.embedding_function = ModernBERTEmbedding(device=device)
            # Adjust defaults for msmarco model
            if self.embedding_function.is_msmarco:
                default_chunk_size = 512
                default_chunk_overlap = 64
        elif embedding_function == "auto":
            self.embedding_function = None  # set in auto-detect block below
        elif embedding_function == "minilm":
            self.embedding_function = GenericSentenceTransformerEmbedding(
                "all-MiniLM-L6-v2", device=device
            )
            default_chunk_size, default_chunk_overlap = sentence_transformer_chunks(
                self.embedding_function, None, None
            )
        elif embedding_function == "mpnet":
            self.embedding_function = GenericSentenceTransformerEmbedding(
                "all-mpnet-base-v2", device=device
            )
            default_chunk_size, default_chunk_overlap = sentence_transformer_chunks(
                self.embedding_function, None, None
            )
        elif embedding_function == "openrouter":
            try:
                self.embedding_function = OpenRouterEmbedding()
            except ValueError:
                logger.warning(
                    "OpenRouter API key not configured; falling back to default ONNX embeddings"
                )
                _openrouter_fallback = True
                self.embedding_function = ONNXMiniLMEmbedding()
                default_chunk_size, default_chunk_overlap = onnx_chunks(None, None)
        else:
            self.embedding_function = ONNXMiniLMEmbedding()  # Use ChromaDB ONNX default
            default_chunk_size, default_chunk_overlap = onnx_chunks(None, None)

        # Use provided values or defaults
        self.chunk_size = chunk_size if chunk_size is not None else default_chunk_size
        self.chunk_overlap = chunk_overlap if chunk_overlap is not None else default_chunk_overlap

        # Initialize settings
        settings = Settings(
            allow_reset=True,
            is_persistent=enable_persist,
            anonymized_telemetry=False,
        )

        if persist_directory and enable_persist:
            self.is_persistent = True
            self.persist_directory = Path(persist_directory).expanduser().resolve()
            self.persist_directory.mkdir(parents=True, exist_ok=True)
            logger.info(f"Using persist directory: {self.persist_directory}")

            settings.persist_directory = str(self.persist_directory)
            self.client = chromadb.PersistentClient(
                path=str(self.persist_directory), settings=settings
            )
        else:
            self.persist_directory = None
            self.client = get_client(settings)

        # Auto-detect stored embedding model to avoid silently destroying existing index.
        # When no explicit embedding function is requested, peek at the stored metadata
        # and re-initialize so the mismatch check below never triggers for read-only ops.
        # Also hold onto the peeked collection so we don't call get_collection again with
        # a mismatched embedding function (newer chromadb raises on that conflict).
        _auto_peeked_collection = None
        reuse_auto_peeked_collection = False
        if embedding_function == "auto":
            try:
                _auto_peeked_collection = self.client.get_collection(name=collection_name)
            except Exception:
                # No existing collection — default to ChromaDB's lightweight ONNX MiniLM
                # model so first-time indexing needs no torch/sentence-transformers.
                self.embedding_function = ONNXMiniLMEmbedding()
                self.chunk_size, self.chunk_overlap = onnx_chunks(chunk_size, chunk_overlap)
            else:
                # Collection exists — detect its backend and rebind the embedding function.
                metadata = _auto_peeked_collection.metadata or {}
                detected = metadata.get("embedding_model", "default")
                detected_backend = metadata.get("embedding_backend")

                if detected_backend == "modernbert" or detected == "modernbert":
                    try:
                        self.embedding_function = ModernBERTEmbedding(device=device)
                        if self.embedding_function.is_msmarco and chunk_size is None:
                            self.chunk_size = 512
                            self.chunk_overlap = 64 if chunk_overlap is None else self.chunk_overlap
                    except Exception:
                        self.embedding_function = None
                        reuse_auto_peeked_collection = True
                        self._stored_model_name = "modernbert"
                        logger.warning(
                            "Stored index uses ModernBERT model but it could not be loaded "
                            "(install it with %s, or rebuild explicitly with "
                            "--embedding-function default); preserving the existing collection",
                            install_hint("torch"),
                        )
                elif detected_backend == "sentence-transformers" or (
                    detected_backend is None
                    and detected not in ("modernbert", "default", "unknown")
                    and not _looks_like_openrouter_model(detected)
                ):
                    try:
                        self.embedding_function = GenericSentenceTransformerEmbedding(
                            detected, device=device
                        )
                        self.chunk_size, self.chunk_overlap = sentence_transformer_chunks(
                            self.embedding_function, chunk_size, chunk_overlap
                        )
                    except Exception:
                        self.embedding_function = None
                        reuse_auto_peeked_collection = True
                        self._stored_model_name = detected
                        logger.warning(
                            "Stored index uses sentence-transformer model %r but it could not be "
                            "loaded (install it with %s, or rebuild explicitly with "
                            "--embedding-function default); preserving the existing collection",
                            detected,
                            install_hint("torch"),
                        )
                elif detected_backend == "openrouter" or (
                    detected_backend is None
                    and detected not in ("modernbert", "default", "unknown")
                    and _looks_like_openrouter_model(detected)
                ):
                    # The stored model is an OpenRouter model name (org/model format); re-init to match.
                    #
                    # For legacy collections (detected_backend is None), the heuristic
                    # _looks_like_openrouter_model() can misfire on HuggingFace models whose
                    # namespace is not in _SENTENCE_TRANSFORMER_NAMESPACES (e.g. joe32140/...).
                    # To be conservative, attempt to load such models as a sentence-transformer
                    # first; only fall through to the OpenRouter path if ST fails.
                    # When detected_backend is "openrouter" (explicit metadata), skip ST.
                    _loaded_via_st = False
                    if detected_backend is None:
                        try:
                            self.embedding_function = GenericSentenceTransformerEmbedding(
                                detected, device=device
                            )
                            _loaded_via_st = True
                            self.chunk_size, self.chunk_overlap = sentence_transformer_chunks(
                                self.embedding_function, chunk_size, chunk_overlap
                            )
                            logger.debug(
                                "Legacy collection: loaded %r as sentence-transformer "
                                "(heuristic initially suggested OpenRouter)",
                                detected,
                            )
                        except Exception:
                            pass  # ST failed; fall through to OpenRouter below
                    if not _loaded_via_st:
                        try:
                            self.embedding_function = OpenRouterEmbedding(model_name=detected)
                        except ValueError:
                            reuse_auto_peeked_collection = True
                            self.embedding_function = None
                            self._stored_model_name = detected
                            logger.warning(
                                "Stored index uses OpenRouter model %r but OPENROUTER_API_KEY is not set; "
                                "preserving the existing collection without rebinding embeddings",
                                detected,
                            )
                else:
                    # ChromaDB-default collection (stored "default", or no model key at
                    # all on legacy indexes): the same MiniLM model, so keep it and only
                    # swap in our thread-capped embedder.
                    self.embedding_function = ONNXMiniLMEmbedding()
                    self.chunk_size, self.chunk_overlap = onnx_chunks(chunk_size, chunk_overlap)
                    reuse_auto_peeked_collection = True

        # Checked before a collection can be recreated below: a bad setting must
        # not cost the existing index. Only an overlap the caller chose is an
        # error; the model's default gives way to a small explicit chunk size.
        if chunk_overlap is None and self.chunk_overlap >= self.chunk_size:
            self.chunk_overlap = self.chunk_size // 5
        check_chunk_config(self.chunk_size, self.chunk_overlap)

        need_recreate = False
        if self.embedding_function is None:
            current_model = "default"
        elif isinstance(self.embedding_function, ModernBERTEmbedding):
            current_model = "modernbert"
        elif isinstance(self.embedding_function, GenericSentenceTransformerEmbedding):
            # Get the actual model name from GenericSentenceTransformerEmbedding
            current_model = self.embedding_function.model_name
        elif isinstance(self.embedding_function, OpenRouterEmbedding):
            current_model = self.embedding_function.model_name
        else:
            current_model = "default"

        need_create_fresh = False
        if _auto_peeked_collection is not None and reuse_auto_peeked_collection:
            # Reuse the no-embedding-function collection handle from auto-detect;
            # only safe when the stored collection itself uses ChromaDB defaults or
            # when we deliberately preserve a foreign collection without rebinding.
            self.collection = _auto_peeked_collection
            if self.embedding_function is not None and not self._bind_embedding_function(
                _auto_peeked_collection
            ):
                # Fall back to the handle's ChromaDB default EF (the same model).
                self.embedding_function = None
            if force_recreate:
                need_recreate = True
        else:
            # A missing OpenRouter key must never delete an index: the fallback
            # model is our choice, not the user's. Checked before the collection
            # is opened, since both the mismatch and the EF-conflict path rebuild.
            if _openrouter_fallback and not force_recreate:
                try:
                    peek = self.client.get_collection(name=collection_name)
                except Exception:
                    if not self._collection_confirmed_missing(collection_name):
                        raise
                else:
                    stored = (peek.metadata or {}).get("embedding_model", "unknown")
                    if stored != current_model:
                        raise ValueError(
                            f"OPENROUTER_API_KEY is not set, and collection {collection_name!r} "
                            f"was built with {stored!r}, so it was left unchanged. Set the key, "
                            "drop --embedding-function openrouter to keep using that model, or "
                            "add --force-recreate to rebuild it with the default model."
                        )

            try:
                # Try to get existing collection
                self.collection = self.client.get_collection(
                    name=collection_name,
                    embedding_function=self.embedding_function,  # Important: Use current embedding function
                )

                # Check if we need to recreate
                metadata = self.collection.metadata or {}
                stored_model = metadata.get("embedding_model", "unknown")

                if force_recreate:
                    logger.info(
                        "Force recreate requested (stored: %r, current: %r)",
                        stored_model,
                        current_model,
                    )
                    need_recreate = True
                elif stored_model != current_model:
                    if not allow_recreate:
                        # Read-only callers (search, status) must never wipe the index.
                        # Warn loudly and keep the existing collection as-is.
                        logger.warning(
                            "Embedding model mismatch (stored: %r, requested: %r) but recreation "
                            "is disabled for this command; using the existing collection unchanged. "
                            "Re-index with --force-recreate to switch models.",
                            stored_model,
                            current_model,
                        )
                        self.collection = self.client.get_collection(name=collection_name)
                        # Null out the mismatched embedding function so search() does not
                        # use it and produce a cryptic ChromaDB InvalidDimensionException.
                        # Setting _stored_model_name routes search() to the existing
                        # clear-error path ("cannot search: stored model could not be loaded").
                        self.embedding_function = None
                        self._stored_model_name = stored_model
                        need_recreate = False
                    else:
                        logger.info(
                            "Model mismatch (stored: %r, current: %r)",
                            stored_model,
                            current_model,
                        )
                        need_recreate = True

            except (ValueError, Exception) as e:
                if embedding_function == "auto" and _auto_peeked_collection is not None:
                    logger.warning(
                        "Auto mode could not rebind collection %r with the detected embedding "
                        "function (%s); preserving the existing collection instead of recreating it: %s",
                        collection_name,
                        current_model,
                        e,
                    )
                    # Peeked handle was fetched WITHOUT an EF — same defect as the
                    # matching-model preserve path. Rebind, or fail loud.
                    self._assign_preserved_collection(_auto_peeked_collection, collection_name)
                    need_recreate = False
                elif not allow_recreate:
                    # Read-only callers (search, status) must never wipe the index.
                    # ChromaDB raised because of an EF conflict — try to get the
                    # collection without binding an EF (metadata-only handle) and
                    # keep it unchanged.
                    try:
                        self.collection = self.client.get_collection(name=collection_name)
                    except Exception as peek_err:
                        if self._collection_confirmed_missing(collection_name):
                            # Brand-new persist_dir with no collection yet: safe to
                            # bootstrap an empty collection without deleting anything.
                            need_create_fresh = True
                        else:
                            # Temporarily unreadable (e.g. sqlite lock during a
                            # concurrent write). Never delete or overwrite a live
                            # collection from a read-only caller.
                            raise RuntimeError(
                                f"Collection {collection_name!r} could not be opened "
                                "and recreation is disabled for this command; not "
                                f"creating or deleting it. Error: {peek_err}"
                            ) from peek_err
                    else:
                        logger.warning(
                            "Collection %r could not be opened with the requested embedding "
                            "function (%r); recreation disabled — reusing existing collection "
                            "unchanged (re-index with --force-recreate to switch models). Error: %s",
                            collection_name,
                            current_model,
                            e,
                        )
                        # Null out the mismatched embedding function so search() does not
                        # use it and produce a cryptic ChromaDB InvalidDimensionException.
                        # Read the stored model name from metadata so search() can raise a
                        # clear RuntimeError instead.
                        _meta = self.collection.metadata or {}
                        _stored = _meta.get("embedding_model")
                        self.embedding_function = None
                        if _stored:
                            self._stored_model_name = _stored
                        need_recreate = False
                else:
                    # Collection doesn't exist *or* Chroma raised an EF-object
                    # conflict even though stored_model == current_model.
                    # Peek without an embedding function before wiping: a matching
                    # collection must be preserved (the 84k-chunk ambient-memory wipe).
                    logger.debug("Collection access error: %s", e)
                    if force_recreate:
                        need_recreate = True
                    else:
                        try:
                            peek = self.client.get_collection(name=collection_name)
                        except Exception as peek_err:
                            # Peek failed: either the collection is absent, or
                            # the catalog is temporarily unreadable (sqlite lock
                            # during a concurrent write). Recreate wipes first —
                            # only do that when list_collections confirms absence.
                            if self._collection_confirmed_missing(collection_name):
                                need_recreate = True
                            else:
                                raise RuntimeError(
                                    f"Collection {collection_name!r} could not be "
                                    "opened and was not confirmed missing; refusing "
                                    "to recreate. "
                                    f"Error: {peek_err}"
                                ) from peek_err
                        else:
                            stored = (peek.metadata or {}).get("embedding_model", "unknown")
                            if stored == current_model:
                                logger.warning(
                                    "Collection %r exists with matching model %r but could not "
                                    "be rebound (%s); preserving it instead of recreating",
                                    collection_name,
                                    stored,
                                    e,
                                )
                                self._assign_preserved_collection(peek, collection_name)
                                need_recreate = False
                            else:
                                need_recreate = True

        if need_create_fresh:
            with self._index_writer_lock():
                metadata = {
                    "hnsw:space": "cosine",
                    "embedding_model": current_model,
                    "embedding_backend": self.embedding_backend_name,
                }
                logger.info(f"Creating new collection with {current_model} embeddings")
                self.collection = self.client.get_or_create_collection(
                    name=collection_name,
                    metadata=metadata,
                    embedding_function=self.embedding_function,
                )
                self._stored_model_name = None

        if need_recreate:
            if not allow_recreate:
                raise RuntimeError(
                    f"Collection {collection_name!r} could not be opened "
                    "and recreation is disabled for this command; not "
                    "creating or deleting it."
                )
            with self._index_writer_lock():
                # Auto mode uses the stored model, so it never has a reason to
                # replace an index; getting here with one means a read failed.
                if (
                    embedding_function == "auto"
                    and not force_recreate
                    and not self._collection_confirmed_missing(collection_name)
                ):
                    raise RuntimeError(
                        f"Collection {collection_name!r} could not be read reliably, so it "
                        "was left unchanged. Try again, or add --force-recreate to rebuild it."
                    )
                # Say why, whichever path above asked for the rebuild.
                if not force_recreate:
                    try:
                        old = self.client.get_collection(name=collection_name)
                    except Exception:
                        pass  # nothing to replace
                    else:
                        stored = (old.metadata or {}).get("embedding_model", "unknown")
                        if stored != current_model:
                            self.recreated_reason = (
                                f"Index was built with {stored!r}; "
                                f"rebuilding with {current_model!r}."
                            )

                # Delete if exists
                try:
                    self.client.delete_collection(collection_name)
                except (ValueError, NotFoundError):
                    pass

                # Create new collection
                metadata = {
                    "hnsw:space": "cosine",
                    "embedding_model": current_model,
                    "embedding_backend": self.embedding_backend_name,
                }
                logger.info(f"Creating new collection with {current_model} embeddings")
                self.collection = self.client.create_collection(
                    name=collection_name,
                    metadata=metadata,
                    embedding_function=self.embedding_function,
                )
                # The unavailable model belonged to the collection we just replaced.
                # Keep the guard only while preserving that old collection.
                self._stored_model_name = None

        # Initialize cache with 5-minute TTL and 100MB memory limit
        self.cache = SmartRAGCache(ttl_seconds=300, max_memory_bytes=100 * 1024 * 1024)

        # Initialize document processor with configured chunk sizes
        logger.debug(f"Using chunk size: {self.chunk_size}, overlap: {self.chunk_overlap}")

        self.processor = DocumentProcessor(
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
        )

        # Initialize scoring weights with defaults
        self.scoring_weights = {
            "term_overlap": 0.4,  # Term frequency scoring
            "depth_penalty": 0.1,  # Path depth penalty (max)
            "recency_boost": 0.1,  # Recent files (max)
        }
        if scoring_weights:
            self.scoring_weights.update(scoring_weights)

    @contextmanager
    def _index_writer_lock(self):
        persist_dir = getattr(self, "persist_directory", None)
        thread_lock = (
            self._writer_thread_lock if persist_dir is not None else _EPHEMERAL_WRITER_LOCK
        )
        with thread_lock:
            if persist_dir is None:
                yield
                return
            if getattr(self._writer_lock_state, "held", False):
                yield
                return
            with index_writer_lock(persist_dir):
                self._writer_lock_state.held = True
                try:
                    yield
                finally:
                    self._writer_lock_state.held = False

    def _collection_confirmed_missing(self, collection_name: str) -> bool:
        """True only when the catalog lists no collection of this name.

        A failed get_collection() is not proof of absence: a sqlite write-lock
        looks the same as "missing". Recreate deletes first, so a false
        missing signal wipes a live index. If the catalog cannot be listed,
        treat the collection as present and refuse to wipe.
        """
        try:
            return collection_name not in {c.name for c in self.client.list_collections()}
        except Exception:
            return False

    def _is_persist_artifact(self, path: Path) -> bool:
        """True for the persist dir, files inside it, or the writer lock.

        Indexing those files is always wrong: they are the index, not a
        corpus. Watcher tests (and any watch of a tree that contains the
        persist dir) would otherwise ingest ``.gptme-rag-writer.lock``.
        """
        if path.name == _WRITER_LOCK_NAME:
            return True
        persist = getattr(self, "persist_directory", None)
        if persist is None:
            return False
        try:
            persist_resolved = Path(persist).resolve()
            resolved = path.resolve()
        except OSError:
            return False
        return resolved == persist_resolved or persist_resolved in resolved.parents

    def _assign_preserved_collection(self, collection, collection_name: str) -> None:
        """Keep an EF-less handle; rebind our embedder or fail loud.

        ``get_collection(name=...)`` returns a handle carrying Chroma's default
        EF. Writing through it embeds at the wrong dimension. The stored model
        matches ours, so our EF is known-compatible — Chroma objected to object
        identity, not the model. Bind it; if Chroma internals hid the attribute,
        null the EF so add/search raise instead of writing MiniLM vectors.
        """
        self.collection = collection
        if self.embedding_function is None:
            return
        if self._bind_embedding_function(collection):
            return
        logger.error(
            "Could not rebind embedding function to preserved "
            "collection %r; it is readable but not writable. "
            "Re-index with --force-recreate to restore writes.",
            collection_name,
        )
        stored = (collection.metadata or {}).get("embedding_model")
        self.embedding_function = None
        if stored:
            self._stored_model_name = stored

    def _bind_embedding_function(self, collection) -> bool:
        """Bind ``self.embedding_function`` onto an EF-less collection handle.

        ``client.get_collection(name=...)`` returns a handle carrying Chroma's
        *default* embedding function.  Writing through such a handle embeds with
        the wrong model, which raises ``InvalidDimensionException`` against
        vectors stored by a non-default model (768-dim ModernBERT vs 384-dim
        MiniLM).  Callers must only use this after verifying the collection's
        stored ``embedding_model`` matches the current one, so the EF is
        known-compatible and Chroma's objection was to object identity, not to
        the model.

        Returns True when the binding is in place and verified, False when
        Chroma's internals do not expose the attribute (version drift), so the
        caller can fail loudly instead of writing wrong-dimension vectors.
        """
        assert self.embedding_function is not None, (
            "callers must skip rebinding when the current EF is Chroma's default; "
            "an EF-less handle is already correct in that case"
        )
        if not hasattr(collection, "_embedding_function"):
            return False
        try:
            collection._embedding_function = self.embedding_function
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("Rebinding embedding function failed: %s", exc)
            return False
        return getattr(collection, "_embedding_function", None) is self.embedding_function

    @property
    def embedding_model_name(self) -> str:
        """Get the name of the current embedding model.

        When auto-detect preserved a collection whose embedder could not be re-loaded
        (API key absent, weights missing), embedding_function is None but
        _stored_model_name records what the collection actually uses.  Return that
        stored name so status and cache-key reflect reality instead of "default".
        """
        if isinstance(self.embedding_function, ModernBERTEmbedding):
            return "modernbert"
        elif isinstance(self.embedding_function, GenericSentenceTransformerEmbedding):
            return self.embedding_function.model_name
        elif isinstance(self.embedding_function, OpenRouterEmbedding):
            return self.embedding_function.model_name
        elif self._stored_model_name is not None:
            # Load failed; report the actual stored model, not "default".
            return self._stored_model_name
        else:
            return "default"

    @property
    def embedding_backend_name(self) -> str:
        """Get the backend class for the current embedding function."""
        if isinstance(self.embedding_function, ModernBERTEmbedding):
            return "modernbert"
        elif isinstance(self.embedding_function, GenericSentenceTransformerEmbedding):
            return "sentence-transformers"
        elif isinstance(self.embedding_function, OpenRouterEmbedding):
            return "openrouter"
        else:
            return "default"

    def _generate_doc_id(self, document: Document) -> Document:
        if not document.doc_id:
            payload = json.dumps(
                {"content": document.content, "metadata": document.metadata},
                default=str,
                sort_keys=True,
            )
            document.doc_id = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return document

    @staticmethod
    def _metadata_timestamp(value: Any) -> float | None:
        """Return a Unix timestamp from numeric or ISO metadata values."""
        if isinstance(value, int | float):
            return float(value)
        if isinstance(value, datetime):
            return value.timestamp()
        if not isinstance(value, str):
            return None

        try:
            return float(value)
        except ValueError:
            pass

        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    def _invalidate_search_cache(self) -> None:
        invalidate_search_cache(self)

    def reset_collection(self) -> None:
        """Reset the collection to a clean state."""
        try:
            self._recreate_collection()
        finally:
            self._invalidate_search_cache()

    def _recreate_collection(self) -> None:
        with self._index_writer_lock():
            try:
                self.client.delete_collection(self.collection_name)
            except (ValueError, NotFoundError):
                pass
            self.collection = self.client.create_collection(
                name=self.collection_name,
                metadata={
                    "hnsw:space": "cosine",
                    "embedding_model": self.embedding_model_name,
                    "embedding_backend": self.embedding_backend_name,
                },
                embedding_function=self.embedding_function,
            )
        logger.debug(f"Reset collection: {self.collection_name}")

    def _refresh_collection(self) -> None:
        """Re-bind the collection handle without wiping data.

        Use this to recover from a stale Collection object after chromadb
        internally recreated the collection (e.g. during a reset_collection
        call on a concurrent path).  Unlike reset_collection, this never
        deletes documents — it only refreshes the cached reference. Cached
        search results came from the old collection, so they are dropped.
        """
        rebuilt = self.client.get_collection(name=self.collection_name)
        require_same_model(self.collection, rebuilt)
        if self.embedding_function is not None and not self._bind_embedding_function(rebuilt):
            raise RuntimeError("Cannot bind the embedding model to the rebuilt index. Restart.")
        self.collection = rebuilt
        self._invalidate_search_cache()
        logger.debug(f"Refreshed collection handle: {self.collection_name}")

    def _with_collection_refresh(self, op_name: str, fn: Callable[[], _T]) -> _T:
        """Run a collection operation, refreshing the handle and retrying once on NotFoundError.

        ``fn`` must read ``self.collection`` when called. A paged read goes in as a
        whole, so a retry starts again at the first page.
        """
        try:
            return fn()
        except NotFoundError:
            logger.debug(f"Collection handle stale on {op_name}; refreshing and retrying")
            self._refresh_collection()
            return fn()

    def _model_not_loaded(self, problem: str) -> RuntimeError:
        name = self._stored_model_name or ""
        backend = (self.collection.metadata or {}).get("embedding_backend")
        if not backend and _looks_like_openrouter_model(name):
            backend = "openrouter"
        return stored_model_error(problem, name, backend)

    def add_document(self, document: Document) -> None:
        """Add a single document to the index."""
        if self._stored_model_name is not None:
            raise self._model_not_loaded("Cannot add documents")
        document = self._generate_doc_id(document)
        assert document.doc_id is not None
        doc_id = document.doc_id

        try:
            with self._index_writer_lock():
                self._with_collection_refresh(
                    "add",
                    lambda: self.collection.add(
                        documents=[document.content],
                        metadatas=[document.metadata],
                        ids=[doc_id],
                    ),
                )
            logger.debug(f"Added document with ID: {document.doc_id}")
        except Exception as e:
            # Never reset the collection here: wiping the entire persistent
            # index because one document failed to add is catastrophic data
            # loss. Surface the error to the caller instead.
            logger.error(f"Error adding document: {e}", exc_info=True)
            raise
        finally:
            self._invalidate_search_cache()

    def delete_documents(self, where: dict) -> None:
        """Delete documents matching the where clause."""
        try:
            self._delete_documents_where(where)
        finally:
            self._invalidate_search_cache()

    def _delete_documents_where(self, where: dict) -> None:
        try:
            with self._index_writer_lock():
                self._with_collection_refresh("delete", lambda: self.collection.delete(where=where))
            logger.debug(f"Deleted documents matching: {where}")
        except Exception as e:
            # A failed delete must not escalate into deleting the whole
            # collection. Surface the error to the caller instead.
            logger.error(f"Error deleting documents: {e}", exc_info=True)
            raise

    def add_documents(self, documents: list[Document], batch_size: int = 10) -> None:
        """Add multiple documents to the index.

        Args:
            documents: List of documents to add
            batch_size: Number of documents to process in each batch
        """
        list(self.add_documents_progress(documents, batch_size=batch_size))

    def add_documents_progress(
        self, documents: list[Document], batch_size: int = 32
    ) -> Generator[int, None, None]:
        n_files = len(set(doc.metadata["source"] for doc in documents))
        logger.debug(f"Adding {len(documents)} chunks from {n_files} files")

        processed = 0
        while processed < len(documents):
            batch = documents[processed : processed + batch_size]
            self._add_documents(batch)
            processed += len(batch)
            yield len(batch)

    def _add_documents(self, documents: list[Document]) -> None:
        if self._stored_model_name is not None:
            raise self._model_not_loaded("Cannot add documents")
        try:
            contents = []
            metadatas = []
            ids = []

            for doc in documents:
                doc = self._generate_doc_id(doc)
                assert doc.doc_id is not None

                contents.append(doc.content)
                metadatas.append(doc.metadata)
                ids.append(doc.doc_id)

            # Upsert, not add: index_file/index_directory no longer delete a
            # source before re-adding it, so re-indexing unchanged content
            # writes ids that already exist (they derive from the content
            # hash). Upsert refreshes their metadata (last_modified feeds the
            # recency boost) instead of skipping or rejecting the existing id.
            try:
                with self._index_writer_lock():
                    self._with_collection_refresh(
                        "upsert",
                        lambda: self.collection.upsert(
                            documents=contents,
                            metadatas=metadatas,  # type: ignore[arg-type]
                            ids=ids,
                        ),
                    )
            finally:
                self._invalidate_search_cache()
        except Exception as e:
            logger.error(f"Failed to process batch: {e}")
            raise

    def _load_gitignore(self, directory: Path) -> list[tuple[Path, GitIgnoreSpec]]:
        """Load gitignore rules for a non-git directory.

        Each ``.gitignore`` applies relative to the directory that holds it, as in
        git, so anchored (``/x``) and directory (``dir/``) patterns match the right
        paths. Global patterns apply relative to ``directory``.

        Returns the rule sets in **ascending precedence** order: global patterns
        first, then ``.gitignore`` files from the outermost ancestor down to
        ``directory``. ``_is_ignored`` walks the list in reverse so the nearest
        ``.gitignore`` decides first, matching git's most-specific-wins rule.
        """
        root = directory.resolve()
        base_lines: list[str] = []

        # Load global gitignore
        global_gitignore = Path.home() / ".config/git/ignore"
        if global_gitignore.exists():
            try:
                base_lines.extend(global_gitignore.read_text(encoding="utf-8").splitlines())
            except Exception as e:
                logger.warning(f"Error reading global gitignore: {e}")

        specs = [(root, _compile_ignore_lines(base_lines, global_gitignore))]

        # Collect .gitignore files from the ancestors, outermost first so the
        # nearest one ends up last (highest precedence).
        ancestors: list[tuple[Path, GitIgnoreSpec]] = []
        current_dir = root
        max_depth = 10  # Limit traversal to avoid infinite loops
        depth = 0
        while current_dir.parent != current_dir and depth < max_depth:
            gitignore_path = current_dir / ".gitignore"
            if gitignore_path.exists():
                try:
                    lines = gitignore_path.read_text(encoding="utf-8").splitlines()
                    spec = _compile_ignore_lines(lines, gitignore_path)
                    ancestors.append((current_dir, spec))
                except Exception as e:
                    logger.warning(f"Error reading {gitignore_path}: {e}")
            current_dir = current_dir.parent
            depth += 1

        specs.extend(reversed(ancestors))
        return specs

    @staticmethod
    def _spec_decision(spec: GitIgnoreSpec, rel_path: str) -> bool | None:
        """Return True (ignored), False (re-included) or None (no rule matches).

        pathspec also matches a directory rule against everything below that
        directory. ``_is_ignored`` decides each directory itself, including the
        scan root and its ancestors, so such a match must not decide a descendant:
        ``!*/`` un-ignores directories, not the files inside them.
        """
        for pattern in reversed(spec.patterns):
            if pattern.regex and pattern.match_file(rel_path):
                # Where the matched directory ends, for directory matches only.
                # ``*/`` matches at every slash, so look at all of them.
                dir_ends = [
                    m.end("ps_d")
                    for m in pattern.regex.finditer(rel_path)
                    if m.groupdict().get("ps_d")
                ]
                if dir_ends and len(rel_path) not in dir_ends:
                    continue
                # A content-only rule such as ``abc/**`` matches ``abc/``
                # through an empty suffix, but does not exclude abc itself.
                # Non-directory matches must also match the directory's name.
                if (
                    rel_path.endswith("/")
                    and not dir_ends
                    and not pattern.match_file(rel_path.rstrip("/"))
                ):
                    continue
                # pathspec marks a plain pattern as include=True (it ignores) and a
                # ``!`` pattern as include=False (it re-includes).
                return pattern.include
        return None

    def _decide_rel_path(
        self,
        rel_path: str,
        root: Path,
        gitignore_specs: list[tuple[Path, GitIgnoreSpec]],
    ) -> bool | None:
        """Decide one path against every rule set, nearest ``.gitignore`` first."""
        for base, spec in reversed(gitignore_specs):
            try:
                root_rel = root.relative_to(base).as_posix()
            except ValueError:
                continue
            # ``root_rel`` is the scan root relative to this rule set's directory
            # (``.`` for the root itself), so ancestor rules see the full path.
            spec_rel = rel_path if root_rel == "." else f"{root_rel}/{rel_path}"
            decision = self._spec_decision(spec, spec_rel)
            if decision is not None:
                return decision
        return None

    def _is_ignored(
        self, file_path: Path, gitignore_specs: list[tuple[Path, GitIgnoreSpec]]
    ) -> bool:
        """Check whether the loaded gitignore rule sets ignore a file."""
        # Judge symlinks by their lexical path inside the already-resolved scan root.
        # Resolving a parent link could move the candidate outside every rule's base.
        path = file_path.absolute()
        root = gitignore_specs[0][0]
        try:
            rel_root = path.relative_to(root).as_posix()
        except ValueError:
            return False

        # Built-in patterns are unconditional, including when the scan root or
        # one of its ancestors is itself excluded (e.g. scanning .git/objects).
        # Keep the lexical path so directory symlinks cannot bypass these rules.
        if _ALWAYS_IGNORED.match_file(path.as_posix()):
            return True

        # Decide the scan root and its loaded ancestors as directories too.
        # This preserves exclusions above the root without letting a directory
        # negation decide descendants (or ignoring the positive rule it cancels).
        outermost = gitignore_specs[1][0] if len(gitignore_specs) > 1 else root
        for directory in [root, *root.parents]:
            if not directory.is_relative_to(outermost):
                break
            if self._decide_rel_path("", directory, gitignore_specs) is True:
                return True

        # Git cannot re-include a file while its parent directory stays excluded.
        # We enumerate files without pruning directories, so decide each prefix
        # through the same precedence walk (a nearer `!dir/` can re-include it).
        parts = rel_root.split("/")
        for depth in range(1, len(parts)):
            parent_rel = "/".join(parts[:depth]) + "/"
            if self._decide_rel_path(parent_rel, root, gitignore_specs) is True:
                return True

        return self._decide_rel_path(rel_root, root, gitignore_specs) is True

    def _snapshot_source_ids(self, sources: Iterable[str]) -> dict[str, set[str]]:
        """Ids stored for each source *before* this run adds anything.

        Read under the writer lock: the scan is offset-based, so a concurrent
        write that inserts or deletes an id between pages would skip or repeat
        ids and leave stale ones behind.
        """
        snapshot: dict[str, set[str]] = {}
        for source in sources:
            with self._index_writer_lock():
                try:
                    snapshot[source] = set(self._iter_ids(where={"source": source}))
                except NotFoundError:
                    # Another indexer may have reset the collection since this
                    # instance last used it. Restart the scan on its new handle.
                    self._refresh_collection()
                    snapshot[source] = set(self._iter_ids(where={"source": source}))
        return snapshot

    def _delete_ids(self, ids: list[str]) -> None:
        """Delete ids in bounded pages, each under the writer lock."""
        try:
            self._delete_id_pages(ids)
        finally:
            self._invalidate_search_cache()

    def _delete_id_pages(self, ids: list[str]) -> None:
        for start in range(0, len(ids), _PAGE_SIZE):
            page = ids[start : start + _PAGE_SIZE]
            try:
                with self._index_writer_lock():
                    self.collection.delete(ids=page)
            except NotFoundError:
                # The cached Collection object is stale: the collection was
                # recreated (reset_collection in another process) between the
                # snapshot and this delete. Re-bind and retry once, as
                # delete_documents does — never wipe the index to recover.
                logger.debug("Collection handle stale on sweep; refreshing and retrying")
                self._refresh_collection()
                with self._index_writer_lock():
                    self.collection.delete(ids=page)

    def _add_then_sweep(self, documents: list[Document], sources: Iterable[str]) -> set[str]:
        """Add ``documents``, then delete only the ids this run made stale.

        Returns the sources that have documents now or had some before.

        Callers hold the writer lock from file collection through this sweep:
        a concurrent replacement must not upsert a snapshotted id that we then
        delete. The snapshot also limits deletion to previously stored ids.
        A failed add raises before the sweep, so the old ids stay in place;
        ``_settle_failed_add`` first undoes the batches that did get written.
        """
        new_ids = {doc_id for doc in documents if (doc_id := self._generate_doc_id(doc).doc_id)}
        prior_ids = self._snapshot_source_ids(sources)
        if documents:
            try:
                self.add_documents(documents)
            except Exception:
                try:
                    self._settle_failed_add(documents, prior_ids)
                except Exception as e:
                    # Report the add failure, not the cleanup failure.
                    logger.error(f"Could not clean up after a failed add: {e}", exc_info=True)
                raise
        stale = sorted(set().union(*prior_ids.values()) - new_ids)
        if stale:
            self._delete_ids(stale)
        added = {str(source) for doc in documents if (source := doc.metadata.get("source"))}
        return added | {source for source, ids in prior_ids.items() if ids}

    def _settle_failed_add(self, documents: list[Document], prior_ids: dict[str, set[str]]) -> None:
        """Leave re-indexed sources with all-old or all-new chunks, never a mix.

        Documents are written in batches, so a failure on a later batch leaves
        the earlier ones stored. A source whose new chunks all landed is swept
        as usual; one that is only partly written goes back to its old chunks.
        Sources with nothing indexed before keep whatever was written.
        """
        new_ids: dict[str, set[str]] = {}
        for doc in documents:
            if doc.doc_id:
                new_ids.setdefault(str(doc.metadata.get("source")), set()).add(doc.doc_id)
        prior_ids = {source: ids for source, ids in prior_ids.items() if ids}
        discard: set[str] = set()
        for source, stored in self._snapshot_source_ids(prior_ids).items():
            prior, new = prior_ids[source], new_ids.get(source, set())
            discard |= prior - new if new <= stored else (new & stored) - prior
        if discard:
            self._delete_ids(sorted(discard))

    def index_directory(
        self,
        directory: Path,
        glob_pattern: str = "**/*.*",
    ) -> int:
        """Index all files in a directory matching the glob pattern.

        Args:
            directory: Directory to index
            glob_pattern: Pattern to match files
            file_limit: Maximum number of files to index

        Returns:
            Number of files indexed
        """
        with self._index_writer_lock():
            return self._index_directory_locked(directory, glob_pattern)

    def _index_directory_locked(self, directory: Path, glob_pattern: str) -> int:
        directory = directory.resolve()  # Convert to absolute path

        # Bind each read to the scanned root: an entry can be swapped for an
        # escaping link (or a parent for a link) after _get_valid_files checks
        # its resolved name, the same check-then-use race as index_file (#3480).
        documents = self.collect_documents(directory, glob_pattern, allowed_roots=[directory])

        if not documents:
            return 0

        sources = sorted(
            {str(source) for doc in documents if (source := doc.metadata.get("source"))}
        )

        # Guard: if the stored embedding model could not be loaded, raise before
        # deleting any documents — otherwise the delete succeeds but the subsequent
        # add_documents call fails, leaving the index permanently empty.
        if self._stored_model_name is not None:
            raise self._model_not_loaded("Cannot index directory")

        # Empty and binary files yield a content-less tombstone; the tombstone
        # itself is not a document to store, and it leaves its source with no new
        # ids so the stale sweep drops its old chunks.
        stored = [doc for doc in documents if not _is_tombstone(doc)]

        # Add first, sweep stale ids after: deleting before the add means one
        # failed add (embedding backend, quota, transient Chroma error) leaves
        # every source in the directory with neither its old nor its new chunks.
        # A file with no text that was never indexed does not count as indexed.
        n_files = len(self._add_then_sweep(stored, sources))

        logger.info(f"Indexed {n_files} files from {directory}")
        return n_files

    def debug_collection(self):
        """Debug function to check collection state."""
        # Get all documents
        results = self.collection.get()

        # Print unique document IDs
        unique_ids = set(results["ids"])
        print(f"\nUnique document IDs: {len(unique_ids)} of {len(results['ids'])}")

        # Print a few example documents
        print("\nExample documents:")
        ids = results["ids"] or []
        docs = results["documents"] or []
        metas = results["metadatas"] or []
        for i in range(min(3, len(ids))):
            print(f"\nDoc {i}:")
            print(f"ID: {ids[i]}")
            print(f"Content (first 100 chars): {docs[i][:100]}...")
            print(f"Metadata: {metas[i]}")

        # Now do a test search
        print("\nTest search for 'Lorem ipsum':")
        if self.embedding_function is not None:
            query_embeddings = cast(QueryEmbeddings, self.embedding_function(["Lorem ipsum"]))
            search_results = self.collection.query(query_embeddings=query_embeddings, n_results=3)
        elif self._stored_model_name is not None:
            # The stored embedding model could not be re-loaded (missing API key / weights).
            # Falling through to query_texts here would use ChromaDB's default 384-dim MiniLM,
            # which mismatches stored vectors of a different dimension and produces a cryptic
            # InvalidDimensionException.  Report the problem and skip the test search.
            print(
                f"  Skipping test search: stored embedding model {self._stored_model_name!r} "
                "could not be loaded (API key missing or model weights unavailable)."
            )
            return
        else:
            search_results = self.collection.query(query_texts=["Lorem ipsum"], n_results=3)
        print("\nRaw search results:")
        print(f"IDs: {(search_results['ids'] or [[]])[0]}")
        print(f"Distances: {(search_results['distances'] or [[]])[0]}")

    def compute_relevance_score(
        self,
        doc: Document,
        distance: float,
        query: str,
        debug: bool = False,
    ) -> tuple[float, dict[str, float]]:
        """Compute a relevance score for a document based on multiple factors.

        Args:
            doc: The document to score
            distance: The embedding distance from the query
            query: The search query
            debug: Whether to log debug information

        Returns:
            tuple[float, dict[str, float]]: The total score and a dictionary of individual scores
        """
        scores = {}

        # Base similarity score (convert distance to similarity)
        scores["base"] = 1 - distance
        total_score = scores["base"]

        # Term matches (simple tf scoring)
        query_terms = set(query.lower().split())
        content_terms = set(doc.content.lower().split())
        term_overlap = len(query_terms & content_terms) / len(query_terms) if query_terms else 0.0
        scores["term_overlap"] = self.scoring_weights["term_overlap"] * term_overlap
        total_score += scores["term_overlap"]

        # Metadata boosts
        if doc.metadata:
            # Path depth penalty
            path_depth = len(Path(doc.metadata.get("source", "")).parts)
            max_depth = 10  # Normalize depth to max of 10 levels
            depth_factor = min(path_depth / max_depth, 1.0)
            scores["depth_penalty"] = -self.scoring_weights["depth_penalty"] * depth_factor
            total_score += scores["depth_penalty"]

            # Recency boost
            scores["recency_boost"] = 0
            if "last_modified" in doc.metadata:
                last_modified = self._metadata_timestamp(doc.metadata["last_modified"])
                if last_modified is not None:
                    days_ago = (time.time() - last_modified) / (24 * 3600)
                    if days_ago < 30:  # 30-day window for recency
                        recency_factor = 1 - (days_ago / 30)
                        scores["recency_boost"] = (
                            self.scoring_weights["recency_boost"] * recency_factor
                        )
                        total_score += scores["recency_boost"]
                else:
                    logger.debug(
                        f"Invalid last_modified timestamp: {doc.metadata['last_modified']}"
                    )

        # Log scoring breakdown if debug is enabled
        if debug and logger.isEnabledFor(logging.DEBUG):
            source = doc.metadata.get("source", "unknown")
            logger.debug(f"\nScoring breakdown for {source}:")
            for factor, score in scores.items():
                logger.debug(f"  {factor:15}: {score:+.3f}")
            logger.debug(f"  {'total':15}: {total_score:.3f}")

        return total_score, scores

    def _matches_paths(
        self,
        doc: Document,
        paths: list[Path] | None = None,
        path_filters: tuple[str, ...] | None = None,
    ) -> bool:
        """Check if document matches any of the given paths or filters.

        Args:
            doc: Document to check
            paths: List of paths to match against (exact path matching)
            path_filters: List of glob patterns to match against

        Returns:
            bool: True if document matches any path or filter
        """
        if doc.metadata is None:
            return False
        source = doc.metadata.get("source", "")
        if not source:
            return False

        source_path = Path(source)

        path_match = True
        filter_match = True

        # Check exact path matches if paths are specified
        if paths:
            path_match = any(
                path.resolve() in source_path.parents or path.resolve() == source_path
                for path in paths
            )
            if not path_match:
                logger.debug(f"Path match failed: {source_path} not in {paths}")
                return False

        # Check pattern matches if filters are specified
        if path_filters:
            # Get both the full path and relative components for matching
            # Globs split on "/", so Windows separators have to be converted
            source_str = source_path.as_posix()
            source_name = source_path.name
            source_parts = source_path.parts

            filter_match = False  # Set to True if any pattern matches
            for pattern in path_filters:
                logger.debug(f"Checking pattern: {pattern} against {source_str}")

                # Handle different pattern types
                if pattern.startswith("*."):
                    # Simple extension filter
                    if source_name.endswith(pattern[1:]):
                        logger.debug(f"Matched extension pattern: {pattern}")
                        filter_match = True
                        break
                else:
                    # Convert pattern to parts for matching
                    pattern_path = Path(pattern)
                    pattern_parts = pattern_path.parts
                    glob_pattern = pattern.replace(os.sep, "/")

                    # Try different matching strategies
                    if (
                        _segment_glob_match(source_str, glob_pattern)
                        or _segment_glob_match(source_str, f"**/{glob_pattern}")
                        or (
                            len(pattern_parts) <= len(source_parts)
                            and _segment_glob_match(
                                Path(*source_parts[-len(pattern_parts) :]).as_posix(),
                                glob_pattern,
                            )
                        )
                    ):
                        logger.debug(f"Matched path pattern: {pattern}")
                        filter_match = True
                        break

            if not filter_match:
                logger.debug(f"No patterns matched: {source_str}")
                return False

        # Both conditions must be met (if specified)
        return path_match and filter_match

    def search(
        self,
        query: str,
        paths: list[Path] | None = None,
        n_results: int = 5,
        where: dict | None = None,
        group_chunks: bool = True,
        max_attempts: int = 3,
        explain: bool = False,
        path_filters: tuple[str, ...] | None = None,
    ) -> tuple[list[Document], list[float], list[dict[str, Any]] | None]:
        """Search for documents similar to the query.

        Note: Results are cached with 5-minute TTL for performance.

        Args:
            query: The search query text
            paths: List of paths to search within (exact path matching)
            n_results: Maximum number of results to return
            where: Additional where clauses for ChromaDB query
            group_chunks: Whether to group chunks from the same document
            max_attempts: Maximum number of search attempts
            explain: Whether to return scoring explanations
            path_filters: Glob patterns to filter documents by path. Supports:
                - Simple extension filters (*.md, *.py)
                - Path patterns (src/*.py, docs/**/*.md)
                - Multiple patterns can be combined

        Returns:
            Tuple of (documents, distances, explanations)
            - documents: List of matching Document objects
            - distances: List of embedding distances
            - explanations: List of scoring explanations (if explain=True)

        Examples:
            # Search in markdown files
            search("query", path_filters=("*.md",))

            # Search in Python files in src directory
            search("query", path_filters=("src/**/*.py",))

            # Search in multiple file types
            search("query", path_filters=("*.md", "*.py"))

            # Combine paths and filters
            search("query", paths=[Path("docs")], path_filters=("*.md",))
        """
        # Read before the query: a write that lands while we query bumps it, and
        # the put below then drops our (possibly pre-write) hits.
        cache_generation = search_cache_generation(self)

        # Check cache first (skip if explain=True since explanations aren't cached)
        if not explain:
            cache_key = CacheKey.from_search(
                query=query,
                paths=paths,
                n_results=n_results,
                where=where,
                group_chunks=group_chunks,
                path_filters=path_filters,
                embedding_model=self.embedding_model_name,
                index_version="v1",
            )

            cached_entry = self.cache.get(cache_key)
            if cached_entry:
                logger.debug(f"Cache hit for query: {query}")
                # Reconstruct Documents from cached data
                documents = [
                    Document(
                        content=content,
                        metadata=metadata,
                        doc_id=doc_id,
                    )
                    for content, metadata, doc_id in zip(
                        cached_entry.document_contents,
                        cached_entry.document_metadatas,
                        cached_entry.document_ids,
                    )
                ]
                return documents, cached_entry.distances, None

            logger.debug(f"Cache miss for query: {query}")

        # Get more results than needed to allow for filtering
        query_n_results = n_results * 3 if group_chunks else n_results

        def query_collection() -> QueryResult | None:
            # Prepare the filter and query together: after a rebuild the old
            # collection's matching sources must not constrain the new query.
            search_where = where.copy() if where else {}

            # Pre-filter documents based on all paths and patterns, so the top-k
            # query runs inside them instead of losing their documents to
            # higher-ranked ones outside.
            if path_filters or paths:
                logger.debug(f"Filtering with paths {paths} and patterns {path_filters}")
                matching_sources = self._sources_matching(paths, path_filters)
                if matching_sources:
                    logger.debug(f"Found {len(matching_sources)} matching files")
                    source_clause = {"source": {"$in": list(matching_sources)}}
                    search_where = (
                        {"$and": [search_where, source_clause]} if search_where else source_clause
                    )
                else:
                    logger.debug("No files matched the filter patterns")
                    return None

            # Query the collection.
            # Always embed via self.embedding_function when available so the query
            # dimension matches the stored vectors even when the collection handle
            # was loaded without an embedding function (e.g. the auto-detect path
            # loads via get_collection() with no ef to avoid chromadb conflicts;
            # falling back to query_texts in that case lets chromadb use its default
            # 384-dim MiniLM, which mismatches 768-dim ModernBERT stored vectors).
            #
            # When _stored_model_name is set, embedding_function is None because the
            # stored model could not be re-loaded (missing API key / weights).  In
            # that case we must NOT fall through to query_texts: ChromaDB would embed
            # with its default MiniLM (384-dim) against stored vectors of a different
            # dimension (e.g. 3072 for OpenRouter or 768 for sentence-transformers),
            # producing a cryptic dimension-mismatch error.  Raise early with a clear
            # message instead.
            if self.embedding_function is not None:
                query_input: dict[str, Any] = {"query_embeddings": self.embedding_function([query])}
            elif self._stored_model_name is not None:
                raise self._model_not_loaded("Cannot search")
            else:
                query_input = {"query_texts": [query]}
            return self.collection.query(
                **query_input,
                n_results=query_n_results,
                where=search_where or None,  # chromadb 1.x rejects empty dict
            )

        results = self._with_collection_refresh("query", query_collection)
        if results is None:
            return [], [], [] if explain else None

        result_ids = results["ids"] or [[]]
        result_docs = results["documents"] or [[]]
        result_metas = results["metadatas"] or [[]]
        result_dists = results["distances"] or [[]]

        if not result_ids[0]:
            return [], [], [] if explain else None

        # Process results
        if group_chunks:
            # Group by source document
            docs_by_source: dict[str, tuple[Document, float]] = {}
            for i, doc_id in enumerate(result_ids[0]):
                source_id = doc_id.split("#chunk")[0]
                if source_id not in docs_by_source:
                    doc = Document(
                        content=result_docs[0][i],
                        metadata=result_metas[0][i],  # type: ignore[arg-type]
                        doc_id=doc_id,
                    )
                    if self._matches_paths(doc, paths, path_filters):
                        docs_by_source[source_id] = (doc, result_dists[0][i])

            # Take top n results
            sorted_docs = sorted(docs_by_source.values(), key=lambda x: x[1])[:n_results]
            if sorted_docs:
                docs_tuple, dist_tuple = zip(*sorted_docs)
                documents = list(docs_tuple)
                distances = list(dist_tuple)
            else:
                documents, distances = [], []
        else:
            # Process individual chunks
            documents, distances, _ = self._process_individual_chunks(
                results, paths, n_results, explain, path_filters
            )

        # Add explanations if requested
        if explain:
            explanations = []
            for doc, distance in zip(documents, distances):
                score, score_breakdown = self.compute_relevance_score(
                    doc, distance, query, debug=explain
                )
                explanations.append(self.explain_scoring(query, doc, distance, score_breakdown))
            return list(documents), list(distances), explanations

        # Cache results before returning (only if not explain mode)
        cache_entry = CacheEntry(
            document_contents=[doc.content for doc in documents],
            document_metadatas=[doc.metadata for doc in documents],
            document_ids=[doc.doc_id or "" for doc in documents],
            distances=list(distances),
            created_at=datetime.now(),
            last_accessed=datetime.now(),
            access_count=0,
            workspace_mtime=0.0,  # TODO: Track workspace modification time
            index_mtime=0.0,  # TODO: Track index modification time
            embedding_time_ms=0.0,  # TODO: Track embedding time
            result_count=len(documents),
        )
        if put_search_cache_if_current(self, cache_key, cache_entry, cache_generation):
            logger.debug(f"Cached {len(documents)} results for query: {query}")
        else:
            logger.debug(f"Index changed during search, not caching: {query}")

        return list(documents), list(distances), None

    def _process_individual_chunks(
        self,
        results: Any,
        paths: list[Path] | None,
        n_results: int,
        explain: bool,
        path_filters: tuple[str, ...] | None = None,
    ) -> tuple[list[Document], list[float], list[dict]]:
        """Process search results as individual chunks."""
        documents: list[Document] = []
        distances: list[float] = []
        explanations: list[dict] = []
        seen_ids = set()

        ids_outer = results["ids"] or [[]]
        docs_outer = results["documents"] or [[]]
        metas_outer = results["metadatas"] or [[]]
        result_distances = (results["distances"] or [[]])[0] if "distances" in results else []

        for i, doc_id in enumerate(ids_outer[0]):
            if len(documents) >= n_results or doc_id in seen_ids:
                break

            doc = Document(
                content=docs_outer[0][i],
                metadata=metas_outer[0][i],
                doc_id=doc_id,
            )

            if not self._matches_paths(doc, paths, path_filters):
                continue

            documents.append(doc)
            distances.append(result_distances[i])
            seen_ids.add(doc_id)

        return documents, distances, explanations

    def _sources_matching(
        self, paths: list[Path] | None, path_filters: tuple[str, ...] | None
    ) -> set[str]:
        """Stored source paths that match ``paths`` and ``path_filters``."""
        # Like list_documents(), bound each read to avoid SQLite's variable
        # limit. Only metadata is needed, not the indexed document contents.
        page_size = 1000
        offset = 0
        matching_sources = set()
        while True:
            page = self.collection.get(limit=page_size, offset=offset, include=["metadatas"])
            for meta in page["metadatas"] or []:
                if not meta or "source" not in meta:
                    continue

                # Create a dummy document for path matching
                doc = Document(content="", metadata=dict(meta), doc_id="temp")

                # Chroma compares exact strings; retain the stored spelling
                # even though _matches_paths normalizes it through Path.
                if self._matches_paths(doc, paths=paths, path_filters=path_filters):
                    matching_sources.add(str(meta["source"]))

            page_count = len(page["ids"] or [])
            if page_count < page_size:
                return matching_sources
            offset += page_count

    def list_documents(self, group_by_source: bool = True) -> list[Document]:
        """List all documents in the index.

        Args:
            group_by_source: Whether to group chunks from the same document

        Returns:
            List of documents
        """
        return self._with_collection_refresh("list", lambda: self._list_documents(group_by_source))

    def _list_documents(self, group_by_source: bool) -> list[Document]:
        # Chroma's unbounded get() can exceed SQLite's variable limit on large
        # collections. Read bounded pages instead; callers still receive the
        # complete list.
        page_size = 1000
        result_ids: list[str] = []
        result_docs: list[str] = []
        result_metas: list[dict] = []
        offset = 0
        while True:
            results = self.collection.get(limit=page_size, offset=offset)
            page_ids = results["ids"] or []
            page_docs = results["documents"] or []
            page_metas = results["metadatas"] or []
            result_ids.extend(page_ids)
            result_docs.extend(page_docs)
            result_metas.extend(page_metas)  # type: ignore[arg-type]
            if len(page_ids) < page_size:
                break
            offset += len(page_ids)
        logger.debug("ChromaDB returned %d documents", len(result_ids))
        if result_ids:
            logger.debug("First document metadata: %s", result_metas[0])

        if not result_ids:
            return []

        if group_by_source:
            # Group chunks by source document
            doc_groups: dict[str, list[Document]] = {}

            for i, doc_id in enumerate(result_ids):
                doc = Document(
                    content=result_docs[i],
                    metadata=result_metas[i],  # type: ignore[arg-type]
                    doc_id=doc_id,
                )

                # Get source document ID (remove chunk suffix if present)
                source_id = doc_id.split("#chunk")[0]

                if source_id not in doc_groups:
                    doc_groups[source_id] = []
                doc_groups[source_id].append(doc)

            # Return first chunk from each document group
            return [chunks[0] for chunks in doc_groups.values()]
        else:
            # Return all documents/chunks
            return [
                Document(
                    content=result_docs[i],
                    metadata=result_metas[i],  # type: ignore[arg-type]
                    doc_id=doc_id,
                )
                for i, doc_id in enumerate(result_ids)
            ]

    def get_document_chunks(self, base_doc_id: str) -> list[Document]:
        """Get all chunks for a document.

        Args:
            base_doc_id: Base document ID (without chunk suffix)

        Returns:
            List of document chunks, ordered by chunk index
        """
        return self._with_collection_refresh(
            "chunk read", lambda: self._get_document_chunks(base_doc_id)
        )

    def _get_document_chunks(self, base_doc_id: str) -> list[Document]:
        # Hold the lock across the id scan and the reads, so a concurrent write
        # cannot shift the scan offsets or delete a chunk in between — either
        # would make reconstruct_document return truncated content.
        chunks = []
        with self._index_writer_lock():
            ids = self._document_ids(base_doc_id)
            for start in range(0, len(ids), _PAGE_SIZE):
                page = self.collection.get(ids=ids[start : start + _PAGE_SIZE])
                contents = page["documents"] or []
                metas = page["metadatas"] or []
                for i, doc_id in enumerate(page["ids"]):
                    metadata = dict(metas[i] or {})
                    chunks.append(
                        Document(
                            content=contents[i],
                            metadata=metadata,
                            doc_id=doc_id,
                            chunk_index=_int_or_none(metadata.get("chunk_index")),
                        )
                    )

        # The collection stores chunk_index only in metadata (Document.chunk_index
        # does not round-trip), and returns entries in storage order.
        chunks.sort(key=lambda x: x.chunk_index or 0)
        return chunks

    def reconstruct_document(self, doc_id: str) -> Document:
        """Reconstruct a full document from its chunks.

        Args:
            doc_id: Base document ID (without chunk suffix)

        Returns:
            Complete document
        """
        chunks = self.get_document_chunks(doc_id)
        if not chunks:
            raise ValueError(f"No chunks found for document {doc_id}")

        content = self._merge_chunk_contents(chunks)

        # Use metadata from first chunk, removing chunk-specific fields
        # Create clean metadata without chunk-specific fields
        metadata = chunks[0].metadata.copy()
        for key in [
            "chunk_index",
            "token_count",
            "is_chunk",
            "chunk_start",
            "chunk_end",
        ]:
            metadata.pop(key, None)

        return Document(
            content=content,
            metadata=metadata,
            doc_id=doc_id,
            source_path=chunks[0].source_path,
            last_modified=chunks[0].last_modified,
        )

    def _chunk_end(self, chunk: Document) -> int | None:
        """Token offset where ``chunk`` ends.

        Prefer the recorded ``chunk_end``; without it, derive the end from the
        chunk's start plus its token count (recorded, or by re-encoding).
        """
        end = _int_or_none(chunk.metadata.get("chunk_end"))
        if end is not None:
            return end
        start = _chunk_start(chunk)
        if start is None:
            return None
        count = _int_or_none(chunk.metadata.get("token_count"))
        if count is None:
            count = len(self.processor.encoding.encode(chunk.content, disallowed_special=()))
        return start + count

    def _merge_chunk_contents(self, chunks: list[Document]) -> str:
        """Concatenate ordered chunks, dropping the token overlap between neighbours.

        Chunks are cut from the original text, so they are joined as-is (no
        separator). A chunk that starts before the previous one ended repeats
        those tokens; the repeated text is located by re-encoding the chunk and
        checked against both neighbours before it is dropped, with a bounded
        suffix/prefix search as fallback.
        """
        encoding = self.processor.encoding
        content = chunks[0].content
        prev_end = self._chunk_end(chunks[0])
        for chunk in chunks[1:]:
            text = chunk.content
            start = _chunk_start(chunk)
            overlap = ""
            if prev_end is not None and start is not None and prev_end > start:
                tokens = encoding.encode(text, disallowed_special=())
                candidate = encoding.decode(tokens[: prev_end - start])
                if content.endswith(candidate) and text.startswith(candidate):
                    overlap = candidate
                else:
                    overlap = _overlap_near(content, text, len(candidate))
            content += text[len(overlap) :]
            prev_end = self._chunk_end(chunk)
        return content

    def verify_document(
        self,
        path: Path,
        content: str | None = None,
        retries: int = 3,
        delay: float = 0.2,
    ) -> bool:
        """Verify that a document is properly indexed.

        Args:
            path: Path to the document
            content: Optional content to verify (if different from file)
            retries: Number of verification attempts
            delay: Delay between retries

        Returns:
            bool: True if document is verified in index
        """
        search_content = content if content is not None else path.read_text(encoding="utf-8")[:100]
        canonical_path = str(path.resolve())

        for attempt in range(retries):
            try:
                results, _, _ = self.search(
                    search_content, n_results=1, where={"source": canonical_path}
                )
                if results and search_content in results[0].content:
                    logger.debug(f"Document verified on attempt {attempt + 1}: {path}")
                    return True
                time.sleep(delay)
            except Exception as e:
                logger.warning(f"Verification attempt {attempt + 1} failed: {e}")
                time.sleep(delay)

        logger.warning(f"Failed to verify document after {retries} attempts: {path}")
        return False

    def explain_scoring(
        self, query: str, doc: Document, distance: float, scores: dict[str, float]
    ) -> dict:
        """Explain the scoring breakdown for a document.

        Args:
            query: The search query
            doc: The document being scored
            distance: The embedding distance from ChromaDB
            scores: Score breakdown from compute_relevance_score

        Returns:
            dict: Detailed scoring breakdown with explanations
        """
        explanations = {}

        # Base similarity score
        explanations["base"] = f"Embedding similarity: {scores['base']:.3f}"

        # Term overlap
        query_terms = set(query.lower().split())
        content_terms = set(doc.content.lower().split())
        term_overlap = len(query_terms & content_terms) / len(query_terms) if query_terms else 0.0
        explanations["term_overlap"] = (
            f"Term overlap {term_overlap:.1%}: +{scores['term_overlap']:.3f}"
        )

        # Path depth
        if "depth_penalty" in scores:
            path_depth = len(Path(doc.metadata.get("source", "")).parts)
            explanations["depth_penalty"] = (
                f"Path depth {path_depth}: {scores['depth_penalty']:.3f}"
            )

        # Recency
        if "recency_boost" in scores:
            if doc.metadata and "last_modified" in doc.metadata:
                last_modified = self._metadata_timestamp(doc.metadata["last_modified"])
                if last_modified is not None:
                    days_ago = (time.time() - last_modified) / (24 * 3600)
                    if days_ago < 30:
                        explanations["recency_boost"] = (
                            f"Modified {days_ago:.1f} days ago: +{scores['recency_boost']:.3f}"
                        )
                    else:
                        explanations["recency_boost"] = f"Modified {days_ago:.1f} days ago: +0"
                else:
                    explanations["recency_boost"] = "Invalid modification time: +0"

        return {
            "scores": scores,
            "explanations": explanations,
            "total_score": sum(scores.values()),
            "weights": self.scoring_weights,
        }

    def get_status(self) -> dict:
        """Get status information about the index.

        Returns:
            dict: Status information including:
                - collection_name: Name of the collection
                - storage_type: "persistent" or "in-memory"
                - persist_directory: Path to persist directory (if persistent)
                - document_count: Number of unique source documents
                - chunk_count: Total number of chunks
                - source_stats: Statistics about document sources
                - config: Basic configuration information
        """
        # Get all documents to analyze
        results = self._with_collection_refresh("status", lambda: self.collection.get())
        result_ids = results["ids"] or []
        result_metas = results["metadatas"] or []

        # Count unique source documents
        sources = set()
        source_stats: dict[str, int] = {}  # Extension -> count

        for metadata in result_metas:
            if metadata and "source" in metadata:
                sources.add(metadata["source"])
                # Get file extension statistics
                ext = Path(str(metadata["source"])).suffix
                source_stats[ext] = source_stats.get(ext, 0) + 1

        status = {
            "collection_name": self.collection_name,
            "storage_type": "persistent" if self.is_persistent else "in-memory",
            "document_count": len(sources),
            "chunk_count": len(result_ids),
            "source_stats": source_stats,
            "config": {
                "chunk_size": self.processor.chunk_size,
                "chunk_overlap": self.processor.chunk_overlap,
                "embedding_model": self.embedding_model_name,
            },
        }

        if self.is_persistent and self.persist_directory:
            status["persist_directory"] = str(self.persist_directory)

        return status

    def _iter_ids(self, where: dict | None = None) -> Generator[str, None, None]:
        """Yield all ids (optionally filtered), read in bounded pages.

        Chroma's unbounded get() can exceed SQLite's variable limit on large
        collections.
        """
        offset = 0
        while True:
            page = self.collection.get(where=where, include=[], limit=_PAGE_SIZE, offset=offset)[
                "ids"
            ]
            yield from page
            if len(page) < _PAGE_SIZE:
                return
            offset += len(page)

    def _document_ids(self, base_doc_id: str) -> list[str]:
        """Ids of a document and its chunks.

        Chunk ids are "<base_id>#chunk<i>-<start>" and chroma has no id-prefix
        filter, so scan the ids. Match the "#chunk" separator too: a bare prefix
        test also claims any id that merely extends this one.
        """
        chunk_prefix = f"{base_doc_id}#chunk"
        return [i for i in self._iter_ids() if i == base_doc_id or i.startswith(chunk_prefix)]

    def _delete_document_ids(self, doc_id: str, deleted: list[int]) -> None:
        """Delete the entries for ``doc_id``, counting each deleted page in ``deleted[0]``.

        The count is kept outside the call so pages deleted before an exception
        are still counted by the caller.
        """
        # Hold the lock across the paged reads: a concurrent write would shift
        # the offsets and skip ids.
        with self._index_writer_lock():
            # Callers may also pass a source path; keep deleting by source.
            by_source = set(self._iter_ids(where={"source": doc_id}))
            ids = sorted(set(self._document_ids(doc_id)) | by_source)
            for start in range(0, len(ids), _PAGE_SIZE):
                page = ids[start : start + _PAGE_SIZE]
                self.collection.delete(ids=page)
                deleted[0] += len(page)

    def delete_document(self, doc_id: str) -> bool:
        """Delete a document and all its chunks from the index.

        Args:
            doc_id: Base document ID (without chunk suffix), or a source path

        Returns:
            bool: True if entries were found and deleted, False if nothing
            matched or the delete failed
        """
        deleted = [0]
        try:
            try:
                self._delete_document_ids(doc_id, deleted)
            except NotFoundError:
                # The cached Collection object is stale: the collection was
                # recreated (reset_collection in another process) before the
                # delete finished. Re-bind and retry once against the new
                # collection, as delete_documents does — never wipe the index.
                # Entries already deleted from the old collection still count.
                logger.debug("Collection handle stale on delete_document; refreshing and retrying")
                self._refresh_collection()
                self._delete_document_ids(doc_id, deleted)
        except Exception as e:
            logger.error(f"Error deleting document {doc_id}: {e}")
            return False
        finally:
            self._invalidate_search_cache()

        if not deleted[0]:
            logger.debug(f"No document or chunks found for: {doc_id}")
            return False
        logger.debug(f"Deleted {deleted[0]} entries for: {doc_id}")
        return True

    @staticmethod
    def _is_git_ignored(repo_dir: Path, path: Path) -> bool:
        """Whether git ignores ``path``; tracked files never count as ignored."""
        result = subprocess.run(
            ["git", "-C", str(repo_dir), "check-ignore", "-q", "--", str(path)],
            capture_output=True,
            check=False,
        )
        # 128 (e.g. a path inside a submodule) means no rule of this repo applies.
        return result.returncode == 0

    def _get_valid_files(
        self,
        path: Path,
        glob_pattern: str = "**/*.*",
        file_limit: int = 100_000,
        allowed_roots: Sequence[Path] | None = None,
    ) -> set[Path]:
        """Get valid files for indexing from a path.

        Args:
            path: Path to scan (file or directory)
            glob_pattern: Pattern to match files (only used for directories)
            file_limit: Maximum number of files to return
            allowed_roots: Resolved directories a single file must stay inside.
                This is a pre-filter on the resolved path; the binding check is
                made again on the opened descriptor in ``Document.from_file``.

        Returns:
            Set of valid file paths
        """
        if not isinstance(file_limit, int):
            raise TypeError("file_limit must be an integer")
        if file_limit < 0:
            raise ValueError("file_limit must be >= 0")

        valid_files: set[Path] = set()
        path = path.resolve()  # Resolve path first

        # The caller's check and this read must share one resolution: the path
        # may have been swapped for a link after that check. Check before
        # branching, so a swapped-in *directory* is rejected too — the
        # directory branch below compares against the already-resolved path.
        if allowed_roots is not None and not any(path.is_relative_to(r) for r in allowed_roots):
            logger.warning(f"Skipping path outside the allowed roots: {path}")
            return valid_files

        # An explicitly requested file or directory fails loudly rather than
        # silently indexing nothing; entries *inside* a directory are skipped.
        if not _utf8_representable_paths([path]):
            raise ValueError(f"Cannot index a path with a non-UTF-8 name: {str(path)!r}")

        # If it's a file, just validate it
        if path.is_file():
            valid_files.add(path)
            return valid_files

        # For directories, use git ls-files if possible
        try:
            # Check if directory is in a git repo
            subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--git-dir"],
                capture_output=True,
                check=True,
            )

            # Get list of tracked files (-z: NUL-separated, unquoted paths so
            # non-ASCII names are not C-quoted when core.quotepath=true).
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(path),
                    "ls-files",
                    "-z",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                ],
                capture_output=True,
                check=True,
            )
            files = [path / os.fsdecode(p) for p in result.stdout.split(b"\0") if p]
            gitignore_patterns = None  # No need for gitignore in git mode
            logger.debug("Using git ls-files for file listing")
        except (subprocess.CalledProcessError, FileNotFoundError):
            # Not a git repo or git not available, fall back to glob
            files = list(path.glob(glob_pattern))
            gitignore_patterns = self._load_gitignore(path)

        # An undecodable name used to abort indexing of the whole directory.
        files = _utf8_representable_paths(files)

        for f in files:
            if not f.is_file():
                continue

            # Check gitignore patterns if in glob mode
            if gitignore_patterns and self._is_ignored(f, gitignore_patterns):
                continue

            rel_path = f.relative_to(path).as_posix()
            if not _glob_match_path(rel_path, glob_pattern):
                continue

            # Resolve symlinks to target
            try:
                resolved = f.resolve()
            except Exception as e:
                logger.warning(f"Error resolving symlink: {f} -> {e}")
                continue

            # A link can point at any readable file. Following it out of the
            # scanned tree would index content the caller never asked for.
            if not resolved.is_relative_to(path):
                logger.warning(f"Skipping symlink that leaves {path}: {f} -> {resolved}")
                continue

            # Chunks are stored under the target, so a link (the file or a
            # directory above it) is only followed to a file this scan would
            # index under its own name.
            if resolved != f:
                target_rel = resolved.relative_to(path).as_posix()
                if not _glob_match_path(target_rel, glob_pattern):
                    logger.debug(f"Skipping symlink to unselected file: {f} -> {resolved}")
                    continue
                if (
                    self._is_ignored(resolved, gitignore_patterns)
                    if gitignore_patterns is not None
                    else self._is_git_ignored(path, resolved)
                ):
                    logger.debug(f"Skipping symlink to ignored file: {f} -> {resolved}")
                    continue

            if self._is_persist_artifact(resolved):
                logger.debug(f"Skipping persist-dir artifact: {resolved}")
                continue

            # The link's own name can be valid UTF-8 while its target is not.
            if not _utf8_representable_paths([resolved]):
                continue

            valid_files.add(resolved)

        # Check file limit. Strict greater-than: a corpus that lands exactly on
        # the cap is complete, not truncated, so it must not log an ERROR.
        if len(valid_files) > file_limit:
            logger.error(
                f"File limit ({file_limit}) reached, was {len(valid_files)}. "
                f"Increase the file limit or use a more specific glob pattern than '{glob_pattern}'."
            )
            # Sort before slicing so truncation is deterministic. Set iteration
            # order is arbitrary; without a sort, a corpus over the cap would
            # index a different subset each run and never reach a stable state.
            valid_files = set(sorted(valid_files)[:file_limit])

        return valid_files

    def collect_documents(
        self,
        path: Path,
        glob_pattern: str = "**/*.*",
        file_limit: int = 100_000,
        allowed_roots: Sequence[Path] | None = None,
    ) -> list[Document]:
        """Collect documents from a file or directory without processing them.

        Args:
            path: Path to collect documents from
            glob_pattern: Pattern to match files (only used for directories)
            file_limit: Maximum number of files to collect per directory
            allowed_roots: See ``_get_valid_files``.

        Returns:
            List of documents ready for processing
        """
        documents: list[Document] = []
        valid_files = self._get_valid_files(path, glob_pattern, file_limit, allowed_roots)

        if not valid_files:
            logger.debug(f"No valid files found in {path}")
            return documents

        # Process files in order (least deep first)
        is_dir = path.is_dir()
        for file_path in sorted(valid_files, key=lambda x: len(x.parts)):
            logger.debug(f"Processing {file_path}")
            try:
                docs = Document.from_file(file_path, self.processor, allowed_roots)
                chunks = list(docs)
            except PathEscapedRootsError as e:
                # Swapped for an escaping link after the resolve above: skip it.
                logger.warning(f"Skipping {file_path}: {e}")
                continue
            except OSError as e:
                if not is_dir:
                    raise  # an explicitly requested file stays a hard error
                # Listed, then deleted or unreadable: skip it, keep the tree.
                logger.warning(f"Skipping {file_path}: {e}")
                continue
            logger.debug(f"Created {len(chunks)} chunks from {file_path}")
            for i, chunk in enumerate(chunks):
                logger.debug(
                    f"Chunk {i} (length: {len(chunk.content)} chars): {chunk.content[:100]}..."
                )
            documents.extend(chunks)

        return documents

    def index_file(self, path: Path, allowed_roots: Sequence[Path] | None = None) -> int:
        """Index a single file.

        Args:
            path: Path to the file to index
            allowed_roots: When given, a file whose resolved path is outside every
                root is skipped (0 documents). Callers that checked the path
                earlier pass this so the check and the read share one resolution.

        Returns:
            Number of documents indexed
        """
        # Collect inside the lock too: otherwise a waiting writer could apply
        # an older file generation after a newer replacement has completed.
        with self._index_writer_lock():
            return self._index_file_locked(path, allowed_roots)

    def _index_file_locked(self, path: Path, allowed_roots: Sequence[Path] | None = None) -> int:
        documents = self.collect_documents(path, allowed_roots=allowed_roots)
        stored = [doc for doc in documents if not _is_tombstone(doc)]
        sources = sorted({str(s) for doc in documents if (s := doc.metadata.get("source"))})

        # Add first, then drop whatever old ids the source no longer produces.
        # An emptied file yields only a tombstone, so it has no new ids and the
        # sweep removes everything previously indexed for it. Deleting before
        # the add would lose the old chunks whenever the add fails.
        self._add_then_sweep(stored, sources)
        return len(stored)

    def get_all_documents(self) -> list[Document]:
        """Get all documents from the index.

        Returns:
            List of all documents in the index, including all chunks.
        """
        logger.debug("Getting all documents from index")
        docs = self.list_documents(group_by_source=False)
        for doc in docs:
            logger.debug("Retrieved document with metadata: %s", doc.metadata)
        return docs
