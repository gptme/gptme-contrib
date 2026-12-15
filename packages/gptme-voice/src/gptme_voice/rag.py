"""Fast gptme-rag lookup for live voice sessions.

The 2026-09-09 standup "what have you been doing in the last hour?" lookup
was dispatched through the fast subagent and killed at 30s (GNU ``timeout``
in ``tool_bridge``, rc=124). Cold ``gptme-rag search`` against the default
index is also the wrong tool for that query: it took ~60s here and ranked
``ABOUT.md`` above today's journals.

This module exposes a synchronous-feeling realtime function that searches a
*recency-scoped* journal corpus through gptme-rag lexical TF-IDF. Explicit
path filters can also select operator-configured sources without loading the
persistent embedding index.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

logger = logging.getLogger(__name__)

TOOL_NAME = "workspace_search"
READ_TOOL_NAME = "workspace_read"
# One read returns at most this much text; the caller pages with ``offset``.
_MAX_READ_CHARS = 4000
DEFAULT_TIMEOUT_SECONDS = 8.0
DEFAULT_RECENCY_HOURS = 24.0
_MAX_RESULTS = 5
_MAX_SNIPPET = 400
# A lookup that names exactly one file is a read of that file. Its query terms
# usually describe the file ("standup brief"), not a passage in it, so a
# 400-char anchored window lands on metadata. Always include the head, keeping
# later implementation passages visible within the same excerpt budget.
_MAX_PINNED_EXCERPT = 2000
_MAX_FILES = 80
_MAX_FILE_BYTES = 200_000
# Shared by ranking and snippet anchoring so both see the same query tokens.
_LEXICAL_STOP_WORDS = "english"

# asyncio.wait_for cannot cancel a running asyncio.to_thread worker — the
# underlying OS thread has no cancellation point and keeps running the
# search to completion even after search() has returned a "timeout" result.
# Route search work through a small dedicated pool (rather than the default
# executor, which is process-wide and shared by every unrelated
# asyncio.to_thread caller) so a pile-up of slow/timed-out searches can only
# ever starve future workspace_search calls, never the rest of the process.
_SEARCH_EXECUTOR = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="voice-rag-search"
)

# Recency phrasing from the 2026-09-09 standup and typical follow-ups.
_RECENCY_RE = re.compile(
    r"\b("
    r"last hour|past hour|this hour|the last hour|"
    r"today|this morning|this afternoon|"
    r"recent(?:ly)?|lately|"
    r"what have you been (?:doing|working on)|"
    r"what (?:did|have) you (?:do|done|been doing)"
    r")\b",
    re.IGNORECASE,
)
# Sub-hour phrases only — the recency-bucket sort should only apply when the
# query explicitly asks about the last hour, not for broader spans like "today"
# or "this morning" (which have a 24h recency window).
_LAST_HOUR_RE = re.compile(
    r"\b(last hour|past hour|this hour|the last hour)\b",
    re.IGNORECASE,
)
_STOP_RE = re.compile(
    r"\b(what|have|has|you|been|doing|working|on|in|the|a|an|of|for|"
    r"please|like|just|specifically)\b",
    re.IGNORECASE,
)

_TRUE = frozenset({"1", "true", "yes", "on"})


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUE


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default
    if value <= 0:
        return default
    return value


def rag_tool_schema() -> dict[str, Any]:
    """Realtime function schema for a low-latency workspace lookup."""
    return {
        "type": "function",
        "name": TOOL_NAME,
        "description": (
            "Fast local retrieval over recent journals or explicitly configured sources via "
            "gptme-rag. Use this for recap questions such as 'what have you "
            "been doing in the last hour?', 'what did you work on today?', or "
            "any recent-activity lookup. Returns in a few seconds. Prefer this "
            "over the subagent for recap queries — the subagent timed out on "
            "exactly this question. Do not use it for hangup, handoff, or "
            "broad investigations. For brief or implementation lookups use include_paths "
            'and/or exclude_paths (e.g. exclude_paths=["journal/"]). '
            "Check coverage: an empty result does not establish that a file is absent."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Natural-language lookup, e.g. 'what have you been "
                        "doing in the last hour'."
                    ),
                },
                "include_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Workspace-relative exact files or directory prefixes, e.g. "
                        "['scripts/runs/voice/', 'knowledge/']. OR within this list. "
                        "No globs, absolute paths or traversal. Narrows the configured "
                        "corpus; cannot grant access to other files."
                    ),
                },
                "exclude_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Workspace-relative exact files or directory prefixes to omit, "
                        "e.g. ['journal/']. Exclusion wins over inclusion. Supplying "
                        "either nonempty filter enables configured non-journal sources."
                    ),
                },
                "n_results": {
                    "type": "integer",
                    "description": "Maximum snippets to return (default 5, cap 8).",
                },
            },
            "required": ["query"],
        },
    }


def read_tool_schema() -> dict[str, Any]:
    """Realtime function schema for reading a file workspace_search surfaced."""
    return {
        "type": "function",
        "name": READ_TOOL_NAME,
        "description": (
            "Read a workspace file directly, in a second or so. Only files that "
            "workspace_search returned earlier in this call can be read: search "
            "first, then read the exact `source` path it returned. Use this "
            "instead of the subagent to open a known file (e.g. a brief the "
            "search found). Keep the subagent for investigation and reasoning."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "A `source` path from a workspace_search result.",
                },
                "offset": {
                    "type": "integer",
                    "description": (
                        "Character offset to continue a long file from "
                        "(use next_offset from the previous read). Default 0."
                    ),
                },
            },
            "required": ["path"],
        },
    }


def rag_instruction_preamble() -> str:
    """Session-instruction block prepended when the tool is advertised."""
    return (
        "WORKSPACE SEARCH:\n"
        "- For recap questions ('what have you been doing', 'last hour', "
        "'today', 'recent work'), call workspace_search. Do NOT use the "
        "subagent for these — it times out on open-ended recap lookups.\n"
        "- Summarise the returned snippets conversationally. Mention the "
        "journal timestamps when they help.\n"
        "- For brief/mechanism lookups use include_paths (exact files or directory "
        "prefixes) and exclude_paths=['journal/']. Filters narrow the declared corpus. "
        "Read coverage; no matches is not proof that a brief/file does not exist.\n"
        "- To open a file the search returned, call workspace_read with its "
        "source path; do not dispatch the subagent just to read a file.\n"
        "- Use the subagent only if workspace_search returns empty or the "
        "caller asks for a specific file, PR, or task the snippets do not "
        "cover.\n\n"
    )


def topic_terms(query: str) -> str:
    """Strip recency/stop phrasing so lexical search has real terms left.

    'what have you been doing in the last hour' → '' (pure recency).
    'training run in the last hour' → 'training run'.
    """
    stripped = _RECENCY_RE.sub(" ", query)
    stripped = _STOP_RE.sub(" ", stripped)
    return " ".join(stripped.split())


def is_recency_query(query: str) -> bool:
    return bool(_RECENCY_RE.search(query))


def is_last_hour_query(query: str) -> bool:
    """True only when the query explicitly asks about the last hour (sub-hour window).

    Use this to gate the _recency_bucket sort.  Broader recency phrases ("today",
    "this morning") do NOT match — those queries should not have their results
    biased toward the most recent hour, as that would omit earlier work from the day.
    """
    return bool(_LAST_HOUR_RE.search(query))


def _path_filters(raw: object, *, globs: bool = False) -> tuple[str, ...]:
    """Validate rooted relative selectors without ever treating them as read paths."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > 32:
        raise ValueError("Path filters must be arrays of at most 32 relative paths")
    paths = []
    for value in raw:
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 512
            or value.startswith("/")
            or "\\" in value
            or any(part in {"", ".", ".."} for part in value.rstrip("/").split("/"))
            or (not globs and any(c in value for c in "*?[]"))
        ):
            raise ValueError(
                "Use workspace-relative exact files or directory prefixes; no traversal or globs"
            )
        paths.append(value.rstrip("/"))
    return tuple(paths)


