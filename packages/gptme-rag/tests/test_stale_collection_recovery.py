"""Regression tests for Indexer stale collection handle recovery (gptme/gptme-contrib#4090)."""

from pathlib import Path

import pytest
from chromadb.errors import NotFoundError
from gptme_rag.indexing.document import Document
from gptme_rag.indexing.indexer import Indexer


def _make_pair(tmp_path: Path) -> tuple[Indexer, Indexer]:
    p = tmp_path / "chroma"
    a = Indexer(persist_directory=p, enable_persist=True, embedding_function="default")
    b = Indexer(persist_directory=p, enable_persist=True, embedding_function="default")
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


def test_status_list_and_chunks_recover_after_external_collection_reset(tmp_path: Path) -> None:
    # The MCP server asks for the status before it indexes, on a cached Indexer.
    for read in (
        lambda a: a.get_status()["document_count"],
        lambda a: len(a.list_documents()),
        lambda a: len(a.get_document_chunks("2")),
    ):
        a, b = _make_pair(tmp_path)
        b.reset_collection()
        b.add_documents([Document(content="rebuilt", metadata={"source": "b.md"}, doc_id="2")])
        assert read(a) == 1


def test_refresh_drops_results_cached_from_the_old_collection(tmp_path: Path) -> None:
    a, b = _make_pair(tmp_path)
    a.add_documents([Document(content="old", metadata={"source": "a.md"}, doc_id="1")])
    assert [d.metadata["source"] for d in a.search("same query")[0]] == ["a.md"]
    b.reset_collection()
    b.add_documents([Document(content="new", metadata={"source": "b.md"}, doc_id="2")])

    a.get_status()  # notices the stale handle
    assert [d.metadata["source"] for d in a.search("same query")[0]] == ["b.md"]


def test_deletes_recover_after_external_collection_reset(tmp_path: Path) -> None:
    for delete in (
        lambda a: a.delete_documents({"source": "b.md"}),
        lambda a: a.delete_document("2"),
    ):
        a, b = _make_pair(tmp_path)
        b.reset_collection()
        b.add_documents([Document(content="rebuilt", metadata={"source": "b.md"}, doc_id="2")])
        delete(a)
        assert a.get_status()["document_count"] == 0


def test_rebuild_without_a_model_label_is_the_default_model(tmp_path: Path) -> None:
    # Ours is labelled "default" by the indexer; a rebuild that names no model
    # at all is the default model too, so the open handle keeps working.
    a, b = _make_pair(tmp_path)
    a.add_documents([Document(content="old", metadata={"source": "a.md"}, doc_id="1")])
    b.client.delete_collection(b.collection_name)
    b.client.create_collection(b.collection_name)

    a.add_documents([Document(content="new", metadata={"source": "b.md"}, doc_id="2")])
    assert [d.metadata["source"] for d in a.search("new")[0]] == ["b.md"]


@pytest.mark.parametrize("rebuilt_with", ["auto", None])
def test_auto_mode_recovers_after_a_forced_rebuild(tmp_path: Path, rebuilt_with) -> None:
    # The MCP server's cached Indexer: it opened an existing index in auto mode,
    # so its embedder is ours while the rebuilt one may be Chroma's default.
    p = tmp_path / "chroma"
    first = Indexer(persist_directory=p, enable_persist=True, embedding_function="auto")
    first.add_documents([Document(content="old", metadata={"source": "a.md"}, doc_id="1")])
    cached = Indexer(persist_directory=p, enable_persist=True, embedding_function="auto")
    rebuilt = Indexer(
        persist_directory=p,
        enable_persist=True,
        embedding_function=rebuilt_with,
        force_recreate=True,
    )
    rebuilt.add_documents([Document(content="new", metadata={"source": "b.md"}, doc_id="2")])

    assert [d.metadata["source"] for d in cached.search("new")[0]] == ["b.md"]
    cached.add_documents([Document(content="more", metadata={"source": "c.md"}, doc_id="3")])
    assert cached.get_status()["document_count"] == 2


def test_rebuild_with_another_model_is_refused_not_mixed(tmp_path: Path) -> None:
    a, b = _make_pair(tmp_path)
    a.add_documents([Document(content="old", metadata={"source": "a.md"}, doc_id="1")])
    b.client.delete_collection(b.collection_name)
    # Same dimension, so Chroma itself would accept the write.
    rebuilt = b.client.create_collection(
        b.collection_name, metadata={"embedding_model": "another-model"}
    )

    doc = Document(content="new", metadata={"source": "b.md"}, doc_id="2")
    for use in (lambda: a.add_documents([doc]), lambda: a.add_document(doc), lambda: a.search("x")):
        with pytest.raises(RuntimeError, match="'another-model'.*Restart"):
            use()
    assert rebuilt.count() == 0


def test_rebuild_between_model_check_and_retry_cannot_mix_vectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _make_pair(tmp_path)
    b.reset_collection()  # a must refresh on its next write
    get_collection = a.client.get_collection
    rebuilt = []

    def rebuild_after_lookup(*args, **kwargs):
        checked = get_collection(*args, **kwargs)
        if not rebuilt:
            # Another process switches models just after refresh obtains the
            # handle it will check. The checked handle must be the one used.
            b.client.delete_collection(b.collection_name)
            rebuilt.append(
                b.client.create_collection(
                    b.collection_name, metadata={"embedding_model": "another-model"}
                )
            )
        return checked

    monkeypatch.setattr(a.client, "get_collection", rebuild_after_lookup)
    with pytest.raises(NotFoundError):
        a.add_document(Document(content="must not mix", metadata={"source": "c.md"}, doc_id="3"))
    assert rebuilt[0].count() == 0


@pytest.mark.parametrize("filter_kind", ["patterns", "paths"])
def test_query_refresh_recomputes_source_filter_after_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filter_kind: str
) -> None:
    a, b = _make_pair(tmp_path)
    a.add_document(Document(content="old", metadata={"source": str(tmp_path / "a.md")}, doc_id="1"))
    query = a.collection.query

    def rebuild_before_query(**kwargs):
        # The source scan has already selected a.md. The retry must select
        # b.md from the rebuilt collection, rather than reusing that clause.
        b.reset_collection()
        b.add_document(
            Document(content="new", metadata={"source": str(tmp_path / "b.md")}, doc_id="2")
        )
        return query(**kwargs)

    monkeypatch.setattr(a.collection, "query", rebuild_before_query)
    filters = {"path_filters": ("*.md",)} if filter_kind == "patterns" else {"paths": [tmp_path]}
    docs, _, _ = a.search("new", **filters)
    assert [doc.metadata["source"] for doc in docs] == [str(tmp_path / "b.md")]
