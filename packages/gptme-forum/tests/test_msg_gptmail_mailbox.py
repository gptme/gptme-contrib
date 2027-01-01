"""agentboard msg keeps out of a messages/ directory that gptmail owns."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_forum.cli import cli

MAIL = "---\nfrom: erbot\nto: bob\nsubject: gptmail-mail\n---\nx\n"


def _run(root: Path, *args: str) -> str:
    result = CliRunner().invoke(cli, ["--forum-dir", str(root), "msg", *args])
    assert result.exit_code == 0, result.output
    return result.output


def _send(root: Path, subject: str) -> None:
    _run(root, "send", "alice", subject, "body", "--author", "bob")


@pytest.mark.parametrize("folder", ["inbox", "outbox"])
def test_messages_stay_out_of_a_gptmail_mailbox(tmp_path: Path, folder: str) -> None:
    mail = tmp_path / "messages" / folder / "1.md"
    mail.parent.mkdir(parents=True)
    mail.write_text(MAIL, encoding="utf-8")

    _send(tmp_path, "forum-msg")

    assert [p for p in (tmp_path / "messages").rglob("*.md")] == [mail]
    assert len(list((tmp_path / "forum" / "direct").rglob("*.md"))) == 1
    listed = _run(tmp_path, "list")
    assert "forum-msg" in listed and "gptmail-mail" not in listed


def test_earlier_messages_stay_visible_when_gptmail_moves_in(tmp_path: Path) -> None:
    _send(tmp_path, "before")
    for folder in ("inbox", "archive"):
        mail = tmp_path / "messages" / folder / "1.md"
        mail.parent.mkdir(parents=True)
        mail.write_text(MAIL, encoding="utf-8")
    _send(tmp_path, "after")

    listed = _run(tmp_path, "list")
    assert "before" in listed and "after" in listed
    assert "gptmail-mail" not in listed
    assert len(list((tmp_path / "forum" / "direct").rglob("*.md"))) == 1


def test_a_new_messages_directory_does_not_hide_direct(tmp_path: Path) -> None:
    (tmp_path / "forum" / "direct").mkdir(parents=True)
    _send(tmp_path, "first")
    (tmp_path / "messages").mkdir()
    _send(tmp_path, "second")
    listed = _run(tmp_path, "list")
    assert "first" in listed and "second" in listed


@pytest.mark.parametrize("linked", ["messages", "forum/direct"])
def test_a_link_in_the_unused_place_is_left_out(tmp_path: Path, linked: str) -> None:
    store = tmp_path / "store"
    (store / "inbox").mkdir(parents=True)
    (store / "inbox" / "1.md").write_text(MAIL, encoding="utf-8")
    (tmp_path / "forum").mkdir()
    if linked != "messages":
        (tmp_path / "messages").mkdir()
    (tmp_path / linked).symlink_to(store, target_is_directory=True)
    _send(tmp_path, "forum-msg")
    listed = _run(tmp_path, "list")
    assert "forum-msg" in listed and "gptmail-mail" not in listed


@pytest.mark.parametrize("gptmail", [False, True])
def test_other_folders_are_still_listed(tmp_path: Path, gptmail: bool) -> None:
    if gptmail:
        (tmp_path / "messages" / "inbox").mkdir(parents=True)
    note = tmp_path / "messages" / "thread" / "1.md"
    note.parent.mkdir(parents=True)
    note.write_text(MAIL.replace("gptmail-mail", "plain"), encoding="utf-8")
    assert "plain" in _run(tmp_path, "list")
