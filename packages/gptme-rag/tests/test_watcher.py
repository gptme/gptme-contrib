"""Tests for the file watcher functionality."""

import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from watchdog.events import FileCreatedEvent, FileDeletedEvent, FileModifiedEvent, FileMovedEvent

from gptme_rag.indexing.watcher import FileWatcher
from gptme_rag.indexing.watcher import IndexEventHandler

logger = logging.getLogger(__name__)


@pytest.fixture(autouse=True)
def isolated_git_config(monkeypatch):
    """Use only fixture-local ignore rules, not user/system or XDG exclusions."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.excludesFile")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", os.devnull)


def _skip_watcher_sleeps(monkeypatch, calls: list[float] | None = None) -> None:
    """Skip (and optionally record) watcher sleeps made by the test's own thread.

    ``watcher.time`` is the global ``time`` module, so patching its ``sleep``
    reaches every thread. Other threads, such as timers left by earlier tests,
    keep the real sleep; otherwise they busy-loop and land in ``calls``.
    """
    real_sleep = time.sleep
    caller = threading.current_thread()

    def sleep(seconds: float) -> None:
        if threading.current_thread() is not caller:
            real_sleep(seconds)
        elif calls is not None:
            calls.append(seconds)

    monkeypatch.setattr("gptme_rag.indexing.watcher.time.sleep", sleep)


class _RecordingCache:
    def clear(self) -> None:
        pass


class _RecordingIndexer:
    """Small indexer double for exercising watcher decoding boundaries."""

    def __init__(self, persist_directory):
        self.cache = _RecordingCache()
        self.persist_directory = persist_directory
        self.indexed: list = []
        self.search_queries: list[str] = []
        self.verify_contents: list[str | None] = []

    def delete_documents(self, where: dict) -> None:
        pass

    def index_file(self, path, allowed_roots=None) -> int:
        self.indexed.append(path)
        return 1

    def search(self, query: str, n_results: int = 1):
        self.search_queries.append(query)
        if not self.indexed:
            return [], [], None
        return [SimpleNamespace(metadata={"source": str(self.indexed[-1])})], [], None

    def verify_document(self, path, content: str | None = None) -> bool:
        self.verify_contents.append(content)
        return path in self.indexed


@pytest.fixture
def non_utf8_default(monkeypatch):
    """Force implicit text reads through the same non-UTF-8 boundary everywhere."""
    original_read_text = Path.read_text

    def read_text_with_ascii_default(path, encoding=None, errors=None):
        if encoding in (None, "locale"):
            encoding = "ascii"
        return original_read_text(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", read_text_with_ascii_default)


def _write_and_verify_utf8(path: Path, content: str) -> None:
    path.write_bytes(content.encode("utf-8"))
    with pytest.raises(UnicodeDecodeError):
        path.read_text()
    assert path.read_text(encoding="utf-8") == content


def test_process_update_reads_utf8_with_explicit_encoding(tmp_path, non_utf8_default):
    """A UTF-8 update is processed under a non-UTF-8 default locale."""
    path = tmp_path / "update.txt"
    _write_and_verify_utf8(path, "watcher update café 東京")
    indexer = _RecordingIndexer(tmp_path / "index")

    IndexEventHandler(indexer)._process_update(path)

    assert indexer.indexed == [path]
    assert indexer.search_queries == ["watcher update café 東京"]


def test_moved_utf8_file_reads_with_explicit_encoding(tmp_path, non_utf8_default):
    """A moved UTF-8 file is indexed under a non-UTF-8 default locale."""
    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"
    _write_and_verify_utf8(source, "watcher move café 東京")
    source.rename(destination)
    indexer = _RecordingIndexer(tmp_path / "index")

    IndexEventHandler(indexer).on_moved(FileMovedEvent(str(source), str(destination)))

    assert indexer.indexed == [destination]
    assert indexer.search_queries == ["watcher move café 東京"]


def test_process_single_update_reads_utf8_with_explicit_encoding(tmp_path, non_utf8_default):
    """A batch UTF-8 update is processed under a non-UTF-8 default locale."""
    path = tmp_path / "batch.txt"
    _write_and_verify_utf8(path, "watcher batch café 東京")
    indexer = _RecordingIndexer(tmp_path / "index")

    IndexEventHandler(indexer)._process_single_update(path, set())

    assert indexer.indexed == [path]
    assert indexer.verify_contents == ["watcher batch café 東京"]


def test_file_watcher_basic(tmp_path, indexer):
    """Test basic file watching functionality."""
    test_file = tmp_path / "test.txt"

    with FileWatcher(indexer, [str(tmp_path)], update_delay=0):
        # Create a new file
        test_file.write_text("Initial content")
        time.sleep(1)  # Wait for the watcher to process

        # Verify file was indexed
        results, _, _ = indexer.search("Initial content")
        assert len(results) == 1
        assert results[0].metadata["filename"] == test_file.name

        # Modify the file
        test_file.write_text("Updated content")
        time.sleep(1)  # Wait for the watcher to process

        # Verify update was indexed
        results, _, _ = indexer.search("Updated content")
        assert len(results) == 1
        assert results[0].metadata["filename"] == test_file.name


def test_file_watcher_pattern_matching(tmp_path, indexer):
    """Test that pattern matching works correctly."""
    with FileWatcher(indexer, [str(tmp_path)], pattern="*.txt", update_delay=0):
        # Create files with different extensions
        txt_file = tmp_path / "test.txt"
        py_file = tmp_path / "test.py"

        txt_file.write_text("Text file content")
        py_file.write_text("Python file content")

        time.sleep(1)  # Wait for the watcher to process

        # Verify only txt file was indexed
        results, _, _ = indexer.search("file content")
        assert len(results) == 1
        assert results[0].metadata["filename"] == txt_file.name


def test_file_watcher_ignore_patterns(tmp_path, indexer):
    """Test that ignore patterns work correctly."""
    with FileWatcher(indexer, [str(tmp_path)], ignore_patterns=["*.ignore"], update_delay=0):
        # Create an ignored file and a normal file
        ignored_file = tmp_path / "test.ignore"
        normal_file = tmp_path / "test.txt"

        ignored_file.write_text("Should be ignored")
        normal_file.write_text("Should be indexed")

        time.sleep(1)  # Wait for the watcher to process

        # Verify only normal file was indexed
        results, _, _ = indexer.search("Should be")
        assert len(results) == 1
        assert results[0].metadata["filename"] == normal_file.name


def test_file_watcher_move(tmp_path, indexer):
    """Test handling of file moves."""
    src_file = tmp_path / "source.txt"
    dst_file = tmp_path / "destination.txt"

    def wait_for_index(
        content: str, filename: str | None = None, retries: int = 15, delay: float = 0.3
    ) -> bool:
        """Wait for content to appear in index with retries."""
        logger.info(f"Waiting for content to be indexed: {content}")
        for attempt in range(retries):
            results, _, _ = indexer.search(content)
            if len(results) == 1:
                if filename is None or results[0].metadata["filename"] == filename:
                    logger.info(f"Found content after {attempt + 1} attempts")
                    return True
            logger.debug(f"Attempt {attempt + 1}: content not found, waiting {delay}s")
            time.sleep(delay)
        logger.warning(f"Content not found after {retries} attempts: {content}")
        return False

    with FileWatcher(indexer, [str(tmp_path)], update_delay=0):
        # Create source file and wait for it to be indexed
        src_file.write_text("Test content")
        assert wait_for_index("Test content", src_file.name), "Source file not indexed"

        # Move the file
        src_file.rename(dst_file)

        # Wait for the moved file to be indexed at new location
        assert wait_for_index("Test content", dst_file.name), "Moved file not indexed"

        # Final verification
        results, _, _ = indexer.search("Test content")
        assert len(results) == 1, "Expected exactly one result"
        assert results[0].metadata["filename"] == dst_file.name, "Wrong filename in metadata"


def test_file_watcher_delete(tmp_path, indexer):
    """Test that deleting a file removes it from the index."""
    test_file = tmp_path / "deleteme.txt"

    with FileWatcher(indexer, [str(tmp_path)], update_delay=0):
        # Create and verify file is indexed
        test_file.write_text("Unique deletable content")
        time.sleep(1)

        results, _, _ = indexer.search("Unique deletable content")
        assert len(results) == 1, "File should be indexed"
        assert results[0].metadata["filename"] == test_file.name

        # Delete the file
        test_file.unlink()
        time.sleep(1)

        # Clear cache so we get fresh results
        indexer.cache.clear()

        # Verify file was removed from index
        results, _, _ = indexer.search("Unique deletable content")
        assert len(results) == 0, "Deleted file should be removed from index"


def test_file_watcher_delete_one_of_many(tmp_path, indexer):
    """Test that deleting one file doesn't affect other indexed files."""
    file_a = tmp_path / "keep.txt"
    file_b = tmp_path / "remove.txt"

    with FileWatcher(indexer, [str(tmp_path)], update_delay=0):
        # Create two files with very different content
        file_a.write_text("Alpha bravo charlie delta")
        file_b.write_text("Xray yankee zulu whiskey")
        time.sleep(1)

        # Verify both are indexed
        results_a, _, _ = indexer.search("Alpha bravo charlie delta")
        assert len(results_a) >= 1
        results_b, _, _ = indexer.search("Xray yankee zulu whiskey")
        assert len(results_b) >= 1

        # Delete only file_b
        file_b.unlink()
        time.sleep(1)
        indexer.cache.clear()

        # file_a should still be in the index
        results_a, _, _ = indexer.search("Alpha bravo charlie delta")
        assert len(results_a) == 1, "Kept file should still be indexed"
        assert results_a[0].metadata["filename"] == file_a.name

        # file_b source should not appear in any results
        all_docs = indexer.list_documents(group_by_source=True)
        sources = [doc.metadata.get("source", "") for doc in all_docs]
        assert not any(file_b.name in s for s in sources), "Deleted file should not appear in index"


