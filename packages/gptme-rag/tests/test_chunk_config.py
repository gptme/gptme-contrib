"""Chunk settings are checked before an index is touched."""

import pytest

pytest.importorskip("chromadb")

from gptme_rag.indexing.document import Document
from gptme_rag.indexing.indexer import Indexer


def test_bad_overlap_does_not_cost_the_existing_index(tmp_path):
    first = Indexer(persist_directory=tmp_path, enable_persist=True, embedding_function="default")
    first.add_documents([Document(content="kept", metadata={"source": "a.md"}, doc_id="a")])

    with pytest.raises(ValueError, match="overlap 60, size 50"):
        Indexer(
            persist_directory=tmp_path,
            enable_persist=True,
            embedding_function="default",
            chunk_size=50,
            chunk_overlap=60,
            force_recreate=True,
        )

    reopened = Indexer(persist_directory=tmp_path, enable_persist=True, allow_recreate=False)
    assert reopened.collection.count() == 1


@pytest.mark.parametrize("embedding_function", ["auto", "default"])
def test_default_overlap_gives_way_to_a_small_chunk_size(tmp_path, embedding_function):
    indexer = Indexer(
        persist_directory=tmp_path,
        enable_persist=True,
        embedding_function=embedding_function,
        chunk_size=20,
    )
    assert (indexer.processor.chunk_size, indexer.processor.chunk_overlap) == (20, 4)


@pytest.mark.parametrize("chunk_size", [0, -10])
def test_bad_chunk_size_is_named_in_the_error(tmp_path, chunk_size):
    """Not the overlap, which the caller never gave."""
    with pytest.raises(ValueError, match=rf"Chunk size must be positive \(got {chunk_size}\)"):
        Indexer(persist_directory=tmp_path, enable_persist=True, chunk_size=chunk_size)


def test_document_with_special_token_is_rebuilt_from_its_chunks(tmp_path):
    source = tmp_path / "tokens.md"
    text = "The stop token is <|endoftext|> here. " + " ".join(f"word{i}" for i in range(200))
    source.write_text(text, encoding="utf-8")
    indexer = Indexer(
        persist_directory=tmp_path / "index", enable_persist=True, embedding_function="default"
    )
    assert indexer.index_file(source) > 1

    chunks = indexer.collection.get(include=["documents", "metadatas"])
    first = next(m for m in chunks["metadatas"] if m["chunk_index"] == 0)
    assert "error" not in first
    docs = [d for d in indexer.get_all_documents() if d.metadata["source"] == str(source)]
    docs.sort(key=lambda d: d.metadata["chunk_index"])
    assert indexer._merge_chunk_contents(docs) == text
