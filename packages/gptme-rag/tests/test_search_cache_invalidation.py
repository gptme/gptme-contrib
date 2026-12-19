"""Writes through a live Indexer invalidate its search cache (gptme/gptme-contrib#3412)."""

import pytest

from gptme_rag.indexing.document import Document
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


def test_add_document_invalidates_the_cache(live_indexer, tmp_path):
    seed = tmp_path / "seed.md"
    seed.write_text("Notes about gardening and tomatoes.")
    live_indexer.index_file(seed)
    docs, _, _ = live_indexer.search("zebra migration patterns", n_results=5)
    assert not any("zebra" in d.content.lower() for d in docs)
    assert live_indexer.cache.get_stats()["entries"] == 1

    live_indexer.add_document(
        Document(
            content="Zebra migration patterns across the Serengeti.",
            metadata={"source": str(tmp_path / "added.md")},
        )
    )
    assert live_indexer.cache.get_stats()["entries"] == 0

    docs, _, _ = live_indexer.search("zebra migration patterns", n_results=5)
    assert any(s.endswith("added.md") for s in _sources(docs))


def test_search_in_flight_during_a_write_does_not_cache_stale_hits(live_indexer, tmp_path):
    seed = tmp_path / "seed.md"
    seed.write_text("Notes about gardening and tomatoes.")
    live_indexer.index_file(seed)

    # A write completes between this search's query and its cache put.
    real_query = live_indexer.collection.query
    wrote = []

    def query_then_write(*args, **kwargs):
        results = real_query(*args, **kwargs)
        if not wrote:
            wrote.append(True)
            late = tmp_path / "late.md"
            late.write_text("Zebra migration patterns across the Serengeti.")
            live_indexer.index_file(late)
        return results

    live_indexer.collection.query = query_then_write  # type: ignore[method-assign]
    live_indexer.search("zebra migration patterns", n_results=5)
    assert wrote
    assert live_indexer.cache.get_stats()["entries"] == 0

    docs, _, _ = live_indexer.search("zebra migration patterns", n_results=5)
    assert any(s.endswith("late.md") for s in _sources(docs))


def test_search_during_a_reset_does_not_leave_stale_hits(live_indexer, tmp_path):
    seed = tmp_path / "seed.md"
    seed.write_text("Notes about gardening and tomatoes.")
    live_indexer.index_file(seed)

    # A search runs after the reset has started but before the old data is gone.
    real_delete = live_indexer.client.delete_collection
    seen = []

    def search_then_delete(name):
        seen.append(live_indexer.search("gardening tomatoes", n_results=5)[0])
        return real_delete(name)

    live_indexer.client.delete_collection = search_then_delete  # type: ignore[method-assign]
    live_indexer.reset_collection()
    assert seen and seen[0]
    assert live_indexer.cache.get_stats()["entries"] == 0

    docs, _, _ = live_indexer.search("gardening tomatoes", n_results=5)
    assert docs == []