def test_file_watcher_batch_updates(tmp_path, indexer):
    """Test handling of multiple rapid updates."""
    test_file = tmp_path / "test.txt"

    def verify_content(content: str, timeout: float = 5.0) -> bool:
        """Verify content appears in index within timeout."""
        start_time = time.time()
        while time.time() - start_time < timeout:
            results, _, _ = indexer.search(content, n_results=1)
            if results and content in results[0].content:
                return True
            time.sleep(0.5)
        logger.debug(f"Content not found within timeout: {content}")
        return False

    with FileWatcher(indexer, [str(tmp_path)], update_delay=0.5):
        # Wait for watcher to initialize
        time.sleep(1.0)

        # Test a few updates with longer delays
        for i in range(3):
            content = f"Content version {i}"
            test_file.write_text(content)
            time.sleep(1.0)  # Wait between updates
            if not verify_content(content):
                logger.error(f"Failed to verify content: {content}")
                raise AssertionError(f"Content not found: {content}")

        # Verify final state
        results, _, _ = indexer.search("Content version")
        assert len(results) == 1, "Expected exactly one result"
        assert "version 2" in results[0].content


def _indexed_sources(indexer) -> set[str]:
    metadatas = indexer.collection.get(include=["metadatas"])["metadatas"] or []
    return {str(meta["source"]) for meta in metadatas if meta and "source" in meta}


def test_file_watcher_start_keeps_other_directories(tmp_path, indexer):
    """Starting a watcher must not wipe documents indexed for other directories."""
    other = tmp_path / "other"
    other.mkdir()
    other_file = other / "kept.txt"
    other_file.write_text("Content indexed outside the watched directory")
    indexer.index_directory(other, "**/*.*")

    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "watched.txt").write_text("Content inside the watched directory")

    with FileWatcher(indexer, [str(watched)], update_delay=0):
        sources = _indexed_sources(indexer)

    assert str(other_file.resolve()) in sources
    assert str((watched / "watched.txt").resolve()) in sources


def test_file_watcher_start_prunes_files_deleted_while_stopped(tmp_path, indexer):
    """Files removed while no watcher ran are dropped when it starts again."""
    watched = tmp_path / "watched"
    watched.mkdir()
    kept = watched / "kept.txt"
    gone = watched / "gone.txt"
    kept.write_text("This file stays")
    gone.write_text("This file is deleted while the watcher is down")
    indexer.index_directory(watched, "**/*.*")
    gone.unlink()

    with FileWatcher(indexer, [str(watched)], update_delay=0):
        sources = _indexed_sources(indexer)

    assert str(kept.resolve()) in sources
    assert str(gone.resolve()) not in sources


def test_file_watcher_start_prunes_files_ignored_while_stopped(tmp_path, indexer):
    """A file gitignored while no watcher ran is dropped when it starts again."""
    watched = tmp_path / "watched"
    watched.mkdir()
    subprocess.run(["git", "init", "-q", str(watched)], check=True)
    secret = watched / "secret.md"
    kept = watched / "kept.md"
    secret.write_text("sensitive content")
    kept.write_text("ordinary content")
    indexer.index_directory(watched, "**/*.*")
    (watched / ".gitignore").write_text("secret.md\n")

    with FileWatcher(indexer, [str(watched)], update_delay=0):
        sources = _indexed_sources(indexer)

    assert str(kept.resolve()) in sources
    assert str(secret.resolve()) not in sources


@pytest.mark.parametrize("exclusion", ["gitignore", "pattern"])
def test_file_watcher_start_checks_eligibility_once_per_source(
    tmp_path, indexer, monkeypatch, exclusion
):
    """Restart checks each multi-chunk file once, including newly excluded files."""
    watched = tmp_path / "watched"
    watched.mkdir()
    subprocess.run(["git", "init", "-q", str(watched)], check=True)
    kept = watched / "kept.md"
    excluded = watched / "excluded.txt"
    for path in (kept, excluded):
        path.write_text(" ".join(f"{path.stem} chunk content {i}" for i in range(100)))
    indexer.index_directory(watched, "**/*.*")
    for path in (kept, excluded):
        assert len(indexer.collection.get(where={"source": str(path.resolve())})["ids"]) > 1

    options = {}
    if exclusion == "gitignore":
        (watched / ".gitignore").write_text("excluded.txt\n")
    else:
        options["pattern"] = "*.md"
    watcher = FileWatcher(indexer, [str(watched)], update_delay=0, **options)
    checks = []
    should_process = watcher.event_handler._should_process

    def record_check(path):
        checks.append(path)
        return should_process(path)

    monkeypatch.setattr(watcher.event_handler, "_should_process", record_check)
    with watcher:
        sources = _indexed_sources(indexer)

    assert str(kept.resolve()) in sources
    assert str(excluded.resolve()) not in sources
    assert sorted(checks) == sorted([str(kept.resolve()), str(excluded.resolve())])


@pytest.mark.parametrize("exclusion", ["gitignore", "pattern"])
def test_file_watcher_start_prunes_files_replaced_by_unselected_links(tmp_path, indexer, exclusion):
    """An eligible alias must not keep old chunks after linking to an excluded target."""
    watched = tmp_path / "watched"
    watched.mkdir()
    subprocess.run(["git", "init", "-q", str(watched)], check=True)
    alias = watched / "alias.md"
    kept = watched / "kept.md"
    alias.write_text("old alias content")
    kept.write_text("keep this ordinary content")
    indexer.index_directory(watched, "*.md")
    indexed_alias = str(alias.resolve())
    assert indexed_alias in _indexed_sources(indexer)

    target = watched / ("payload.md" if exclusion == "gitignore" else "payload.txt")
    target.write_text("unselected target content")
    if exclusion == "gitignore":
        (watched / ".gitignore").write_text("payload.md\n")
    alias.unlink()
    alias.symlink_to(target)

    with FileWatcher(indexer, [str(watched)], pattern="*.md", update_delay=0):
        sources = _indexed_sources(indexer)

    assert sources == {str(kept.resolve())}


