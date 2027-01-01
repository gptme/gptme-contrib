import hashlib
import json
import logging
import math
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import weakref
from _thread import LockType
from collections.abc import Callable
from functools import cached_property
from pathlib import Path
from typing import Any

from chromadb import Collection
from chromadb.api.types import Documents, EmbeddingFunction
from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

logger = logging.getLogger(__name__)


def _effective_cpu_count(max_threads: int = 4) -> int:
    """Return usable CPU count respecting Linux cgroup quotas, capped at ``max_threads``.

    ONNXRuntime defaults to spawning one thread per host CPU and pinning affinity,
    which causes severe thread contention and ``pthread_setaffinity_np`` errors
    inside containers with CPU quotas.
    """
    quota_cpus: int | None = None
    try:
        cpu_max = Path("/sys/fs/cgroup/cpu.max").read_text(encoding="utf-8").strip().split()
        if len(cpu_max) == 2 and cpu_max[0] != "max":
            quota_us, period_us = int(cpu_max[0]), int(cpu_max[1])
            if quota_us > 0 and period_us > 0:
                quota_cpus = max(1, math.ceil(quota_us / period_us))
    except OSError:
        pass
    if quota_cpus is None:
        try:
            quota_us = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text(encoding="utf-8"))
            period_us = int(
                Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text(encoding="utf-8")
            )
            if quota_us > 0 and period_us > 0:
                quota_cpus = max(1, math.ceil(quota_us / period_us))
        except OSError:
            pass
    if sys.platform == "linux":
        avail = len(os.sched_getaffinity(0))
    else:
        avail = os.cpu_count() or 1
    effective = min(avail, quota_cpus) if quota_cpus is not None else avail
    return max(1, min(max_threads, effective))


def onnx_chunks(chunk_size: int | None, chunk_overlap: int | None) -> tuple[int, int]:
    """Chunk defaults for ONNXMiniLMEmbedding, keeping explicitly given values.

    The model drops input after 256 wordpieces. Measured on 250 Markdown files,
    0.8% of 160-token chunks are longer than that, against 16% at 192. On 200 Python
    files it is 2.3% of the 160-token chunks, and the overlap repeats part of the cut end.
    """
    return (
        160 if chunk_size is None else chunk_size,
        32 if chunk_overlap is None else chunk_overlap,
    )


