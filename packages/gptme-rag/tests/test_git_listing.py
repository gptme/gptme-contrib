"""Tests for git ls-files path handling in Indexer._get_valid_files."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from gptme_rag.indexing.indexer import Indexer


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_get_valid_files_includes_non_ascii_names_in_git_repo(tmp_path):
    """git ls-files -z must preserve non-ASCII filenames when core.quotepath=true."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "core.quotepath", "true"], check=True)

    tracked = repo / "café.py"
    tracked.write_text("print('hello')\n", encoding="utf-8")
    plain = repo / "plain.py"
    plain.write_text("print('plain')\n", encoding="utf-8")
    nested_dir = repo / "données"
    nested_dir.mkdir()
    nested = nested_dir / "résumé.txt"
    nested.write_text("summary\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)

    # Also test an untracked non-ASCII file (--others --exclude-standard).
    untracked = repo / "naïve.md"
    untracked.write_text("# Notes\n", encoding="utf-8")

    indexer = Indexer.__new__(Indexer)
    files = indexer._get_valid_files(repo, "**/*.*", 100_000)
    names = {p.name for p in files}

    assert "plain.py" in names
    assert "café.py" in names
    assert "résumé.txt" in names
    assert "naïve.md" in names