def test_file_watcher_start_prunes_deleted_symlink_targets(tmp_path, indexer):
    """An index built before out-of-tree links were refused can hold their targets."""
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "target.txt"
    target.write_text("Reached through a symlink in the watched directory")
    watched = tmp_path / "watched"
    watched.mkdir()
    (watched / "link.txt").symlink_to(target)
    # A symlink loop must not stop the watcher from starting.
    (watched / "loop.txt").symlink_to(watched / "loop.txt")
    indexer.index_file(target)
    indexed_target = str(target.resolve())
    assert indexed_target in _indexed_sources(indexer)
    target.unlink()

    with FileWatcher(indexer, [str(watched)], update_delay=0):
        sources = _indexed_sources(indexer)

    assert indexed_target not in sources


def _watched_tree_with_links(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A watched dir holding one link to a file outside it and one to a file inside."""
    secret = tmp_path / "secret.txt"
    secret.write_text("outside the watched tree")
    watched = tmp_path / "watched"
    (watched / "docs").mkdir(parents=True)
    (watched / "docs" / "note.txt").write_text("inside the watched tree")
    (watched / "escape.txt").symlink_to(secret)
    (watched / "alias.txt").symlink_to(watched / "docs" / "note.txt")
    return watched, watched / "escape.txt", watched / "alias.txt"


def test_watcher_events_do_not_follow_links_out_of_the_tree(tmp_path):
    watched, escape, alias = _watched_tree_with_links(tmp_path)
    handler = IndexEventHandler(_RecordingIndexer(tmp_path / "index"), roots=[watched])
    try:
        handler.on_created(FileCreatedEvent(str(escape)))
        handler.on_modified(FileModifiedEvent(str(escape)))
        assert not handler._timers

        handler.on_created(FileCreatedEvent(str(alias)))
        assert list(handler._timers) == [alias.resolve()]
    finally:
        handler.cancel_pending_updates()


def test_watcher_move_does_not_follow_links_out_of_the_tree(tmp_path):
    watched, escape, alias = _watched_tree_with_links(tmp_path)
    indexer = _RecordingIndexer(tmp_path / "index")
    handler = IndexEventHandler(indexer, roots=[watched])

    handler.on_moved(FileMovedEvent(str(watched / "old.txt"), str(escape)))
    assert indexer.indexed == []

    handler.on_moved(FileMovedEvent(str(watched / "old.txt"), str(alias)))
    assert indexer.indexed == [alias.resolve()]


def test_watcher_rechecks_links_when_a_queued_update_runs(tmp_path):
    """A queued file can be replaced by a link before its debounce timer fires."""
    watched, _, _ = _watched_tree_with_links(tmp_path)
    queued = watched / "queued.txt"
    queued.symlink_to(tmp_path / "secret.txt")
    indexer = _RecordingIndexer(tmp_path / "index")

    IndexEventHandler(indexer, roots=[watched])._process_update(queued)

    assert indexer.indexed == []


def test_file_watcher_does_not_index_links_out_of_the_tree(tmp_path, indexer):
    """Covers both the initial scan and a link created while watching."""
    watched, _, _ = _watched_tree_with_links(tmp_path)
    secret = str((tmp_path / "secret.txt").resolve())
    later = watched / "later.txt"

    with FileWatcher(indexer, [str(watched)], update_delay=0):
        assert secret not in _indexed_sources(indexer)
        (watched / "escape2.txt").symlink_to(secret)
        later.write_text("written after the link, so its event comes second")
        deadline = time.time() + 15
        while str(later.resolve()) not in _indexed_sources(indexer):
            assert time.time() < deadline, "watcher never indexed the sentinel file"
            time.sleep(0.1)
        sources = _indexed_sources(indexer)

    assert str((watched / "docs" / "note.txt").resolve()) in sources
    assert secret not in sources


class _FailingReindexIndexer:
    """Indexer that records deletes and fails the subsequent reindex."""

    def __init__(self, persist_directory):
        self.cache = _RecordingCache()
        self.persist_directory = persist_directory
        self.deleted: list[dict] = []

    def delete_documents(self, where: dict) -> None:
        self.deleted.append(where)

    def index_file(self, _path, allowed_roots=None) -> int:
        raise RuntimeError("embedding backend unavailable")

    def search(self, *args, **kwargs):
        return [], [], None

    def verify_document(self, path, content=None) -> bool:
        return False


def test_watcher_update_keeps_old_chunks_when_reindex_fails(tmp_path):
    """FileWatcher must not delete a source before a reindex that can fail.

    Indexer.index_file already add-then-sweeps so a failed embed keeps the
    previous chunks. The watcher used to delete first, then swallow the
    exception, leaving a file that still exists on disk unsearchable.
    """
    path = tmp_path / "note.md"
    path.write_text("hello")
    indexer = _FailingReindexIndexer(tmp_path / "index")

    IndexEventHandler(indexer)._update_file(path)

    assert indexer.deleted == []


def test_watcher_retries_keep_old_chunks_when_reindex_fails(tmp_path):
    path = tmp_path / "note.md"
    path.write_text("hello")
    indexer = _FailingReindexIndexer(tmp_path / "index")

    with pytest.raises(RuntimeError, match="embedding backend unavailable"):
        IndexEventHandler(indexer)._update_index_with_retries(path, "hello", max_attempts=1)

    assert indexer.deleted == []


def test_watcher_empty_file_drops_old_chunks(tmp_path, indexer):
    """Emptying a file through the watcher must not leave its old chunks searchable.

    Removing the watcher's pre-delete is safe because ``Indexer.index_file``
    sweeps even when the file yields zero new documents (a tombstone).
    """
    path = (tmp_path / "note.md").resolve()
    path.write_text("stale zebra content")
    IndexEventHandler(indexer)._update_file(path)
    assert indexer.collection.get(where={"source": str(path)})["documents"]

    path.write_text("")
    IndexEventHandler(indexer)._update_file(path)

    assert indexer.collection.get(where={"source": str(path)})["documents"] == []


def test_watcher_empty_file_invalidates_cached_search(tmp_path, indexer):
    """Emptying a file must invalidate cached search results, not just rows.

    Each update verifies itself with a search, which populates the result
    cache. A tombstone reindex (zero documents) still changes what is
    searchable, so the cache must be cleared before the early return.
    """
    path = (tmp_path / "note.md").resolve()
    path.write_text("stale zebra content")
    handler = IndexEventHandler(indexer)
    handler._update_file(path)
    assert indexer.search("stale zebra content", n_results=1)[0]

    path.write_text("")
    handler._update_file(path)

    assert indexer.search("stale zebra content", n_results=1)[0] == []


def test_watcher_move_of_empty_file_invalidates_cached_search(tmp_path, indexer):
    """Moving an empty file over an indexed one must clear cached results.

    The tombstone reindex returns zero documents and breaks out of the
    verification loop; the cache clear has to happen before that break.
    """
    dest = (tmp_path / "note.md").resolve()
    dest.write_text("stale zebra content")
    handler = IndexEventHandler(indexer)
    handler._update_file(dest)
    assert indexer.search("stale zebra content", n_results=1)[0]

    src = tmp_path / "note.md.tmp"
    src.write_text("")
    src.replace(dest)
    handler._process_move(FileMovedEvent(str(src), str(dest)))

    assert indexer.search("stale zebra content", n_results=1)[0] == []


def test_watcher_move_keeps_dest_chunks_when_reindex_fails(tmp_path):
    """Atomic-save on_moved must not drop the destination before reindex."""
    src = tmp_path / "note.md.tmp"
    dest = tmp_path / "note.md"
    src.write_text("hello")
    dest.write_text("old")
    indexer = _FailingReindexIndexer(tmp_path / "index")
    event = FileMovedEvent(str(src), str(dest))

    IndexEventHandler(indexer)._process_move(event)

    dest_where = {"source": str(dest.resolve())}
    assert dest_where not in indexer.deleted


class _FlakyReindexIndexer(_FailingReindexIndexer):
    """Fails ``index_file`` a fixed number of times, then records success."""

    def __init__(self, persist_directory, failures: int):
        super().__init__(persist_directory)
        self.failures = failures
        self.index_calls: list = []

    def index_file(self, path, allowed_roots=None) -> int:
        self.index_calls.append(path)
        if len(self.index_calls) <= self.failures:
            raise RuntimeError("embedding backend unavailable")
        return 1

    def search(self, *args, **kwargs):
        if not self.index_calls:
            return [], [], None
        doc = SimpleNamespace(metadata={"source": str(self.index_calls[-1])})
        return [doc], [], None


def test_watcher_move_retries_a_failed_reindex_without_dropping_chunks(tmp_path, monkeypatch):
    """A transient index failure on a move is retried, not treated as final.

    The move path must not delete the destination before reindexing: it retries
    the index call (``max_attempts``), so one failed embed neither loses the
    previous chunks nor skips the new content.
    """
    _skip_watcher_sleeps(monkeypatch)
    src = tmp_path / "note.md.tmp"
    dest = tmp_path / "note.md"
    src.write_text("hello")
    dest.write_text("old")
    indexer = _FlakyReindexIndexer(tmp_path / "index", failures=2)
    event = FileMovedEvent(str(src), str(dest))

    IndexEventHandler(indexer)._process_move(event)

    assert {"source": str(dest.resolve())} not in indexer.deleted
    assert len(indexer.index_calls) == 3


def test_watcher_move_drops_dest_chunks_when_content_unreadable(tmp_path, monkeypatch):
    """An unreadable replacement drops the old dest chunks after all read attempts.

    This is the only remaining delete on a move, and it is deliberate: the
    destination was replaced on disk, so its previous chunks describe content
    that no longer exists there. It runs only after the read retries are
    exhausted; the pre-fix code deleted before even trying to read.
    """
    _skip_watcher_sleeps(monkeypatch)
    src = tmp_path / "note.md.tmp"
    dest = tmp_path / "note.md"
    src.write_text("hello")
    dest.write_bytes(b"\xff\xfe\x00binary")
    indexer = _FailingReindexIndexer(tmp_path / "index")
    event = FileMovedEvent(str(src), str(dest))

    IndexEventHandler(indexer)._process_move(event)

    assert {"source": str(dest.resolve())} in indexer.deleted


def test_watcher_move_keeps_dest_chunks_on_transient_read_error(tmp_path, monkeypatch):
    """A transient read error (e.g. PermissionError) on a file that still exists
    on disk must keep the destination's old chunks instead of dropping them."""
    _skip_watcher_sleeps(monkeypatch)
    src = tmp_path / "note.md.tmp"
    dest = tmp_path / "note.md"
    src.write_text("hello")
    dest.write_text("old")
    resolved_dest = dest.resolve()

    orig_read_text = Path.read_text

    def _failing_read_text(self, *args, **kwargs):
        if self == resolved_dest:
            raise PermissionError("file temporarily locked")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _failing_read_text)
    indexer = _FailingReindexIndexer(tmp_path / "index")
    event = FileMovedEvent(str(src), str(dest))

    IndexEventHandler(indexer)._process_move(event)

    assert {"source": str(resolved_dest)} not in indexer.deleted


