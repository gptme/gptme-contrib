"""Tests for lightweight ONNX default embeddings and model-mismatch auto-rebuild."""

from pathlib import Path

import pytest

from gptme_rag import embeddings as emb_mod
from gptme_rag.embeddings import ONNXMiniLMEmbedding, _effective_cpu_count
from gptme_rag.indexing.indexer import Indexer


def test_onnx_embedding_name_is_default():
    assert ONNXMiniLMEmbedding.name() == "default"


def test_effective_cpu_count_is_bounded():
    n = _effective_cpu_count(max_threads=4)
    assert 1 <= n <= 4


def test_lazy_sentence_transformers_missing_raises_clear_hint(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "sentence_transformers":
            raise ModuleNotFoundError("No module named 'sentence_transformers'", name=name)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(emb_mod, "SentenceTransformer", None)
    monkeypatch.setattr(builtins, "__import__", fake_import)

    with pytest.raises(ImportError, match=r"gptme-rag\[torch\]"):
        emb_mod._get_sentence_transformer("joe32140/ModernBERT-base-msmarco", "cpu")


def test_new_auto_index_uses_onnx_default_without_modernbert(tmp_path: Path, monkeypatch):
    def fail_modernbert(*_args, **_kwargs):
        raise AssertionError("ModernBERTEmbedding must not be constructed for a new auto index")

    monkeypatch.setattr(emb_mod.ModernBERTEmbedding, "__init__", fail_modernbert)
    indexer = Indexer(persist_directory=tmp_path / "idx", enable_persist=True)
    assert isinstance(indexer.embedding_function, ONNXMiniLMEmbedding)
    assert indexer.recreated_reason is None
    assert (indexer.collection.metadata or {}).get("embedding_model") == "default"


def test_auto_index_rebuilds_with_sentence_when_stored_model_unavailable(
    tmp_path: Path, monkeypatch
):
    persist_dir = tmp_path / "idx"
    # Seed a collection claiming it was built with modernbert.
    import chromadb
    from chromadb.config import Settings

    client = chromadb.PersistentClient(
        path=str(persist_dir),
        settings=Settings(allow_reset=True, is_persistent=True, anonymized_telemetry=False),
    )
    client.create_collection(
        name="default",
        metadata={"embedding_model": "modernbert", "embedding_backend": "modernbert"},
    )

    def unavailable_modernbert(*_args, **_kwargs):
        raise ImportError("sentence-transformers not installed")

    monkeypatch.setattr(emb_mod.ModernBERTEmbedding, "__init__", unavailable_modernbert)

    indexer = Indexer(
        persist_directory=persist_dir,
        enable_persist=True,
        embedding_function="auto",
        allow_recreate=True,
    )
    assert isinstance(indexer.embedding_function, ONNXMiniLMEmbedding)
    assert indexer.recreated_reason is not None
    assert "modernbert" in indexer.recreated_reason
    assert (indexer.collection.metadata or {}).get("embedding_model") == "default"
