"""A command that failed, wholly or in part, must not exit with 0 or claim success."""

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner, Result

from gptmail import agent_cli
from gptmail.cli import cli
from gptmail.lib import AgentEmail, UnrepliedEmail

MAIL = b"From: bo@example.com\nTo: ada@example.com\nSubject: Hi\nMessage-ID: <1@example.com>\n\nHello\n"


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "workspace"
    for name in ("inbox", "sent", "archive", "drafts", "filters"):
        (root / "email" / name).mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name in ("GIT_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_EMAIL", "ada@example.com")
    monkeypatch.chdir(root)
    agent_cli._repo_root.cache_clear()
    yield root
    agent_cli._repo_root.cache_clear()


@pytest.fixture
def maildir(tmp_path: Path) -> Path:
    root = tmp_path / "maildir"
    for name in ("cur", "new", "tmp"):
        (root / name).mkdir(parents=True)
    (root / "cur" / "1:2,S").write_bytes(MAIL)
    return root


def run(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args))


def test_import_of_a_good_maildir_exits_with_0(workspace: Path, maildir: Path) -> None:
    result = run("import-maildir", str(maildir), "archive")

    assert result.exit_code == 0, result.output
    assert len(list((workspace / "email" / "archive").glob("*.md"))) == 1


def test_import_from_a_missing_folder(tmp_path: Path) -> None:
    result = run("import-maildir", str(tmp_path / "nope"), "archive")

    assert result.exit_code == 1
    assert "does not exist" in result.output


def test_import_from_a_folder_that_is_no_maildir(maildir: Path) -> None:
    """One level too high used to report "Success: 0" and exit with 0."""
    result = run("import-maildir", str(maildir.parent), "archive")

    assert result.exit_code == 1
    assert "is not a maildir" in result.output


def test_import_with_one_unreadable_message(workspace: Path, maildir: Path) -> None:
    (maildir / "new" / "2").write_bytes(b"\nno headers\n")

    result = run("import-maildir", str(maildir), "archive")

    assert result.exit_code == 1
    assert "Success: 1, Failed: 1" in result.output
    assert len(list((workspace / "email" / "archive").glob("*.md"))) == 1


@pytest.mark.parametrize("command", ["export", "import", "sync"])
def test_an_unknown_folder(command: str, maildir: Path) -> None:
    args = {
        "export": ("export-maildir", "nope", str(maildir)),
        "import": ("import-maildir", str(maildir), "nope"),
        "sync": ("sync-maildir", "nope"),
    }[command]

    result = run(*args)

    assert result.exit_code == 1
    assert "Unknown folder" in result.output
    assert "Sync complete" not in result.output


def test_export_exits_with_0(tmp_path: Path) -> None:
    result = run("export-maildir", "all", str(tmp_path / "out"))

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("returncode", [0, 1])
def test_process_unreplied_counts_only_what_worked(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    path = workspace / "email" / "inbox" / "1.md"
    path.write_text("x")
    mail = UnrepliedEmail(
        message_id="<1@example.com>",
        subject="Hi",
        sender="bo@example.com",
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        folder="inbox",
        path=path,
    )
    monkeypatch.setattr(AgentEmail, "get_unreplied_emails", lambda self, folders=None: [mail])
    real_run = subprocess.run

    def fake_gptme(cmd: list[str], **kwargs: object) -> object:
        if cmd[0] != "gptme":
            return real_run(cmd, **kwargs)
        return SimpleNamespace(returncode=returncode, stderr="boom")

    monkeypatch.setattr(subprocess, "run", fake_gptme)

    result = run("process-unreplied")

    assert result.exit_code == returncode, result.output
    assert f"Processed {1 - returncode} unreplied emails." in result.output
