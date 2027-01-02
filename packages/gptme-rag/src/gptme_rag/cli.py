import contextlib
import json
import logging
import os
import shutil
import signal
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import click
from rich.console import Console
from rich.logging import RichHandler
from rich.markup import escape
from rich.syntax import Syntax
from rich.text import Text
from tqdm import tqdm

from .benchmark import RagBenchmark
from .indexing.document import Document
from .indexing.gc import ChromaCatalogError, gc_orphan_segment_dirs
from .indexing.indexer import Indexer
from .indexing.watcher import FileWatcher
from .query.context_assembler import ContextAssembler

console = Console()
logger = logging.getLogger(__name__)


@dataclass
class _StoredFingerprint:
    """Change-detection fingerprint for one indexed source.

    content_hashes holds every generation currently stored for the source;
    has_unhashed marks legacy chunks written before content hashing, which
    force the mtime fallback. last_modified is that fallback timestamp.
    """

    content_hashes: set[str] = field(default_factory=set)
    has_unhashed: bool = False
    last_modified: float | None = None


# TODO: change this to a more appropriate location
default_persist_dir = Path.home() / ".cache" / "gptme" / "rag"
EMBEDDING_FUNCTION_CHOICES = ["auto", "modernbert", "minilm", "mpnet", "openrouter", "default"]

# The defaults are set in Indexer.__init__ and the *_chunks functions in embeddings.
CHUNK_SIZE_HELP = (
    "Size of document chunks in tokens. The default depends on the embedding model: 160 for the "
    "default ONNX MiniLM and for minilm, 240 for mpnet, 512 for modernbert, 1000 for openrouter "
    "(160 without an OpenRouter API key, because the default model is used then). "
    "MiniLM ignores everything after 256 word pieces of a chunk and mpnet after 384, so larger "
    "chunks lose text there."
)
CHUNK_OVERLAP_HELP = (
    "Overlap between chunks in tokens. The default depends on the embedding model: 32 for the "
    "default ONNX MiniLM and for minilm, 48 for mpnet, 64 for modernbert, 200 for openrouter "
    "(32 without an OpenRouter API key). "
    "Must be smaller than the chunk size."
)


class _JsonWarningCaptureHandler(logging.Handler):
    def __init__(self, messages: list[str]):
        super().__init__(level=logging.WARNING)
        self.messages = messages
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


@contextlib.contextmanager
def _muted_rich_log_handlers():
    """Silence the CLI's RichHandler on the root logger for the block.

    ``search`` hides log output while it loads the index and re-prints the
    warnings it captured itself. The RichHandler logs to stderr, which
    non-json ``search`` leaves visible, so it is muted here instead.
    """
    root = logging.getLogger()
    muted = [(h, h.level) for h in root.handlers if isinstance(h, RichHandler)]
    for handler, _ in muted:
        handler.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        for handler, level in muted:
            handler.setLevel(level)


class ChunkMerger:
    @staticmethod
    def find_best_overlap(text1: str, text2: str) -> int:
        """Find the best overlap between the end of text1 and start of text2."""
        max_overlap = min(len(text1), len(text2))
        min_overlap = 20  # Minimum meaningful overlap

        for size in range(max_overlap, min_overlap - 1, -1):
            if text1[-size:] == text2[:size]:
                return size
        return 0

    @staticmethod
    def merge_chunks(chunks: list[Document]) -> str:
        """Merge multiple chunks into coherent text, removing overlaps."""
        if not chunks:
            return ""
        if len(chunks) == 1:
            return chunks[0].content

        # Sort chunks by index
        sorted_chunks = sorted(chunks, key=lambda x: x.metadata.get("chunk_index", 0))

        # Start with first chunk
        merged_content = sorted_chunks[0].content

        # Merge subsequent chunks, removing overlaps
        for chunk in sorted_chunks[1:]:
            overlap_size = ChunkMerger.find_best_overlap(merged_content, chunk.content)
            if overlap_size > 0:
                merged_content += chunk.content[overlap_size:]
            else:
                merged_content += "\n" + chunk.content

        return merged_content

    @staticmethod
    def get_adjacent_chunks(doc: Document, indexer: Indexer) -> list[Document]:
        """Get adjacent chunks for a document."""
        if doc.doc_id is None:
            return []
        base_id = doc.doc_id.split("#chunk")[0]
        chunk_index = int(doc.metadata.get("chunk_index", 0))
        all_chunks = indexer.get_document_chunks(base_id)

        chunks = [doc]
        for chunk in all_chunks:
            if chunk.metadata.get("chunk_index") in [chunk_index - 1, chunk_index + 1]:
                chunks.append(chunk)

        return sorted(chunks, key=lambda x: x.metadata.get("chunk_index", 0))


