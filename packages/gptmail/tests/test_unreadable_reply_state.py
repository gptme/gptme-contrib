"""An unreadable reply tracker must not read as "no unreplied mail" (gptme/gptme-contrib#3784)."""

from contextlib import contextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner

import gptmail.cli as gptmail_cli
from gptmail.communication_utils.state import tracking
from gptmail.communication_utils.state.locks import LockError
from gptmail.lib import AgentEmail

CORRUPT = [
    pytest.param("", id="empty"),
    pytest.param("null", id="null"),
    pytest.param("[]", id="list"),
    pytest.param('{"messages": null}', id="null-messages"),
    pytest.param('{"messages": {"m1@example.com": {"state": "bogus"}}}', id="bad-entry"),
]


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentEmail:
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (tmp_path / "email" / subdir).mkdir(parents=True)
    monkeypatch.setenv("EMAIL_ALLOWLIST", "friend@example.com")
    monkeypatch.setenv("AGENT_EMAIL", "test@example.com")
    monkeypatch.setattr(gptmail_cli, "get_workspace_dir", lambda **_: tmp_path)
    agent = AgentEmail(str(tmp_path), "test@example.com")
    (agent.email_dir / "inbox" / "m1.md").write_text(
        "Message-ID: <m1@example.com>\n"
        "From: Friend <friend@example.com>\n"
        "To: test@example.com\n"
        "Date: Mon, 07 Sep 2026 10:00:00 +0000\n"
        "Subject: please answer\n"
        "\n"
        "Body\n"
    )
    return agent


def test_healthy_tracker_reports_the_mail(agent: AgentEmail) -> None:
    result = CliRunner().invoke(gptmail_cli.cli, ["check-unreplied"])
    assert result.exit_code == 1
    assert "Found 1 unreplied emails" in result.output


@pytest.mark.parametrize("state", CORRUPT)
@pytest.mark.parametrize(
    "command", [["check-unreplied"], ["process-unreplied", "--dry-run"], ["check-complexity"]]
)
def test_corrupt_tracker_exits_2(agent: AgentEmail, state: str, command: list[str]) -> None:
    state_file = agent.locks_dir / "email.json"
    state_file.write_text(state)

    result = CliRunner().invoke(gptmail_cli.cli, command)

    assert result.exit_code == 2
    assert str(state_file) in result.output
    assert "No unreplied emails" not in result.output
    assert state_file.read_text() == state


def test_locked_tracker_raises(agent: AgentEmail, monkeypatch: pytest.MonkeyPatch) -> None:
    (agent.locks_dir / "email.json").write_text('{"messages": {}}')

    @contextmanager
    def _held(*_args, **_kwargs):
        raise LockError("held")
        yield

    monkeypatch.setattr(tracking, "file_lock", _held)
    with pytest.raises(ValueError, match="held"):
        agent.get_unreplied_emails()


def test_unreadable_mail_file_still_skips_only_that_file(agent: AgentEmail) -> None:
    (agent.email_dir / "inbox" / "bad.md").write_bytes(b"\xff\xfe\xff")
    assert [e.message_id for e in agent.get_unreplied_emails()] == ["<m1@example.com>"]