def test_watcher_move_drops_dest_chunks_without_retry_on_unicode_decode_error(
    tmp_path, monkeypatch
):
    """Replacing a destination with non-UTF-8 bytes drops old chunks immediately
    without retrying the read loop."""
    sleep_calls: list[float] = []
    _skip_watcher_sleeps(monkeypatch, sleep_calls)
    src = tmp_path / "note.md.tmp"
    dest = tmp_path / "note.md"
    src.write_text("hello")
    dest.write_bytes(b"\xff\xfe\x00binary")
    indexer = _FailingReindexIndexer(tmp_path / "index")
    event = FileMovedEvent(str(src), str(dest))

    IndexEventHandler(indexer)._process_move(event)

    assert {"source": str(dest.resolve())} in indexer.deleted
    assert sleep_calls == []


def _replace_indexed_note_with_escaping_link(tmp_path, indexer):
    """An indexed file that is later replaced by a link to a file outside the tree."""
    watched, _, _ = _watched_tree_with_links(tmp_path)
    note = watched / "docs" / "note.txt"
    indexer.index_file(note)
    indexed = str(note.resolve())
    assert indexed in _indexed_sources(indexer)
    note.unlink()
    note.symlink_to(tmp_path / "secret.txt")
    return watched, note, indexed


def test_watcher_drops_chunks_of_a_file_replaced_by_an_escaping_link(tmp_path, indexer):
    watched, note, indexed = _replace_indexed_note_with_escaping_link(tmp_path, indexer)
    handler = IndexEventHandler(indexer, roots=[watched])
    try:
        handler.on_modified(FileModifiedEvent(str(note)))
        assert not handler._timers
    finally:
        handler.cancel_pending_updates()

    assert indexed not in _indexed_sources(indexer)


def test_watcher_drops_chunks_when_a_queued_update_finds_an_escaping_link(tmp_path, indexer):
    watched, note, indexed = _replace_indexed_note_with_escaping_link(tmp_path, indexer)
    handler = IndexEventHandler(indexer, roots=[watched])

    # The timer was queued while the file was regular, so it carries the plain path.
    handler._process_update(watched / "docs" / "note.txt")

    assert indexed not in _indexed_sources(indexer)


def test_watcher_drops_chunks_when_a_move_lands_an_escaping_link(tmp_path, indexer):
    watched, note, indexed = _replace_indexed_note_with_escaping_link(tmp_path, indexer)
    handler = IndexEventHandler(indexer, roots=[watched])

    handler.on_moved(FileMovedEvent(str(watched / "elsewhere.txt"), str(note)))

    assert indexed not in _indexed_sources(indexer)


def test_file_watcher_start_prunes_files_replaced_by_escaping_links(tmp_path, indexer):
    """After a restart, a source that is now a link out of the tree must not linger."""
    watched, _, indexed = _replace_indexed_note_with_escaping_link(tmp_path, indexer)
    secret = str((tmp_path / "secret.txt").resolve())

    with FileWatcher(indexer, [str(watched)], update_delay=0):
        sources = _indexed_sources(indexer)

    assert indexed not in sources
    assert secret not in sources


def test_watcher_does_not_process_gitignored_file_in_git_repo(tmp_path):
    """Gitignored files in a git repo must be skipped by IndexEventHandler."""
    import subprocess
    from gptme_rag.indexing.watcher import IndexEventHandler

    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / ".gitignore").write_text("secret.md\nbuild/\n")
    secret = root / "secret.md"
    secret.write_text("secret-token\n")
    build_file = root / "build" / "out.md"
    build_file.parent.mkdir()
    build_file.write_text("generated\n")
    ok = root / "ok.md"
    ok.write_text("ok\n")

    handler = IndexEventHandler(indexer=object(), pattern="**/*.*")
    assert handler._should_process(str(secret)) is False
    assert handler._should_process(str(build_file)) is False
    assert handler._should_process(str(ok)) is True
    assert handler._should_skip_file(secret, set()) is True
    assert handler._should_skip_file(ok, set()) is False


