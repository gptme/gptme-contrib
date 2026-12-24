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


@pytest.mark.parametrize("git", [True, False])
def test_get_valid_files_refuses_symlinks_that_leave_the_tree(tmp_path, git):
    """Only links whose target is inside the scanned directory are followed."""
    if git and shutil.which("git") is None:
        pytest.skip("git not installed")
    secret = tmp_path / "secret.md"
    secret.write_text("SUPERSECRET\n")
    # A sibling sharing the root's name as a prefix must not count as inside it.
    sibling = tmp_path / "repo-private"
    sibling.mkdir()
    (sibling / "plan.md").write_text("private\n")

    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    note = repo / "docs" / "note.md"
    note.write_text("hello\n")
    (repo / "escape.md").symlink_to(secret)
    (repo / "sibling.md").symlink_to(sibling / "plan.md")
    (repo / "alias.md").symlink_to(note)
    if git:
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)

    indexer = Indexer.__new__(Indexer)
    expected = {note.resolve()}
    assert indexer._get_valid_files(repo, "**/*.md") == expected

    # A root that is itself a link is what the caller asked for.
    root_link = tmp_path / "repo-link"
    root_link.symlink_to(repo, target_is_directory=True)
    assert indexer._get_valid_files(root_link, "**/*.md") == expected
    # So is a single file passed by name.
    assert indexer._get_valid_files(repo / "escape.md") == {secret.resolve()}


def test_get_valid_files_falls_back_to_glob_without_a_git_executable(tmp_path, monkeypatch):
    """A missing git binary raises FileNotFoundError, not CalledProcessError."""
    (tmp_path / "note.md").write_text("hello\n")

    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr("gptme_rag.indexing.indexer.subprocess.run", no_git)

    indexer = Indexer.__new__(Indexer)
    assert indexer._get_valid_files(tmp_path, "**/*.md") == {(tmp_path / "note.md").resolve()}


@pytest.mark.parametrize("git", [True, False])
def test_get_valid_files_follows_links_only_to_selected_files(tmp_path, git):
    """Chunks are stored under the target, so an alias must not select a file alone."""
    if git and shutil.which("git") is None:
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    payload = repo / "payload.txt"
    payload.write_text("does not match the pattern\n")
    ignored = repo / "secret.md"
    ignored.write_text("ignored\n")
    (repo / ".gitignore").write_text("secret.md\n")
    (repo / "a.md").symlink_to(payload)
    (repo / "b.md").symlink_to(payload)
    (repo / "c.md").symlink_to(ignored)
    if git:
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)

    indexer = Indexer.__new__(Indexer)

    assert indexer._get_valid_files(repo, "**/*.md") == set()


@pytest.mark.parametrize("target_dir, gitignore", [("private", "private/\n"), ("real", "")])
def test_get_valid_files_checks_targets_behind_linked_directories(tmp_path, target_dir, gitignore):
    """An explicit pattern segment walks a directory link; its files are not links."""
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / target_dir).mkdir()
    (repo / target_dir / "x.md").write_text("reached through a linked directory\n")
    (repo / ".gitignore").write_text(gitignore)
    (repo / "docs" / "linkdir").symlink_to(repo / target_dir, target_is_directory=True)

    indexer = Indexer.__new__(Indexer)

    assert indexer._get_valid_files(repo, "docs/linkdir/*.md") == set()


@pytest.mark.parametrize("git", [False, True])
def test_get_valid_files_skips_non_utf8_names(tmp_path, git):
    """A name that cannot be decoded to UTF-8 must not abort the whole directory."""
    import os

    if git and shutil.which("git") is None:
        pytest.skip("git not installed")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "good.txt").write_text("good content\n")
    bad = os.path.join(os.fsencode(repo), b"caf\xe9.txt")
    try:
        with open(bad, "wb") as f:
            f.write(b"latin one name")
        # A link whose *target* has an undecodable name must not leak through.
        (repo / "link.txt").symlink_to(os.fsdecode(bad))
    except OSError as e:  # e.g. APFS rejects non-UTF-8 names (EILSEQ)
        pytest.skip(f"filesystem rejects non-UTF-8 names: {e}")
    if "\udce9" not in os.fsdecode(bad):
        pytest.skip("non-UTF-8 locale: fsdecode yields an encodable name")
    if git:
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)

    indexer = Indexer.__new__(Indexer)
    files = indexer._get_valid_files(repo, "**/*.*")

    names = {p.name for p in files}
    assert "good.txt" in names
    assert all("\udce9" not in str(p) for p in files)
