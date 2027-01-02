"""Tests for lightweight ONNX default embeddings and model-mismatch auto-rebuild."""

from pathlib import Path

import pytest

from gptme_rag import embeddings as emb_mod
from gptme_rag._install import install_hint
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
    assert indexer.chunk_size == 160
    assert indexer.chunk_overlap == 32
    assert indexer.recreated_reason is None
    assert (indexer.collection.metadata or {}).get("embedding_model") == "default"


def test_auto_index_preserves_collection_when_stored_model_unavailable(tmp_path: Path, monkeypatch):
    """Auto mode must not silently wipe an existing torch collection when torch is missing."""
    persist_dir = tmp_path / "idx"
    _seed_modernbert_collection(persist_dir)

    def unavailable_modernbert(*_args, **_kwargs):
        raise ImportError("sentence-transformers not installed")

    monkeypatch.setattr(emb_mod.ModernBERTEmbedding, "__init__", unavailable_modernbert)

    indexer = Indexer(
        persist_directory=persist_dir,
        enable_persist=True,
        embedding_function="auto",
        allow_recreate=True,
    )
    assert indexer.recreated_reason is None
    assert indexer.collection.count() == 1
    assert indexer._stored_model_name == "modernbert"
    with pytest.raises(RuntimeError) as error:
        indexer.search("content")
    assert f"leave it out. Otherwise run `{install_hint('torch')}` to keep" in str(error.value)

    # Explicit --embedding-function default with allow_recreate=True rebuilds on request.
    rebuilt = Indexer(
        persist_directory=persist_dir,
        enable_persist=True,
        embedding_function="default",
        allow_recreate=True,
    )
    assert isinstance(rebuilt.embedding_function, ONNXMiniLMEmbedding)
    assert rebuilt.recreated_reason is not None
    assert (rebuilt.collection.metadata or {}).get("embedding_model") == "default"


def _seed_modernbert_collection(persist_dir: Path) -> None:
    import chromadb
    from chromadb.config import Settings

    client = chromadb.PersistentClient(
        path=str(persist_dir),
        settings=Settings(allow_reset=True, is_persistent=True, anonymized_telemetry=False),
    )
    col = client.create_collection(
        name="default",
        metadata={"embedding_model": "modernbert", "embedding_backend": "modernbert"},
    )
    col.add(ids=["kept"], embeddings=[[0.1] * 768], documents=["modernbert content"])


def test_status_without_torch_keeps_a_modernbert_index(tmp_path: Path, monkeypatch):
    """`status` is read-only: a missing torch extra must not delete the index."""
    from click.testing import CliRunner

    from gptme_rag import cli as cli_mod

    persist_dir = tmp_path / "idx"
    _seed_modernbert_collection(persist_dir)

    def unavailable_modernbert(*_args, **_kwargs):
        raise ImportError("sentence-transformers not installed")

    monkeypatch.setattr(emb_mod.ModernBERTEmbedding, "__init__", unavailable_modernbert)
    monkeypatch.setattr(cli_mod, "default_persist_dir", persist_dir)

    result = CliRunner().invoke(cli_mod.cli, ["status"])
    assert result.exit_code == 0, result.output

    reopened = Indexer(persist_directory=persist_dir, enable_persist=True, allow_recreate=False)
    assert reopened.collection.count() == 1


def test_transient_model_load_failure_keeps_the_index(tmp_path: Path, monkeypatch):
    """Only a missing torch extra rebuilds; an offline Hub or device error does not."""
    persist_dir = tmp_path / "idx"
    _seed_modernbert_collection(persist_dir)

    def offline_modernbert(*_args, **_kwargs):
        raise OSError("couldn't connect to huggingface.co")

    monkeypatch.setattr(emb_mod.ModernBERTEmbedding, "__init__", offline_modernbert)

    indexer = Indexer(persist_directory=persist_dir, enable_persist=True, allow_recreate=True)
    assert indexer.recreated_reason is None
    assert indexer.collection.count() == 1


def test_allow_recreate_false_bootstraps_empty_persist_dir(tmp_path: Path):
    """MCP and read-only callers with allow_recreate=False can bootstrap a fresh index dir."""
    persist_dir = tmp_path / "fresh_idx"
    persist_dir.mkdir()

    indexer = Indexer(persist_directory=persist_dir, enable_persist=True, allow_recreate=False)
    assert indexer.collection.count() == 0
    assert indexer.get_status()["document_count"] == 0