def test_watcher_processes_tracked_file_even_if_matching_gitignore(tmp_path):
    """Tracked files are included by git ls-files --cached, so watcher should process them."""
    import subprocess
    from gptme_rag.indexing.watcher import IndexEventHandler

    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    tracked = root / "tracked.md"
    tracked.write_text("tracked content\n")
    subprocess.run(["git", "add", "tracked.md"], cwd=root, check=True)
    (root / ".gitignore").write_text("tracked.md\n")

    handler = IndexEventHandler(indexer=object(), pattern="**/*.*")
    assert handler._should_process(str(tracked)) is True


def test_watcher_does_not_process_gitignored_file_in_non_git_dir(tmp_path, monkeypatch):
    """Non-git directories fall back to .gitignore rules just like index_directory."""
    from gptme_rag.indexing.watcher import IndexEventHandler

    # Keep git from discovering an enclosing repo, so the fallback is exercised.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    root = tmp_path / "plain"
    root.mkdir()
    (root / ".gitignore").write_text("secret.md\nignored_dir/\n")
    secret = root / "secret.md"
    secret.write_text("secret\n")
    nested = root / "ignored_dir" / "note.md"
    nested.parent.mkdir()
    nested.write_text("nested\n")
    ok = root / "ok.md"
    ok.write_text("ok\n")

    handler = IndexEventHandler(indexer=object(), pattern="**/*.*")
    assert handler._should_process(str(secret)) is False
    assert handler._should_process(str(nested)) is False
    assert handler._should_process(str(ok)) is True


@pytest.mark.parametrize("roots", ["link", None], ids=["root-via-link", "no-roots"])
def test_watcher_gitignore_honored_for_symlinked_root_outside_git(tmp_path, monkeypatch, roots):
    """A non-git root reached through a symlink still applies its .gitignore (#3583).

    Watchdog reports events under the scheduled (link) path, while the
    fallback loads rules from the resolved root; the candidate must be
    resolved the same way or every file reads as "not ignored".
    """
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    real = tmp_path / "real"
    real.mkdir()
    (real / ".gitignore").write_text("secret.md\nignored_dir/\n")
    (real / "secret.md").write_text("secret\n")
    (real / "ignored_dir").mkdir()
    (real / "ignored_dir" / "note.md").write_text("nested\n")
    (real / "ok.md").write_text("ok\n")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    handler = IndexEventHandler(
        indexer=object(), pattern="**/*.*", roots=None if roots is None else [link]
    )
    assert handler._should_process(str(link / "secret.md")) is False
    assert handler._should_process(str(link / "ignored_dir" / "note.md")) is False
    assert handler._should_process(str(link / "ok.md")) is True


def _git_repo_ignoring(tmp_path, ignored_name):
    import subprocess

    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text(f"{ignored_name}\n")
    return root


def test_watcher_move_removes_source_chunks_when_source_became_gitignored(tmp_path):
    """Renaming a file that was indexed before it was gitignored still drops its chunks.

    Reproduces the review finding on #3462: ``notes.md`` indexed, then added to
    ``.gitignore``, then renamed to ``public.md``. The source cleanup must not
    consult gitignore, or the old source's chunks outlive the rename. The
    destination indexes successfully here: a failed one keeps the source (#3464).
    """
    root = _git_repo_ignoring(tmp_path, "notes.md")
    src = root / "notes.md"
    dest = root / "public.md"
    src.write_text("hello")
    dest.write_text("hello")
    indexer = _FlakyReindexIndexer(tmp_path / "index", failures=0)
    event = FileMovedEvent(str(src), str(dest))

    IndexEventHandler(indexer, pattern="**/*.md")._process_move(event)

    assert {"source": str(src.resolve())} in indexer.deleted


def test_watcher_delete_queues_cleanup_when_file_became_gitignored(tmp_path):
    """Deleting a file indexed before it was gitignored still queues chunk removal."""
    root = _git_repo_ignoring(tmp_path, "notes.md")
    gone = root / "notes.md"
    handler = IndexEventHandler(indexer=object(), pattern="**/*.md")
    queued = []
    handler._queue_deletion = queued.append  # type: ignore[method-assign]

    handler.on_deleted(FileDeletedEvent(str(gone)))

    assert queued == [gone]


def test_watcher_modify_queues_cleanup_when_file_became_gitignored(tmp_path):
    """Editing a file indexed before it was gitignored drops its stale chunks.

    Review finding on #3462: ``notes.md`` indexed, added to ``.gitignore``, then
    edited. ``on_modified`` used to drop the event, leaving outdated content
    searchable (``_prune_missing_sources`` ignores files that still exist).
    """
    root = _git_repo_ignoring(tmp_path, "notes.md")
    note = root / "notes.md"
    note.write_text("edited")
    handler = IndexEventHandler(indexer=object(), pattern="**/*.md")
    deletions, updates = [], []
    handler._queue_deletion = deletions.append  # type: ignore[method-assign]
    handler._queue_update = updates.append  # type: ignore[method-assign]

    handler.on_modified(FileModifiedEvent(str(note)))

    assert deletions == [note]
    assert updates == []


def test_watcher_modify_still_queues_update_for_unignored_file(tmp_path):
    root = _git_repo_ignoring(tmp_path, "notes.md")
    ok = root / "ok.md"
    ok.write_text("edited")
    handler = IndexEventHandler(indexer=object(), pattern="**/*.md")
    deletions, updates = [], []
    handler._queue_deletion = deletions.append  # type: ignore[method-assign]
    handler._queue_update = updates.append  # type: ignore[method-assign]

    handler.on_modified(FileModifiedEvent(str(ok)))

    assert updates == [ok]
    assert deletions == []


def test_watcher_move_drops_dest_chunks_when_dest_became_gitignored(tmp_path):
    """An atomic save (``notes.md.tmp`` -> ``notes.md``) over a now-ignored file
    must remove the destination's old chunks instead of silently skipping it."""
    root = _git_repo_ignoring(tmp_path, "notes.md")
    src = root / "notes.md.tmp"
    dest = root / "notes.md"
    src.write_text("new")
    dest.write_text("new")
    indexer = _FailingReindexIndexer(tmp_path / "index")

    IndexEventHandler(indexer, pattern="**/*.md")._process_move(FileMovedEvent(str(src), str(dest)))

    assert {"source": str(dest.resolve())} in indexer.deleted


