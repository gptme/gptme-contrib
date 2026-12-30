"""Default chunks must not be longer than what the embedding model reads."""

from pathlib import Path
from types import SimpleNamespace

import gptme_rag.indexing.indexer as indexer_module
import pytest
from gptme_rag.indexing.indexer import Indexer

# What sentence-transformers reports as max_seq_length for these models.
LIMITS = {"all-MiniLM-L6-v2": 256, "all-mpnet-base-v2": 384, "org/long-model": 8192}


class _FakeSentenceTransformer:
    is_msmarco = False

    def __init__(self, model_name: str, device: str = "cpu"):
        self.model_name = model_name
        self.model = SimpleNamespace(max_seq_length=LIMITS[model_name])

    @staticmethod
    def name() -> str:
        return "fake-sentence-transformer"

    @staticmethod
    def is_legacy() -> bool:
        return False

    def __call__(self, input):
        return [[0.5] * 8 for _ in input]

    def embed_query(self, input):
        return self(input)


@pytest.fixture(autouse=True)
def _fake_models(monkeypatch):
    monkeypatch.setattr(
        indexer_module, "GenericSentenceTransformerEmbedding", _FakeSentenceTransformer
    )


@pytest.mark.parametrize(("name", "expected"), [("minilm", (160, 32)), ("mpnet", (240, 48))])
def test_new_index_and_auto_reuse_get_the_same_fitting_default(
    tmp_path: Path, name: str, expected: tuple[int, int]
):
    created = Indexer(persist_directory=tmp_path, enable_persist=True, embedding_function=name)
    assert (created.chunk_size, created.chunk_overlap) == expected

    reused = Indexer(persist_directory=tmp_path, enable_persist=True, embedding_function="auto")
    assert isinstance(reused.embedding_function, _FakeSentenceTransformer)
    assert (reused.chunk_size, reused.chunk_overlap) == expected
    assert (reused.processor.chunk_size, reused.processor.chunk_overlap) == expected


def test_explicit_values_win(tmp_path: Path):
    Indexer(persist_directory=tmp_path, enable_persist=True, embedding_function="minilm")
    reused = Indexer(
        persist_directory=tmp_path,
        enable_persist=True,
        embedding_function="auto",
        chunk_size=300,
        chunk_overlap=10,
    )
    assert (reused.chunk_size, reused.chunk_overlap) == (300, 10)


def test_model_with_a_long_input_keeps_the_large_default():
    model = _FakeSentenceTransformer("org/long-model")
    assert indexer_module.sentence_transformer_chunks(model, None, None) == (1000, 200)
