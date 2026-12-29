"""Guard ``_load_agents`` against malformed, non-mapping, or bad-entry ``agents.yaml``."""

from __future__ import annotations

import json
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from gptmail import agent_cli
from gptmail.agent_cli import agent
from gptmail.transport.agent import AgentTransport

pytestmark = pytest.mark.usefixtures("clean_agent_scanner")


# Files that are there but can't be used as a registry at all.
BROKEN_FILES = ["peer1: [unclosed\n", "- peer1\n- peer2\n"]


@pytest.fixture
def registry_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Temp workspace with ``messages/``."""
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir(parents=True)
    monkeypatch.setenv("AGENT_NAME", "selfagent")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def peer_inbox(registry_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Deliver to a local directory instead of over SSH."""
    inbox = registry_workspace / "peer1" / "messages" / "inbox"
    inbox.mkdir(parents=True)

    def _local_deliver(_agents: dict[str, dict[str, str]], *, mailbox: str = "default"):
        return AgentTransport.local_deliver(inbox)

    monkeypatch.setattr(agent_cli, "_ssh_deliver", _local_deliver)
    return inbox


def _write_registry(workspace: Path, content: str) -> Path:
    path = workspace / "messages" / "agents.yaml"
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "content",
    [
        "peer1: [unclosed\n",
        "peer1:\n\tssh: peer1@host\n",
        "peer1:\n  updated: 2026-02-30\n",
    ],
)
def test_load_agents_malformed_yaml_fails_with_message(
    registry_workspace: Path, content: str
) -> None:
    path = _write_registry(registry_workspace, content)

    with pytest.raises(click.ClickException) as excinfo:
        agent_cli._load_agents()
    assert excinfo.value.exit_code == 1
    assert f"invalid agent registry at {path}: " in excinfo.value.message


def test_load_agents_invalid_utf8_fails_with_message(registry_workspace: Path) -> None:
    (registry_workspace / "messages" / "agents.yaml").write_bytes(b"\xff\xfe\x00")

    with pytest.raises(click.ClickException, match="invalid agent registry"):
        agent_cli._load_agents()


@pytest.mark.parametrize("warn_missing", [True, False])
def test_load_agents_unreadable_path_fails_with_message(
    registry_workspace: Path, warn_missing: bool
) -> None:
    (registry_workspace / "messages" / "agents.yaml").mkdir()

    with pytest.raises(click.ClickException, match="invalid agent registry"):
        agent_cli._load_agents(warn_missing=warn_missing)


@pytest.mark.parametrize(
    "content",
    [
        "- peer1\n- peer2\n",
        "[]\n",
        "peer1\n",
        '""\n',
        "42\n",
        "true\n",
        "false\n",
    ],
)
def test_load_agents_non_mapping_root_fails_with_message(
    registry_workspace: Path, content: str
) -> None:
    _write_registry(registry_workspace, content)

    with pytest.raises(click.ClickException, match="expected a YAML mapping") as excinfo:
        agent_cli._load_agents()
    assert excinfo.value.exit_code == 1


