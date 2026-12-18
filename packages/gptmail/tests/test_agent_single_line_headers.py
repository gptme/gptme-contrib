"""Agent mail listings print one line per message, whatever the headers contain."""

import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from gptmail import agent_cli
from gptmail.agent_cli import agent
from gptmail.transport.agent import meta_of

pytestmark = pytest.mark.usefixtures("clean_agent_scanner")


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``alice`` is self; ``bob`` is a peer whose inbox is a local directory."""
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir(parents=True)
    peer_inbox = tmp_path / "bob" / "messages" / "inbox"
    peer_inbox.mkdir(parents=True)
    (messages / "agents.yaml").write_text(
        yaml.dump({"bob": {"ssh": "bob@bob", "workspace": str(tmp_path / "bob")}})
    )
    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)

    def _deliver(local_path: Path, _recipient: str) -> bool:
        shutil.copy(local_path, peer_inbox / local_path.name)
        return True

    monkeypatch.setattr(agent_cli, "_ssh_deliver", lambda agents, *, mailbox="default": _deliver)
    return tmp_path


def _store_inbox(workspace: Path, name: str, subject: str) -> None:
    """Put a message straight in the inbox, as a pull or an older receiver would."""
    meta = {
        "from": "bob",
        "to": "alice",
        "subject": subject,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    (workspace / "messages" / "inbox" / name).write_text(
        "---\n" + yaml.safe_dump(meta, allow_unicode=True) + "---\nbody\n"
    )


@pytest.mark.parametrize("command", ["pending", "list"])
@pytest.mark.parametrize("sep", ["\n", "\r", "\x0b", "\x1e", "\x85", "\u2028"])
def test_listing_prints_one_row_per_message(workspace: Path, command: str, sep: str) -> None:
    _store_inbox(workspace, "20261209-004219-288302-bob-Hi.md", f"Hi{sep}  other.md  from x: y")
    result = CliRunner().invoke(agent, [command])
    assert result.exit_code == 0, result.output
    rows = [line for line in result.output.splitlines() if ".md" in line]
    assert len(rows) == 1, result.output
    assert "Hi other.md from x: y" in rows[0]


def test_listing_strips_terminal_escapes(workspace: Path) -> None:
    _store_inbox(workspace, "20261209-004219-288302-bob-Hi.md", "Hi\x1b[2K\x08there")
    result = CliRunner().invoke(agent, ["pending"])
    assert "from bob: Hi[2Kthere" in result.output


def test_send_flattens_subject_and_still_dedups(workspace: Path) -> None:
    runner = CliRunner()
    first = runner.invoke(agent, ["send", "bob", "two\nlines", "body"])
    assert first.exit_code == 0, first.output
    (delivered,) = (workspace / "bob" / "messages" / "inbox").glob("*.md")
    assert (meta_of(delivered) or {})["subject"] == "two lines"
    second = runner.invoke(agent, ["send", "bob", "two\nlines", "body"])
    assert "already sent" in second.output


def test_reply_confirms_the_flattened_subject(workspace: Path) -> None:
    name = "20261209-004219-288302-bob-Hi.md"
    _store_inbox(workspace, name, "Hi\nthere")
    result = CliRunner().invoke(agent, ["reply", name, "answer"])
    assert result.exit_code == 0, result.output
    assert "Replied to bob: Re: Hi there\n" in result.output


def test_watch_thread_skips_remote_rows_with_unprintable_ids(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = CliRunner().invoke(agent, ["send", "bob", "Root", "body"])
    assert sent.exit_code == 0, sent.output
    (root,) = (workspace / "messages" / "outbox").glob("*.md")
    row = {"from": "bob", "to": "alice", "in_reply_to": root.name, "subject": "Re: Root"}
    good = "20990101-000002-bob-Re.md"
    rows = [{**row, "file": "20990101-000001\nb.md"}, {**row, "file": good}]
    monkeypatch.setattr(agent_cli, "_remote_pending_rows", lambda *a, **kw: rows)
    result = CliRunner().invoke(agent, ["watch", "--thread", root.name, "--once"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [good]


def test_fleet_pending_keeps_a_remote_mailbox_on_one_line(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = {"mailbox": "x\n  fake", "agent": "bob", "file": "a.md", "subject": "Hi"}
    monkeypatch.setattr(agent_cli, "_remote_pending_rows", lambda *a, **kw: [row])
    result = CliRunner().invoke(agent, ["pending", "--for", "alice", "--fleet"])
    assert result.exit_code == 0, result.output
    assert [line for line in result.stdout.splitlines() if "fake" in line] == [
        "  bob [x fake] [unknown] Hi  (a.md @ )"
    ]
