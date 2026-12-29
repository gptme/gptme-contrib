"""Dependency contracts for lightweight hooks and existing dense consumers."""

from pathlib import Path

try:
    import tomllib
except ImportError:
    import tomli as tomllib


METADATA = Path(__file__).parents[1] / "pyproject.toml"


def test_base_install_is_lesson_matcher_only():
    project = tomllib.loads(METADATA.read_text())["project"]
    assert project["dependencies"] == ["regex>=2024.11.6"]


def test_dense_and_existing_extras_keep_their_runtime():
    extras = tomllib.loads(METADATA.read_text())["project"]["optional-dependencies"]
    assert "chromadb>=1.0" in extras["full"]
    assert "tokenizers<1.0" in extras["full"]
    assert "tiktoken>=0.7" in extras["full"]
    assert all(not dep.startswith("sentence-transformers") for dep in extras["full"])
    assert "gptme-rag[full]" in extras["torch"]
    assert "sentence-transformers>=3.3.1" in extras["torch"]
    assert "gptme-rag[full]" in extras["mcp"]
    for consumer in ("test", "dev"):
        assert "gptme-rag[torch]" in extras[consumer]
    # Document imports DocumentProcessor at module scope, which needs tiktoken.
    assert "tiktoken>=0.7" in extras["lexical"]
    assert "scikit-learn>=1.3" in extras["lexical"]


def _run_entry(monkeypatch, missing: str):
    """Run gptme_rag._entry.main with `.cli` failing to import `missing`."""
    import builtins
    import importlib

    import pytest

    entry = importlib.import_module("gptme_rag._entry")
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 1 and name == "cli":
            raise ModuleNotFoundError(f"No module named {missing!r}", name=missing)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    return entry, pytest


def test_entry_explains_missing_full_extra(monkeypatch):
    entry, pytest = _run_entry(monkeypatch, "chromadb")
    with pytest.raises(SystemExit) as exc:
        entry.main()
    assert "gptme-rag[full]" in str(exc.value.code)


def test_entry_keeps_traceback_for_missing_submodule_of_installed_package(monkeypatch):
    """pathspec<1.0 lacks pathspec.patterns.gitignore: a version problem, not a missing extra."""
    entry, pytest = _run_entry(monkeypatch, "pathspec.patterns.gitignore")
    with pytest.raises(ModuleNotFoundError):
        entry.main()
