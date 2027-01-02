"""Who imports gptme_rag from Python needs pip: pipx installs somewhere else."""

import sys

import pytest

import gptme_rag
from gptme_rag._install import library_hint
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
