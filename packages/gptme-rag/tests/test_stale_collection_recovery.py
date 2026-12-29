"""Regression tests for Indexer stale collection handle recovery (gptme/gptme-contrib#4090)."""

from pathlib import Path

import pytest
from chromadb.errors import NotFoundError
from gptme_rag.indexing.document import Document
from gptme_rag.indexing.indexer import Indexer


class _DummyEF:
    def __call__(self, input):
        return [[0.1, 0.2, 0.3, 0.4] for _ in input]


def _make_pair(tmp_path: Path) -> tuple[Indexer, Indexer]:
    p = tmp_path / "chroma"
    a = Indexer(persist_directory=p, enable_persist=True, embedding_function=_DummyEF())
    b = Indexer(persist_directory=p, enable_persist=True, embedding_function=_DummyEF())
    return a, b


def test_search_recovers_after_external_collection_reset(tmp_path: Path) -> None:
    a, b = _make_pair(tmp_path)
    a.add_documents([Document(content="hello world", metadata={"source": "a.md"}, doc_id="1")])
    b.reset_collection()
    b.add_documents([Document(content="rebuilt doc", metadata={"source": "b.md"}, doc_id="2")])

    docs, _dists, _ = a.search("rebuilt")
    assert [d.metadata["source"] for d in docs] == ["b.md"]


def test_search_with_path_filter_recovers_after_external_collection_reset(
    tmp_path: Path,
) -> None:
    a, b = _make_pair(tmp_path)
    a.add_documents([Document(content="hello world", metadata={"source": "a.md"}, doc_id="1")])
    b.reset_collection()
    b.add_documents([Document(content="rebuilt doc", metadata={"source": "b.md"}, doc_id="2")])

    docs, _dists, _ = a.search("rebuilt", path_filters=("b.md",))
    assert [d.metadata["source"] for d in docs] == ["b.md"]


def test_add_documents_recovers_after_external_collection_reset(tmp_path: Path) -> None:
    a, b = _make_pair(tmp_path)
    a.add_documents([Document(content="hello world", metadata={"source": "a.md"}, doc_id="1")])
    b.reset_collection()

    a.add_documents([Document(content="after reset", metadata={"source": "c.md"}, doc_id="3")])
    docs, _dists, _ = a.search("after reset")
    assert [d.metadata["source"] for d in docs] == ["c.md"]


def test_add_document_recovers_after_external_collection_reset(tmp_path: Path) -> None:
    a, b = _make_pair(tmp_path)
    a.add_document(Document(content="hello world", metadata={"source": "a.md"}, doc_id="1"))
    b.reset_collection()

    a.add_document(Document(content="single after reset", metadata={"source": "d.md"}, doc_id="4"))
    docs, _dists, _ = a.search("single after reset")
    assert [d.metadata["source"] for d in docs] == ["d.md"]


def test_search_propagates_not_found_if_retry_also_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, _b = _make_pair(tmp_path)
    a.add_documents([Document(content="hello world", metadata={"source": "a.md"}, doc_id="1")])

    def _always_fail(*_args, **_kwargs):
        raise NotFoundError("still missing")

    monkeypatch.setattr(a, "_refresh_collection", lambda: None)
    monkeypatch.setattr(a.collection, "query", _always_fail)

    with pytest.raises(NotFoundError, match="still missing"):
        a.search("hello")
