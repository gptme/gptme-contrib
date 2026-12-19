"""Glob patterns must match Windows-style relative paths."""

from __future__ import annotations

from pathlib import Path, PureWindowsPath

import pytest

from gptme_rag.indexing import indexer as indexer_module
from gptme_rag.indexing.document import Document
from gptme_rag.indexing.indexer import Indexer


def test_get_valid_files_matches_pattern_with_windows_separators(tmp_path, monkeypatch):
    """str() of a Windows relative path uses backslashes; the glob needs POSIX."""
    nested = tmp_path / "src" / "pkg" / "foo.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("print('foo')\n", encoding="utf-8")

    relative_to = Path.relative_to

    def windows_relative_to(self, *args, **kwargs):
        return PureWindowsPath(relative_to(self, *args, **kwargs).as_posix())

    monkeypatch.setattr(Path, "relative_to", windows_relative_to)

    indexer = Indexer.__new__(Indexer)
    indexer.persist_directory = None
    files = indexer._get_valid_files(tmp_path, "src/**/*.py")

    assert files == {nested.resolve()}


@pytest.mark.parametrize("pattern", ["src/**/*.py", "**/src/**/*.py", "pkg/*.py"])
def test_matches_paths_matches_windows_source(monkeypatch, pattern):
    """Search-side path filters must see the same "/" separators as indexing."""
    monkeypatch.setattr(indexer_module, "Path", PureWindowsPath)
    doc = Document(content="", metadata={"source": r"C:\repo\src\pkg\foo.py"})

    indexer = Indexer.__new__(Indexer)

    assert indexer._matches_paths(doc, path_filters=(pattern,))
    assert not indexer._matches_paths(doc, path_filters=("docs/**/*.py",))


def test_matches_paths_keeps_backslash_patterns_on_windows(monkeypatch):
    monkeypatch.setattr(indexer_module, "Path", PureWindowsPath)
    monkeypatch.setattr(indexer_module.os, "sep", "\\")
    doc = Document(content="", metadata={"source": r"C:\repo\src\pkg\foo.py"})

    indexer = Indexer.__new__(Indexer)

    assert indexer._matches_paths(doc, path_filters=(r"pkg\*.py",))
