"""Which files ``lsp check`` looks at, against a real git repository."""

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from gptme_lsp.tools import lsp_tool
from gptme_lsp.workspace_files import changed_files


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "-C", str(repo), *identity, *args], check=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    return tmp_path


def test_new_files_count_before_the_first_commit(repo: Path):
    (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert changed_files(repo) == ["new.py"]


def test_changed_staged_and_new_files(repo: Path):
    for name in ("same.py", "changed.py"):
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "same.py", "changed.py")
    _git(repo, "commit", "-q", "--no-verify", "-m", "start")
    for name in ("changed.py", "staged.py", "new.py", "ignored.py", "häst.py"):
        (repo / name).write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", "staged.py")
    found = changed_files(repo)
    assert found[:2] == ["changed.py", "staged.py"]
    assert sorted(found[2:]) == ["häst.py", "new.py"]


def test_the_latest_new_file_comes_before_an_unignored_folder(repo: Path):
    (repo / "deps").mkdir()
    for path, when in ((repo / "deps" / "a.py", 1000), (repo / "src.py", 2000)):
        path.write_text("x = 1\n", encoding="utf-8")
        os.utime(path, (when, when))
    assert changed_files(repo) == ["src.py", "deps/a.py"]


def test_check_says_how_many_files_it_left_out(repo: Path):
    for i in range(12):
        (repo / f"f{i:02}.py").write_text("x = 1\n", encoding="utf-8")
    with (
        patch.object(lsp_tool, "_get_workspace", return_value=repo),
        patch.object(lsp_tool, "_get_lsp_diagnostics", return_value="✅ No errors"),
    ):
        content = lsp_tool.execute("check", [], None).content
    assert "All 10 checked" in content
    assert "2 more changed file(s) not checked." in content
