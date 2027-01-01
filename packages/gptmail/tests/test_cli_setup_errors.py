"""A workspace that isn't set up gives one readable error, not a traceback."""

import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptmail import agent_cli
from gptmail.cli import cli

FOLDERS = ["inbox", "sent", "archive", "drafts", "filters"]


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty folder outside any repository, with no address configured."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("GIT_DIR", "GIT_WORK_TREE", "AGENT_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    agent_cli._repo_root.cache_clear()
    yield tmp_path
    agent_cli._repo_root.cache_clear()


def _git_init(folder: Path) -> None:
    subprocess.run(["git", "init", "-q", str(folder)], check=True)


def _error(args: list[str], exit_code: int) -> str:
    result = CliRunner().invoke(cli, args)
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == exit_code
    return result.output


# check-unreplied is the one that matters most: its exit code 1 means "mail found".
@pytest.mark.parametrize(
    "args",
    [
        ["check-unreplied"],
        ["list"],
        ["compose", "a@b.c", "Hi", "x"],
        ["send", "message-id"],
        ["read", "message-id"],
        ["reply", "message-id", "x"],
        ["archive", "message-id"],
        ["thread", "message-id"],
        ["mark-no-reply", "message-id"],
        ["list-completed"],
        ["sync-maildir"],
        ["process-unreplied", "--dry-run"],
        ["check-completion-status", "message-id"],
        ["export-maildir", "inbox", "destination"],
        ["import-maildir", "source", "inbox"],
        ["check-complexity"],
        ["forward-untrusted", "--dry-run"],
    ],
)
def test_outside_a_repository(folder: Path, args: list[str]) -> None:
    # Capture the real process's stderr, including any inherited by git.
    result = subprocess.run(
        [sys.executable, "-m", "gptmail.cli", *args],
        cwd=folder,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == (
        "Error: gptmail works on the email/ folder of a git repository. "
        "Run it inside your workspace.\n"
    )


def test_without_an_address(folder: Path) -> None:
    _git_init(folder)
    assert "Set AGENT_EMAIL" in _error(["check-unreplied"], 2)


def test_every_missing_folder_is_named_at_once(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_init(folder)
    monkeypatch.setenv("AGENT_EMAIL", "ada@example.com")
    (folder / "email" / "sent").mkdir(parents=True)
    assert "missing in" in (output := _error(["check-unreplied"], 2))
    assert "inbox, archive, drafts, filters" in output


def test_a_set_up_workspace_still_works(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_init(folder)
    monkeypatch.setenv("AGENT_EMAIL", "ada@example.com")
    for name in FOLDERS:
        (folder / "email" / name).mkdir(parents=True)
    result = CliRunner().invoke(cli, ["check-unreplied"])
    assert (result.exit_code, result.exception) == (0, None)
    assert "No unreplied emails found." in result.output


def test_agent_messages_outside_a_repository(folder: Path) -> None:
    assert "Not in a git repository" in _error(["agent", "list"], 1)
