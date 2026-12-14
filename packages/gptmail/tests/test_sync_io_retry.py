"""Transient maildir I/O failures must not permanently consume a message."""

import errno
from pathlib import Path

import pytest
from gptmail import lib
from gptmail.lib import AgentEmail

RAW = (
    "From: Friend <friend@example.com>\n"
    "To: bob@example.com\n"
    "Subject: Retry import\n"
    "Date: Fri, 11 Dec 2026 03:00:00 +0000\n"
    "Message-ID: <retry@example.com>\n\n"
    "Please do not lose this message.\n"
)


@pytest.fixture
def maildir_agent(tmp_path: Path) -> tuple[AgentEmail, Path, Path]:
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "email" / folder).mkdir(parents=True)
    agent = AgentEmail(tmp_path, "bob@example.com")
    maildir = tmp_path / "maildir"
    for subdir in ("cur", "new", "tmp"):
        (maildir / subdir).mkdir(parents=True)
    source = maildir / "new" / "1700000000.1.host"
    source.write_text(RAW)
    agent.external_maildir_folders["inbox"] = maildir
    imported = agent.email_dir / "inbox" / agent._format_filename("<retry@example.com>")
    return agent, source, imported


def test_rename_between_listing_and_read_is_retried(
    maildir_agent: tuple[AgentEmail, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, source, imported = maildir_agent
    original_read = Path.read_bytes
    renamed = source.parent.parent / "cur" / (source.name + ":2,S")

    def rename_then_read(path: Path) -> bytes:
        if path == source:
            path.rename(renamed)
        return original_read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", rename_then_read)
        agent.sync_from_maildir("inbox")

    assert renamed.exists()
    assert not imported.exists()
    assert source.name not in agent._load_sync_state("inbox")
    agent.sync_from_maildir("inbox")
    assert "Please do not lose this message." in imported.read_text()
    assert source.name in agent._load_sync_state("inbox")


def test_disk_full_during_import_is_retried(
    maildir_agent: tuple[AgentEmail, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, source, imported = maildir_agent
    original_write = lib.write_private_text

    def disk_full(path: Path, text: str) -> None:
        if path == imported:
            raise OSError(errno.ENOSPC, "No space left on device")
        original_write(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(lib, "write_private_text", disk_full)
        agent.sync_from_maildir("inbox")

    assert not imported.exists()
    assert source.name not in agent._load_sync_state("inbox")
    agent.sync_from_maildir("inbox")
    assert "Please do not lose this message." in imported.read_text()
    assert source.name in agent._load_sync_state("inbox")


def test_missing_message_id_remains_permanently_processed(
    maildir_agent: tuple[AgentEmail, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    agent, source, imported = maildir_agent
    source.write_text(RAW.replace("Message-ID: <retry@example.com>\n", ""))

    agent.sync_from_maildir("inbox")

    assert not imported.exists()
    assert source.name in agent._load_sync_state("inbox")
    capsys.readouterr()
    agent.sync_from_maildir("inbox")
    assert "No Message-ID" not in capsys.readouterr().out


def test_overlong_message_id_is_not_retried_forever(
    maildir_agent: tuple[AgentEmail, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    agent, source, _ = maildir_agent
    source.write_text(RAW.replace("<retry@example.com>", "<" + "a" * 300 + "@x>"))

    agent.sync_from_maildir("inbox")

    assert source.name in agent._load_sync_state("inbox")
    assert "File name too long" in capsys.readouterr().out
    agent.sync_from_maildir("inbox")
    assert "File name too long" not in capsys.readouterr().out
