"""Mail without a Message-ID or with a broken sender must reach the agent.

Both were dropped at import with one line in the log and never tried again.
"""

from pathlib import Path

import pytest
from gptmail.lib import AgentEmail

DATE = "Date: Mon, 01 Jan 2024 10:00:00 +0000\n"
HEAD = "To: bob@example.com\n"


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentEmail:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("EMAIL_ALLOWLIST", "alice@example.com")
    monkeypatch.delenv("EMAIL_QUARANTINE_RECIPIENTS", raising=False)
    monkeypatch.delenv("AGENT_EMAIL_ALIASES", raising=False)
    for name in ("INBOX", "Sent"):
        for subdir in ("new", "cur", "tmp"):
            (tmp_path / "maildir" / name / subdir).mkdir(parents=True)
    monkeypatch.setenv("MAILDIR_INBOX", str(tmp_path / "maildir" / "INBOX"))
    monkeypatch.setenv("MAILDIR_SENT", str(tmp_path / "maildir" / "Sent"))
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "workspace" / "email" / folder).mkdir(parents=True)
    return AgentEmail(tmp_path / "workspace", "bob@example.com")


def _drop(agent: AgentEmail, name: str, text: str) -> None:
    (agent.external_maildir_inbox / "new" / name).write_bytes(text.encode())


def _sync(agent: AgentEmail) -> list[str]:
    fresh = AgentEmail(agent.workspace, "bob@example.com")
    fresh.sync_from_maildir("inbox")
    return sorted(m[0] for m in fresh.list_messages("inbox"))


def _unreplied(agent: AgentEmail) -> set[str]:
    return {
        u.subject for u in AgentEmail(agent.workspace, "bob@example.com").get_unreplied_emails()
    }


@pytest.mark.parametrize("header", ["", "Message-ID:\n", "Message-ID:  \n"])
def test_mail_without_id_is_imported_once(agent: AgentEmail, header: str) -> None:
    _drop(
        agent,
        "1",
        f"From: alice@example.com\n{HEAD}{DATE}{header}Subject: scan ready\n\nsee you\n",
    )

    first = _sync(agent)
    assert len(first) == 1
    assert _unreplied(agent) == {"scan ready"}
    assert "see you" in agent.read_message(first[0])

    # Neither the next run nor a lost sync state makes a second copy.
    assert _sync(agent) == first
    (agent.email_dir / ".sync_state_inbox.json").unlink()
    assert _sync(agent) == first


def test_same_text_delivered_twice_without_id_or_date_is_two_mails(agent: AgentEmail) -> None:
    for minute in ("01", "02"):
        _drop(
            agent,
            minute,
            f"Received: from printer; Mon, 01 Jan 2024 10:{minute}:00 +0000\n"
            f"From: alice@example.com\n{HEAD}Subject: paper jam\n\ntray 2\n",
        )
    assert len(_sync(agent)) == 2


UNDATED = f"From: alice@example.com\n{HEAD}Subject: disk full\n\n/var is 100%\n"


@pytest.mark.parametrize("same_run", [True, False])
def test_undated_text_delivered_twice_is_two_mails(agent: AgentEmail, same_run: bool) -> None:
    """A local script that writes to the maildir adds neither Date nor Received."""
    _drop(agent, "1704103200.1.host", UNDATED)
    if not same_run:
        assert len(_sync(agent)) == 1
    _drop(agent, "1704103260.2.host", UNDATED)

    both = _sync(agent)
    assert len(both) == 2
    assert _sync(agent) == both
    (agent.email_dir / ".sync_state_inbox.json").unlink()
    assert _sync(agent) == both


def test_undated_text_repeated_after_archiving_is_a_new_mail(agent: AgentEmail) -> None:
    _drop(agent, "1704103200.1.host", UNDATED)
    first = _sync(agent)
    stored = next((agent.email_dir / "inbox").glob("*.md"))
    stored.rename(agent.email_dir / "archive" / stored.name)

    _drop(agent, "1704103260.2.host", UNDATED)
    second = _sync(agent)
    assert len(second) == 1
    assert second != first


@pytest.mark.parametrize(
    "renamed",
    ["1704103200.1.host,U=7:2,S", "1704103200.1.host,U=9:2,", "1704103200.1.host;2,S"],
)
@pytest.mark.parametrize("lost_state", [True, False])
def test_renamed_undated_mail_stays_one_mail(
    agent: AgentEmail, renamed: str, lost_state: bool
) -> None:
    """Reading a mail or a new mbsync UID renames its file."""
    _drop(agent, "1704103200.1.host,U=7", UNDATED)
    first = _sync(agent)
    (agent.external_maildir_inbox / "new" / "1704103200.1.host,U=7").rename(
        agent.external_maildir_inbox / "cur" / renamed
    )
    if lost_state:
        (agent.email_dir / ".sync_state_inbox.json").unlink()
    assert _sync(agent) == first


def _forget_delivery(agent: AgentEmail) -> None:
    """Make the stored mail look like one from before the delivery was recorded."""
    for path in (agent.email_dir / "inbox").glob("*.md"):
        lines = path.read_text().split("\n")
        path.write_text("\n".join(x for x in lines if not x.startswith("X-Gptmail-Delivery")))


def test_undated_mail_missing_from_the_sync_state_stays_one_mail(agent: AgentEmail) -> None:
    """A sync that was stopped has stored the mail but not saved its state."""
    _drop(agent, "0", f"From: alice@example.com\n{HEAD}{DATE}Subject: other\n\nx\n")
    _sync(agent)
    state = agent.email_dir / ".sync_state_inbox.json"
    before = state.read_text()
    _drop(agent, "1704103200.1.host", UNDATED)
    both = _sync(agent)
    state.write_text(before)
    assert _sync(agent) == both