def test_git_check_ignore_timeout_falls_back_to_gitignore_parsing(tmp_path, monkeypatch):
    """A hung ``git check-ignore`` must not stall the watcher; .gitignore parsing takes over."""
    import subprocess

    from gptme_rag.indexing import watcher as watcher_mod

    root = tmp_path / "plain"
    root.mkdir()
    (root / ".gitignore").write_text("secret.md\n")
    secret = root / "secret.md"
    secret.write_text("x")
    seen = {}

    def _hang(*args, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        raise subprocess.TimeoutExpired(cmd="git", timeout=kwargs["timeout"])

    monkeypatch.setattr(watcher_mod.subprocess, "run", _hang)

    handler = IndexEventHandler(indexer=object(), pattern="**/*.md")
    assert handler._is_gitignored(secret) is True
    assert seen["timeout"] is not None


def test_watcher_gitignore_uses_watched_root_repo_not_nested_repo(tmp_path):
    """An ignored directory holding a nested clone stays ignored.

    Review finding on #3462: ``git -C <file's parent> check-ignore`` finds the
    nested repo first, so the outer ``external/`` rule was never consulted.
    """
    import subprocess

    root = _git_repo_ignoring(tmp_path, "external/")
    nested = root / "external" / "lib"
    nested.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    readme = nested / "README.md"
    readme.write_text("vendored")
    ok = root / "ok.md"
    ok.write_text("ok")

    handler = IndexEventHandler(indexer=object(), pattern="**/*.md", roots=[root])

    assert handler._should_process(str(readme)) is False
    assert handler._should_skip_file(readme, set()) is True
    assert handler._should_process(str(ok)) is True


def test_watcher_ignored_symlink_replace_keeps_target_chunks(tmp_path):
    """Replacing a gitignored link must not delete its tracked target's chunks.

    Review finding on #3462: ``ln -sf`` over ignored ``latest.md`` (-> ``docs/note.md``)
    used to delete the chunks of ``docs/note.md``.
    """
    root = _git_repo_ignoring(tmp_path, "latest.md")
    note = root / "docs" / "note.md"
    note.parent.mkdir()
    note.write_text("note")
    tmp_link = root / "latest.md.tmp"
    tmp_link.symlink_to(note)
    link = root / "latest.md"
    link.symlink_to(note)
    indexer = _FailingReindexIndexer(tmp_path / "index")
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])

    handler._process_move(FileMovedEvent(str(tmp_link), str(link)))

    assert {"source": str(note.resolve())} not in indexer.deleted
    # The link's own path may hold chunks from when it was a regular file.
    assert {"source": str(link.parent.resolve() / "latest.md")} in indexer.deleted


def test_watcher_modify_of_ignored_symlink_keeps_target_chunks(tmp_path):
    root = _git_repo_ignoring(tmp_path, "latest.md")
    note = root / "note.md"
    note.write_text("note")
    link = root / "latest.md"
    link.symlink_to(note)
    handler = IndexEventHandler(indexer=object(), pattern="**/*.md", roots=[root])
    deletions, updates = [], []
    handler._queue_deletion = deletions.append  # type: ignore[method-assign]
    handler._queue_update = updates.append  # type: ignore[method-assign]

    handler.on_modified(FileModifiedEvent(str(link)))

    assert deletions == []
    assert updates == []


@pytest.mark.parametrize("event_type", [FileCreatedEvent, FileModifiedEvent])
@pytest.mark.parametrize("tracked", [False, True])
def test_queued_update_rechecks_gitignore_before_reading(
    tmp_path, monkeypatch, event_type, tracked
):
    """A .gitignore edit during debounce takes effect without another note event."""
    import subprocess
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "")
    note = root / "notes.md"
    note.write_text("newly private content")
    if tracked:
        subprocess.run(["git", "add", "notes.md"], cwd=root, check=True)
    indexer = _RecordingIndexer(tmp_path / "index")
    deleted = []
    indexer.delete_documents = deleted.append
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    if event_type is FileCreatedEvent:
        handler.on_created(event_type(str(note)))
    else:
        handler.on_modified(event_type(str(note)))
    pending = handler._timers[note]
    (root / ".gitignore").write_text("notes.md\n")
    handler.on_modified(FileModifiedEvent(str(root / ".gitignore")))
    reads = []
    read_content = handler._read_content

    def record_read(path, *args, **kwargs):
        if path == note:
            reads.append(path)
        return read_content(path, *args, **kwargs)

    monkeypatch.setattr(handler, "_read_content", record_read)
    pending.function()

    assert note not in handler._timers
    assert indexer.indexed == ([note] if tracked else [])
    assert reads == ([note] if tracked else [])
    assert deleted == ([] if tracked else [{"source": str(note)}])


@pytest.mark.parametrize("outside_root", [False, True])
def test_queued_update_ignored_link_preserves_target(tmp_path, monkeypatch, outside_root):
    """Callback cleanup removes only the former source if it became an ignored link."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "")
    note = root / "notes.md"
    note.write_text("old regular content")
    target = (tmp_path if outside_root else root) / "target.md"
    target.write_text("keep target")
    indexer = _RecordingIndexer(tmp_path / "index")
    deleted = []
    indexer.delete_documents = deleted.append
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    handler.on_modified(FileModifiedEvent(str(note)))
    pending = handler._timers[note]
    (root / ".gitignore").write_text("notes.md\n")
    note.unlink()
    note.symlink_to(target)
    pending.function()

    assert indexer.indexed == []
    assert deleted == [{"source": str(note)}]


@pytest.mark.parametrize("event_type", [FileCreatedEvent, FileModifiedEvent])
def test_alias_to_unselected_target_is_not_queued(tmp_path, monkeypatch, event_type):
    """Chunks are stored under the target, so an alias must not select it alone."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "")
    target = root / "payload.txt"
    target.write_text("private payload")
    alias = root / "alias.md"
    alias.symlink_to(target)
    indexer = _RecordingIndexer(tmp_path / "index")
    deleted = []
    indexer.delete_documents = deleted.append
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    if event_type is FileCreatedEvent:
        handler.on_created(event_type(str(alias)))
    else:
        handler.on_modified(event_type(str(alias)))

    assert handler._timers == {}
    assert indexer.indexed == []
    assert {"source": str(target)} not in deleted


def test_ignored_atomic_save_supersedes_destination_update(tmp_path, monkeypatch):
    """An already-fired debounce callback cannot reindex an ignored replacement."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "")
    note = root / "notes.md"
    note.write_text("old")
    indexer = _RecordingIndexer(tmp_path / "index")
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    handler.on_modified(FileModifiedEvent(str(note)))
    pending = handler._timers[note]
    (root / ".gitignore").write_text("notes.md\n")
    replacement = root / "notes.md.tmp"
    replacement.write_text("ignored replacement")
    replacement.replace(note)

    handler.on_moved(FileMovedEvent(str(replacement), str(note)))
    # Model a callback that already started and was waiting for the move lock.
    pending.function()

    assert note not in handler._timers
    assert indexer.indexed == []


@pytest.mark.parametrize("outside_root", [False, True])
def test_ignored_symlink_modification_drops_former_regular_source(tmp_path, outside_root):
    """Clean the link's former source, never its unchanged target's chunks."""
    root = _git_repo_ignoring(tmp_path, "")
    link = root / "latest.md"
    link.write_text("formerly indexed regular file")
    former_source = str(link.resolve())
    target = (tmp_path if outside_root else root) / "note.md"
    target.write_text("keep target")
    indexer = _FailingReindexIndexer(tmp_path / "index")
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    (root / ".gitignore").write_text("latest.md\n")
    link.unlink()
    link.symlink_to(target)

    handler.on_modified(FileModifiedEvent(str(link)))

    assert indexer.deleted == [{"source": former_source}]
    assert {"source": str(target.resolve())} not in indexer.deleted


@pytest.mark.parametrize("event_kind", ["modify", "move"])
@pytest.mark.parametrize("explicit_roots", [False, True])
def test_ignored_symlink_replacement_supersedes_former_source_timer(
    tmp_path, monkeypatch, event_kind, explicit_roots
):
    """A regular-file timer must not follow its replacement into an ignored target."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "")
    link = root / "latest.md"
    link.write_text("old regular content")
    target = root / "secret.md"
    target.write_text("ignored target content")
    indexer = _RecordingIndexer(tmp_path / "index")
    handler = IndexEventHandler(
        indexer, pattern="**/*.md", roots=[root] if explicit_roots else None
    )
    handler.on_modified(FileModifiedEvent(str(link)))
    pending = handler._timers[link]
    (root / ".gitignore").write_text("latest.md\nsecret.md\n")
    replacement = root / "latest.md.tmp"
    replacement.symlink_to(target)
    replacement.replace(link)

    if event_kind == "modify":
        handler.on_modified(FileModifiedEvent(str(link)))
    else:
        handler.on_moved(FileMovedEvent(str(replacement), str(link)))
    pending.function()

    assert link not in handler._timers
    assert indexer.indexed == []