@pytest.mark.parametrize("content", ["", "# comment only\n", "null\n", "{}\n"])
def test_load_agents_empty_or_null_yaml_is_quietly_empty(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    _write_registry(registry_workspace, content)

    assert agent_cli._load_agents() == {}
    assert capsys.readouterr().err == ""


def test_load_agents_skips_non_string_and_blank_keys_keeping_valid_entries(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_registry(
        registry_workspace,
        (
            "123:\n  ssh: num@host\n  workspace: /num\n"
            "true:\n  ssh: bool@host\n  workspace: /bool\n"
            "null:\n  ssh: null@host\n  workspace: /null\n"
            "2026-01-01:\n  ssh: date@host\n  workspace: /date\n"
            '"" :\n  ssh: empty@host\n  workspace: /empty\n'
            '"   ":\n  ssh: ws@host\n  workspace: /ws\n'
            "Peer1:\n  ssh: peer1@host\n  workspace: /peer1\n"
        ),
    )

    loaded = agent_cli._load_agents()
    assert loaded == {"peer1": {"ssh": "peer1@host", "workspace": "/peer1"}}
    err = capsys.readouterr().err
    assert "ignoring invalid agent key" in err


def test_load_agents_keeps_non_mapping_entries_with_empty_settings(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_registry(
        registry_workspace,
        (
            "bad_str: ssh://bad\n"
            "bad_list:\n  - a\n  - b\n"
            "bad_false: false\n"
            "no_settings:\n"
            "empty_mapping: {}\n"
            "peer1:\n  ssh: peer1@host\n  workspace: /peer1\n"
        ),
    )

    assert agent_cli._load_agents() == {
        "bad_str": {},
        "bad_list": {},
        "bad_false": {},
        "no_settings": {},
        "empty_mapping": {},
        "peer1": {"ssh": "peer1@host", "workspace": "/peer1"},
    }
    err = capsys.readouterr().err
    assert err.count("is not a mapping") == 3
    for name in ("bad_str", "bad_list", "bad_false"):
        assert f"Warning: agent '{name}' in " in err


def test_load_agents_missing_file_honors_warn_missing(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert agent_cli._load_agents(warn_missing=False) == {}
    assert capsys.readouterr().err == ""

    assert agent_cli._load_agents(warn_missing=True) == {}
    assert "no agent registry" in capsys.readouterr().err


@pytest.mark.parametrize("content", BROKEN_FILES)
@pytest.mark.parametrize(
    "args",
    [
        ["send", "peer1", "Hello", "body"],
        ["broadcast", "Hi", "body"],
        ["pull", "--json"],
        ["pending"],
        ["pending", "--for", "peer2", "--fleet", "--json"],
        ["status"],
        ["watch", "--once"],
    ],
    ids=" ".join,
)
def test_cli_exits_1_on_broken_registry_file(
    registry_workspace: Path, args: list[str], content: str
) -> None:
    """A broken file must not read as "no new mail" or as a completed broadcast."""
    _write_registry(registry_workspace, content)

    result = CliRunner().invoke(agent, args)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Error: invalid agent registry at " in result.stderr
    assert result.stdout == ""
    assert list((registry_workspace / "messages" / "outbox").iterdir()) == []


def test_cli_reply_exits_1_on_broken_registry_file(registry_workspace: Path) -> None:
    _write_registry(registry_workspace, BROKEN_FILES[0])
    msg = registry_workspace / "messages" / "inbox" / "20260101-000000-peer1-q.md"
    msg.write_text(
        "---\nfrom: peer1\nto: selfagent\ntimestamp: 2026-01-01T00:00:00Z\nsubject: Q\n---\n\nhi\n",
        encoding="utf-8",
    )
    before = msg.read_text(encoding="utf-8")

    result = CliRunner().invoke(agent, ["reply", msg.name, "answer"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Error: invalid agent registry at " in result.stderr
    # Not stamped as replied, so it is still pending once the file is fixed.
    assert msg.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("content", ["peer1:\n", "peer1: not-a-mapping\n"])
def test_cli_send_and_broadcast_report_failed_delivery_to_peer_without_settings(
    registry_workspace: Path, content: str
) -> None:
    _write_registry(registry_workspace, content)

    send_res = CliRunner().invoke(agent, ["send", "peer1", "Hello", "body"])
    assert send_res.exit_code == 1
    assert isinstance(send_res.exception, SystemExit)
    assert "Sent to" not in send_res.stdout
    assert "unknown agent" not in send_res.stderr
    assert "agent 'peer1' config missing required key(s): ssh" in send_res.stderr

    broadcast_res = CliRunner().invoke(agent, ["broadcast", "Hi", "body"])
    assert broadcast_res.exit_code == 1
    assert isinstance(broadcast_res.exception, SystemExit)
    assert "Delivery to peer1 FAILED" in broadcast_res.stderr
    assert "Sent to" not in broadcast_res.stdout


@pytest.mark.parametrize("content", ["peer1:\n", "peer1: not-a-mapping\n"])
def test_cli_pull_and_pending_json_skip_peer_without_settings(
    registry_workspace: Path, content: str
) -> None:
    _write_registry(registry_workspace, content)

    pull_res = CliRunner().invoke(agent, ["pull", "--json"])
    assert pull_res.exit_code == 0, pull_res.output
    assert json.loads(pull_res.stdout)["agents_polled"] == []

    pending_res = CliRunner().invoke(agent, ["pending", "--for", "peer2", "--fleet", "--json"])
    assert pending_res.exit_code == 0, pending_res.output
    assert json.loads(pending_res.stdout) == []


def test_cli_send_succeeds_for_valid_peer_alongside_invalid_entries(
    registry_workspace: Path, peer_inbox: Path
) -> None:
    _write_registry(
        registry_workspace,
        (
            "123:\n  ssh: num@host\n  workspace: /num\n"
            "broken: not-a-mapping\n"
            "Peer1:\n  ssh: peer1@host\n  workspace: /peer1\n"
        ),
    )

    result = CliRunner().invoke(agent, ["send", "peer1", "Hello", "body"])
    assert result.exit_code == 0, result.output
    assert "Sent to peer1: Hello" in result.stdout
    assert "Warning:" in result.stderr
    assert len(list(peer_inbox.glob("*.md"))) == 1