def test_sync_state_is_saved_when_one_file_replaces_another(agent: AgentEmail) -> None:
    _drop(agent, "0", f"From: alice@example.com\n{HEAD}{DATE}Subject: other\n\nx\n")
    _drop(agent, "keep", f"From: alice@example.com\n{HEAD}{DATE}Subject: keep\n\nx\n")
    _sync(agent)
    (agent.external_maildir_inbox / "new" / "0").unlink()
    _drop(agent, "1704103200.1.host", UNDATED)
    _sync(agent)
    assert "1704103200.1.host" in (agent.email_dir / ".sync_state_inbox.json").read_text()


@pytest.mark.parametrize("state", ["complete", "without it", "lost"])
def test_undated_mail_stored_by_an_older_version_stays_one_mail(
    agent: AgentEmail, state: str
) -> None:
    _drop(agent, "0", f"From: alice@example.com\n{HEAD}{DATE}Subject: other\n\nx\n")
    _sync(agent)
    path = agent.email_dir / ".sync_state_inbox.json"
    before = path.read_text()
    _drop(agent, "1704103200.1.host", UNDATED)
    both = _sync(agent)
    _forget_delivery(agent)
    if state == "without it":
        path.write_text(before)
    elif state == "lost":
        path.unlink()
    assert _sync(agent) == both


@pytest.mark.parametrize("order", [("inbox", "archive"), ("archive", "inbox")])
def test_undated_mail_in_inbox_and_all_mail_has_one_id(
    agent: AgentEmail, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, order: tuple[str, str]
) -> None:
    all_mail = tmp_path / "maildir" / "All"
    for subdir in ("new", "cur", "tmp"):
        (all_mail / subdir).mkdir(parents=True)
    monkeypatch.setenv("MAILDIR_ARCHIVE", str(all_mail))
    _drop(agent, "1704103200.1.host", UNDATED)
    (all_mail / "new" / "1704103200.7.host").write_text(UNDATED)

    for folder in order:
        AgentEmail(agent.workspace, "bob@example.com").sync_from_maildir(folder)
        if folder == "inbox" and order[0] == "inbox":  # archived before All Mail is read
            stored = next((agent.email_dir / "inbox").glob("*.md"))
            stored.rename(agent.email_dir / "archive" / stored.name)
    names = {p.name for f in order for p in (agent.email_dir / f).glob("*.md")}
    assert len(names) == 1


def test_undated_mail_keeps_the_id_it_was_stored_under(agent: AgentEmail) -> None:
    """Reply state is kept by ID: a new one would have the mail answered again."""
    _drop(agent, "1704103200.1.host", UNDATED)
    _sync(agent)
    names = [p.name for p in (agent.email_dir / "inbox").glob("*.md")]
    assert names == ["no-id-8e7443ebea67418b523567567ed98e7f_at_gptmail.invalid.md"]


@pytest.mark.parametrize("wildcard", [False, True])
@pytest.mark.parametrize(
    "sender",
    ["name@", "alice@example.com <name@>", '"alice@example.com" <x@', "alice@example.com, name@"],
)
def test_broken_sender_is_listed_but_never_trusted(
    agent: AgentEmail, monkeypatch: pytest.MonkeyPatch, sender: str, wildcard: bool
) -> None:
    if wildcard:
        monkeypatch.setenv("EMAIL_ALLOWLIST", "*")
    _drop(agent, "1", f"From: {sender}\n{HEAD}{DATE}Message-ID: <broken@x>\nSubject: hi\n\nhello\n")
    _drop(
        agent,
        "2",
        f"From: alice@example.com\n{HEAD}{DATE}Message-ID: <ok@x>\nSubject: ok\n\nhello\n",
    )

    assert _sync(agent) == ["<broken@x>", "<ok@x>"]
    assert _sync(agent) == ["<broken@x>", "<ok@x>"]
    stored = agent.read_message("<broken@x>")
    assert f"X-Original-From: {sender}\n" in stored
    assert "\nFrom: \n" in f"\n{stored}"
    assert _unreplied(agent) == {"ok"}


def test_broken_recipient_beside_the_agent_is_imported(agent: AgentEmail) -> None:
    _drop(
        agent,
        "1",
        f"From: alice@example.com\nTo: bob@example.com, name@\n{DATE}"
        "Message-ID: <to@x>\nSubject: to both\n\nhello\n",
    )
    assert _sync(agent) == ["<to@x>"]


def test_one_unreadable_mail_does_not_stop_the_others(
    agent: AgentEmail, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("1", "2", "3"):
        _drop(
            agent,
            name,
            f"From: alice@example.com\n{HEAD}{DATE}Message-ID: <m{name}@x>\nSubject: {name}\n\n{name}\n",
        )
    real = AgentEmail._is_duplicate_message

    def fails_for_two(self, message, folder):
        if message["Subject"] == "2":
            raise ValueError("unreadable")
        return real(self, message, folder)

    monkeypatch.setattr(AgentEmail, "_is_duplicate_message", fails_for_two)

    assert _sync(agent) == ["<m1@x>", "<m3@x>"]
    assert capsys.readouterr().out.count("Error processing") == 1
    assert _sync(agent) == ["<m1@x>", "<m3@x>"]
    assert "Error processing" not in capsys.readouterr().out
