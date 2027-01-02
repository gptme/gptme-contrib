"""Who imports gptme_rag from Python needs pip: pipx installs somewhere else."""

import sys

import pytest

import gptme_rag
from gptme_rag import _entry, _install
from gptme_rag._install import install_hint, library_hint
from gptme_rag.lexical import LexicalDependencyMissing, TfidfIndex


@pytest.mark.parametrize(
    ("name", "module"),
    [
        ("Indexer", "gptme_rag.indexing.indexer"),
        ("ContextAssembler", "gptme_rag.query.context_assembler"),
    ],
)
def test_a_class_without_its_dependencies(monkeypatch, name, module):
    monkeypatch.delitem(vars(gptme_rag), name, raising=False)
    monkeypatch.setitem(sys.modules, module, None)  # importing it now fails
    with pytest.raises(AttributeError) as error:
        getattr(gptme_rag, name)
    assert library_hint("full") in str(error.value)


def test_keyword_search_without_scikit_learn(monkeypatch):
    monkeypatch.setitem(sys.modules, "sklearn.feature_extraction.text", None)
    with pytest.raises(LexicalDependencyMissing) as error:
        TfidfIndex()._make_vectorizer()
    assert library_hint("lexical") in str(error.value)
    assert library_hint("lexical").startswith("pip install ")


@pytest.mark.parametrize("as_program", [False, True])
def test_a_model_that_needs_torch(monkeypatch, as_program):
    """The program and Python callers share this code, but not the install command."""
    embeddings = pytest.importorskip("gptme_rag.embeddings")
    monkeypatch.setattr(embeddings, "SentenceTransformer", None)
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    monkeypatch.setattr(_install, "running_as_program", False)
    if as_program:
        monkeypatch.setattr("gptme_rag.cli.main", lambda: None)
        _entry.main()
    hint = (install_hint if as_program else library_hint)("torch")
    with pytest.raises(ImportError) as error:
        embeddings._load_sentence_transformer_cls()
    assert hint in str(error.value)
    assert hint in str(embeddings.stored_model_error("Cannot search", "some-model", None))