class SearchOutputFormatter:
    def __init__(self, console: Console, raw: bool = False):
        self.console = console
        self.raw = raw

    def format_file(self, doc: Document, content: str) -> str:
        """Format content as a file."""
        source = doc.metadata.get("source", "unknown")
        return f'<file path="{source}">\n{content}\n</file>'

    def format_chunks(self, doc: Document, content: str) -> str:
        """Format content as chunks."""
        source = doc.metadata.get("source", "unknown")
        return f'<chunks path="{source}">\n{content}\n</chunks>'

    def _indent_content(self, content: str, indent: int = 0) -> str:
        """Format content without extra indentation for XML blocks."""
        return content

    def print_content(self, content: str, doc: Document):
        """Print content with optional syntax highlighting."""
        lexer = doc.metadata.get("extension", "").lstrip(".") or "text"
        if self.raw:
            self.console.file.write(f"{content}\n")
            self.console.file.flush()
        else:
            self.console.print(Syntax(content, lexer, theme="monokai", word_wrap=True))

    def print_score(self, relevance: float):
        """Print relevance score."""
        self.console.print(f"\n[yellow]Relevance: {relevance:.2f}[/yellow]")

    def print_summary_header(self):
        """Print header for summary view."""
        self.console.print("\n[bold]Most Relevant Documents:[/bold]")

    def print_document_header(self, i: int, source: str):
        """Print document header in summary view."""
        self.console.print(f"\n[cyan]{i + 1}. {escape(str(source))}[/cyan]", emoji=False)

    def print_preview(self, doc: Document):
        """Print document preview in summary view."""
        preview = doc.content[:200] + ("..." if len(doc.content) > 200 else "")
        lexer = doc.metadata.get("extension", "").lstrip(".") or "text"
        self.console.print("\n[bold]Preview:[/bold]")
        self.console.print(Syntax(preview, lexer, theme="monokai", word_wrap=True))

    def print_context_info(self, context):
        """Print context information."""
        self.console.print("\n[bold]Full Context:[/bold]")
        self.console.print(f"Total tokens: {context.total_tokens}")
        self.console.print(f"Documents included: {len(context.documents)}")
        self.console.print(f"Truncated: {context.truncated}")


@click.group()
@click.option("-v", "--verbose", is_flag=True, help="Enable verbose output")
def cli(verbose: bool):
    """RAG implementation for gptme context management."""
    # Log to stderr: stdout carries command output (``search --json``) and,
    # for ``mcp``, the JSON-RPC stream, which a log line would corrupt.
    handler = RichHandler(console=Console(stderr=True))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[handler],
    )


