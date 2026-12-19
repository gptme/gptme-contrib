"""Writes through a live Indexer invalidate its search cache (gptme/gptme-contrib#3412)."""

import pytest

from gptme_rag.indexing.indexer import Indexer


@pytest.fixture
def live_indexer(tmp_path):
    return Indexer(
        persist_directory=tmp_path / "index",
        collection_name="cache_invalidation",
        enable_persist=True,
        embedding_function="minilm",
    )


def _sources(docs):
    return {doc.metadata.get("source", "") for doc in docs}


def test_index_file_after_search_returns_the_new_file(live_indexer, tmp_path):
    first = tmp_path / "first.md"
    first.write_text("Notes about gardening and tomatoes.")
    live_indexer.index_file(first)
    docs, _, _ = live_indexer.search("zebra migration patterns", n_results=5)
    assert not any(s.endswith("second.md") for s in _sources(docs))

    second = tmp_path / "second.md"
    second.write_text("Zebra migration patterns across the Serengeti.")
    live_indexer.index_file(second)

    docs, _, _ = live_indexer.search("zebra migration patterns", n_results=5)
    assert any(s.endswith("second.md") for s in _sources(docs))


def test_index_directory_and_delete_invalidate_the_cache(live_indexer, tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "a.md").write_text("Notes about gardening and tomatoes.")
    live_indexer.index_directory(corpus)
    live_indexer.search("gardening tomatoes", n_results=5)
    assert live_indexer.cache.get_stats()["entries"] == 1

    (corpus / "b.md").write_text("Zebra migration patterns across the Serengeti.")
    live_indexer.index_directory(corpus)
    assert live_indexer.cache.get_stats()["entries"] == 0

    docs, _, _ = live_indexer.search("zebra migration patterns", n_results=5)
    source = next(s for s in _sources(docs) if s.endswith("b.md"))
    assert live_indexer.delete_document(source)
    assert live_indexer.cache.get_stats()["entries"] == 0
    docs, _, _ = live_indexer.search("zebra migration patterns", n_results=5)
    assert not any(s.endswith("b.md") for s in _sources(docs))