def sentence_transformer_chunks(
    embedding_function: object, chunk_size: int | None, chunk_overlap: int | None
) -> tuple[int, int]:
    """Chunk defaults that fit what a sentence-transformers model reads, at most 1000/200.

    A model drops input after ``max_seq_length`` word pieces: 256 for MiniLM, 384 for
    MPNet. Uses the ratio measured in :func:`onnx_chunks` (160 tokens for 256 pieces).
    Explicitly given values are kept.
    """
    limit = getattr(getattr(embedding_function, "model", None), "max_seq_length", None)
    size = min(1000, limit * 5 // 8) if isinstance(limit, int) and limit >= 8 else 1000
    return (
        size if chunk_size is None else chunk_size,
        size // 5 if chunk_overlap is None else chunk_overlap,
    )


def stored_model_error(problem: str, name: str, backend: str | None) -> RuntimeError:
    """Why an index cannot be used with its stored model, and what to do about it."""
    if backend == "default":
        # Always installed: another model was asked for, or rebinding failed.
        return RuntimeError(
            f"{problem}: the stored embedding model {name!r} is not in use. Leave out "
            "--embedding-function to use it, or rebuild the index with --force-recreate."
        )
    remedy = "set OPENROUTER_API_KEY" if backend == "openrouter" else "install gptme-rag[torch]"
    return RuntimeError(
        f"{problem}: the stored embedding model {name!r} is not in use. "
        "If you passed --embedding-function, leave it out. "
        f"Otherwise {remedy} to keep using it, or rebuild the index with "
        "`gptme-rag index DIR --embedding-function default --force-recreate`."
    )


def require_same_model(open_index: Collection, rebuilt: Collection) -> None:
    """Refuse a rebuilt index whose embedding model is not the one in use.

    Two models can share a dimension, and then a write would silently mix
    vectors that cannot be compared. A missing label means the default model,
    because the indexer names every other model it writes.
    """
    ours, theirs = (
        (c.metadata or {}).get("embedding_model") or "default" for c in (open_index, rebuilt)
    )
    if ours != theirs:
        raise RuntimeError(
            f"The index was rebuilt with embedding model {theirs!r}, but this process "
            f"uses {ours!r}. Restart it to use the rebuilt index."
        )


class ONNXMiniLMEmbedding(ONNXMiniLM_L6_V2):
    """ChromaDB's built-in ONNX MiniLM-L6-v2 embedder with cgroup-aware thread caps."""

    @staticmethod
    def name() -> str:
        return "default"

    @cached_property
    def model(self) -> Any:  # type: ignore[override]
        self._download_model_if_not_exists()
        so = self.ort.SessionOptions()
        so.log_severity_level = 3
        so.graph_optimization_level = self.ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.intra_op_num_threads = _effective_cpu_count()
        so.inter_op_num_threads = 1
        providers = list(self._preferred_providers) if self._preferred_providers else None
        if providers and "CoreMLExecutionProvider" in providers:
            providers.remove("CoreMLExecutionProvider")
        if not providers:
            providers = ["CPUExecutionProvider"]
        return self.ort.InferenceSession(
            os.path.join(self.DOWNLOAD_PATH, self.EXTRACTED_FOLDER_NAME, "model.onnx"),
            providers=providers,
            sess_options=so,
        )


# Lazily imported so the default ONNX path never pays torch/sentence-transformers
# import cost or requires the optional ``torch`` extra.
SentenceTransformer: Any = None
_REAL_SENTENCE_TRANSFORMER: Any = None
# Weak values: a loaded model stays shared while any embedder holds it and is
# freed once the last one is gone, so long-running processes do not pin every
# model they ever loaded.
_SENTENCE_TRANSFORMER_CACHE: weakref.WeakValueDictionary[tuple[str, str], Any] = (
    weakref.WeakValueDictionary()
)
_SENTENCE_TRANSFORMER_ENCODE_LOCKS: weakref.WeakKeyDictionary[Any, LockType] = (
    weakref.WeakKeyDictionary()
)
_SENTENCE_TRANSFORMER_CACHE_LOCK = threading.Lock()


def _load_sentence_transformer_cls() -> Any:
    """Import and cache ``sentence_transformers.SentenceTransformer`` on demand."""
    global SentenceTransformer, _REAL_SENTENCE_TRANSFORMER
    if SentenceTransformer is None:
        try:
            from sentence_transformers import SentenceTransformer as _st
        except ModuleNotFoundError as exc:
            raise ImportError(
                "This embedding model requires the optional 'torch' extra "
                "(sentence-transformers). Install it with: "
                'pipx install "gptme-rag[torch]" or uv tool install "gptme-rag[torch]"'
            ) from exc
        _REAL_SENTENCE_TRANSFORMER = _st
        SentenceTransformer = _st
    return SentenceTransformer


def _get_sentence_transformer(model_name: str, device: str) -> tuple[Any, LockType]:
    """Return a shared SentenceTransformer for ``(model_name, device)`` and its encode lock.

    Reusing the loaded read-only model avoids repeated weight deserialization
    and HuggingFace Hub metadata checks when multiple Indexer instances are
    created in the same process. The model's fast tokenizer is not safe for
    concurrent use ("Already borrowed"), so every holder of a shared model must
    call ``encode`` under the returned lock. Monkeypatched ``SentenceTransformer``
    classes (used in tests) bypass the cache.
    """
    st_cls = _load_sentence_transformer_cls()
    if st_cls is not _REAL_SENTENCE_TRANSFORMER:
        return st_cls(model_name, device=device), threading.Lock()
    key = (model_name, device)
    with _SENTENCE_TRANSFORMER_CACHE_LOCK:
        model = _SENTENCE_TRANSFORMER_CACHE.get(key)
        if model is None:
            model = st_cls(model_name, device=device)
            _SENTENCE_TRANSFORMER_CACHE[key] = model
            _SENTENCE_TRANSFORMER_ENCODE_LOCKS[model] = threading.Lock()
        return model, _SENTENCE_TRANSFORMER_ENCODE_LOCKS[model]


OPENROUTER_EMBEDDINGS_ENDPOINT = "https://openrouter.ai/api/v1/embeddings"
DEFAULT_OPENROUTER_EMBEDDING_MODEL = "openai/text-embedding-3-large"
DEFAULT_OPENROUTER_MAX_INPUTS_PER_REQUEST = 64
DEFAULT_OPENROUTER_MAX_TOKENS_PER_REQUEST = 24_000


class ModernBERTEmbedding(EmbeddingFunction):
    def __init__(
        self,
        model_name: str = "joe32140/ModernBERT-base-msmarco",
        device: str = "cpu",
        cache_path: Path | None = None,
    ):
        """Initialize ModernBERT embedding function.

        Args:
            model_name: Name of the ModernBERT model to use. Options:
                - "joe32140/ModernBERT-base-msmarco" (default, optimized for retrieval)
                  Best for search/retrieval tasks, trained with contrastive learning on MS MARCO.
                  Recommended chunk size: 512-1024 tokens for general text, 256-512 for code.
                - "answerdotai/ModernBERT-base" (general purpose)
                  Better for tasks requiring deeper semantic understanding.
                  Can handle longer chunks (up to 8192 tokens).
            device: Device to run the model on (defaults to 'cpu')
            cache_path: SQLite file for the content-hash embedding cache. ``None``
                reads ``GPTME_RAG_EMBEDDING_CACHE`` (a path, or ``off`` to
                disable) and otherwise uses ``~/.cache/gptme-rag/local-embeddings.sqlite``.

        Note:
            The msmarco variant is specifically optimized for retrieval tasks and should give
            better results for search/similarity use cases. It works best with smaller chunk
            sizes as it's trained on passage-level data.
        """
        self.model_name = model_name
        self.is_msmarco = "msmarco" in model_name.lower()
        self.model, self._encode_lock = _get_sentence_transformer(model_name, device)
        self.cache_model = _sentence_transformer_cache_key(model_name, self.model)
        self.cache = (
            _open_local_embedding_cache(cache_path) if self.cache_model is not None else None
        )
        if self.cache_model is None:
            logger.warning(
                "Sentence-transformers model %s has no resolved revision; "
                "disabling the persistent embedding cache",
                model_name,
            )
        self.stats = {"cached_texts": 0, "embedded_texts": 0}
        self._stats_lock = threading.Lock()

    def _encode(self, texts: list[str]) -> list[list[float]]:
        # Batch inputs for efficiency
        with self._encode_lock:
            embeddings: list[list[float]] = self.model.encode(
                texts,
                batch_size=32,  # Adjust based on GPU memory
                convert_to_numpy=True,
                normalize_embeddings=True,  # Normalize for cosine similarity
            ).tolist()
        return embeddings

    def __call__(self, texts: Documents) -> list[list[float]]:  # type: ignore[override]
        """Generate embeddings for the input texts.

        Args:
            texts: List of texts to embed

        Returns:
            List of embeddings
        """
        return cached_encode(
            list(texts),
            encode=self._encode,
            model_name=self.cache_model or self.model_name,
            cache=self.cache,
            stats=self.stats,
            stats_lock=self._stats_lock,
        )


def resolve_openrouter_api_key() -> str | None:
    """Return an OpenRouter API key from the environment, if configured."""
    return os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENROUTER_API_KEY_EVAL")


def _default_openrouter_cache_path() -> Path:
    cache_root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return cache_root / "gptme-rag" / "openrouter-embeddings.sqlite"


def _ensure_private_cache_file(path: Path) -> None:
    """Create ``path`` with 0600 mode before sqlite opens it.

    For a *new* file, permissions are set via :func:`os.fchmod` on the open
    file descriptor *before* closing it.  This is race-free: no window exists
    between creation and the first chmod in which another process could read the
    file at the wrong permissions.  The unconditional :func:`os.chmod` afterward
    corrects *existing* files whose permissions may have drifted (e.g. created
    by an older version of this code).
    """
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.fchmod(fd, 0o600)  # race-free: set perms on fd before closing
        os.close(fd)
    os.chmod(path, 0o600)  # correct existing files whose perms may have drifted


class _SQLiteEmbeddingCache:
    """Small SQLite cache keyed by embedding model and content hash.

    Bounded by ``max_rows``: before each insert batch, the oldest entries (by
    ``accessed_at``) are pruned to make room so that freshly inserted rows are
    never evicted.  If the batch itself exceeds ``max_rows``, it is truncated to
    the last ``max_rows`` items before the prune/insert step.
    """

    DEFAULT_MAX_ROWS = 100_000  # ~3-4 GB at 3072-dim float32; safe default

    def __init__(self, path: Path, max_rows: int = DEFAULT_MAX_ROWS):
        path = path.expanduser()
        # 0o700: cache directory is owner-only; defence-in-depth alongside
        # the per-file 0o600 set by _ensure_private_cache_file.
        # Note: mkdir(mode=) is ignored when the directory already exists; the
        # explicit chmod below corrects pre-existing directories.
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass  # best-effort; the file-level 0o600 is the primary guard
        self.max_rows = max_rows
        _ensure_private_cache_file(path)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        # busy_timeout must come before journal_mode=WAL: if two processes
        # race to open a brand-new file and set WAL simultaneously, the loser
        # raises OperationalError immediately without a timeout.  5 s is
        # enough for any realistic cold-start contention.
        self.conn.execute("PRAGMA busy_timeout=5000")
        # WAL mode allows concurrent readers while a writer holds the lock,
        # and prevents "database is locked" errors when multiple processes
        # (e.g. parallel indexing runs) read the cache simultaneously.
        self.conn.execute("PRAGMA journal_mode=WAL")
        os.chmod(path, 0o600)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS embeddings ("
            "model TEXT NOT NULL, "
            "content_hash TEXT NOT NULL, "
            "embedding_json TEXT NOT NULL, "
            "accessed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')), "
            "PRIMARY KEY (model, content_hash)"
            ")"
        )
        # Migrate existing caches that lack the accessed_at column.
        try:
            self.conn.execute(
                "ALTER TABLE embeddings ADD COLUMN accessed_at TEXT NOT NULL DEFAULT '2000-01-01T00:00:00.000Z'"
            )
        except sqlite3.OperationalError:
            pass  # Column already exists
        self.conn.commit()
        self.lock = threading.Lock()

    @staticmethod
    def content_hash(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()

    def get_many(self, model: str, hashes: list[str]) -> dict[str, list[float]]:
        if not hashes:
            return {}

        found: dict[str, list[float]] = {}
        with self.lock:
            for offset in range(0, len(hashes), 500):
                chunk = list(dict.fromkeys(hashes[offset : offset + 500]))
                placeholders = ",".join("?" for _ in chunk)
                rows = self.conn.execute(
                    "SELECT content_hash, embedding_json FROM embeddings "
                    f"WHERE model = ? AND content_hash IN ({placeholders})",
                    [model, *chunk],
                ).fetchall()
                valid_hashes: list[str] = []
                for content_hash, embedding_json in rows:
                    try:
                        vector = json.loads(embedding_json)
                    except (TypeError, ValueError):
                        logger.warning(
                            "Ignoring malformed embedding cache row for model %s, hash %s",
                            model,
                            content_hash,
                        )
                        continue
                    if not _is_embedding_vector(vector):
                        logger.warning(
                            "Ignoring invalid embedding cache row for model %s, hash %s",
                            model,
                            content_hash,
                        )
                        continue
                    found[content_hash] = vector
                    valid_hashes.append(content_hash)
                if valid_hashes:
                    update_placeholders = ",".join("?" for _ in valid_hashes)
                    self.conn.execute(
                        "UPDATE embeddings "
                        "SET accessed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                        f"WHERE model = ? AND content_hash IN ({update_placeholders})",
                        [model, *valid_hashes],
                    )
            self.conn.commit()
        return found

    def put_many(self, model: str, items: list[tuple[str, list[float]]]) -> None:
        if not items:
            return
        # If the batch itself exceeds max_rows, keep only the last max_rows items.
        if len(items) > self.max_rows:
            items = items[-self.max_rows :]

        now = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
        with self.lock:
            # Prune BEFORE inserting so freshly inserted rows always survive.
            # All rows in an executemany batch get the same accessed_at timestamp,
            # so a post-insert prune has no tiebreaker and can arbitrarily evict
            # just-inserted entries.  Pre-emptively free (len(items)) slots instead.
            row_count = self.conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
            target = self.max_rows - len(items)
            if row_count > target:
                excess = row_count - target
                self.conn.execute(
                    "DELETE FROM embeddings WHERE (model, content_hash) IN ("
                    "  SELECT model, content_hash FROM embeddings ORDER BY accessed_at ASC LIMIT ?"
                    ")",
                    (excess,),
                )
            self.conn.executemany(
                f"INSERT OR REPLACE INTO embeddings "
                f"(model, content_hash, embedding_json, accessed_at) VALUES (?, ?, ?, ({now}))",
                [(model, content_hash, json.dumps(vector)) for content_hash, vector in items],
            )
            self.conn.commit()


LOCAL_EMBEDDING_CACHE_ENV = "GPTME_RAG_EMBEDDING_CACHE"
_CACHE_DISABLED_VALUES = frozenset({"0", "off", "false", "no", "none"})


def _is_embedding_vector(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(
            isinstance(component, int | float) and not isinstance(component, bool)
            for component in value
        )
    )


def _sentence_transformer_cache_key(model_name: str, model: object) -> str | None:
    """Return a key pinned to the model weights resolved by transformers."""
    modules = getattr(model, "modules", None)
    if not callable(modules):
        return None
    for module in modules():
        config = getattr(module, "config", None)
        revision = getattr(config, "_commit_hash", None)
        if isinstance(revision, str) and revision:
            return f"{model_name}@{revision}"
    return None


def _default_local_cache_path() -> Path:
    raw_root = os.environ.get("XDG_CACHE_HOME", "").strip()
    cache_root = Path(raw_root) if raw_root else Path.home() / ".cache"
    return cache_root / "gptme-rag" / "local-embeddings.sqlite"


def _open_local_embedding_cache(cache_path: Path | None) -> "_SQLiteEmbeddingCache | None":
    """Open the content-hash cache for local (sentence-transformers) embeddings.

    Local embedding on CPU is the dominant cost of an incremental index run:
    change detection is per *file* (content hash), so one appended line
    re-embeds every chunk of that file, although all but the last chunk are
    byte-identical to what is already stored. Caching by chunk content hash
    turns those into lookups.

    Resolution order: explicit ``cache_path``; ``GPTME_RAG_EMBEDDING_CACHE``
    (``off``/``0``/``false`` disables, anything else is a path); the default
    under ``XDG_CACHE_HOME``. Returns ``None`` when disabled or unopenable —
    embedding must never fail because the cache did.
    """
    if cache_path is None:
        raw = os.environ.get(LOCAL_EMBEDDING_CACHE_ENV, "").strip()
        if raw.lower() in _CACHE_DISABLED_VALUES:
            return None
        cache_path = Path(raw) if raw else _default_local_cache_path()
    try:
        return _SQLiteEmbeddingCache(cache_path)
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Local embedding cache unavailable at %s: %s", cache_path, exc)
        return None


def cached_encode(
    texts: list[str],
    *,
    encode: Callable[[list[str]], list[list[float]]],
    model_name: str,
    cache: "_SQLiteEmbeddingCache | None",
    stats: dict[str, int] | None = None,
    stats_lock: LockType | None = None,
) -> list[list[float]]:
    """Embed ``texts`` with ``encode``, computing only cache misses.

    Duplicate texts within one call are embedded once. Cache read/write
    failures degrade to plain encoding. ``stats`` (``cached_texts`` /
    ``embedded_texts``) is incremented in place when given.
    """
    if not texts:
        return []
    hashes = [_SQLiteEmbeddingCache.content_hash(text) for text in texts]
    if cache is None:
        unique: dict[str, str] = {}
        for content_hash, text in zip(hashes, texts):
            unique.setdefault(content_hash, text)
        vectors = encode(list(unique.values()))
        encoded = dict(zip(unique, vectors))
        _increment_cache_stats(stats, stats_lock, cached=0, embedded=len(unique))
        return [encoded[content_hash] for content_hash in hashes]

    try:
        cached = cache.get_many(model_name, list(dict.fromkeys(hashes)))
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("Embedding cache read failed; embedding all %d texts: %s", len(texts), exc)
        cached = {}
    n_cached = sum(1 for content_hash in hashes if content_hash in cached)

    missing: dict[str, str] = {}
    for content_hash, text in zip(hashes, texts):
        if content_hash not in cached and content_hash not in missing:
            missing[content_hash] = text
    if missing:
        fresh_vectors = encode(list(missing.values()))
        fresh = list(zip(missing.keys(), fresh_vectors))
        cached.update(fresh)
        try:
            cache.put_many(model_name, fresh)
        except sqlite3.Error as exc:
            logger.warning("Embedding cache write failed for %d texts: %s", len(fresh), exc)
    _increment_cache_stats(stats, stats_lock, cached=n_cached, embedded=len(missing))
    logger.debug(
        "cached_encode: %d texts, %d cache hits, %d embedded", len(texts), n_cached, len(missing)
    )
    return [cached[content_hash] for content_hash in hashes]


def _increment_cache_stats(
    stats: dict[str, int] | None,
    lock: LockType | None,
    *,
    cached: int,
    embedded: int,
) -> None:
    if stats is None:
        return
    if lock is None:
        stats["cached_texts"] = stats.get("cached_texts", 0) + cached
        stats["embedded_texts"] = stats.get("embedded_texts", 0) + embedded
        return
    with lock:
        stats["cached_texts"] = stats.get("cached_texts", 0) + cached
        stats["embedded_texts"] = stats.get("embedded_texts", 0) + embedded


class OpenRouterEmbedding(EmbeddingFunction):
    """ChromaDB embedding function backed by OpenRouter's embeddings API."""

    is_msmarco = False

    def __init__(
        self,
        model_name: str | None = None,
        api_key: str | None = None,
        cache_path: Path | None = None,
        max_inputs_per_request: int = DEFAULT_OPENROUTER_MAX_INPUTS_PER_REQUEST,
        max_tokens_per_request: int = DEFAULT_OPENROUTER_MAX_TOKENS_PER_REQUEST,
    ):
        self.model_name = (
            model_name
            or os.environ.get("OPENROUTER_EMBEDDING_MODEL")
            or DEFAULT_OPENROUTER_EMBEDDING_MODEL
        )
        self.api_key = api_key or resolve_openrouter_api_key()
        if not self.api_key:
            raise ValueError(
                "OpenRouter embeddings require OPENROUTER_API_KEY; "
                "Indexer falls back to local embeddings when no key is configured"
            )
        self.cache = _SQLiteEmbeddingCache(cache_path or _default_openrouter_cache_path())
        self.max_inputs_per_request = max_inputs_per_request
        self.max_tokens_per_request = max_tokens_per_request
        self.stats = {
            "requests": 0,
            "api_texts": 0,
            "cached_texts": 0,
            "tokens": 0,
            "cost": 0.0,
        }

    @staticmethod
    def name() -> str:
        """Return a stable ChromaDB embedding-function name."""
        return "openrouter"

    def __call__(self, input: Documents) -> list[list[float]]:  # type: ignore[override]
        """Generate embeddings for the input texts."""
        texts = [text if text.strip() else " " for text in input]
        if not texts:
            return []

        hashes = [_SQLiteEmbeddingCache.content_hash(text) for text in texts]
        try:
            cached = self.cache.get_many(self.model_name, list(dict.fromkeys(hashes)))
        except (sqlite3.Error, ValueError) as exc:
            logger.warning(
                "OpenRouter embedding cache read failed; embedding all %d texts: %s",
                len(texts),
                exc,
            )
            cached = {}
        self.stats["cached_texts"] += sum(1 for content_hash in hashes if content_hash in cached)

        missing = [
            (i, texts[i]) for i, content_hash in enumerate(hashes) if content_hash not in cached
        ]
        fresh: list[tuple[str, list[float]]] = []
        for batch in self._make_batches(missing):
            vectors = self._embed_batch([text for _i, text in batch])
            for (idx, _text), vector in zip(batch, vectors):
                cached[hashes[idx]] = vector
                fresh.append((hashes[idx], vector))

        try:
            self.cache.put_many(self.model_name, fresh)
        except sqlite3.Error as exc:
            logger.warning(
                "OpenRouter embedding cache write failed for %d texts: %s", len(fresh), exc
            )
        return [cached[content_hash] for content_hash in hashes]

    @staticmethod
    def _approx_tokens(text: str) -> int:
        return max(1, len(text) // 2)

    def _make_batches(self, items: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
        batches: list[list[tuple[int, str]]] = []
        current: list[tuple[int, str]] = []
        current_tokens = 0

        for idx, text in items:
            token_count = self._approx_tokens(text)
            if token_count > self.max_tokens_per_request:
                raise ValueError(
                    f"Text at index {idx} is too large (~{token_count} tokens) for the OpenRouter "
                    f"embeddings API (max {self.max_tokens_per_request} tokens per request). "
                    f"Reduce --chunk-size to avoid this error."
                )
            if current and (
                len(current) >= self.max_inputs_per_request
                or current_tokens + token_count > self.max_tokens_per_request
            ):
                batches.append(current)
                current = []
                current_tokens = 0
            current.append((idx, text))
            current_tokens += token_count

        if current:
            batches.append(current)
        return batches

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        payload = json.dumps({"model": self.model_name, "input": texts}).encode("utf-8")
        last_error: Exception | None = None

        for attempt in range(6):
            request = urllib.request.Request(
                OPENROUTER_EMBEDDINGS_ENDPOINT,
                data=payload,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=180) as response:
                    data = json.loads(response.read())
                if "error" in data:
                    raise RuntimeError(f"OpenRouter embeddings error: {data['error']}")

                rows = sorted(data["data"], key=lambda row: row["index"])
                if len(rows) != len(texts):
                    raise RuntimeError(
                        f"OpenRouter embeddings API returned {len(rows)} vectors for "
                        f"{len(texts)} input texts — malformed or partial response."
                    )
                actual_indices = [row["index"] for row in rows]
                if actual_indices != list(range(len(texts))):
                    raise RuntimeError(
                        f"OpenRouter embeddings API returned non-contiguous indices {actual_indices!r}; "
                        f"expected {list(range(len(texts)))} — malformed response, embeddings "
                        "would be assigned to the wrong texts."
                    )
                usage = data.get("usage") or {}
                self.stats["requests"] += 1
                self.stats["api_texts"] += len(texts)
                self.stats["tokens"] += int(usage.get("total_tokens") or 0)
                self.stats["cost"] += float(usage.get("cost") or 0.0)
                return [_l2_normalize(row["embedding"]) for row in rows]
            except urllib.error.HTTPError as exc:
                last_error = exc
                body = exc.read()[:300].decode("utf-8", "replace")
                if exc.code not in (408, 429, 500, 502, 503, 504):
                    raise RuntimeError(f"OpenRouter embeddings HTTP {exc.code}: {body}") from exc
                logger.warning("OpenRouter embeddings HTTP %s; retrying", exc.code)
                time.sleep(min(60, 2**attempt) + 0.5 * attempt)
            except RuntimeError:
                # RuntimeErrors are permanent (e.g. bad model name, API-level error,
                # or count mismatch above) — do not retry.
                raise
            except Exception as exc:
                last_error = exc
                logger.warning("OpenRouter embeddings request failed; retrying: %r", exc)
                time.sleep(min(60, 2**attempt))

        raise RuntimeError(f"OpenRouter embeddings failed after retries: {last_error!r}")


def _l2_normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return vector
    return [value / norm for value in vector]


class GenericSentenceTransformerEmbedding(EmbeddingFunction):
    """Generic embedding function for any sentence-transformers model."""

    def __init__(self, model_name: str, device: str = "cpu", cache_path: Path | None = None):
        """Initialize with any sentence-transformers model.

        Args:
            model_name: Hugging Face model name (e.g., "all-MiniLM-L6-v2", "all-mpnet-base-v2")
            device: Device to run the model on (defaults to 'cpu')
            cache_path: See :class:`ModernBERTEmbedding`.
        """
        self.model_name = model_name
        self.model, self._encode_lock = _get_sentence_transformer(model_name, device)
        self.cache_model = _sentence_transformer_cache_key(model_name, self.model)
        self.cache = (
            _open_local_embedding_cache(cache_path) if self.cache_model is not None else None
        )
        if self.cache_model is None:
            logger.warning(
                "Sentence-transformers model %s has no resolved revision; "
                "disabling the persistent embedding cache",
                model_name,
            )
        self.stats = {"cached_texts": 0, "embedded_texts": 0}
        self._stats_lock = threading.Lock()

    def _encode(self, texts: list[str]) -> list[list[float]]:
        with self._encode_lock:
            embeddings: list[list[float]] = self.model.encode(
                texts,
                batch_size=32,
                convert_to_numpy=True,
                normalize_embeddings=True,
            ).tolist()
        return embeddings

    def __call__(self, texts: Documents) -> list[list[float]]:  # type: ignore[override]
        """Generate embeddings for the input texts."""
        return cached_encode(
            list(texts),
            encode=self._encode,
            model_name=self.cache_model or self.model_name,
            cache=self.cache,
            stats=self.stats,
            stats_lock=self._stats_lock,
        )
