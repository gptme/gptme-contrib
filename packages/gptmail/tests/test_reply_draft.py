"""Who a ``gptmail reply`` goes to, and how it quotes the original."""

from pathlib import Path

import pytest
from click.testing import CliRunner, Result

import gptmail.cli as gptmail_cli
from gptmail.lib import AgentEmail

MESSAGE_ID = "<original@example.com>"
AUDIT = "\n<!-- send-audit: allowlist=wildcard sent_at=2026-12-30T10:00:00Z -->\n"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for folder in ["inbox", "sent", "archive", "drafts", "filters"]:
        (tmp_path / "email" / folder).mkdir(parents=True)
    monkeypatch.setenv("AGENT_EMAIL", "bob@agent.org")
    monkeypatch.setenv("EMAIL_ALLOWLIST", "x.com")
    monkeypatch.setenv("EMAIL_SEND_ALLOWLIST", "*")
    monkeypatch.setattr(gptmail_cli, "get_workspace_dir", lambda *, quiet=False: tmp_path)
    return tmp_path


def _reply(workspace: Path, folder: str, *headers: str, body: str = "Which day?\n") -> Result:
    name = AgentEmail(str(workspace))._format_filename(MESSAGE_ID)
    lines = [*headers, "Date: Wed, 30 Dec 2026 10:00:00 +0100", f"Message-ID: {MESSAGE_ID}"]
    (workspace / "email" / folder / name).write_text(
        "\n".join(lines) + "\n\n" + body, encoding="utf-8"
    )
    return CliRunner().invoke(gptmail_cli.cli, ["reply", MESSAGE_ID, "Any news?"])


def _draft(workspace: Path) -> tuple[str, str]:
    """The To line and the body of the only draft."""
    (path,) = (workspace / "email" / "drafts").glob("*.md")
    head, body = path.read_text(encoding="utf-8").split("\n\n", 1)
    return next(line for line in head.splitlines() if line.startswith("To: ")), body


@pytest.mark.parametrize(
    ("extra", "to"),
    [
        ([], "To: Erik <erik@x.com>"),
        (["Cc: ann@x.com"], "To: Erik <erik@x.com>, ann@x.com"),
        (["Reply-To: bob@agent.org"], "To: Erik <erik@x.com>"),
    ],
)
def test_a_follow_up_goes_to_the_people_the_mail_went_to(
    workspace: Path, extra: list[str], to: str
) -> None:
    result = _reply(
        workspace,
        "sent",
        "From: bob@agent.org",
        "To: Erik <erik@x.com>",
        *extra,
        body="Which day?\n" + AUDIT,
    )
    assert result.exit_code == 0, result.output
    to_line, body = _draft(workspace)
    assert to_line == to
    assert "> Which day?" in body
    assert "send-audit" not in body


def test_a_follow_up_to_an_archived_sent_mail(workspace: Path) -> None:
    email = AgentEmail(str(workspace))
    path = workspace / "email" / "sent" / email._format_filename(MESSAGE_ID)
    path.write_text(
        f"From: bob@agent.org\nTo: erik@x.com\nMessage-ID: {MESSAGE_ID}\n\nWhich day?\n{AUDIT}"
    )
    email._record_local_send(path)
    email.archive(MESSAGE_ID)
    result = CliRunner().invoke(gptmail_cli.cli, ["reply", MESSAGE_ID, "Any news?"])
    assert result.exit_code == 0, result.output
    to_line, body = _draft(workspace)
    assert to_line == "To: erik@x.com"
    assert "send-audit" not in body


def test_a_sent_mail_without_a_recipient_is_an_error(workspace: Path) -> None:
    result = _reply(workspace, "sent", "From: bob@agent.org", "To: undisclosed-recipients:;")
    assert result.exit_code == 1
    assert "gptmail compose" in result.output
    assert not list((workspace / "email" / "drafts").iterdir())


@pytest.mark.parametrize("folder", ["inbox", "archive"])
def test_a_received_mail_that_forges_our_address_does_not_choose_the_recipient(
    workspace: Path, folder: str
) -> None:
    headers = ["From: bob@agent.org", "To: attacker@evil.example"]
    result = _reply(workspace, folder, *headers, body="Hi\n" + AUDIT)
    assert result.exit_code == 0, result.output
    assert _draft(workspace)[0] == "To: bob@agent.org"


@pytest.mark.parametrize(
    ("sender", "shown"),
    [
        ("=?UTF-8?Q?Erik_Bj=C3=A4reholt?= <erik@x.com>", "Erik Bjäreholt <erik@x.com>"),
        ("=?UTF-8?Q?a=0A=0Ab?= <erik@x.com>", "a b <erik@x.com>"),
        ("Erik <erik@x.com>", "Erik <erik@x.com>"),
    ],
)
def test_the_quote_shows_a_readable_sender(workspace: Path, sender: str, shown: str) -> None:
    result = _reply(workspace, "inbox", f"From: {sender}", "To: bob@agent.org")
    assert result.exit_code == 0, result.output
    assert f"On Wed, 30 Dec 2026 10:00:00 +0100, {shown} wrote:\n" in _draft(workspace)[1]
