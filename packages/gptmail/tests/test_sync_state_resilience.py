"""Sync state must survive an absent maildir and a malformed state file.

Regressions for gptme/gptme-contrib#3783 and gptme/gptme-contrib#3785.
"""

import shutil
from pathlib import Path

import pytest
from gptmail.lib import AgentEmail


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentEmail:
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "email" / folder).mkdir(parents=True)
    monkeypatch.setenv("EMAIL_ALLOWLIST", "friend@example.com")
    agent = AgentEmail(tmp_path, "bob@example.com")
    maildir = tmp_path / "maildir"
    for subdir in ("cur", "new", "tmp"):
        (maildir / subdir).mkdir(parents=True)
    agent.external_maildir_folders["inbox"] = maildir
    for n in (1, 2):
        (maildir / "new" / f"{n}.host").write_text(
            "From: Friend <friend@example.com>\n"
            "To: bob@example.com\n"
            f"Subject: s{n}\n"
            "Date: Fri, 11 Dec 2026 03:00:00 +0000\n"
            f"Message-ID: <m{n}@example.com>\n\n"
            f"body {n}\n"
        )
    return agent


def _unreplied(agent: AgentEmail) -> list[str]:
    return [e.message_id for e in agent.get_unreplied_emails()]


@pytest.mark.parametrize("missing", [("cur", "new"), ("new",)])
@pytest.mark.parametrize("leave_empty_dirs", [False, True])
def test_absent_maildir_does_not_resurrect_archived_mail(
    agent: AgentEmail, tmp_path: Path, missing: tuple[str, ...], leave_empty_dirs: bool
) -> None:
    maildir = agent.external_maildir_folders["inbox"]
    agent.sync_from_maildir("inbox")
    agent.archive("<m1@example.com>")

    away = tmp_path / "away"
    away.mkdir()
    for subdir in missing:
        shutil.move(maildir / subdir, away / subdir)
        if leave_empty_dirs:
            (maildir / subdir).mkdir()
    agent.sync_from_maildir("inbox")
    assert agent._load_sync_state("inbox") == {"1.host", "2.host"}

    for subdir in missing:
        if leave_empty_dirs:
            (maildir / subdir).rmdir()
        shutil.move(away / subdir, maildir / subdir)
    agent.sync_from_maildir("inbox")
    assert _unreplied(agent) == ["<m2@example.com>"]


def test_one_missing_subdir_keeps_state(agent: AgentEmail) -> None:
    """cur/ still lists a message, so the listing is not empty, only partial."""
    maildir = agent.external_maildir_folders["inbox"]
    agent.sync_from_maildir("inbox")
    (maildir / "new" / "1.host").rename(maildir / "cur" / "1.host:2,S")
    shutil.rmtree(maildir / "new")
    agent.sync_from_maildir("inbox")
    assert agent._load_sync_state("inbox") == {"1.host", "2.host"}


def test_deleted_message_is_still_pruned(agent: AgentEmail) -> None:
    maildir = agent.external_maildir_folders["inbox"]
    agent.sync_from_maildir("inbox")
    (maildir / "new" / "1.host").unlink()
    agent.sync_from_maildir("inbox")
    assert agent._load_sync_state("inbox") == {"2.host"}


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"null",
        b"[]",
        b'{"processed_files": null}',
        b'{"processed_files": "1.host"}',
        b'{"processed_files": [1, "1.host"]}',
        b'{"processed_files": [["1.host"]]}',
        b"\xff\xfe",
    ],
)
def test_malformed_sync_state_is_replaced(agent: AgentEmail, content: bytes) -> None:
    agent._get_sync_state_path("inbox").write_bytes(content)
    agent.sync_from_maildir("inbox")
    assert sorted(_unreplied(agent)) == ["<m1@example.com>", "<m2@example.com>"]
    assert agent._load_sync_state("inbox") == {"1.host", "2.host"}
