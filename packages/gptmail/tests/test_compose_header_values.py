"""Every header value of a composed draft stays on its own line."""

import subprocess
from email import message_from_bytes
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptmail.cli import cli
from gptmail.lib import AgentEmail

BREAKS = ["\n", "\r", "\r\n", "\n\n"]


@pytest.fixture
def agent(tmp_path: Path) -> AgentEmail:
    for subdir in ["inbox", "sent", "archive", "drafts", "filters"]:
        (tmp_path / "email" / subdir).mkdir(parents=True)
    return AgentEmail(str(tmp_path), "bob@example.com")


def _drafts(tmp_path: Path) -> list[Path]:
    return list((tmp_path / "email" / "drafts").glob("*.md"))


@pytest.mark.parametrize("line_break", BREAKS)
@pytest.mark.parametrize(
    ("field", "header"),
    [
        ("to", "To"),
        ("subject", "Subject"),
        ("from_address", "From"),
        ("reply_to", "In-Reply-To"),
        ("references", "References"),
    ],
)
def test_line_break_in_a_header_value_is_refused(
    agent: AgentEmail, tmp_path: Path, field: str, header: str, line_break: str
) -> None:
    value = f"a@example.com{line_break}To: other@example.net"
    fields: dict = {"to": "friend@example.com", "subject": "Hi", "content": "Body"}
    fields[field] = [value] if field == "references" else value

    with pytest.raises(ValueError, match=f"^{header} must not contain a line break$"):
        agent.compose(**fields)
    assert _drafts(tmp_path) == []


def test_line_break_in_the_configured_name_is_refused(agent: AgentEmail, tmp_path: Path) -> None:
    named = AgentEmail(str(tmp_path), "bob@example.com", "Bob\nTo: other@example.net")
    with pytest.raises(ValueError, match="^From must not contain a line break$"):
        named.compose("friend@example.com", "Hi", "Body")


@pytest.mark.parametrize("body", ["Body", "<html><body>Body</body></html>"])
def test_break_at_the_end_is_trimmed_and_the_mail_is_sent(
    agent: AgentEmail, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    """``"$(command)\\n"`` style values are harmless and keep working."""
    monkeypatch.setenv("EMAIL_SEND_ALLOWLIST", "*")
    sent: list[bytes] = []

    def deliver(*args, **kwargs):
        sent.append(kwargs.get("input") or b"")
        return subprocess.CompletedProcess(args[0], 0)

    monkeypatch.setattr(subprocess, "run", deliver)
    agent.send(agent.compose("friend@example.com\n", "Hi\r\n", body, references=["<a@b>\n"]))

    message = message_from_bytes(sent[-1])
    assert message.get_all("To") == ["friend@example.com"]
    assert message.get_all("Subject") == ["Hi"]
    assert message.get_all("References") == ["<a@b>"]


def test_cli_names_the_header_without_a_traceback(
    agent: AgentEmail, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("gptmail.cli.get_workspace_dir", lambda *, quiet=False: tmp_path)
    monkeypatch.setenv("AGENT_EMAIL", "bob@example.com")
    result = CliRunner().invoke(cli, ["compose", "a@example.com", "Hi\nTo: b@example.net", "Body"])
    assert result.exit_code == 1
    assert "Error: Subject must not contain a line break" in result.output
    assert isinstance(result.exception, SystemExit)