def test_status_on_fresh_persist_dir_reports_empty(tmp_path: Path, monkeypatch):
    """First-time `gptme-rag status` with no index yet reports 0 documents, not an error."""
    from click.testing import CliRunner

    from gptme_rag import cli as cli_mod

    persist_dir = tmp_path / "fresh_status_idx"
    persist_dir.mkdir()
    monkeypatch.setattr(cli_mod, "default_persist_dir", persist_dir)

    result = CliRunner().invoke(cli_mod.cli, ["status"])
    assert result.exit_code == 0, result.output
    assert "Error getting index status" not in result.output
    assert "Total Documents: 0" in result.output


def test_openrouter_without_key_keeps_a_modernbert_index(tmp_path: Path, monkeypatch):
    """A missing env var must not delete the index built by the old default."""
    persist_dir = tmp_path / "idx"
    _seed_modernbert_collection(persist_dir)
    for name in ("OPENROUTER_API_KEY", "OPENROUTER_API_KEY_EVAL"):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(ValueError, match="left unchanged"):
        Indexer(
            persist_directory=persist_dir,
            enable_persist=True,
            embedding_function="openrouter",
        )

    reopened = Indexer(persist_directory=persist_dir, enable_persist=True, allow_recreate=False)
    assert reopened.collection.count() == 1


def test_rebuild_after_embedding_conflict_says_why(tmp_path: Path, monkeypatch):
    """ChromaDB can raise on an EF conflict instead of returning the collection."""
    from chromadb.api.client import Client

    persist_dir = tmp_path / "idx"
    _seed_modernbert_collection(persist_dir)
    real_get_collection = Client.get_collection

    def conflicting_get_collection(self, *args, **kwargs):
        if kwargs.get("embedding_function") is not None:
            raise ValueError("Embedding function conflict")
        return real_get_collection(self, *args, **kwargs)

    monkeypatch.setattr(Client, "get_collection", conflicting_get_collection)

    indexer = Indexer(
        persist_directory=persist_dir, enable_persist=True, embedding_function="default"
    )
    assert indexer.recreated_reason == (
        "Index was built with 'modernbert'; rebuilding with 'default'."
    )
    assert indexer.collection.count() == 0


def test_auto_index_never_deletes_an_index_it_could_not_read(tmp_path: Path, monkeypatch):
    """One failed read (a locked database) is not "no index yet"."""
    from chromadb.api.client import Client

    persist_dir = tmp_path / "idx"
    _seed_modernbert_collection(persist_dir)
    real_get_collection = Client.get_collection
    calls = []

    def locked_once(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return real_get_collection(self, *args, **kwargs)

    monkeypatch.setattr(Client, "get_collection", locked_once)
    with pytest.raises(RuntimeError, match="left unchanged"):
        Indexer(persist_directory=persist_dir, enable_persist=True, allow_recreate=True)

    reopened = Indexer(persist_directory=persist_dir, enable_persist=True, allow_recreate=False)
    assert reopened.collection.count() == 1


def test_progress_counts_a_file_only_after_its_last_chunk(tmp_path: Path, monkeypatch):
    from click.testing import CliRunner

    from gptme_rag import cli as cli_mod

    docs = tmp_path / "docs"
    docs.mkdir()
    for i in range(60):
        (docs / f"{i:02}.md").write_text(f"note {i} " + "word " * 600)

    done = []

    def stop_inside_a_file(self, documents, **_kwargs):
        sources = [d.metadata["source"] for d in documents]
        files = list(dict.fromkeys(sources))
        cut = sources.index(files[50]) + 1  # 50 whole files and the first chunk of one more
        assert sources[cut] == files[50]
        done.append(files)
        yield cut
        yield len(sources) - cut

    monkeypatch.setattr(Indexer, "add_documents_progress", stop_inside_a_file)
    # Not through default_persist_dir: the option read that when the module was imported.
    result = CliRunner().invoke(
        cli_mod.cli, ["index", str(docs), "--persist-dir", str(tmp_path / "idx")]
    )
    assert result.exit_code == 0, result.output
    assert done
    assert "Indexed 50/60 files (10 files left)" in result.output


def test_other_model_on_a_default_index_says_to_drop_the_flag(tmp_path: Path):
    indexer = Indexer(persist_directory=tmp_path / "idx", enable_persist=True)
    # State after a read-only command asked for a different model.
    indexer.embedding_function = None
    indexer._stored_model_name = "default"
    with pytest.raises(RuntimeError, match="Leave out --embedding-function"):
        indexer.search("content")
