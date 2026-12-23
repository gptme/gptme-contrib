"""File watcher for automatic index updates."""

import logging
import os
import subprocess
import time
from pathlib import Path
from threading import Lock, Timer
from datetime import datetime

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .document import PathEscapedRootsError, _read_within_roots
from .indexer import Indexer

logger = logging.getLogger(__name__)

# Bound `git check-ignore`: it runs under the watcher lock on every event.
_GIT_CHECK_IGNORE_TIMEOUT_S = 5


class IndexEventHandler(FileSystemEventHandler):
    """Handle file system events for index updates."""

    def __init__(
        self,
        indexer: Indexer,
        pattern: str = "**/*.*",
        ignore_patterns: list[str] | None = None,
        roots: list[Path] | None = None,
    ):
        """Initialize the event handler.

        Args:
            indexer: The indexer to update
            pattern: Glob pattern for files to index
            ignore_patterns: List of glob patterns to ignore
            roots: Watched directories. Symlinks that resolve outside all of
                them are not indexed. None disables the check.
        """
        self.indexer = indexer
        self.pattern = pattern
        self._roots = None if roots is None else [Path(os.path.realpath(r)) for r in roots]
        self.ignore_patterns = ignore_patterns or [".git", "__pycache__", "*.pyc"]
        self._pending_updates: set[Path] = set()
        self._last_update = time.time()
        self._update_delay = 1.0  # seconds
        self._lock = Lock()
        self._timers: dict[Path, Timer] = {}

    def on_modified(self, event: FileSystemEvent) -> None:
        """Handle file modification events."""
        src = str(event.src_path)
        if event.is_directory or not self._should_process(src, check_gitignore=False):
            return
        if self._is_gitignored(Path(src)):
            # Indexed before it became ignored: drop the now-stale chunks
            # instead of leaving outdated content searchable.
            # Keep the link's target intact, but remove its former regular source.
            if os.path.islink(src) or self._under_linked_directory(Path(src)):
                with self._lock:
                    self._drop_replaced_source(Path(src))
            else:
                self._queue_deletion(Path(src))
        else:
            self._queue_update(Path(src))

    def on_created(self, event: FileSystemEvent) -> None:
        """Handle file creation events."""
        src = str(event.src_path)
        if not event.is_directory and self._should_process(src):
            self._queue_update(Path(src))

    def on_deleted(self, event: FileSystemEvent) -> None:
        """Handle file deletion events.

        Moving a directory out of the watched tree produces only a
        ``DirDeletedEvent`` (no per-file events), so a deleted directory
        removes every indexed source beneath it.
        """
        src = str(event.src_path)
        if event.is_directory:
            # No ignore-pattern filter here: neither the initial index nor the
            # file-event filters exclude by ancestor, so any directory (even
            # node_modules or __pycache__) may hold indexed sources.
            if not self._is_persist_path(Path(src)):
                self._delete_directory(Path(src).resolve())
        elif self._should_process(src, check_gitignore=False):
            # Cleanup must not consult gitignore: a file indexed before it was
            # ignored still has chunks that need removing.
            self._queue_deletion(Path(src))

    def _delete_directory(self, directory: Path) -> None:
        """Remove every indexed source under ``directory`` from the index."""
        prefix = os.path.join(str(directory), "")
        with self._lock:
            for pending in [p for p in self._timers if str(p).startswith(prefix)]:
                self._timers.pop(pending).cancel()
            self._remove_directory_sources(directory, prefix)

    def _remove_directory_sources(self, directory: Path, prefix: str) -> None:
        """Scan and remove sources while serialized with timer callbacks."""
        sources: set[str] = set()
        page_size = 1000
        offset = 0
        try:
            while True:
                page = self.indexer.collection.get(
                    include=["metadatas"], limit=page_size, offset=offset
                )
                ids = page["ids"] or []
                for meta in page["metadatas"] or []:
                    source = str((meta or {}).get("source", ""))
                    if source.startswith(prefix):
                        sources.add(source)
                if len(ids) < page_size:
                    break
                offset += len(ids)
            if not sources:
                return
            logger.info(f"Removing {len(sources)} file(s) under deleted directory {directory}")
            for source in sorted(sources):
                self.indexer.delete_documents({"source": source})
            self.indexer.cache.clear()
        except Exception as e:
            logger.error(f"Error removing directory {directory} from index: {e}", exc_info=True)

    def _should_process(self, path: str, *, check_gitignore: bool = True) -> bool:
        """Check if a file should be processed based on pattern, ignore patterns, and gitignore.

        Pass ``check_gitignore=False`` when removing a path from the index: the
        path may have been indexed before it became ignored.
        """
        path_obj = Path(path)
        if self._is_persist_path(path_obj):
            return False
        if not path_obj.match(self.pattern):
            return False
        if any(path_obj.match(pattern) for pattern in self.ignore_patterns):
            return False
        return not (check_gitignore and self._is_gitignored(path_obj))

    def _is_gitignored(self, path: Path) -> bool:
        """Check whether ``path`` is excluded by gitignore rules.

        Mirrors ``Indexer.index_directory``: uses ``git check-ignore`` inside
        a git repository (preserving tracked files that match ``.gitignore``,
        matching ``git ls-files --cached --others --exclude-standard``), and
        falls back to ``Indexer._load_gitignore`` / ``_is_ignored`` outside git.
        """
        abs_path = path.absolute()
        check_dir = abs_path.parent
        while not check_dir.is_dir() and check_dir.parent != check_dir:
            check_dir = check_dir.parent
        if not check_dir.is_dir():
            return False

        # Ask the watched root's repository, not the innermost one around the
        # file: a nested clone or worktree inside an ignored directory (e.g.
        # ``external/lib``) must not hide the outer repo's ``external/`` rule.
        # Resolve only the parent so an ignored symlink keeps its own name.
        real_path = Path(os.path.realpath(check_dir)) / abs_path.name
        roots = [r for r in self._roots or [] if real_path.is_relative_to(r)]
        if not roots:
            return self._ignored_from(check_dir, abs_path, abs_path, check_dir)
        # Watched roots can overlap, and each one is scanned on its own: a file
        # that any enclosing root selects belongs in the index.
        return all(self._ignored_from(root, real_path, abs_path, check_dir) for root in roots)

    def _ignored_from(self, git_dir: Path, git_path: Path, abs_path: Path, check_dir: Path) -> bool:
        """Whether ``git_dir``'s repository (or, outside git, the files) ignore the path."""
        try:
            result = subprocess.run(
                ["git", "-C", str(git_dir), "check-ignore", "-q", "--", str(git_path)],
                capture_output=True,
                check=False,
                timeout=_GIT_CHECK_IGNORE_TIMEOUT_S,
            )
            if result.returncode == 0:
                return True
            if result.returncode == 1:
                return False
        except (OSError, subprocess.TimeoutExpired):
            pass

        # Not in a git repo (exit 128) or git unavailable: fall back to .gitignore parsing.
        # _load_gitignore roots its rules at the resolved directory, so judge the
        # candidate under that same resolved directory. Watchdog reports events
        # under the scheduled (possibly symlinked) path; passing that lexical path
        # makes every file read as "not ignored" (#3583). Resolve only the
        # directory part so an ignored symlink keeps its own name.
        real_dir = Path(os.path.realpath(check_dir))
        real_file = real_dir / abs_path.relative_to(check_dir)
        load_gitignore = getattr(self.indexer, "_load_gitignore", None)
        is_ignored = getattr(self.indexer, "_is_ignored", None)
        if callable(load_gitignore) and callable(is_ignored):
            specs = load_gitignore(real_dir)
            return bool(is_ignored(real_file, specs))

        fallback = Indexer.__new__(Indexer)
        specs = fallback._load_gitignore(real_dir)
        return fallback._is_ignored(real_file, specs)

    def _queue_update(self, path: Path) -> None:
        """Queue a file for update with debouncing.

        Multiple rapid events for the same file are coalesced into a single update.
        """
        resolved_path = path.resolve()

        with self._lock:
            if self._leaves_roots(path) or self._links_to_unselected(path):
                self._drop_replaced_source(path)
                return
            if self._should_skip_file(path, set()):
                return

            # Cancel any existing timer for this path.
            if resolved_path in self._timers:
                self._timers[resolved_path].cancel()

            # Schedule update after delay (debouncing)
            timer = Timer(
                self._update_delay,
                lambda: self._process_update(resolved_path, timer, event_path=path),
            )
            self._timers[resolved_path] = timer
            timer.start()
            logger.debug(f"Queued update for {path} (delay: {self._update_delay}s)")

    def _queue_deletion(self, path: Path) -> None:
        """Queue a file for deletion from the index with debouncing."""
        resolved_path = path.resolve()

        with self._lock:
            # Cancel any pending update timer for this path
            if resolved_path in self._timers:
                self._timers[resolved_path].cancel()

            # Schedule deletion after delay (debouncing)
            timer = Timer(self._update_delay, lambda: self._process_deletion(resolved_path, timer))
            self._timers[resolved_path] = timer
            timer.start()
            logger.debug(f"Queued deletion for {path} (delay: {self._update_delay}s)")

    def _process_deletion(self, path: Path, timer: Timer | None = None) -> None:
        """Process a deletion only if this exact timer is still current."""
        canonical_path = str(path)
        # Keep validation and mutation atomic with moves and new events.
        with self._lock:
            if timer is not None and self._timers.get(path) is not timer:
                logger.debug(f"Skipping superseded deletion for {path}")
                return
            self._timers.pop(path, None)
            # An ignored modification queues this callback, and the ignore rule
            # can be removed during debounce without another file event. A file
            # that is present and eligible again is updated, not deleted.
            if path.is_file() and self._should_process(canonical_path):
                self._update_file(path)
                return
            logger.info(f"Removing deleted file from index: {canonical_path}")
            try:
                self.indexer.delete_documents({"source": canonical_path})
                self.indexer.cache.clear()
                logger.debug(f"Successfully removed {canonical_path} from index")
            except Exception as e:
                logger.error(f"Error removing {canonical_path} from index: {e}", exc_info=True)

    def _process_update(
        self, path: Path, timer: Timer | None = None, *, event_path: Path | None = None
    ) -> None:
        """Process an update only if this exact timer is still current."""
        with self._lock:
            if timer is not None and self._timers.get(path) is not timer:
                logger.debug(f"Skipping superseded update for {path}")
                return
            self._timers.pop(path, None)
            # Timers use canonical source keys, but ignore rules apply to the
            # event name too: an alias can become ignored independently of its target.
            if event_path is not None and event_path != path:
                if (
                    self._leaves_roots(event_path)
                    or self._links_to_unselected(event_path)
                    or self._is_gitignored(event_path)
                ):
                    self._drop_replaced_source(event_path)
                    # The alias shared (and replaced) the target's timer. Keep the
                    # target's own pending update if it is selected on its own;
                    # an alias must not ingest a target the pattern excludes.
                    if not self._should_process(str(path)):
                        return
            self._update_file(path)

    def _read_content(self, path: Path, *, errors: str = "strict") -> str:
        """Use the same root-bound read for verification as for indexing."""
        if self._roots is None:
            return path.read_text(encoding="utf-8", errors=errors)
        content, _ = _read_within_roots(path.resolve(), self._roots)
        return content.decode("utf-8", errors=errors)

    def _update_file(self, path: Path) -> None:
        """Update the index while serialized with moves and deletions."""
        logger.debug(f"Processing update for {path}")
        # Checked again here: the file may have become a link since it was queued.
        if self._leaves_roots(path):
            self._drop_replaced_source(path)
            return
        # Ignore rules can change during debounce without another file event.
        # Remove the old source without resolving a replacement link to its target.
        if self._is_gitignored(path):
            self._drop_replaced_source(path)
            return
        # The queued key was canonical when queued; if it has since become a link,
        # reading follows it, so the target's ignore state counts too.
        resolved = Path(os.path.realpath(path))
        if self._links_to_unselected(path) or (resolved != path and self._is_gitignored(resolved)):
            self._drop_replaced_source(path)
            return

        try:
            if not path.exists():
                logger.debug(f"File no longer exists, skipping: {path}")
                return

            # Read file content to ensure it's readable. Undecodable bytes must
            # still reach index_file, which drops the file's previous chunks.
            content = self._read_content(path, errors="replace")
            canonical_path = str(path)

            # Indexer.index_file add-then-sweeps, so a failed embed keeps the
            # previous chunks. Do not delete first.
            logger.debug(f"Indexing new content for {canonical_path}")
            n_indexed = self.indexer.index_file(path, allowed_roots=self._roots)

            # Clear search cache to ensure fresh results. A tombstone reindex
            # (zero documents) also changes what is searchable, so this must
            # happen before the early return.
            self.indexer.cache.clear()

            if n_indexed == 0:
                # The indexer skipped the path: it resolved outside the roots,
                # so it was swapped for an escaping link after the checks above.
                # Its old chunks are stored under the lexical source; drop them.
                if self._leaves_roots(path):
                    self._drop_replaced_source(path)
                logger.warning(f"No documents indexed for {path}")
                return

            # Verify the update
            logger.debug(f"Verifying update for {canonical_path}")
            results, _, _ = self.indexer.search(content[:100], n_results=1)
            if not results:
                logger.warning(f"No results found after indexing {path}")
            elif canonical_path not in str(results[0].metadata.get("source", "")):
                logger.warning(f"Found results but source doesn't match for {path}")
            else:
                logger.debug(f"Successfully updated {path}")

        except PathEscapedRootsError:
            self._drop_replaced_source(path)
        except FileNotFoundError:
            logger.debug(f"File no longer exists (likely moved/deleted): {path}")
        except Exception as e:
            logger.error(f"Error updating {path}: {e}", exc_info=True)

    def on_moved(self, event: FileSystemEvent) -> None:
        """Serialize file moves with callbacks that may already have fired."""
        with self._lock:
            self._process_move(event)

    def _process_move(self, event: FileSystemEvent) -> None:
        """Replace source and destination while holding the mutation lock."""
        if not event.is_directory:
            src_str = str(event.src_path)
            dest_str = str(event.dest_path)
            logger.info(f"File moved: {src_str} -> {dest_str}")
            src_path = Path(src_str).resolve()
            dest_path = Path(dest_str).resolve()

            # Removing the registration also supersedes an already-fired timer.
            pending_src = self._timers.pop(src_path, None)
            if pending_src is not None:
                pending_src.cancel()

            # Remove old file from index if it was being tracked. Gitignore is
            # not consulted: the source may have been indexed before it was
            # ignored, and its chunks must not outlive the rename.
            # When the destination is indexed below, the source is dropped only
            # after that succeeds (#3464). If it fails, the old chunks stay
            # searchable under the old path until the destination indexes or the
            # next start's prune drops the vanished source. A same-path move
            # never deletes: index_file add-then-sweeps that source itself.
            src_tracked = src_path != dest_path and self._should_process(
                src_str, check_gitignore=False
            )

            source_dropped = False

            def drop_source() -> None:
                nonlocal source_dropped
                if not src_tracked or source_dropped:
                    return
                source_dropped = True
                logger.debug(f"Removing old path from index: {src_path}")
                try:
                    self.indexer.delete_documents({"source": str(src_path)})
                    # The search cache may still hold results for the old path.
                    self.indexer.cache.clear()
                    logger.debug(f"Deleted old documents for: {src_path}")
                except Exception as e:
                    logger.warning(f"Error removing old path {src_path} from index: {e}")

            # A move onto a link we do not follow replaces whatever was indexed there.
            dest_skipped_link = self._should_process(dest_str) and (
                self._leaves_roots(Path(dest_str)) or self._links_to_unselected(Path(dest_str))
            )
            if dest_skipped_link:
                self._drop_replaced_source(Path(dest_str))

            # Index the file at its new location if it matches our patterns
            dest_eligible = self._should_process(dest_str, check_gitignore=False)
            # Indexing reads the resolved target, so its ignore state counts
            # too: a link renamed onto an eligible name must not expose an
            # ignored file (the debounce path checks the target in _update_file).
            if not dest_eligible or dest_skipped_link:
                drop_source()
            if dest_eligible and (
                self._is_gitignored(Path(dest_str)) or self._is_gitignored(dest_path)
            ):
                drop_source()
                # The destination is gitignored but may have been indexed before
                # it was (e.g. an editor's atomic save over it): drop the stale
                # chunks rather than leave the old content searchable.
                # A link's chunks live under its target, which is neither
                # ignored nor changed: deleting dest_path would drop those.
                if os.path.islink(dest_str) or self._under_linked_directory(Path(dest_str)):
                    # Only chunks stored under the link's own path (from when it
                    # was a regular file) are ours to drop.
                    self._drop_replaced_source(Path(dest_str))
                else:
                    # Supersede callbacks even if they already fired and await our lock.
                    pending = self._timers.pop(dest_path, None)
                    if pending is not None:
                        pending.cancel()
                    try:
                        self.indexer.delete_documents({"source": str(dest_path)})
                        self.indexer.cache.clear()
                    except Exception as e:
                        logger.warning(f"Error removing ignored destination {dest_path}: {e}")
            elif dest_eligible and not dest_skipped_link:
                logger.info(f"Indexing moved file at new location: {dest_path}")

                # A pending or already-fired timer belongs to the old dest.
                # Callbacks check their own identity, not a path tombstone,
                # so later events cannot accidentally re-enable an old timer.
                pending = self._timers.pop(dest_path, None)
                if pending is not None:
                    pending.cancel()

                # Wait for the file to be fully moved and readable. A transient
                # read error is retried; if the file is still on disk after all
                # attempts, keep its old chunks. Only drop old chunks when the
                # destination is gone or was replaced with non-UTF-8 content.
                max_attempts = 3
                content = None
                read_error: Exception | None = None
                for attempt in range(max_attempts):
                    try:
                        content = self._read_content(dest_path)
                        break
                    except PathEscapedRootsError:
                        # Nothing indexable can arrive, and the source is gone.
                        drop_source()
                        self._drop_replaced_source(dest_path)
                        return
                    except UnicodeDecodeError as e:
                        read_error = e
                        break
                    except Exception as e:
                        read_error = e
                        if attempt < max_attempts - 1:
                            logger.warning(f"Error reading moved file (attempt {attempt + 1}): {e}")
                            time.sleep(0.5)  # Wait before retry

                if content is None:
                    if isinstance(read_error, UnicodeDecodeError):
                        logger.error(
                            f"Failed to decode moved file {dest_path} as UTF-8: {read_error}"
                        )
                    else:
                        logger.error(
                            f"Failed to read moved file after {max_attempts} attempts: {read_error}"
                        )
                    if (
                        isinstance(read_error, UnicodeDecodeError | FileNotFoundError)
                        or not dest_path.exists()
                    ):
                        # Nothing indexable arrived, so the source has no content
                        # to preserve either.
                        drop_source()
                        try:
                            self.indexer.delete_documents({"source": str(dest_path)})
                            # Invalidate even though the new content is unindexable.
                            self.indexer.cache.clear()
                        except Exception as e:
                            logger.warning(f"Error removing replaced content for {dest_path}: {e}")
                    else:
                        logger.warning(
                            f"Keeping existing indexed chunks for {dest_path} after transient read error"
                        )
                    return

                # index_file add-then-sweeps, so a failed embed keeps the
                # destination's previous chunks instead of leaving it unsearchable.
                for attempt in range(max_attempts):
                    try:
                        # Index the file
                        n_indexed = self.indexer.index_file(dest_path, allowed_roots=self._roots)
                        drop_source()

                        # Clear search cache to ensure fresh results. A
                        # tombstone reindex (zero documents) also changes what
                        # is searchable, so this must precede the early break.
                        self.indexer.cache.clear()

                        if n_indexed == 0:
                            # Nothing was indexed (the destination resolved
                            # outside the roots, or the file is empty); retrying
                            # only widens the window in which a link can be
                            # swapped in. An escaping link's old chunks sit under
                            # the lexical source, so drop them as _update_file does.
                            if self._leaves_roots(dest_path):
                                self._drop_replaced_source(dest_path)
                            logger.warning(f"No documents indexed for moved file: {dest_path}")
                            break

                        # Verify the update with content-based search
                        results, _, _ = self.indexer.search(
                            content[:50]
                        )  # Search by content prefix
                        if results and any(
                            str(dest_path) == doc.metadata.get("source") for doc in results
                        ):
                            logger.info(f"Successfully verified moved file: {dest_path}")
                            break
                        elif attempt < max_attempts - 1:
                            logger.warning(
                                f"Verification failed, retrying... ({attempt + 1}/{max_attempts})"
                            )
                            time.sleep(0.5)  # Wait before retry
                        else:
                            logger.error(
                                f"Failed to verify moved file after {max_attempts} attempts: {dest_path}"
                            )
                    except Exception as e:
                        if attempt < max_attempts - 1:
                            logger.warning(
                                f"Error processing moved file (attempt {attempt + 1}): {e}"
                            )
                            time.sleep(0.5)  # Wait before retry
                        else:
                            logger.error(
                                f"Failed to process moved file after {max_attempts} attempts: {e}"
                            )

    def _should_skip_file(self, path: Path, processed_paths: set[str]) -> bool:
        """Check if a file should be skipped during processing."""
        canonical_path = str(path.resolve())

        # Skip if already processed
        if canonical_path in processed_paths:
            logger.debug(f"Skipping already processed file: {path}")
            return True

        # Skip if not a file
        if not path.is_file():
            logger.debug(f"Skipping non-file: {path}")
            return True

        if self._leaves_roots(path) or self._links_to_unselected(path):
            return True

        # Skip persist-dir internals (lock file, chroma sqlite, segment dirs)
        if self._is_persist_path(path):
            logger.debug(f"Skipping persist-dir artifact: {path}")
            return True

        # Skip binary and system files
        if path.suffix in {".sqlite3", ".db", ".bin", ".pyc", ".lock", ".git"}:
            logger.debug(f"Skipping binary/system file: {path}")
            return True

        # Skip if doesn't match pattern
        if not path.match(self.pattern):
            logger.debug(f"Skipping file not matching pattern {self.pattern}: {path}")
            return True

        # Skip if matches ignore patterns
        if any(path.match(pattern) for pattern in self.ignore_patterns):
            logger.debug(f"Skipping file matching ignore pattern: {path}")
            return True

        # Skip if excluded by gitignore
        if self._is_gitignored(path):
            logger.debug(f"Skipping gitignored file: {path}")
            return True

        logger.debug(f"File will be processed: {path}")
        return False

    def _leaves_roots(self, path: Path) -> bool:
        """Whether ``path`` is a link to something outside every watched directory."""
        if self._roots is None:
            return False
        resolved = Path(os.path.realpath(path))
        if any(resolved.is_relative_to(root) for root in self._roots):
            return False
        logger.warning(f"Skipping symlink that leaves the watched tree: {path} -> {resolved}")
        return True

    def _links_to_unselected(self, path: Path) -> bool:
        """Whether ``path`` links to a file that is not indexed under its own name.

        The link may be the file itself or a directory above it.

        Chunks are stored under the target, so following such a link would leave
        nothing to say which alias selected it once that alias is ignored.
        """
        resolved = os.path.realpath(path)
        if resolved == os.path.abspath(path):
            return False
        return not self._should_process(resolved)

    def _under_linked_directory(self, path: Path) -> bool:
        """Whether a symlinked directory sits between a watched root and ``path``'s leaf.

        Resolving such a path names the link target's file, not the alias leaf.
        Without ``roots`` there is no boundary to walk up to, so the check is off
        (like the other root checks) instead of reacting to links such as
        ``/var`` or ``/tmp`` above the watched tree.
        """
        if self._roots is None:
            return False
        parent = Path(os.path.abspath(path.parent))
        while True:
            # A link inside the tree is a link even when it points back at a root.
            if parent.is_symlink() and any(
                Path(os.path.realpath(parent.parent)).is_relative_to(root) for root in self._roots
            ):
                return True
            if Path(os.path.realpath(parent)) in self._roots:
                return False
            if parent.parent == parent:
                return False
            parent = parent.parent

    def _drop_replaced_source(self, path: Path) -> None:
        """Drop chunks and pending updates for a file that has become a skipped link.

        Sources are stored under the file's resolved path, which was ``path``
        itself before it turned into a link. Only the leaf is looked up: a link
        higher up would name another corpus's sources, which are not ours to drop.
        """
        if self._under_linked_directory(path):
            return
        parent = Path(os.path.realpath(path.parent))
        if self._roots is not None and not any(parent.is_relative_to(r) for r in self._roots):
            return
        former_path = parent / path.name
        pending = self._timers.pop(former_path, None)
        if pending is not None:
            pending.cancel()
        source = str(former_path)
        try:
            self.indexer.delete_documents({"source": source})
            self.indexer.cache.clear()
        except Exception as e:
            logger.warning(f"Error removing replaced source {source} from index: {e}")

    def _is_persist_path(self, path: Path) -> bool:
        """Skip the indexer's persist dir — those files are the index, not corpus."""
        is_persist = getattr(self.indexer, "_is_persist_artifact", None)
        if callable(is_persist):
            return bool(is_persist(path))
        persist = getattr(self.indexer, "persist_directory", None)
        if persist is None:
            return False
        try:
            persist_resolved = Path(persist).resolve()
            resolved = path.resolve()
        except OSError:
            return False
        return resolved == persist_resolved or persist_resolved in resolved.parents

    def _update_index_with_retries(self, path: Path, content: str, max_attempts: int = 5) -> bool:
        """Update index for a file with retries."""
        # Try indexing with verification. index_file add-then-sweeps, so a
        # failed embed keeps the previous chunks.
        for attempt in range(max_attempts):
            try:
                # Exponential backoff
                if attempt > 0:
                    wait_time = 0.5 * (2**attempt)
                    logger.debug(f"Waiting {wait_time}s before retry {attempt + 1}")
                    time.sleep(wait_time)

                logger.info(f"Indexing attempt {attempt + 1} for {path}")

                # Index the file
                n_indexed = self.indexer.index_file(path, allowed_roots=self._roots)
                if n_indexed == 0:
                    self.indexer.cache.clear()
                    if self._leaves_roots(path):
                        self._drop_replaced_source(path)
                        return True
                    # An in-root file may be temporarily empty while a writer
                    # truncates and rewrites it. Preserve its bounded retries.
                    logger.warning(f"No documents indexed for {path}; retrying")
                    continue

                # Verify with multiple search attempts
                for verify_attempt in range(3):
                    if verify_attempt > 0:
                        time.sleep(0.2)
                    if self.indexer.verify_document(path, content=content):
                        logger.info(f"Successfully verified index update for {path}")
                        return True
                    logger.debug(f"Verification attempt {verify_attempt + 1} failed")

                if attempt < max_attempts - 1:
                    logger.warning(
                        f"Verification failed, retrying... ({attempt + 1}/{max_attempts})"
                    )

            except Exception as e:
                logger.error(f"Error during indexing attempt {attempt + 1}: {e}", exc_info=True)
                if attempt == max_attempts - 1:
                    raise

        logger.error(f"Failed to verify index update after {max_attempts} attempts for {path}")
        return False

    def _process_single_update(self, path: Path, processed_paths: set[str]) -> None:
        """Process a single file update.

        Args:
            path: Path to the file to process
            processed_paths: Set of already processed canonical paths
        """
        if self._should_skip_file(path, processed_paths):
            return

        max_attempts = 3
        base_delay = 0.2

        for attempt in range(max_attempts):
            try:
                # Exponential backoff for retries
                wait_time = base_delay * (2**attempt)
                time.sleep(wait_time)

                if not path.exists():
                    logger.warning(f"File no longer exists: {path}")
                    return

                # Read current content for verification
                try:
                    current_content = self._read_content(path)
                except PathEscapedRootsError:
                    self._drop_replaced_source(path)
                    return
                except Exception as e:
                    logger.warning(f"Failed to read file {path}: {e}")
                    if attempt < max_attempts - 1:
                        continue
                    else:
                        raise

                canonical_path = str(path.resolve())

                # Update index. index_file add-then-sweeps, so a failed embed
                # keeps the previous chunks.
                if self._update_index_with_retries(path, current_content):
                    processed_paths.add(canonical_path)
                    logger.info(f"Successfully processed update for {path}")
                    return

            except Exception as e:
                logger.error(
                    f"Error processing update for {path} (attempt {attempt + 1}): {e}",
                    exc_info=True,
                )
                if attempt == max_attempts - 1:
                    raise

    def _process_updates(self) -> None:
        """Process all pending updates."""
        if not self._pending_updates:
            logger.debug("No pending updates to process")
            return

        # Get all pending updates that still exist
        existing_updates = [p for p in self._pending_updates if p.exists()]
        if not existing_updates:
            logger.debug("No existing files to process")
            return

        logger.info(f"Processing {len(existing_updates)} updates")

        # Sort updates by modification time to get latest versions
        updates = sorted(
            existing_updates,
            key=lambda p: datetime.fromtimestamp(p.stat().st_mtime),
            reverse=True,
        )
        logger.debug(f"Sorted updates: {[str(p) for p in updates]}")

        # Process only the latest version of each file
        processed_paths: set[str] = set()
        for path in updates:
            self._process_single_update(path, processed_paths)

        self._pending_updates.clear()
        self._last_update = time.time()
        logger.info("Finished processing updates")

    def cancel_pending_updates(self) -> None:
        """Cancel all pending update timers."""
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()


