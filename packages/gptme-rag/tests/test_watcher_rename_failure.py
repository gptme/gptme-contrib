"""A rename whose destination fails to index keeps the file searchable (#3464).

The move handler drops the source's chunks only after the destination indexes.
If indexing fails, the old chunks stay under the old path. A later successful
move or update, a directory delete, or the prune at the next start removes them.
"""

import shutil
from pathlib import Path

import pytest
from watchdog.events import DirDeletedEvent, FileMovedEvent

from gptme_rag.indexing.watcher import FileWatcher, IndexEventHandler


def _sources(indexer) -> set[str]:
    got = indexer.collection.get()
    return {m["source"] for m in got["metadatas"] or []}


def _contents_for(indexer, source: Path) -> list[str]:
    got = indexer.collection.get(where={"source": str(source)})
    return list(got["documents"] or [])


@pytest.fixture
def no_sleep(monkeypatch):
    # The handler is called directly in these tests, so no timer threads run.
    monkeypatch.setattr("gptme_rag.indexing.watcher.time.sleep", lambda _s: None)


class _Backend:
    def __init__(self, indexer, monkeypatch):
        self.indexer, self.monkeypatch = indexer, monkeypatch
        self.real = indexer.index_file

    def down(self) -> None:
        def fail(_path):
            raise RuntimeError("embedding backend unavailable")

        self.monkeypatch.setattr(self.indexer, "index_file", fail)

    def up(self) -> None:
        self.monkeypatch.setattr(self.indexer, "index_file", self.real)


@pytest.fixture
def backend(indexer, monkeypatch):
    return _Backend(indexer, monkeypatch)


def _indexed_then_moved(indexer, src: Path, dest: Path, text: str) -> IndexEventHandler:
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(text, encoding="utf-8")
    handler = IndexEventHandler(indexer)
    handler._update_file(src.resolve())
    assert _contents_for(indexer, src.resolve())
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))
    return handler


def test_failed_destination_index_keeps_source_chunks(tmp_path, indexer, no_sleep, backend):
    src, dest = tmp_path / "a.md", tmp_path / "b.md"
    handler = _indexed_then_moved(indexer, src, dest, "renamed payload")
    backend.down()

    handler._process_move(FileMovedEvent(str(src), str(dest)))

    assert _contents_for(indexer, src.resolve()) == ["renamed payload"]
    assert str(dest.resolve()) not in _sources(indexer)


def test_successful_destination_index_drops_source(tmp_path, indexer, no_sleep):
    src, dest = tmp_path / "a.md", tmp_path / "b.md"
    handler = _indexed_then_moved(indexer, src, dest, "renamed payload")

    handler._process_move(FileMovedEvent(str(src), str(dest)))

    assert str(src.resolve()) not in _sources(indexer)
    assert _contents_for(indexer, dest.resolve()) == ["renamed payload"]


def test_prune_on_start_reconciles_a_failed_rename(tmp_path, indexer, no_sleep, backend):
    watched = tmp_path / "w"
    src, dest = watched / "a.md", watched / "b.md"
    handler = _indexed_then_moved(indexer, src, dest, "renamed payload")
    backend.down()
    handler._process_move(FileMovedEvent(str(src), str(dest)))
    backend.up()

    with FileWatcher(indexer, [str(watched)], pattern="**/*.md", update_delay=0):
        sources = _sources(indexer)

    assert str(src.resolve()) not in sources
    assert str(dest.resolve()) in sources


def test_recreated_source_replaces_the_kept_chunks(tmp_path, indexer, no_sleep, backend):
    src, dest = tmp_path / "a.md", tmp_path / "b.md"
    handler = _indexed_then_moved(indexer, src, dest, "renamed payload")
    backend.down()
    handler._process_move(FileMovedEvent(str(src), str(dest)))
    backend.up()

    src.write_text("brand new file")
    handler._update_file(src.resolve())

    assert _contents_for(indexer, src.resolve()) == ["brand new file"]


def test_chained_move_after_a_failed_rename(tmp_path, indexer, no_sleep, backend):
    watched = tmp_path / "w"
    a, b, c = watched / "a.md", watched / "b.md", watched / "c.md"
    handler = _indexed_then_moved(indexer, a, b, "chained payload")
    backend.down()
    handler._process_move(FileMovedEvent(str(a), str(b)))
    backend.up()
    shutil.move(str(b), str(c))

    handler._process_move(FileMovedEvent(str(b), str(c)))

    assert _contents_for(indexer, c.resolve()) == ["chained payload"]
    # The first source is still kept (no in-memory chain); the start prune drops it.
    with FileWatcher(indexer, [str(watched)], pattern="**/*.md", update_delay=0):
        sources = _sources(indexer)
    assert str(a.resolve()) not in sources
    assert str(b.resolve()) not in sources
    assert str(c.resolve()) in sources


def test_directory_at_old_path_is_pruned(tmp_path, indexer, no_sleep, backend):
    watched = tmp_path / "w"
    src, dest = watched / "a.md", watched / "b.md"
    handler = _indexed_then_moved(indexer, src, dest, "renamed payload")
    backend.down()
    handler._process_move(FileMovedEvent(str(src), str(dest)))
    backend.up()
    src.mkdir()

    with FileWatcher(indexer, [str(watched)], pattern="**/*.md", update_delay=0):
        sources = _sources(indexer)

    assert str(src.resolve()) not in sources
    assert str(dest.resolve()) in sources


def test_removing_the_old_subtree_drops_the_kept_chunks(tmp_path, indexer, no_sleep, backend):
    watched = tmp_path / "w"
    src, dest = watched / "sub" / "a.md", watched / "b.md"
    handler = _indexed_then_moved(indexer, src, dest, "renamed payload")
    backend.down()
    handler._process_move(FileMovedEvent(str(src), str(dest)))

    shutil.rmtree(watched / "sub")
    handler.on_deleted(DirDeletedEvent(str(watched / "sub")))

    assert str(src.resolve()) not in _sources(indexer)


def test_symlink_at_old_path_is_pruned(tmp_path, indexer, no_sleep, backend):
    # The old path becomes a link to another watched file. A link is indexed
    # under its target, so the kept chunks under the old path would never be
    # replaced and would keep serving the renamed file's stale content.
    watched = tmp_path / "w"
    src, dest = watched / "a.md", watched / "b.md"
    other = watched / "other.md"
    handler = _indexed_then_moved(indexer, src, dest, "renamed payload")
    other.write_text("other payload")
    backend.down()
    handler._process_move(FileMovedEvent(str(src), str(dest)))
    backend.up()
    src.symlink_to(other)

    with FileWatcher(indexer, [str(watched)], pattern="**/*.md", update_delay=0):
        sources = _sources(indexer)

    # Sources are stored under the path resolved only up to the parent: the
    # leaf is now a link, so resolving it would name other.md instead.
    assert str(src.parent.resolve() / src.name) not in sources
    assert str(dest.resolve()) in sources
    assert str(other.resolve()) in sources