def _selected(
    source: str, includes: tuple[str, ...], excludes: tuple[str, ...]
) -> bool:
    def matches(prefix: str) -> bool:
        return source == prefix or source.startswith(prefix + "/")

    return (not includes or any(map(matches, includes))) and not any(
        map(matches, excludes)
    )


class VoiceRag:
    """Bounded gptme-rag lookup; filters only narrow operator-approved sources."""

    def __init__(
        self,
        workspace: str | None,
        *,
        enabled: bool | None = None,
        timeout_seconds: float | None = None,
        recency_hours: float | None = None,
        search_impl: Callable[[str, int], list[dict[str, Any]]] | None = None,
    ):
        # Anchor the workspace now: a relative path would otherwise be re-read
        # against the process cwd on every `path.absolute()`, so a cwd change
        # between source selection and the pinned-fd read could name a different
        # tree than the one validated.
        self.workspace = Path(workspace).expanduser().absolute() if workspace else None
        self.enabled = _env_flag("GPTME_VOICE_RAG") if enabled is None else enabled
        # Fail closed at construction time: if gptme-rag is not installed and
        # no override search_impl is supplied, advertising workspace_search would
        # be misleading — every call returns "could not be read" and the model
        # may not fall back to the subagent correctly.
        if self.enabled and search_impl is None:
            try:
                import gptme_rag  # noqa: F401
            except ImportError:
                logger.warning(
                    "GPTME_VOICE_RAG is set but gptme-rag is not installed; "
                    "disabling workspace_search tool"
                )
                self.enabled = False
        self.timeout_seconds = (
            _env_float("GPTME_VOICE_RAG_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
            if timeout_seconds is None
            else timeout_seconds
        )
        self.recency_hours = (
            _env_float("GPTME_VOICE_RAG_RECENCY_HOURS", DEFAULT_RECENCY_HOURS)
            if recency_hours is None
            else recency_hours
        )
        self._search_impl = search_impl
        try:
            self.source_paths = _path_filters(
                [
                    p
                    for p in os.environ.get("GPTME_VOICE_RAG_SOURCE_PATHS", "").split(
                        os.pathsep
                    )
                    if p
                ],
                globs=True,
            )
        except ValueError:
            logger.warning(
                "Invalid GPTME_VOICE_RAG_SOURCE_PATHS; extra sources disabled"
            )
            self.source_paths = ()

    @classmethod
    def from_env(cls, workspace: str | None) -> VoiceRag:
        return cls(workspace)

    def collect_recent_files(
        self,
        now: float | None = None,
        *,
        include_paths: tuple[str, ...] = (),
        exclude_paths: tuple[str, ...] = (),
    ) -> list[Path]:
        """Newest-first journal files inside the recency window."""
        if self.workspace is None:
            return []
        journal = self.workspace / "journal"
        if not journal.is_dir():
            return []

        clock = now if now is not None else time.time()
        cutoff = clock - self.recency_hours * 3600
        today = datetime.fromtimestamp(clock, tz=timezone.utc).date()
        # Span enough calendar days to cover the full recency window.
        # recency_hours=24 needs at most 2 dirs (today + yesterday);
        # recency_hours=48 needs 3, etc.  Add 1 extra as a safety margin.
        n_days = int(self.recency_hours // 24) + 2
        # Also scan a couple of days AHEAD of the UTC date.  Journal directories
        # are conventionally named by the machine's local calendar date; when the
        # writer's timezone is ahead of the server's UTC clock, a file written
        # shortly after local midnight lands in a directory dated one (rarely two)
        # days greater than today's UTC date.  The per-file mtime cutoff below is
        # authoritative, so scanning these extra dirs cannot return stale files —
        # it only prevents silently missing a genuinely recent entry near midnight.
        day_dirs = [
            journal / (today + timedelta(days=d)).isoformat() for d in range(-n_days, 3)
        ]

        # Symlink rejection belongs to the filtered corpus, where an operator
        # grant is being narrowed. The legacy unfiltered recap follows the
        # workspace layout as-is: agents commonly keep journals on a separate
        # repo or volume behind a symlinked `journal/` (or day) directory, and
        # rejecting those would silently turn every recap into an empty result.
        filtered = bool(include_paths or exclude_paths)
        found: list[tuple[float, Path]] = []
        seen: set[Path] = set()
        for day_dir in day_dirs:
            if not day_dir.is_dir():
                continue
            for path in day_dir.glob("*.md"):
                if filtered and not self._safe_source(path):
                    continue
                if not _selected(self._relpath(path), include_paths, exclude_paths):
                    continue
                resolved = path.resolve()
                if resolved in seen:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if stat.st_size > _MAX_FILE_BYTES:
                    continue
                # Apply the mtime cutoff to all directories including today's.
                # A journal file written hours ago in today's dir is stale for
                # sub-24h windows (e.g. GPTME_VOICE_RAG_RECENCY_HOURS=1).
                if stat.st_mtime < cutoff:
                    continue
                seen.add(resolved)
                found.append((stat.st_mtime, path))

        found.sort(key=lambda item: item[0], reverse=True)
        return [path for _, path in found[:_MAX_FILES]]

    def _safe_source(self, path: Path, root: Path | None = None) -> bool:
        """Reject symlinks (including parents), escapes and non-files before reading.

        ``root`` must be the root that was pinned for the read. Resolving the
        workspace again here would validate a different tree when the workspace
        root is (or contains) a symlink that is retargeted mid-search, so the
        file that passes this check would not be the file that gets read.
        """
        if self.workspace is None:
            return False
        try:
            resolved_root = root if root is not None else self.workspace.resolve()
            relative = path.absolute().relative_to(self.workspace.absolute())
            candidate = resolved_root / relative
            return candidate.resolve() == candidate and candidate.is_file()
        except (OSError, ValueError, RuntimeError):
            return False

    def _collect_filtered_files(
        self, includes: tuple[str, ...], excludes: tuple[str, ...]
    ) -> list[Path]:
        recent = self.collect_recent_files(
            include_paths=includes, exclude_paths=excludes
        )
        if self.workspace is None:
            return recent
        paths: list[Path] = []
        seen: set[Path] = set()
        for pattern in self.source_paths:
            for path in self.workspace.glob(pattern):
                if (
                    path in seen
                    or not self._safe_source(path)
                    or not _selected(self._relpath(path), includes, excludes)
                ):
                    continue
                try:
                    if path.stat().st_size > _MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                seen.add(path)
                paths.append(path)
                if len(paths) >= _MAX_FILES:
                    # Stop globbing, but still merge the recent journals below
                    # instead of returning early and silently dropping them.
                    break
            if len(paths) >= _MAX_FILES:
                break
        # Only journals that the configured globs did not already collect need
        # reserved room. Counting a file twice spent the reservation budget on
        # paths that were going to be deduplicated anyway, trimming configured
        # source files that would otherwise have fit.
        pending_recent = [p for p in recent if p not in seen]
        if pending_recent:
            # Reserve room for the journal corpus so a broad configured glob
            # cannot starve recent journals out of the filtered corpus.
            reserved = min(len(pending_recent), _MAX_FILES // 2)
            paths = paths[: _MAX_FILES - reserved]
        return (paths + pending_recent)[:_MAX_FILES]

    @contextmanager
    def _pinned_corpus(self) -> Iterator[tuple[int | None, Path | None]]:
        """Pin one workspace root and yield it alongside the descriptor.

        The resolved root is captured here, next to the ``os.open`` that pins it,
        so validation and reads share one tree even if the workspace path is a
        symlink that is retargeted mid-search. Yields ``(None, None)`` when the
        root cannot be pinned safely.
        """
        fd = None
        root: Path | None = None
        if (
            self.workspace is not None
            and hasattr(os, "O_NOFOLLOW")
            and os.open in os.supports_dir_fd
        ):
            try:
                root = self.workspace.resolve()
                fd = os.open(
                    root,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                )
            except (OSError, RuntimeError) as exc:
                fd = None
                root = None
                logger.debug("cannot open workspace root: %s", exc)
        try:
            yield fd, root
        finally:
            if fd is not None:
                os.close(fd)

    @contextmanager
    def _pinned_root(self) -> Iterator[int | None]:
        """Hold one workspace directory open across source selection and reads."""
        with self._pinned_corpus() as (fd, _root):
            yield fd

    def _read_source(self, path: Path, root_fd: int) -> tuple[bytes, float, str]:
        """Read below the pinned root, never following source symlinks."""
        if self.workspace is None:
            raise OSError("No workspace configured")
        relative = path.absolute().relative_to(self.workspace.absolute())
        if any(part in {".", ".."} for part in relative.parts):
            raise OSError("Invalid source path")
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory = root_fd
            for part in relative.parts[:-1]:
                directory = os.open(part, flags, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(
                relative.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            stream = stack.enter_context(os.fdopen(fd, "rb"))
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Source is not a regular file")
            return stream.read(_MAX_FILE_BYTES + 1), info.st_mtime, relative.as_posix()

    def _load_documents(
        self,
        paths: list[Path],
        root_fd: int | None,
        *,
        pinned: bool = True,
        root: Path | None = None,
    ) -> list[Any]:
        """Load documents, either through the pinned root or by direct read.

        `pinned=True` is the hardened filtered path: it requires a pinned root
        descriptor and rejects symlinks. `pinned=False` preserves the legacy
        unfiltered recap behavior, which reads journal files directly and works
        on platforms without no-follow directory descriptors.
        """
        if pinned and root_fd is None:
            return []
        try:
            from gptme_rag.indexing.document import Document
        except ImportError:
            logger.warning(
                "gptme-rag is not installed; workspace_search cannot load documents"
            )
            return []

        docs = []
        for path in paths:
            try:
                if pinned:
                    assert root_fd is not None
                    if not self._safe_source(path, root):
                        continue
                    raw, modified, rel = self._read_source(path, root_fd)
                    if len(raw) > _MAX_FILE_BYTES:
                        continue
                    content = raw.decode("utf-8", errors="replace")
                else:
                    content = path.read_text(encoding="utf-8", errors="replace")
                    if len(content.encode("utf-8")) > _MAX_FILE_BYTES:
                        continue
                    rel = self._relpath(path)
                    modified = path.stat().st_mtime
            except OSError as exc:
                logger.debug("skip unreadable %s: %s", path, exc)
                continue
            if not content.strip():
                continue
            mtime = datetime.fromtimestamp(modified, tz=timezone.utc)
            docs.append(
                Document(
                    content=content,
                    metadata={
                        "source": rel,
                        "filename": path.name,
                        "last_modified": mtime.isoformat(),
                    },
                    source_path=path,
                    doc_id=rel,
                    last_modified=mtime,
                )
            )
        return docs

    def _relpath(self, path: Path) -> str:
        if self.workspace is None:
            return str(path)
        try:
            return path.absolute().relative_to(self.workspace.absolute()).as_posix()
        except ValueError:
            return str(path)

    def _search_lexical(
        self,
        query: str,
        docs: list[Any],
        n_results: int,
        *,
        require_match: bool = False,
    ) -> list[Any]:
        from gptme_rag.lexical import TfidfIndex

        index = TfidfIndex(
            stop_words=_LEXICAL_STOP_WORDS,
            ngram_range=(1, 2),
            relevance_floor=1e-12 if require_match else 0.0,
        )
        index.index(docs)
        return [hit.document for hit in index.search(query, n_results=n_results)]

    def _search_sync(
        self,
        query: str,
        n_results: int,
        includes: tuple[str, ...] = (),
        excludes: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        filtered = bool(includes or excludes)
        coverage: dict[str, Any] = {
            "mode": "filtered" if filtered else "recent_journals",
            "journal_recency_hours": self.recency_hours,
            "source_paths": list(self.source_paths) if filtered else [],
            "include_paths": list(includes),
            "exclude_paths": list(excludes),
            "file_limit": _MAX_FILES,
            "max_file_bytes": _MAX_FILE_BYTES,
        }
        terms = topic_terms(query)
        if filtered and not re.search(r"\w", terms):
            return {
                "status": "error",
                "query": query,
                "backend": "none",
                "coverage": coverage,
                "results": [],
                "error": (
                    "Filtered search requires topic terms. Name a topic or omit path "
                    "filters for a recent-journal recap."
                ),
            }
        n_results = max(1, min(int(n_results), 8))
        if self._search_impl is not None:
            if filtered:
                # An injected backend has its own corpus. Filters may only
                # narrow the operator-approved corpus, so intersect its hits
                # with the selected files instead of trusting backend sources.
                approved_paths = self._collect_filtered_files(includes, excludes)
                approved = {self._relpath(path) for path in approved_paths}
                coverage["selected_files"] = len(approved_paths)
                # Ask for the whole bounded corpus: post-filtering a top-N list
                # would drop matching hits that rank below excluded sources.
                candidates = self._search_impl(query, max(n_results, _MAX_FILES))
                results = [
                    r for r in candidates if str(r.get("source", "")) in approved
                ]
            else:
                results = self._search_impl(query, n_results)
                results = [
                    r
                    for r in results
                    if _selected(str(r.get("source", "")), includes, excludes)
                ]
            return {
                "status": "ok" if results else "empty",
                "query": query,
                "backend": "injected",
                "coverage": coverage,
                "results": results[:n_results],
            }

        if filtered:
            # Open the root before selecting, so reads cannot move to a later
            # target, and read only below that one pinned handle.
            with self._pinned_corpus() as (root_fd, pinned_root):
                paths = self._collect_filtered_files(includes, excludes)
                docs = self._load_documents(
                    paths, root_fd, pinned=True, root=pinned_root
                )
        else:
            # Legacy recap path: no pinned descriptor requirement, so it keeps
            # working on platforms without no-follow directory descriptors.
            paths = self.collect_recent_files()
            docs = self._load_documents(paths, None, pinned=False)
        coverage["selected_files"] = len(paths)
        if not paths:
            return {
                "status": "empty",
                "query": query,
                "backend": "none",
                "coverage": coverage,
                "results": [],
                "message": (
                    "No files matched the bounded corpus and path filters. This is not proof "
                    "that a file or brief does not exist. Check coverage or use the subagent."
                ),
            }

        if not docs:
            return {
                "status": "empty",
                "query": query,
                "backend": "none",
                "coverage": coverage,
                "results": [],
                "message": "Selected sources could not be read; this is not proof of absence.",
            }

        # Only a sole selected file named exactly by include_paths counts as a
        # read; directory prefixes and multi-file selections keep the anchored
        # snippet so a broad filter cannot inflate the tool output.
        # Keyed on the selected file's own source: a directory prefix that
        # resolves to one file is not a read of that file.
        sole = self._relpath(paths[0]) if filtered and len(paths) == 1 else None
        pinned = {sole} if sole in includes else set()

        backend = "recency"
        ranked = list(docs)
        if terms:
            try:
                if filtered:
                    lexical = self._search_lexical(
                        terms, docs, n_results=len(docs), require_match=True
                    )
                else:
                    lexical = self._search_lexical(terms, docs, n_results=len(docs))
                if filtered or lexical:
                    ranked = lexical
                    backend = "lexical"
                if not ranked and pinned:
                    # A read of one named file returns it even when the query
                    # describes the file rather than quoting words from it.
                    ranked = [doc for doc in docs if _doc_source(doc) in pinned]
                    backend = "path"
                # else: lexical returned no matches — keep the recency order and
                # the "recency" backend label rather than mislabeling the fallback.
            except Exception as exc:  # noqa: BLE001 - lexical is optional
                logger.info("lexical search unavailable (%s); using recency order", exc)
                if filtered:
                    return {
                        "status": "error",
                        "query": query,
                        "results": [],
                        "coverage": coverage,
                        "error": "Filtered lexical search unavailable; cannot establish topic matches.",
                    }
                backend = "recency"

        # Explicit last-hour queries keep last-hour files at the front even after
        # lexical rank.  Broader recency spans ("today", "this morning") already
        # get the right result from recency order alone — sorting everything
        # written in the last hour to the front would push morning work out of the
        # top-N for a user asking about their whole day.
        if not filtered and is_last_hour_query(query):
            hour_cutoff = time.time() - 3600

            def _recency_bucket(doc: Any) -> int:
                path = getattr(doc, "source_path", None)
                if path is None:
                    return 1
                try:
                    return 0 if path.stat().st_mtime >= hour_cutoff else 1
                except OSError:
                    return 1

            ranked.sort(key=_recency_bucket)

        results = [
            _format_result(doc, terms, max_chars=_MAX_PINNED_EXCERPT)
            if _doc_source(doc) in pinned
            else _format_result(doc, terms if filtered else "")
            for doc in ranked[:n_results]
        ]
        payload: dict[str, Any] = {
            "status": "ok" if results else "empty",
            "query": query,
            "backend": backend,
            "coverage": coverage,
            "results": results,
        }
        if not results:
            payload["message"] = (
                "No topic matches in the selected bounded corpus. This is not proof "
                "that a file or brief does not exist. Check coverage or use the subagent."
            )
        return payload

    def _read_sync(
        self, rel: str, offset: int, recent_journal: bool = False
    ) -> dict[str, Any]:
        if self.workspace is None:
            return {"error": "workspace_read has no workspace."}
        path = self.workspace / rel
        if recent_journal:
            # Preserve the branch that surfaced this hit; recency/date cutoffs
            # can move between search and read, including between pages.
            try:
                with path.open("rb") as stream:
                    data, source = stream.read(_MAX_FILE_BYTES + 1), rel
            except OSError as exc:
                return {"status": "not_found", "error": f"{rel}: {exc}"}
        else:
            with self._pinned_corpus() as (fd, root):
                if fd is None or root is None:
                    return {"error": "workspace_read cannot pin the workspace."}
                if not self._safe_source(path, root):
                    return {"status": "not_found", "error": f"{rel} is not readable."}
                try:
                    data, _mtime, source = self._read_source(path, fd)
                except OSError as exc:
                    return {"status": "not_found", "error": f"{rel}: {exc}"}
        if len(data) > _MAX_FILE_BYTES:
            return {"error": f"{rel} is too large to read; use the subagent."}
        text = data.decode("utf-8", errors="replace")
        chunk = text[offset : offset + _MAX_READ_CHARS]
        end = offset + len(chunk)
        return {
            "status": "ok",
            "source": source,
            "offset": offset,
            "content": chunk,
            "total_chars": len(text),
            **({"next_offset": end} if end < len(text) else {}),
        }

    async def read(
        self, path: str, offset: int = 0, *, recent_journal: bool = False
    ) -> dict[str, Any]:
        """Read one corpus file below the pinned root, bounded and paged."""
        if not self.enabled:
            return {"error": "workspace_read is not enabled on this server."}
        try:
            # This is an exact surfaced filename, never a glob to expand.
            (rel,) = _path_filters([path], globs=True)
        except ValueError as exc:
            return {"error": str(exc)}
        offset = max(0, offset)
        try:
            loop = asyncio.get_running_loop()
            return await asyncio.wait_for(
                loop.run_in_executor(
                    _SEARCH_EXECUTOR, self._read_sync, rel, offset, recent_journal
                ),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError:
            return {"status": "timeout", "error": "workspace_read timed out."}
        except Exception as exc:  # noqa: BLE001
            # Same contract as search(): never propagate into the receive loop.
            logger.error("workspace_read error: %s", exc, exc_info=True)
            return {"status": "error", "error": str(exc)}

    async def search(
        self,
        query: str,
        n_results: int = _MAX_RESULTS,
        *,
        include_paths: list[str] | None = None,
        exclude_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            return {"error": "workspace_search is not enabled on this server."}
        if not query.strip():
            return {"error": "No query provided"}

        try:
            includes = _path_filters(include_paths)
            excludes = _path_filters(exclude_paths)
        except ValueError as exc:
            return {"error": str(exc)}
        started = time.perf_counter()
        try:
            loop = asyncio.get_running_loop()
            payload = await asyncio.wait_for(
                loop.run_in_executor(
                    _SEARCH_EXECUTOR,
                    self._search_sync,
                    query.strip(),
                    n_results,
                    includes,
                    excludes,
                ),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError:
            return {
                "status": "timeout",
                "query": query,
                "error": (
                    f"workspace_search exceeded {self.timeout_seconds:.0f}s. "
                    "Try a narrower query."
                ),
            }
        except Exception as exc:  # noqa: BLE001
            # Any unhandled exception from _search_sync must NOT propagate out of
            # search() into the realtime client's _receive_loop, which has no
            # general handler and would terminate the WebSocket on a single bad call.
            logger.error("workspace_search error: %s", exc, exc_info=True)
            return {
                "status": "error",
                "query": query,
                "error": str(exc),
            }
        payload["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        return payload


def _doc_source(doc: Any) -> str:
    source = ""
    if getattr(doc, "metadata", None):
        source = str(doc.metadata.get("source") or "")
    if not source and getattr(doc, "source_path", None) is not None:
        source = str(doc.source_path)
    return source


def _format_result(
    doc: Any, terms: str = "", max_chars: int = _MAX_SNIPPET
) -> dict[str, Any]:
    source = _doc_source(doc)
    content = (getattr(doc, "content", None) or "").strip()
    start = 0
    if terms:
        # Only filtered lexical hits pass terms, so scikit-learn is installed.
        from sklearn.feature_extraction.text import CountVectorizer

        # Match the ranker's analyzer (ngrams up to 2) so a phrase-only match is
        # anchored on the phrase rather than on an earlier single word.
        vectorizer = CountVectorizer(stop_words=_LEXICAL_STOP_WORDS, ngram_range=(1, 2))
        stop_words = vectorizer.get_stop_words() or frozenset()
        # Tokenise the document like the ranker does: a bigram it scored may span
        # punctuation, newlines or stop words, so a literal search would miss it.
        words = [
            (word, match.start())
            for match in re.finditer(vectorizer.token_pattern, content)
            if (word := match.group().lower()) not in stop_words
        ]
        offsets: dict[str, int] = {}
        for i, (word, offset) in enumerate(words):
            offsets.setdefault(word, offset)
            if i + 1 < len(words):
                offsets.setdefault(f"{word} {words[i + 1][0]}", offset)
        # Whole-file lexical ranking needs a matching passage, not just a header.
        analyze = vectorizer.build_analyzer()
        for term in sorted(set(analyze(terms)), key=len, reverse=True):
            if term in offsets:
                start = max(0, offsets[term] - 80)
                break
    prefix = ""
    if max_chars > _MAX_SNIPPET:
        # Keep the head even when descriptive terms match trailing metadata.
        # Reserve a normal passage for a late match rather than losing either.
        # Each "…" counts against the budget, so the snippet fits max_chars.
        if min(len(content), start + _MAX_SNIPPET) <= max_chars:
            start = 0
            if len(content) > max_chars:
                max_chars -= 1
        else:
            prefix = content[: max_chars - _MAX_SNIPPET - 1] + "…"
            max_chars = _MAX_SNIPPET - 1
    snippet = content[start : start + max_chars]
    if prefix:
        snippet = prefix + snippet
    elif start:
        snippet = "…" + snippet
    if len(content) > start + max_chars:
        snippet = snippet.rstrip() + "…"
    mtime = None
    last_modified = getattr(doc, "last_modified", None)
    if last_modified is not None:
        mtime = last_modified.isoformat()
    elif getattr(doc, "metadata", None):
        mtime = doc.metadata.get("last_modified")
    return {
        "source": source,
        "mtime": mtime,
        "snippet": snippet,
    }