@cli.command()
@click.argument("paths", nargs=-1, required=True, type=click.Path(exists=True, path_type=Path))
@click.option("--pattern", "-p", default="**/*.*", help="Glob pattern for files to index")
@click.option(
    "--persist-dir",
    type=click.Path(path_type=Path),
    default=default_persist_dir,
    help="Directory to persist the index",
)
@click.option(
    "--embedding-function",
    type=click.Choice(EMBEDDING_FUNCTION_CHOICES),
    default="auto",
    help="Embedding function to use. 'auto' (default) preserves the embedding model of an existing collection.",
)
@click.option(
    "--device",
    type=click.Choice(["cuda", "cpu"]),
    default="cpu",
    help="Device to run embeddings on (defaults to cpu)",
)
@click.option(
    "--force-recreate",
    is_flag=True,
    help="Force recreation of the collection",
)
@click.option(
    "--chunk-size",
    type=int,
    default=None,
    help=CHUNK_SIZE_HELP,
)
@click.option(
    "--chunk-overlap",
    type=int,
    default=None,
    help=CHUNK_OVERLAP_HELP,
)
@click.option(
    "--file-limit",
    type=click.IntRange(min=0),
    default=100_000,
    help="Maximum number of files to index per directory (default: 100000)",
)
def index(
    paths: list[Path],
    pattern: str,
    persist_dir: Path,
    embedding_function: str,
    device: str,
    force_recreate: bool,
    chunk_size: int | None,
    chunk_overlap: int | None,
    file_limit: int,
):
    """Index documents in one or more directories."""
    try:
        if embedding_function and embedding_function != "auto" and not force_recreate:
            console.print(
                "[yellow]Warning:[/yellow] Changing embedding model may require recreating the collection. "
                "Use --force-recreate if you encounter dimension mismatch errors.",
                style="yellow",
            )

        indexer = Indexer(
            persist_directory=persist_dir,
            enable_persist=True,
            embedding_function=embedding_function,
            device=device,
            force_recreate=force_recreate,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
        if indexer.recreated_reason:
            console.print(indexer.recreated_reason, style="yellow")

        # Get existing files and their metadata from the index, using absolute paths
        existing_docs = indexer.get_all_documents()
        logger.debug("Found %d existing documents in index", len(existing_docs))

        # Map each indexed source to its stored change-detection fingerprint:
        # content_hash (primary) plus last_modified (fallback for legacy docs that
        # predate content hashing). Stored per-chunk but read once per source.
        existing_files: dict[str, _StoredFingerprint] = {}
        for doc in existing_docs:
            if "source" in doc.metadata:
                abs_path = os.path.abspath(doc.metadata["source"])
                entry = existing_files.setdefault(abs_path, _StoredFingerprint())
                if "content_hash" in doc.metadata:
                    entry.content_hashes.add(str(doc.metadata["content_hash"]))
                else:
                    entry.has_unhashed = True
                last_modified = doc.metadata.get("last_modified")
                if last_modified:
                    try:
                        # Parse ISO format timestamp to float
                        parsed = datetime.fromisoformat(last_modified).timestamp()
                    except ValueError:
                        logger.warning("Invalid last_modified format: %s", last_modified)
                    else:
                        # Keep the first valid timestamp. A later chunk with a
                        # bad last_modified must not zero a good stored mtime —
                        # that would re-embed every legacy source on every run.
                        if entry.last_modified is None:
                            entry.last_modified = parsed
                elif entry.last_modified is None:
                    entry.last_modified = 0.0
                # logger.debug("Existing file: %s", abs_path)  # Too spammy

        logger.debug("Loaded %d existing files from index", len(existing_files))

        # First, collect all documents and filter for new/modified.
        # cleanup_hashes: source -> current hash when that generation is already
        # stored but leftover older hashes remain (add succeeded, delete failed).
        # Those sources must not be re-added — chunk IDs include content_hash, so
        # a second add of the same bytes collides — only the stale IDs are deleted.
        all_documents = []
        cleanup_hashes: dict[str, str] = {}
        empty_sources: set[str] = set()
        with console.status("Collecting documents...") as status:
            for path in paths:
                if path.is_file():
                    status.update(Text(f"Processing file: {path}"))
                else:
                    status.update(Text(f"Processing directory: {path}"))

                documents = indexer.collect_documents(path, pattern, file_limit=file_limit)

                # Filter for new or modified documents
                filtered_documents = []
                for doc in documents:
                    source = doc.metadata.get("source")
                    if source:
                        # Resolve to absolute path for consistent comparison
                        abs_source = os.path.abspath(source)
                        doc.metadata["source"] = abs_source

                        existing = existing_files.get(abs_source)
                        if not (doc.content or "").strip():
                            # Empty/whitespace source: never index it. If it
                            # previously had chunks, drop them all.
                            if existing is not None:
                                empty_sources.add(abs_source)
                                logger.debug("Empty file, dropping stale chunks: %s", abs_source)
                            else:
                                logger.debug("Skipping empty file: %s", abs_source)
                            continue
                        if existing is None:
                            logger.debug("New file: %s", abs_source)
                            filtered_documents.append(doc)
                            continue

                        # Primary key: content hash. An unchanged hash means the file
                        # is unchanged even if mtime moved (git restore/checkout,
                        # worktree churn) — skip it instead of re-embedding.
                        current_hash = doc.metadata.get("content_hash")
                        if current_hash is not None:
                            current_hash = str(current_hash)
                            stored_hashes = existing.content_hashes
                            has_unhashed = existing.has_unhashed
                            if stored_hashes:
                                if current_hash in stored_hashes:
                                    # Current generation is already indexed. Skip
                                    # re-embed even when leftover unhashed/legacy
                                    # chunks remain — re-adding the same IDs
                                    # UniqueConstraintErrors and aborts cleanup.
                                    if stored_hashes != {current_hash} or has_unhashed:
                                        cleanup_hashes[abs_source] = current_hash
                                        logger.debug(
                                            "Current generation already indexed: %s",
                                            abs_source,
                                        )
                                    else:
                                        logger.debug("Unchanged file: %s", abs_source)
                                    continue
                                logger.debug(
                                    "Modified file: %s (content hash changed)",
                                    abs_source,
                                )
                                filtered_documents.append(doc)
                                continue
                            # stored_hashes empty: pure legacy, fall through to mtime

                        # Fallback for legacy stored docs without content_hash:
                        # compare mtime (rounded to microseconds).
                        current_mtime = os.path.getmtime(abs_source)
                        stored_mtime = existing.last_modified or 0.0
                        if round(current_mtime, 6) > round(stored_mtime, 6):
                            logger.debug(
                                "Modified file: %s (current: %s, stored: %s)",
                                abs_source,
                                current_mtime,
                                stored_mtime,
                            )
                            filtered_documents.append(doc)
                        else:
                            logger.debug("Unchanged file: %s", abs_source)

                all_documents.extend(filtered_documents)

        def stale_ids_for(hash_by_source: Mapping[str, str | None]) -> list[str]:
            return [
                doc.doc_id
                for doc in existing_docs
                if doc.doc_id
                and str(doc.metadata.get("source", "")) in hash_by_source
                and doc.metadata.get("content_hash")
                != hash_by_source.get(str(doc.metadata.get("source", "")))
            ]

        def ids_for_sources(sources: set[str]) -> list[str]:
            return [
                doc.doc_id
                for doc in existing_docs
                if doc.doc_id and str(doc.metadata.get("source", "")) in sources
            ]

        # Sources indexed earlier under one of the requested paths whose file no
        # longer exists: drop their chunks so search stops returning deleted
        # content. Sources outside the requested paths are left alone.
        # Collection resolves symlink roots before storing source paths; pruning
        # must use that same namespace, including when a root is relative.
        roots = [str(p.resolve()) for p in paths]
        deleted_sources = {
            source
            for source in existing_files
            if not os.path.isfile(source)
            and any(
                source == root or source.startswith(root.rstrip(os.sep) + os.sep) for root in roots
            )
        }
        empty_sources |= deleted_sources

        leftover_stale_ids = stale_ids_for(cleanup_hashes) + ids_for_sources(empty_sources)

        if not all_documents:
            if leftover_stale_ids:
                try:
                    indexer.collection.delete(ids=leftover_stale_ids)
                except Exception as delete_err:
                    logger.warning(
                        "Failed to delete %d leftover stale chunk(s): %s",
                        len(leftover_stale_ids),
                        delete_err,
                    )
                    console.print(
                        "⚠️ Leftover stale chunks remain; they will be removed on the next run",
                        style="yellow",
                    )
                else:
                    n_cleaned = len(cleanup_hashes) + len(empty_sources)
                    console.print(
                        f"✅ Removed leftover stale chunks for {n_cleaned} files",
                        style="green",
                    )
            else:
                console.print("No new or modified documents to index", style="yellow")
            return

        # Then process them with a progress bar. Preserve the previous chunks until
        # every replacement chunk has been embedded successfully: deleting first
        # turns a transient embedding failure into data loss. New chunk IDs include
        # content_hash, so old and replacement generations can coexist briefly;
        # after a successful add, delete only the IDs from the old generation.
        sources = {str(doc.metadata.get("source", "")) for doc in all_documents}
        n_files = len(sources)
        n_chunks = len(all_documents)

        logger.info(f"Found {n_files} new/modified files to index ({n_chunks} chunks)")

        current_hash_by_source: dict[str, str | None] = {}
        for doc in all_documents:
            raw_hash = doc.metadata.get("content_hash")
            current_hash_by_source[str(doc.metadata.get("source", ""))] = (
                str(raw_hash) if raw_hash is not None else None
            )
        stale_ids = stale_ids_for(current_hash_by_source) + leftover_stale_ids

        is_tty = sys.stdout.isatty()
        console.print(f"Indexing {n_files} files ({n_chunks} chunks)...")
        indexed_sources: set[str] = set()
        # A file counts as indexed once its last chunk is stored.
        last_chunk = {str(doc.metadata.get("source", "")): i for i, doc in enumerate(all_documents)}
        chunk_offset = 0
        last_reported_files = 0
        with tqdm(
            total=n_chunks,
            desc="Indexing documents",
            unit="chunk",
            disable=not is_tty,
        ) as pbar:
            for progress in indexer.add_documents_progress(all_documents):
                for i in range(chunk_offset, min(chunk_offset + progress, n_chunks)):
                    source = str(all_documents[i].metadata.get("source", ""))
                    if last_chunk[source] == i:
                        indexed_sources.add(source)
                chunk_offset += progress
                files_left = max(0, n_files - len(indexed_sources))
                if is_tty:
                    pbar.set_postfix_str(f"{files_left} files left")
                elif files_left > 0 and (len(indexed_sources) - last_reported_files >= 50):
                    last_reported_files = len(indexed_sources)
                    console.print(
                        f"Indexed {len(indexed_sources)}/{n_files} files ({files_left} files left)"
                    )
                pbar.update(progress)

        if stale_ids:
            try:
                indexer.collection.delete(ids=stale_ids)
            except Exception as delete_err:
                # Add already succeeded. Failing the command here would hide that
                # the new generation is indexed; a retry sees the current hash
                # already stored and deletes leftover older IDs without re-adding.
                logger.warning(
                    "Indexed replacements but failed to delete %d stale chunk(s): %s",
                    len(stale_ids),
                    delete_err,
                )
                console.print(
                    "⚠️ New chunks indexed; leftover stale chunks will be removed on the next run",
                    style="yellow",
                )

        console.print(
            f"✅ Successfully indexed {n_files} files ({n_chunks} chunks)",
            style="green",
        )
    except Exception as e:
        console.print(f"❌ Error indexing directory: {escape(str(e))}", style="red", emoji=False)
        if logger.isEnabledFor(logging.DEBUG):
            console.print_exception()
        raise SystemExit(1) from e


@cli.command()
@click.argument("query")
@click.argument("paths", nargs=-1, type=click.Path(path_type=Path))
@click.option(
    "--n-results",
    "-n",
    type=click.IntRange(min=1),
    default=5,
    help="Number of results to return",
)
@click.option(
    "--persist-dir",
    type=click.Path(path_type=Path),
    default=default_persist_dir,
    help="Directory to persist the index",
)
@click.option("--max-tokens", default=4000, help="Maximum tokens in context window")
@click.option(
    "--min-relevance",
    type=click.FloatRange(0.0, 1.0),
    default=None,
    help="Drop results with relevance (1 - distance) below this threshold",
)
@click.option(
    "--format",
    type=click.Choice(["summary", "full"]),
    default="summary",
    help="Output format: summary (preview only) or full (complete content)",
)
@click.option(
    "--expand",
    type=click.Choice(["none", "adjacent", "file"]),
    default="none",
    help="Context expansion: none (matched chunks), adjacent (with neighboring chunks), file (entire file)",
)
@click.option("--raw", is_flag=True, help="Skip syntax highlighting")
@click.option(
    "--score",
    is_flag=True,
    help="Output relevance scores",
)
@click.option("--explain", is_flag=True, help="Show scoring explanations")
@click.option(
    "--weights",
    type=click.STRING,
    help="Custom scoring weights as JSON string, e.g. '{\"recency_boost\": 0.3}'",
)
@click.option(
    "--embedding-function",
    type=click.Choice(EMBEDDING_FUNCTION_CHOICES),
    help="Embedding function to use",
)
@click.option(
    "--device",
    type=click.Choice(["cuda", "cpu"]),
    help="Device to run embeddings on (cuda or cpu)",
)
@click.option(
    "--filter",
    "-f",
    multiple=True,
    help="Filter results by path pattern (glob). Can be specified multiple times.",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    default=False,
    help="Output results as JSON (machine-readable).",
)
def search(
    query: str,
    paths: list[Path],
    n_results: int,
    persist_dir: Path,
    max_tokens: int,
    min_relevance: float | None,
    score: bool,
    format: str,
    expand: str,
    raw: bool,
    explain: bool,
    weights: str | None,
    embedding_function: str | None,
    device: str | None,
    filter: tuple[str, ...],
    output_json: bool,
):
    """Search the index and assemble context."""
    paths = [path.resolve() for path in paths]

    # Hide ChromaDB/progress output during initialization and search.
    # In json mode: skip Rich status (avoids stream mixing that pollutes json output)
    # and redirect stderr too (suppresses model-loading progress bars like "Loading weights").
    status_ctx = contextlib.nullcontext() if output_json else console.status("Initializing...")
    captured_warnings: list[str] = []

    # Parse custom weights before installing the warning handler so early returns
    # cannot leave the handler attached to the root logger.
    scoring_weights = None
    if weights:
        try:
            scoring_weights = json.loads(weights)
        except json.JSONDecodeError as e:
            if output_json:
                print(json.dumps({"error": f"Invalid weights JSON: {e}", "query": query}))
            else:
                console.print(
                    f"❌ Invalid weights JSON: {escape(str(e))}", style="red", emoji=False
                )
            raise SystemExit(1) from e
        except Exception as e:
            if output_json:
                print(json.dumps({"error": f"Error parsing weights: {e}", "query": query}))
            else:
                console.print(
                    f"❌ Error parsing weights: {escape(str(e))}", style="red", emoji=False
                )
            raise SystemExit(1) from e

    # Capture in both modes: log output is hidden during init/search regardless
    # of --json (the RichHandler is muted), so warnings would otherwise be
    # swallowed for humans too (not just JSON consumers).
    warning_handler = _JsonWarningCaptureHandler(captured_warnings)
    logging.getLogger().addHandler(warning_handler)
    with status_ctx, _muted_rich_log_handlers():
        # Redirect stdout to suppress ChromaDB/model-loading noise that would
        # corrupt stdout consumers.  In json mode, also redirect stderr:
        # tqdm "Loading weights" progress bars go to stderr, and Click 8.4+
        # CliRunner mixes stderr into result.output (mix_stderr parameter was
        # removed), which would corrupt JSON output for callers.
        # In non-json mode, keep stderr visible so callers can diagnose
        # partial failures (missing model, fallback used, etc.).
        try:
            with open(os.devnull, "w", encoding="utf-8") as devnull:
                stderr_ctx = (
                    contextlib.redirect_stderr(devnull) if output_json else contextlib.nullcontext()
                )
                try:
                    with contextlib.redirect_stdout(devnull), stderr_ctx:
                        # Initialize indexer with explicit arguments.
                        # allow_recreate=False: search is read-only — passing an explicit
                        # --embedding-function that differs from the stored model must never
                        # silently delete the collection (data loss). A warning is emitted
                        # instead and the existing collection is kept unchanged.
                        indexer = Indexer(
                            persist_directory=persist_dir,
                            enable_persist=True,
                            scoring_weights=scoring_weights,
                            embedding_function=embedding_function or "auto",
                            device=device or "cpu",
                            allow_recreate=False,
                        )
                        assembler = ContextAssembler(max_tokens=max_tokens)

                        # Without PATHS, --filter applies to the whole index; it
                        # must not narrow the search to the current directory.
                        search_paths = list(paths)
                        if filter:
                            logger.debug(f"Using path filters: {filter}")

                        explanations: list | None = None
                        if explain:
                            documents, distances, explanations = indexer.search(
                                query,
                                n_results=n_results,
                                paths=search_paths,
                                path_filters=filter,
                                explain=True,
                            )
                        else:
                            documents, distances, _ = indexer.search(
                                query, n_results=n_results, paths=search_paths, path_filters=filter
                            )

                        if min_relevance is not None and distances:
                            keep = [
                                i
                                for i, d in enumerate(distances)
                                if max(0.0, min(1.0, 1 - d)) >= min_relevance
                            ]
                            documents = [documents[i] for i in keep]
                            distances = [distances[i] for i in keep]
                            if explanations:
                                explanations = [explanations[i] for i in keep]

                        # Assemble context window (must be inside try/except to catch errors in json mode)
                        if documents:
                            context = assembler.assemble_context(documents, user_query=query)
                        else:
                            context = None
                except Exception as e:
                    # In json mode stderr is redirected to /dev/null, so an unhandled
                    # exception would produce a silent failure with no output on stdout
                    # and no traceback visible.  Emit a JSON error object so callers
                    # get a diagnosable response instead of empty stdout + non-zero exit.
                    if output_json:
                        error_output: dict[str, object] = {"error": str(e), "query": query}
                        if captured_warnings:
                            error_output["warnings"] = captured_warnings
                        print(json.dumps(error_output))
                    elif not logger.isEnabledFor(logging.DEBUG):
                        # A sentence reads well alone. An empty message, or the bare
                        # "'documents'" of a KeyError, needs the type beside it.
                        message = str(e) if " " in str(e) else repr(e)
                        raise click.ClickException(message) from e
                    raise
        finally:
            logging.getLogger().removeHandler(warning_handler)
            if not output_json:
                # The RichHandler was muted above, so the warnings were not shown.
                # Re-emit before propagating any search failure.
                for message in captured_warnings:
                    console.print(f"⚠️  {message}", style="yellow", markup=False, emoji=False)

    if not documents:
        if output_json:
            empty_output: dict[str, object] = {
                "query": query,
                "results": [],
                "total_results": 0,
                "context": {
                    "total_tokens": 0,
                    "truncated": False,
                    "results_in_context": 0,
                },
            }
            if captured_warnings:
                empty_output["warnings"] = captured_warnings
            print(
                json.dumps(
                    empty_output,
                    indent=2,
                )
            )
        else:
            console.print("No results found", style="yellow")
            if indexer.collection.count() == 0:
                console.print("The index is empty. Add files with: gptme-rag index PATH")
        return

    # Debug info in verbose mode
    logger.debug(f"Found {len(documents)} documents")
    for doc in documents:
        logger.debug(f"Document: {doc.doc_id}, source: {doc.metadata.get('source')}")

    def get_expanded_content(doc: Document, expand: str, indexer: Indexer) -> str:
        """Get content based on expansion mode.

        When expand='file' is used, the content is read directly from the filesystem
        to ensure freshness. The chunks are verified against the current file content
        to ensure they match, preventing display of outdated content.

        When expand='adjacent', neighboring chunks are retrieved from the index
        and merged.
        """
        logger.debug(f"Expanding content with mode: {expand}")
        logger.debug(f"Document ID: {doc.doc_id}")
        source = doc.metadata.get("source")
        logger.debug(f"Source: {source}")

        if expand == "file":
            if not source or not Path(source).is_file():
                logger.warning(f"Source file not found: {source}")
                return doc.content

            try:
                # Read fresh content directly from filesystem
                content = Path(source).read_text(encoding="utf-8")

                # Verify that chunk content exists in current file
                if doc.content not in content:
                    logger.warning(f"Chunk content not found in current file: {source}")
                    return doc.content

                return content
            except Exception as e:
                logger.error(f"Error reading file {source}: {e}")
                return doc.content

        chunks = [doc]
        if expand == "adjacent":
            chunks = ChunkMerger.get_adjacent_chunks(doc, indexer)
            logger.debug(f"Found {len(chunks)} adjacent chunks")

        return ChunkMerger.merge_chunks(chunks)

    # JSON output mode — emit machine-readable result and exit early
    if output_json:
        if format != "summary":
            print(
                "Warning: --format is ignored when --json is used (JSON output includes all content)",
                file=sys.stderr,
            )
        results = []
        try:
            for i, doc in enumerate(documents):
                relevance = max(0.0, min(1.0, float(1 - distances[i]))) if distances else None
                content = get_expanded_content(doc, expand, indexer)
                result: dict = {
                    "source": doc.metadata.get("source", "unknown"),
                    "relevance": relevance,
                    "content": content,
                    "metadata": {
                        k: v
                        for k, v in doc.metadata.items()
                        if k not in ("source",)  # already top-level
                    },
                }
                if explain and explanations:
                    result["explanation"] = explanations[i]
                results.append(result)
        except Exception as e:
            # get_expanded_content() can raise (e.g. ChunkMerger on a corrupted
            # index entry). In JSON mode the caller expects a JSON error object
            # on stdout — emit one before re-raising.
            print(json.dumps({"error": str(e), "query": query}))
            raise
        # Always compute total_tokens from raw content for consistent semantics.
        # context.total_tokens adds XML formatting overhead and query tokens that
        # are not part of the returned content — use raw content counts instead.
        total_tokens = sum(assembler.count_tokens(r["content"]) for r in results)
        # context is always set here: the `if not documents: return` guard above
        # ensures we only reach this point with non-empty documents, so the
        # `if documents: context = assembler.assemble_context(...)` branch always ran.
        assert context is not None
        # results_in_context: how many of the returned results fit in the assembled
        # context window. When expand=="none" and truncated, this is less than
        # total_results; when expanding, all results are returned.
        results_in_context = len(context.documents) if expand == "none" else len(results)
        # truncated: indicates some results were excluded from the context.
        # Covers both token-limit truncation (context.truncated) and content
        # deduplication by assemble_context (which silently drops duplicates
        # without setting context.truncated). When expand is active, all results
        # are returned in full, so truncated is always False.
        truncated = (
            (context.truncated or len(context.documents) < len(results))
            if expand == "none"
            else False
        )
        output: dict[str, object] = {
            "query": query,
            "total_results": len(results),
            "results": results,
            "context": {
                "total_tokens": total_tokens,
                "truncated": truncated,
                "results_in_context": results_in_context,
            },
        }
        if captured_warnings:
            output["warnings"] = captured_warnings
        print(json.dumps(output, indent=2, default=str))
        return

    # Initialize output formatter
    formatter = SearchOutputFormatter(console, raw)

    # Handle full format with expanded context
    if format == "full":
        for i, doc in enumerate(documents):
            # Show relevance info first
            if distances and score:
                formatter.print_score(1 - distances[i])

            # Get and format content
            content = get_expanded_content(doc, expand, indexer)
            formatted = (
                formatter.format_file(doc, content)
                if expand == "file"
                else formatter.format_chunks(doc, content)
            )

            # Display content
            formatter.print_content(formatted, doc)
            console.print()
        return

    # Show summary view
    formatter.print_summary_header()

    for i, doc in enumerate(documents):
        source = doc.metadata.get("source", "unknown")
        formatter.print_document_header(i, source)

        # Show scoring explanation if requested
        if explain and explanations:
            explanation = explanations[i]
            console.print("\n[bold]Scoring Breakdown:[/bold]")

            # Show individual score components
            scores = explanation.get("scores", {})
            for factor, score in scores.items():
                # Color code the scores
                if score > 0:
                    score_color = "green"
                    sign = "+"
                elif score < 0:
                    score_color = "red"
                    sign = ""
                else:
                    score_color = "yellow"
                    sign = " "

                # Print score and explanation
                console.print(
                    f"  {factor:15} [{score_color}]{sign}{score:>6.3f}[/{score_color}] | {explanation['explanations'][factor]}"
                )

            # Show total score
            total = explanation["total_score"]
            console.print(f"\n  {'Total':15} [bold blue]{total:>7.3f}[/bold blue]")
        else:
            # Just show the base relevance score
            if distances and score:
                formatter.print_score(1 - distances[i])

        # Display preview
        formatter.print_preview(doc)

    # Show assembled context info
    formatter.print_context_info(context)


@cli.command()
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--pattern", "-p", default="**/*.*", help="Glob pattern for files to index")
@click.option(
    "--persist-dir",
    type=click.Path(path_type=Path),
    default=default_persist_dir,
    help="Directory to persist the index",
)
@click.option(
    "--ignore-patterns",
    "-i",
    multiple=True,
    default=[],
    help="Glob patterns to ignore",
)
@click.option(
    "--embedding-function",
    type=click.Choice(EMBEDDING_FUNCTION_CHOICES),
    help="Embedding function to use",
)
@click.option(
    "--device",
    type=click.Choice(["cuda", "cpu"]),
    help="Device to run embeddings on (cuda or cpu)",
)
@click.option(
    "--chunk-size",
    type=int,
    default=None,
    help=CHUNK_SIZE_HELP,
)
@click.option(
    "--chunk-overlap",
    type=int,
    default=None,
    help=CHUNK_OVERLAP_HELP,
)
def watch(
    directory: Path,
    pattern: str,
    persist_dir: Path,
    ignore_patterns: list[str],
    embedding_function: str | None,
    device: str | None,
    chunk_size: int | None,
    chunk_overlap: int | None,
):
    """Watch directory for changes and update index automatically."""
    try:
        # Initialize indexer with explicit arguments.
        # allow_recreate=False when an explicit embedding function is given:
        # watch is a long-running daemon — silently deleting the entire collection
        # because the stored model differs from the requested model would cause
        # permanent data loss. A warning is emitted instead and the existing
        # collection is kept unchanged, matching the protection already in search.
        indexer = Indexer(
            persist_directory=persist_dir,
            enable_persist=True,
            embedding_function=embedding_function or "auto",
            device=device or "cpu",
            chunk_size=chunk_size,  # Now optional in Indexer
            chunk_overlap=chunk_overlap,  # Now optional in Indexer
            allow_recreate=embedding_function is None or embedding_function == "auto",
        )

        # Initial indexing
        console.print(f"Performing initial indexing of {escape(str(directory))}", emoji=False)
        with console.status("Indexing..."):
            try:
                indexer.index_directory(directory, pattern)
            except RuntimeError as e:
                # If the embedding function is mismatched and the stored model failed to load,
                # log a warning and skip indexing. The watcher will still run and can ingest
                # changes once a compatible embedding function is provided.
                if (
                    "Cannot add documents" in str(e)
                    or "Cannot index directory" in str(e)
                    or "stored embedding model" in str(e)
                ):
                    console.print(f"⚠️  Warning: {escape(str(e))}", style="yellow", emoji=False)
                    console.print(
                        "Continuing to watch for changes, but indexing is skipped until a compatible "
                        "embedding function is provided.",
                        style="yellow",
                    )
                else:
                    raise

        console.print("Starting file watcher...")

        try:
            file_watcher = FileWatcher(indexer, [str(directory)], pattern, ignore_patterns)
            with file_watcher:
                console.print("Watching for changes. Press Ctrl+C to stop.")
                # Keep the main thread alive

                try:
                    signal.pause()
                except AttributeError:  # Windows doesn't have signal.pause
                    while True:
                        time.sleep(1)
        except KeyboardInterrupt:
            console.print("\nStopping file watcher...")

    except Exception as e:
        console.print(f"❌ Error watching directory: {escape(str(e))}", style="red", emoji=False)
        console.print_exception()
        raise SystemExit(1) from e


@cli.command("gc-orphans")
@click.option(
    "--persist-dir",
    type=click.Path(path_type=Path),
    default=default_persist_dir,
    help="Directory to persist the index",
)
@click.option(
    "--apply",
    is_flag=True,
    help="Actually delete orphan UUID dirs. Default is dry-run.",
)
def gc_orphans(persist_dir: Path, apply: bool):
    """Remove leftover Chroma segment dirs not listed in chroma.sqlite3.

    Recreating a collection leaves UUID-named HNSW folders on disk. This
    command lists them (dry-run) or deletes them (--apply). Live segment
    and collection dirs are never touched. --apply refuses if an indexer
    currently holds the persist-dir writer lock.
    """
    try:
        orphans = gc_orphan_segment_dirs(persist_dir, apply=apply)
    except (ChromaCatalogError, RuntimeError) as exc:
        console.print(f"❌ {escape(str(exc))}", style="red", emoji=False)
        raise SystemExit(1) from exc
    if not orphans:
        console.print("No orphan segment dirs", style="green")
        return
    mode = "Removed" if apply else "Would remove"
    console.print(f"{mode} {len(orphans)} orphan dir(s):")
    for path in orphans:
        console.print(f"  {path.name}")
    if not apply:
        console.print("Dry-run. Pass --apply to delete.", style="yellow")


@cli.command()
@click.option(
    "--persist-dir",
    type=click.Path(path_type=Path),
    default=default_persist_dir,
    help="Directory to persist the index",
)
@click.option(
    "--force",
    is_flag=True,
    help="Skip confirmation prompt",
)
def clean(persist_dir: Path, force: bool):
    """Clear the index by removing the persist directory."""
    try:
        if not persist_dir.exists():
            console.print("✅ Index directory does not exist", style="green")
            return

        if not force:
            if not click.confirm(f"Are you sure you want to delete the index at {persist_dir}?"):
                console.print("Operation cancelled", style="yellow")
                return

        shutil.rmtree(persist_dir)
        console.print("✅ Successfully cleared the index", style="green")
    except click.Abort:
        raise  # Ctrl-C or no answer at the prompt: click prints "Aborted!"
    except Exception as e:
        console.print(f"❌ Error clearing index: {escape(str(e))}", style="red", emoji=False)
        if logging.getLogger().level <= logging.DEBUG:
            console.print_exception()
        raise SystemExit(1) from e


@cli.command()
def status():
    """Show the status of the index."""
    try:
        with console.status("Getting index status..."):
            indexer = Indexer(
                persist_directory=default_persist_dir, enable_persist=True, allow_recreate=False
            )
            status = indexer.get_status()

        # Print basic information
        console.print("\n[bold]Index Status[/bold]")
        console.print(f"Collection: [cyan]{status['collection_name']}[/cyan]")
        console.print(f"Storage Type: [cyan]{status['storage_type']}[/cyan]")
        if "persist_directory" in status:
            console.print(
                f"Persist Directory: [cyan]{escape(str(status['persist_directory']))}[/cyan]",
                emoji=False,
            )

        # Print document statistics
        console.print("\n[bold]Document Statistics[/bold]")
        console.print(f"Total Documents: [green]{status['document_count']:,}[/green]")
        console.print(f"Total Chunks: [green]{status['chunk_count']:,}[/green]")

        # Print source statistics
        if status["source_stats"]:
            console.print("\n[bold]Source Statistics[/bold]")
            for ext, count in sorted(
                status["source_stats"].items(), key=lambda x: x[1], reverse=True
            ):
                ext_display = ext if ext else "no extension"
                percentage = (count / status["chunk_count"]) * 100 if status["chunk_count"] else 0
                console.print(
                    f"  {ext_display:12} [yellow]{count:4}[/yellow] chunks ([yellow]{percentage:4.1f}%[/yellow])"
                )

        # Print configuration
        console.print("\n[bold]Configuration[/bold]")
        console.print(f"Chunk Size: [blue]{status['config']['chunk_size']:,}[/blue] tokens")
        console.print(f"Chunk Overlap: [blue]{status['config']['chunk_overlap']:,}[/blue] tokens")
        if "embedding_model" in status["config"]:
            console.print(f"Embedding Model: [blue]{status['config']['embedding_model']}[/blue]")

    except Exception as e:
        console.print(f"❌ Error getting index status: {escape(str(e))}", style="red", emoji=False)
        if logging.getLogger().level <= logging.DEBUG:
            console.print_exception()
        raise SystemExit(1) from e


@cli.command()
@click.option(
    "--persist-dir",
    type=click.Path(path_type=Path),
    default=default_persist_dir,
    help="Directory of the index to expose over MCP",
)
def mcp(persist_dir: Path):
    """Run gptme-rag as an MCP (Model Context Protocol) stdio server.

    Exposes ``rag_query``, ``rag_index_status``, and ``rag_index_refresh``
    tools to any MCP-capable client (Claude Code, Cursor, Codex, gptme).

    \b
    Requires the ``mcp`` extra:
      pipx install --force "gptme-rag[mcp] @ git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-rag"
    """
    from gptme_rag.mcp_server import run as run_mcp

    try:
        run_mcp(persist_dir=persist_dir)
    except ImportError as e:  # the extra is missing
        raise click.ClickException(str(e)) from e


@cli.group()
def benchmark():
    """Run performance benchmarks."""
    pass


@benchmark.command()
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--pattern", "-p", default="**/*.*", help="Glob pattern for files to benchmark")
@click.option(
    "--persist-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Directory to persist the index",
)
def indexing(directory: Path, pattern: str, persist_dir: Path | None):
    """Benchmark document indexing performance."""

    benchmark = RagBenchmark(index_dir=persist_dir)

    with console.status("Running indexing benchmark..."):
        benchmark.run_indexing_benchmark(directory, pattern)

    benchmark.print_results()


@benchmark.command()
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--queries",
    "-q",
    multiple=True,
    default=["test", "document", "example"],
    help="Queries to benchmark",
)
@click.option(
    "--n-results",
    "-n",
    type=click.IntRange(min=1),
    default=5,
    help="Number of results per query",
)
@click.option(
    "--persist-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Directory to persist the index",
)
def search_benchmark(
    directory: Path,
    queries: list[str],
    n_results: int,
    persist_dir: Path | None,
):
    """Benchmark search performance."""

    benchmark = RagBenchmark(index_dir=persist_dir)

    # First index the directory
    with console.status("Indexing documents..."):
        benchmark.run_indexing_benchmark(directory)

    # Then run search benchmark
    with console.status("Running search benchmark..."):
        benchmark.run_search_benchmark(list(queries), n_results)

    benchmark.print_results()


@benchmark.command()
@click.argument("directory", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--duration",
    "-d",
    default=5.0,
    help="Duration of the benchmark in seconds",
)
@click.option(
    "--updates-per-second",
    "-u",
    default=2.0,
    help="Number of updates per second",
)
@click.option(
    "--persist-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Directory to persist the index",
)
def watch_perf(
    directory: Path,
    duration: float,
    updates_per_second: float,
    persist_dir: Path | None,
):
    """Benchmark file watching performance."""

    benchmark = RagBenchmark(index_dir=persist_dir)

    with console.status("Running file watching benchmark..."):
        benchmark.run_watch_benchmark(
            directory,
            duration=duration,
            updates_per_second=updates_per_second,
        )

    benchmark.print_results()


def main(args=None):
    """Entry point for the CLI."""
    return cli(args=args)


if __name__ == "__main__":
    main()
