"""Tests for IndexEventHandler passing allowed_roots only when roots are configured."""

import os
from pathlib import Path
from types import SimpleNamespace

from gptme_rag.indexing.watcher import IndexEventHandler
from watchdog.events import FileMovedEvent


class _LegacyIndexer:
    """Duck-typed indexer whose index_file only accepts (path)."""

    def __init__(self) -> None:
        self.indexed: list[Path] = []
        self.deleted: list[dict[str, str]] = []
        self.cache = SimpleNamespace(clear=lambda: None)

    def index_file(self, path: Path) -> int:
        self.indexed.append(path)
        return 1

    def delete_documents(self, where: dict[str, str]) -> None:
        self.deleted.append(where)

    def search(self, query: str, n_results: int = 1):
        docs = [SimpleNamespace(metadata={"source": str(p)}) for p in self.indexed]
        return docs[:n_results], [], []


class _RecordingIndexer(_LegacyIndexer):
    """Indexer that records whether allowed_roots was passed."""

    def __init__(self) -> None:
        super().__init__()
        self.allowed_roots_calls: list[list[Path] | None] = []

    def index_file(self, path: Path, allowed_roots: list[Path] | None = None) -> int:
        self.allowed_roots_calls.append(allowed_roots)
        return super().index_file(path)


def test_update_file_omits_allowed_roots_when_roots_is_none(tmp_path: Path) -> None:
    target = tmp_path / "note.md"
    target.write_text("hello world\n", encoding="utf-8")

    indexer = _LegacyIndexer()
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=None)

    handler._update_file(target.resolve())

    assert indexer.indexed == [target.resolve()]


def test_process_move_omits_allowed_roots_when_roots_is_none(tmp_path: Path) -> None:
    src = tmp_path / "old.md"
    dest = tmp_path / "new.md"
    dest.write_text("moved content\n", encoding="utf-8")

    indexer = _LegacyIndexer()
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=None)

    handler._process_move(FileMovedEvent(str(src), str(dest)))

    assert indexer.indexed == [dest.resolve()]
    assert indexer.deleted == [{"source": str(src.resolve())}]


def test_update_file_passes_allowed_roots_when_roots_configured(tmp_path: Path) -> None:
    target = tmp_path / "note.md"
    target.write_text("hello world\n", encoding="utf-8")

    indexer = _RecordingIndexer()
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[tmp_path])

    handler._update_file(target.resolve())

    expected_roots = [Path(os.path.realpath(tmp_path))]
    assert indexer.indexed == [target.resolve()]
    assert indexer.allowed_roots_calls == [expected_roots]


def test_process_move_passes_allowed_roots_when_roots_configured(tmp_path: Path) -> None:
    src = tmp_path / "old.md"
    dest = tmp_path / "new.md"
    dest.write_text("moved content\n", encoding="utf-8")

    indexer = _RecordingIndexer()
    handler = IndexEventHandler(indexer, pattern="**/*.md", roots=[tmp_path])

    handler._process_move(FileMovedEvent(str(src), str(dest)))

    expected_roots = [Path(os.path.realpath(tmp_path))]
    assert indexer.indexed == [dest.resolve()]
    assert indexer.allowed_roots_calls == [expected_roots]
