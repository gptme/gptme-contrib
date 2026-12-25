"""A mail finished by an overlapping run is not processed again (gptme/gptme-contrib#3781)."""

from pathlib import Path

import pytest
from gptmail import watcher
from gptmail.lib import AgentEmail

A, B = "<a@example.com>", "<b@example.com>"


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentEmail:
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "email" / folder).mkdir(parents=True)
    monkeypatch.setenv("EMAIL_ALLOWLIST", "friend@example.com")
    monkeypatch.setenv("AGENT_EMAIL", "bob@example.com")
    agent = AgentEmail(tmp_path, "bob@example.com")
    for hour, message_id in enumerate((A, B)):
        (agent.email_dir / "inbox" / agent._format_filename(message_id)).write_text(
            f"Message-ID: {message_id}\n"
            "From: Friend <friend@example.com>\n"
            "To: bob@example.com\n"
            f"Date: Fri, 11 Dec 2026 0{hour}:00:00 +0000\n"
            "Subject: hi\n\nBody\n"
        )
    return agent


def _finish(agent: AgentEmail, message_id: str, how: str) -> None:
    if how == "replied":
        agent._mark_replied(message_id, "<reply@example.com>")
    elif how == "no-reply":
        agent._mark_no_reply_needed(message_id, "nothing to do")
    else:
        # Sent by a route that never reached the tracker.
        (agent.email_dir / "sent" / "reply.md").write_text(
            f"Message-ID: <reply@example.com>\nIn-Reply-To: {message_id}\n\nBody\n"
        )


@pytest.mark.parametrize("how", ["replied", "no-reply", "sent-file"])
def test_mail_finished_while_the_run_was_busy_is_skipped(agent: AgentEmail, how: str) -> None:
    handled: list[str] = []

    def callback(message_id: str, subject: str, sender: str) -> None:
        handled.append(message_id)
        # Another run takes B's lock, finishes it and releases it meanwhile.
        _finish(agent, B, how)

    assert agent.process_unreplied_emails(callback) == 1
    assert handled == [A]


def test_mail_nobody_finished_is_still_processed(agent: AgentEmail) -> None:
    handled: list[str] = []
    assert agent.process_unreplied_emails(lambda mid, *_: handled.append(mid)) == 2
    assert handled == [A, B]


@pytest.mark.parametrize("finished_elsewhere", [True, False])
def test_watcher_single_mail_rechecks_under_the_lock(
    agent: AgentEmail, monkeypatch: pytest.MonkeyPatch, finished_elsewhere: bool
) -> None:
    listed = AgentEmail.get_unreplied_emails

    def list_then_finish(self, folders=None):
        unreplied = listed(self, folders)
        if finished_elsewhere:
            _finish(agent, A, "replied")
        return unreplied

    handled: list[str] = []
    monkeypatch.setattr(AgentEmail, "get_unreplied_emails", list_then_finish)
    monkeypatch.setattr(watcher, "WORKSPACE_DIR", agent.workspace)
    monkeypatch.setattr(watcher, "process_single_email", lambda mid, *_, **__: handled.append(mid))

    assert watcher.process_unreplied_emails(limit=1) is (not finished_elsewhere)
    assert handled == ([] if finished_elsewhere else [A])
