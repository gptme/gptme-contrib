"""A text file replaced by binary or undecodable bytes must leave the index.

Regression tests for gptme/gptme-contrib#3413: ``Document.from_file`` yielded
nothing for such a file, so the stale sweep never saw its source and the old
chunks stayed searchable.
"""

from pathlib import Path

import pytest

pytest.importorskip("chromadb")

from gptme_rag.indexing.document import Document  # noqa: E402
from gptme_rag.indexing.document_processor import DocumentProcessor  # noqa: E402

UNINDEXABLE = [
    pytest.param(b"hello\x00world", id="nul-byte"),
    pytest.param(b"\xff\xfe\xfa not utf-8", id="undecodable"),
]


def _ids_for(indexer, path: Path) -> list[str]:
    return indexer.collection.get(where={"source": str(path.resolve())})["ids"]


@pytest.mark.parametrize("data", UNINDEXABLE)
def test_from_file_yields_a_tombstone(tmp_path, data):
    f = tmp_path / "a.txt"
    f.write_bytes(data)

    docs = list(Document.from_file(f, processor=DocumentProcessor()))

    assert [d.content for d in docs] == [""]
    assert docs[0].metadata["source"] == str(f)


@pytest.mark.parametrize("data", UNINDEXABLE)
def test_index_file_drops_chunks_of_replaced_file(indexer, tmp_path, data):
    f = tmp_path / "note.md"
    f.write_text("searchable text")
    indexer.index_file(f)
    assert _ids_for(indexer, f)
    f.write_bytes(data)

    assert indexer.index_file(f) == 0
    assert _ids_for(indexer, f) == []


@pytest.mark.parametrize("data", UNINDEXABLE)
def test_index_directory_drops_only_the_replaced_file(indexer, tmp_path, data):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    replaced, kept = corpus / "replaced.md", corpus / "kept.md"
    replaced.write_text("searchable text")
    kept.write_text("other text")
    indexer.index_directory(corpus, glob_pattern="**/*.md")
    kept_ids = _ids_for(indexer, kept)
    assert kept_ids
    replaced.write_bytes(data)

    indexer.index_directory(corpus, glob_pattern="**/*.md")

    assert _ids_for(indexer, replaced) == []
    assert _ids_for(indexer, kept) == kept_ids


@pytest.mark.parametrize("data", UNINDEXABLE)
def test_never_indexed_binary_is_not_counted_or_stored(indexer, tmp_path, data):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "image.md").write_bytes(data)

    assert indexer.index_directory(corpus, glob_pattern="**/*.md") == 0
    assert indexer.collection.get()["ids"] == []


def test_failed_reread_does_not_look_like_a_binary_replacement(tmp_path, monkeypatch):
    """Only the bytes already read may decide: a tombstone deletes the old chunks."""
    f = tmp_path / "note.md"
    f.write_text("searchable text")

    def unreadable(*args, **kwargs):
        raise OSError("transient read failure")

    monkeypatch.setattr("builtins.open", unreadable)
    processor = DocumentProcessor.__new__(DocumentProcessor)
    monkeypatch.setattr(
        processor,
        "process_text",
        lambda text, metadata: iter(
            [{"text": text, "metadata": {"chunk_index": 0, "chunk_start": 0}}]
        ),
        raising=False,
    )

    docs = list(Document.from_file(f, processor=processor))

    assert [d.content for d in docs] == ["searchable text"]


@pytest.mark.parametrize("data", UNINDEXABLE)
def test_watcher_drops_chunks_of_replaced_file(indexer, tmp_path, data):
    """The watcher must reach the sweep even when the new bytes do not decode."""
    pytest.importorskip("watchdog")
    from gptme_rag.indexing.watcher import IndexEventHandler

    f = tmp_path / "note.md"
    f.write_text("searchable text")
    indexer.index_file(f)
    assert _ids_for(indexer, f)
    f.write_bytes(data)

    IndexEventHandler(indexer)._update_file(f.resolve())

    assert _ids_for(indexer, f) == []