@pytest.mark.parametrize("event_kind", ["modify", "move"])
def test_ignored_symlink_cleanup_without_explicit_roots(tmp_path, event_kind):
    root = _git_repo_ignoring(tmp_path, "latest.md\n")
    target = root / "note.md"
    target.write_text("target unchanged")
    link = root / "latest.md"
    link.symlink_to(target)
    indexer = _FailingReindexIndexer(tmp_path / "index")
    handler = IndexEventHandler(indexer, pattern="**/*.md")

    if event_kind == "modify":
        handler.on_modified(FileModifiedEvent(str(link)))
    else:
        handler.on_moved(FileMovedEvent(str(root / "latest.md.tmp"), str(link)))

    assert indexer.deleted == [{"source": str(link.absolute())}]


def test_watcher_move_does_not_index_ignored_target_through_renamed_link(tmp_path):
    """Review finding on #3462: renaming an unignored link onto an eligible name
    must not index its gitignored target."""
    root = _git_repo_ignoring(tmp_path, "secret.txt")
    secret = root / "secret.txt"
    secret.write_text("private")
    alias = root / "alias.md"
    alias.symlink_to(secret)
    public = root / "public.md"
    alias.rename(public)
    indexer = _RecordingIndexer(tmp_path / "index")
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])

    handler._process_move(FileMovedEvent(str(alias), str(public)))

    assert indexer.indexed == []


def test_queued_alias_ignore_keeps_independently_selected_target_update(tmp_path, monkeypatch):
    """Review finding on #3462: an ignored alias event must not discard the
    pending update of a target the pattern selects on its own."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "")
    note = root / "note.md"
    note.write_text("fresh")
    alias = root / "alias.md"
    alias.symlink_to(note)
    indexer = _RecordingIndexer(tmp_path / "index")
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    handler.on_modified(FileModifiedEvent(str(note)))
    handler.on_modified(FileModifiedEvent(str(alias)))  # replaces the shared timer
    pending = handler._timers[note]
    (root / ".gitignore").write_text("alias.md\n")
    pending.function()

    assert indexer.indexed == [note]


def test_queued_deletion_updates_file_that_is_no_longer_ignored(tmp_path, monkeypatch):
    """Review finding on #3462: an ignored modification queues a deletion; if the
    ignore rule is removed before it fires, the file is re-indexed, not dropped."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "notes.md")
    note = root / "notes.md"
    note.write_text("edited")
    indexer = _RecordingIndexer(tmp_path / "index")
    deleted = []
    indexer.delete_documents = deleted.append
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    handler.on_modified(FileModifiedEvent(str(note)))
    pending = handler._timers[note]
    (root / ".gitignore").write_text("")
    pending.function()

    assert indexer.indexed == [note]
    assert deleted == []


