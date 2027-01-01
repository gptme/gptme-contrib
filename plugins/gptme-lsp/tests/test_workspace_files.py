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
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A developer's global git config (core.excludesFile, signing) must not
    # change which files these repositories report.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    # Git also reads a default ignore file from $XDG_CONFIG_HOME/git/ignore.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    _git(tmp_path, "init", "-q")
    return tmp_path


def test_new_files_count_before_the_first_commit(repo: Path):
    (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert changed_files(repo) == (["new.py"], False)


def test_changed_staged_and_new_files(repo: Path):
    for name in ("same.py", "changed.py"):
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "same.py", "changed.py")
    _git(
        repo, "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", "start"
    )
    for name in ("changed.py", "staged.py", "new.py", "ignored.py", "häst.py"):
        (repo / name).write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", "staged.py")
    found, _ = changed_files(repo)
    assert found[:2] == ["changed.py", "staged.py"]
    assert sorted(found[2:]) == ["häst.py", "new.py"]


def test_the_latest_new_file_comes_before_an_unignored_folder(repo: Path):
    (repo / "deps").mkdir()
    for path, when in ((repo / "deps" / "a.py", 1000), (repo / "src.py", 2000)):
        path.write_text("x = 1\n", encoding="utf-8")
        os.utime(path, (when, when))
    assert changed_files(repo) == (["src.py", "deps/a.py"], False)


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


def test_files_no_server_answers_for_do_not_use_up_the_cap(repo: Path):
    (repo / "src.py").write_text("x = 1\n", encoding="utf-8")
    os.utime(repo / "src.py", (1000, 1000))
    (repo / "node_modules").mkdir()
    for i in range(12):
        path = repo / "node_modules" / f"m{i:02}.js"
        path.write_text("x = 1\n", encoding="utf-8")
        os.utime(path, (2000 + i, 2000 + i))

    def diagnostics(file: Path, workspace: Path | None = None) -> str | None:
        return "✅ No errors" if file.suffix == ".py" else None

    with (
        patch.object(lsp_tool, "_get_workspace", return_value=repo),
        patch.object(lsp_tool, "_get_lsp_diagnostics", side_effect=diagnostics),
    ):
        content = lsp_tool.execute("check", [], None).content
    assert "All 1 checked" in content


def test_files_no_server_is_installed_for_are_not_reported_as_left_out(repo: Path):
    for i in range(10):
        path = repo / f"f{i:02}.py"
        path.write_text("x = 1\n", encoding="utf-8")
        os.utime(path, (2000 + i, 2000 + i))
    (repo / "node_modules").mkdir()
    for i in range(30):
        path = repo / "node_modules" / f"m{i:02}.js"
        path.write_text("x = 1\n", encoding="utf-8")
        os.utime(path, (1000, 1000))

    def diagnostics(file: Path, workspace: Path | None = None) -> str | None:
        return "✅ No errors" if file.suffix == ".py" else None

    with (
        patch.object(lsp_tool, "_get_workspace", return_value=repo),
        patch.object(lsp_tool, "_get_lsp_diagnostics", side_effect=diagnostics),
        patch.object(lsp_tool.shutil, "which", return_value=None),
    ):
        content = lsp_tool.execute("check", [], None).content
    assert "All 10 checked" in content
    assert "not checked" not in content


def test_a_file_removed_after_listing_does_not_lose_the_others(repo: Path):
    for name in ("a.py", "gone.py"):
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    real_lstat = Path.lstat

    def lstat(self: Path, *args, **kwargs):
        if self.name == "gone.py":
            raise FileNotFoundError(self)
        return real_lstat(self, *args, **kwargs)

    with patch.object(Path, "lstat", lstat):
        files, incomplete = changed_files(repo)
        assert sorted(files) == ["a.py", "gone.py"]
        assert not incomplete


def test_a_slow_listing_of_new_files_keeps_the_tracked_ones(repo: Path):
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "a.py")
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if "ls-files" in cmd:
            raise subprocess.TimeoutExpired(cmd, 10)
        return real_run(cmd, *args, **kwargs)

    with patch.object(subprocess, "run", run):
        assert changed_files(repo) == (["a.py"], True)


def test_check_says_when_the_listing_of_new_files_failed(repo: Path):
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    with (
        patch.object(lsp_tool, "_get_workspace", return_value=repo),
        patch.object(lsp_tool, "changed_files", return_value=([], True)),
    ):
        content = lsp_tool.execute("check", [], None).content
    assert "No changed files with LSP support" in content
    assert "failed or timed out" in content


def test_a_folder_that_is_not_a_repository_is_incomplete(tmp_path: Path):
    assert changed_files(tmp_path) == ([], True)
