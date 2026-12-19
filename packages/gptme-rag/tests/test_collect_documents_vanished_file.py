"""collect_documents keeps indexing a tree when one listed file vanishes (gptme/gptme-contrib#3414)."""

import pytest

from gptme_rag.indexing.document_processor import DocumentProcessor
from gptme_rag.indexing.indexer import Indexer


def _indexer(files):
    idx = Indexer.__new__(Indexer)
    idx.processor = DocumentProcessor()
    idx._get_valid_files = lambda *a, **k: set(files)
    return idx


def test_collect_documents_skips_vanished_file(tmp_path):
    keep = tmp_path / "keep.txt"
    keep.write_text("hello keep\n")
    gone = tmp_path / "gone.txt"
    docs = _indexer({keep, gone}).collect_documents(tmp_path)
    assert any("hello keep" in d.content for d in docs)


def test_collect_documents_still_raises_when_an_explicit_file_vanishes_before_read(
    tmp_path,
):
    # _get_valid_files is stubbed to return the path, i.e. the file was listed and
    # then vanished before it was read. A file that is already missing when
    # collect_documents is called never reaches the read (it yields no documents).
    gone = tmp_path / "gone.txt"
    with pytest.raises(FileNotFoundError):
        _indexer({gone}).collect_documents(gone)