def test_queued_update_does_not_follow_replacement_link_to_ignored_target(tmp_path, monkeypatch):
    """Review finding on #3462: a regular file replaced by a link to an ignored
    target during debounce must not ingest that target."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "secret.txt")
    note = root / "notes.md"
    note.write_text("regular")
    secret = root / "secret.txt"
    secret.write_text("private")
    indexer = _RecordingIndexer(tmp_path / "index")
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    handler.on_modified(FileModifiedEvent(str(note)))
    pending = handler._timers[note]
    note.unlink()
    note.symlink_to(secret)
    pending.function()

    assert indexer.indexed == []


def test_watcher_does_not_index_a_link_swapped_in_after_the_root_check(tmp_path, indexer):
    """The check and the read must share one resolution (gptme-contrib#3480)."""
    watched, _, _ = _watched_tree_with_links(tmp_path)
    note = watched / "docs" / "note.txt"
    secret = (tmp_path / "secret.txt").resolve()
    handler = IndexEventHandler(indexer, roots=[watched])

    original = handler._leaves_roots

    def check_then_swap(path):
        verdict = original(path)
        # An in-tree writer replaces the file just after the check passed.
        if not verdict and not note.is_symlink():
            note.unlink()
            note.symlink_to(secret)
        return verdict

    handler._leaves_roots = check_then_swap  # type: ignore[method-assign]
    handler._update_file(note)

    assert note.is_symlink(), "the swap must have happened for this test to mean anything"
    assert str(secret) not in _indexed_sources(indexer)


def test_index_file_refuses_a_directory_swapped_in_outside_the_roots(tmp_path, indexer):
    """A swap to a link pointing at an outside directory must not index it.

    The directory branch of ``_get_valid_files`` compares against the path it
    already resolved, so the root check has to run before that branch
    (gptme-contrib#3577 review finding).
    """
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("private")

    link = root / "link"
    link.symlink_to(outside, target_is_directory=True)

    assert indexer._get_valid_files(link, allowed_roots=[root.resolve()]) == set()
    assert indexer.index_file(link, allowed_roots=[root.resolve()]) == 0
    assert not any(str(outside.resolve()) in s for s in _indexed_sources(indexer))


def test_watcher_drops_stale_chunks_when_a_swapped_link_is_rejected(tmp_path, indexer):
    """A file that becomes an escaping link loses its old chunks.

    The caller's checks can pass and the indexer still reject the resolved
    path; the old chunks live under the lexical source and must go
    (gptme-contrib#3577 review finding).
    """
    watched, _, _ = _watched_tree_with_links(tmp_path)
    note = watched / "docs" / "note.txt"
    indexer.index_file(note)
    old_source = str(note.resolve())
    assert old_source in _indexed_sources(indexer)
    secret = (tmp_path / "secret.txt").resolve()

    handler = IndexEventHandler(indexer, roots=[watched])
    original_leaves = handler._leaves_roots
    calls = {"n": 0}

    def leaves_roots_stale_once(path):
        calls["n"] += 1
        if calls["n"] == 1:
            return False  # the verdict the caller took before the swap
        return original_leaves(path)

    handler._leaves_roots = leaves_roots_stale_once  # type: ignore[method-assign]
    handler._links_to_unselected = lambda _path: False  # type: ignore[method-assign]
    note.unlink()
    note.symlink_to(secret)

    handler._update_file(note)

    sources = _indexed_sources(indexer)
    assert str(secret) not in sources
    assert old_source not in sources


def test_batch_update_zero_documents_clears_stale_source_without_retry(
    tmp_path, indexer, monkeypatch
):
    """The real batch caller treats an escaping link as terminal."""
    root = tmp_path / "root"
    root.mkdir()
    note = root / "note.txt"
    note.write_text("previous batch content")
    old_source = str(note.resolve())
    indexer.index_file(note)
    assert old_source in _indexed_sources(indexer)
    indexer.search("previous batch content")
    assert indexer.cache.get_stats()["entries"] > 0

    outside = tmp_path / "outside.txt"
    outside.write_text("outside content")
    real_index_file = indexer.index_file
    indexed = []

    def replace_before_index(path, **kwargs):
        # _process_single_update has passed its selection check and read the
        # old file. Replace it immediately before the real indexer opens it.
        indexed.append(path)
        note.unlink()
        note.symlink_to(outside)
        return real_index_file(path, **kwargs)

    monkeypatch.setattr(indexer, "index_file", replace_before_index)
    sleep_calls = []
    monkeypatch.setattr(time, "sleep", sleep_calls.append)
    handler = IndexEventHandler(indexer, roots=[root])
    handler._process_single_update(note, set())

    assert old_source not in _indexed_sources(indexer)
    assert str(outside.resolve()) not in _indexed_sources(indexer)
    assert indexer.cache.get_stats()["entries"] == 0
    assert indexed == [note]
    assert sleep_calls == [0.2]  # Initial batch delay only, no retry backoff.


@pytest.mark.parametrize("event_kind", ["move", "queued"])
def test_file_replaced_by_link_to_unselected_target_drops_former_source(
    tmp_path, monkeypatch, event_kind
):
    """The old regular file's chunks go; the unselected target is not read."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "")
    note = root / "notes.md"
    note.write_text("old regular content")
    payload = root / "payload.txt"
    payload.write_text("unselected")
    indexer = _RecordingIndexer(tmp_path / "index")
    deleted = []
    indexer.delete_documents = deleted.append
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    handler.on_modified(FileModifiedEvent(str(note)))
    pending = handler._timers[note]
    replacement = root / "notes.md.tmp"
    replacement.symlink_to(payload)
    replacement.replace(note)

    if event_kind == "move":
        handler.on_moved(FileMovedEvent(str(replacement), str(note)))
    pending.function()

    assert indexer.indexed == []
    assert {"source": str(note)} in deleted
    assert {"source": str(payload)} not in deleted


@pytest.mark.parametrize("nested_first", [False, True])
def test_overlapping_roots_index_a_file_any_root_selects(tmp_path, nested_first):
    """A nested repo watched on its own is not hidden by the outer repo's rules."""
    import subprocess

    root = _git_repo_ignoring(tmp_path, "external/")
    nested = root / "external" / "lib"
    nested.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    readme = nested / "README.md"
    readme.write_text("vendored")
    roots = [nested, root] if nested_first else [root, nested]

    handler = IndexEventHandler(indexer=object(), pattern="**/*.md", roots=roots)

    assert handler._should_process(str(readme)) is True


def test_file_behind_linked_directory_is_judged_by_its_real_name(tmp_path, monkeypatch):
    """The watcher matches the initial scan for paths through a directory link."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "")
    (root / "real").mkdir()
    (root / "real" / "x.md").write_text("reached through a linked directory")
    (root / "linkdir").symlink_to(root / "real", target_is_directory=True)
    handler = IndexEventHandler(
        _RecordingIndexer(tmp_path / "index"), pattern="linkdir/*.md", roots=[root]
    )

    handler.on_created(FileCreatedEvent(str(root / "linkdir" / "x.md")))

    assert handler._timers == {}


@pytest.mark.parametrize("pattern", ["linkdir/*.md", "**/*.md"])
def test_linked_directory_event_does_not_drop_the_targets_chunks(tmp_path, monkeypatch, pattern):
    """An event under a linked directory must not delete the target file's own chunks."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "private/\n" if pattern == "**/*.md" else "")
    (root / "private").mkdir()
    (root / "private" / "x.md").write_text("indexed by another run")
    (root / "linkdir").symlink_to(root / "private", target_is_directory=True)
    indexer = _RecordingIndexer(tmp_path / "index")
    deleted: list[dict] = []
    indexer.delete_documents = deleted.append  # type: ignore[method-assign]
    handler = IndexEventHandler(indexer, pattern=pattern, roots=[root])

    handler.on_created(FileCreatedEvent(str(root / "linkdir" / "x.md")))
    handler.on_modified(FileModifiedEvent(str(root / "linkdir" / "x.md")))
    for timer in list(handler._timers.values()):  # fire what the events queued
        timer.function(*timer.args, **timer.kwargs)

    assert deleted == []


def test_replaced_source_is_dropped_without_roots(tmp_path):
    """With roots=None a symlink above the tree (like /tmp, /var) must not disable the drop."""
    outer = tmp_path / "outer"
    outer.mkdir()
    (tmp_path / "alias").symlink_to(outer, target_is_directory=True)
    (outer / "ignored.md").write_text("now a link")
    indexer = _RecordingIndexer(tmp_path / "index")
    deleted: list[dict] = []
    indexer.delete_documents = deleted.append  # type: ignore[method-assign]
    handler = IndexEventHandler(indexer, pattern="*.md")

    handler._drop_replaced_source(tmp_path / "alias" / "ignored.md")

    assert deleted == [{"source": str(outer / "ignored.md")}]


def test_directory_link_back_to_the_root_does_not_drop_the_targets_chunks(tmp_path, monkeypatch):
    """root/linkdir -> root: an event on root/linkdir/x.md must keep root/x.md's chunks."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = tmp_path / "root"
    root.mkdir()
    (root / "x.md").write_text("indexed independently")
    (root / "linkdir").symlink_to(root, target_is_directory=True)
    indexer = _RecordingIndexer(tmp_path / "index")
    deleted: list[dict] = []
    indexer.delete_documents = deleted.append  # type: ignore[method-assign]
    handler = IndexEventHandler(indexer, pattern="linkdir/*.md", roots=[root])

    handler._drop_replaced_source(root / "linkdir" / "x.md")

    assert deleted == []


def test_move_onto_linked_directory_does_not_drop_the_targets_chunks(tmp_path, monkeypatch):
    """An atomic save to linkdir/x.md (private/ ignored) must keep private/x.md's chunks."""
    from threading import Timer

    monkeypatch.setattr(Timer, "start", lambda self: None)
    root = _git_repo_ignoring(tmp_path, "private/\n")
    (root / "private").mkdir()
    (root / "private" / "x.md").write_text("indexed by another run")
    (root / "linkdir").symlink_to(root / "private", target_is_directory=True)
    indexer = _RecordingIndexer(tmp_path / "index")
    deleted: list[dict] = []
    indexer.delete_documents = deleted.append  # type: ignore[method-assign]
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[root])
    tmp_file = root / "linkdir" / ".x.md.tmp"

    handler._process_move(FileMovedEvent(str(tmp_file), str(root / "linkdir" / "x.md")))

    assert {"source": str(root / "private" / "x.md")} not in deleted


@pytest.mark.parametrize("caller", ["queued", "batch", "move"])
def test_watcher_verification_read_refuses_a_swap(tmp_path, indexer, monkeypatch, caller):
    """All three real update callers refuse a link before verification reads."""
    root = tmp_path / "root"
    root.mkdir()
    note = root / "note.txt"
    note.write_text("previous content")
    indexer.index_file(note)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside content")
    handler = IndexEventHandler(indexer, roots=[root])
    real_read = handler._read_content
    reads = []

    def swap_then_read(path, **kwargs):
        reads.append(path)
        note.unlink()
        note.symlink_to(outside)
        return real_read(path, **kwargs)

    monkeypatch.setattr(handler, "_read_content", swap_then_read)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    if caller == "queued":
        handler._update_file(note)
    elif caller == "batch":
        handler._process_single_update(note, set())
    else:
        handler.on_moved(FileMovedEvent(str(root / "old.txt"), str(note)))

    assert reads == [note]
    assert str(note) not in _indexed_sources(indexer)
    assert str(outside) not in _indexed_sources(indexer)


def test_batch_update_retries_a_transiently_empty_file(tmp_path, indexer, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    note = root / "note.txt"
    note.write_text("previous content")
    indexer.index_file(note)
    real_index_file = indexer.index_file
    indexed = []

    def truncate_on_first_index(path, **kwargs):
        indexed.append(path)
        if len(indexed) == 1:
            note.write_text("")
        return real_index_file(path, **kwargs)

    def finish_write_during_backoff(delay):
        if indexed:
            note.write_text("replacement content")

    monkeypatch.setattr(indexer, "index_file", truncate_on_first_index)
    monkeypatch.setattr(time, "sleep", finish_write_during_backoff)

    handler = IndexEventHandler(indexer, roots=[root])
    handler._process_single_update(note, set())

    # The empty result was retried rather than treated as a final tombstone.
    # (Verification still compares against the pre-read content, as on master,
    # so later attempts may repeat; what matters is the rewrite is indexed.)
    assert len(indexed) >= 2
    result = indexer.collection.get(where={"source": str(note)})
    assert any("replacement content" in text for text in result["documents"])