class FileWatcher:
    """Watch files and update the index automatically."""

    def __init__(
        self,
        indexer: Indexer,
        paths: list[str],
        pattern: str = "**/*.*",
        ignore_patterns: list[str] | None = None,
        update_delay: float = 1.0,
    ):
        """Initialize the file watcher.

        Args:
            indexer: The indexer to update
            paths: List of paths to watch
            pattern: Glob pattern for files to index
            ignore_patterns: List of glob patterns to ignore
            update_delay: Delay between updates (0 for immediate updates in tests)
        """
        self.indexer = indexer
        self.paths = [Path(p) for p in paths]
        self.event_handler = IndexEventHandler(indexer, pattern, ignore_patterns, roots=self.paths)
        # For tests, use minimal delays
        if update_delay == 0:
            self.event_handler._update_delay = 0.1
            self.startup_delay = 0.5
        else:
            self.event_handler._update_delay = update_delay
            self.startup_delay = 2.0
        self.observer = Observer()

    def start(self) -> None:
        """Start watching for file changes."""
        # Do not reset the collection: a persistent index holds documents for
        # other directories too. Re-indexing each watched path replaces its
        # files' chunks; files deleted while the watcher was down are pruned.
        for path in self.paths:
            path.mkdir(parents=True, exist_ok=True)
            self._prune_missing_sources(path)
            self.indexer.index_directory(path, self.event_handler.pattern)
            self.observer.schedule(self.event_handler, str(path), recursive=True)

        # Start observer and wait for it to be ready
        self.observer.start()
        time.sleep(self.startup_delay)

    def _prune_missing_sources(self, path: Path) -> None:
        """Drop indexed sources under ``path`` that are gone or no longer eligible."""
        root = str(path.resolve())
        prefix = root.rstrip(os.sep) + os.sep
        # A symlinked file is stored under its target, which may lie outside
        # root; a dangling link is what still ties that source to this root.
        # realpath, unlike Path.resolve, does not raise on symlink loops.
        dangling = {
            os.path.realpath(link)
            for link in path.rglob("*")
            if link.is_symlink() and not os.path.exists(link)
        }
        metadatas = self.indexer.collection.get(include=["metadatas"])["metadatas"] or []
        sources = {
            source for meta in metadatas if meta and isinstance(source := meta.get("source"), str)
        }
        missing = {
            source
            for source in sources
            if (source == root or source.startswith(prefix) or source in dangling)
            and (
                not os.path.isfile(source)
                # A file under root that was replaced by a link to outside it.
                or (
                    source.startswith(prefix)
                    and not Path(os.path.realpath(source)).is_relative_to(root)
                )
                # A file that stopped being eligible while no watcher ran (now
                # gitignored, or no longer matching the pattern). The following
                # ``index_directory`` only sweeps sources it collects this run,
                # so an ineligible file is never collected and its old chunks
                # would stay searchable forever.
                or (
                    source.startswith(prefix)
                    and (
                        not self.event_handler._should_process(source)
                        or self.event_handler._links_to_unselected(Path(source))
                    )
                )
            )
        }
        for source in sorted(missing):
            self.indexer.delete_documents({"source": source})
        if missing:
            logger.info(f"Pruned {len(missing)} deleted file(s) under {root}")

    def stop(self) -> None:
        """Stop watching for file changes."""
        # Cancel any pending update timers before stopping
        self.event_handler.cancel_pending_updates()
        self.observer.stop()
        self.observer.join()
        logger.info("Stopped file watcher")

    def __enter__(self) -> "FileWatcher":
        """Start watching when used as context manager."""
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        """Stop watching when exiting context manager."""
        self.stop()
