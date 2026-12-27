"""Guard ``_load_agents`` against malformed, non-mapping, or bad-entry ``agents.yaml``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptmail import agent_cli
from gptmail.agent_cli import agent
from gptmail.transport.agent import AgentTransport

pytestmark = pytest.mark.usefixtures("clean_agent_scanner")


@pytest.fixture
def registry_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Temp workspace with ``messages/`` and no SSH side effects."""
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir(parents=True)
    peer_inbox = tmp_path / "peer1" / "messages" / "inbox"
    peer_inbox.mkdir(parents=True)

    monkeypatch.setenv("AGENT_NAME", "selfagent")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)

    def _local_deliver(_agents: dict[str, dict[str, str]], *, mailbox: str = "default"):
        def _deliver(local_path: Path, recipient: str) -> bool:
            if recipient not in _agents:
                return False
            return bool(AgentTransport.local_deliver(peer_inbox)(local_path, recipient))

        return _deliver

    monkeypatch.setattr(agent_cli, "_ssh_deliver", _local_deliver)
    return tmp_path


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
def test_load_agents_malformed_yaml_returns_empty_with_warning(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    _write_registry(registry_workspace, content)

    assert agent_cli._load_agents() == {}
    err = capsys.readouterr().err
    assert "Warning:" in err
    assert "agents.yaml" in err


def test_load_agents_invalid_utf8_returns_empty_with_warning(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (registry_workspace / "messages" / "agents.yaml").write_bytes(b"\xff\xfe\x00")

    assert agent_cli._load_agents() == {}
    assert "Warning:" in capsys.readouterr().err


def test_load_agents_unreadable_directory_returns_empty_with_warning(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (registry_workspace / "messages" / "agents.yaml").mkdir()

    assert agent_cli._load_agents() == {}
    assert "Warning:" in capsys.readouterr().err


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
def test_load_agents_non_mapping_root_returns_empty_with_warning(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    _write_registry(registry_workspace, content)

    assert agent_cli._load_agents() == {}
    err = capsys.readouterr().err
    assert "Warning:" in err
    assert "expected a YAML mapping" in err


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


def test_load_agents_skips_non_mapping_entries_keeping_valid_entries(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_registry(
        registry_workspace,
        (
            "bad_str: ssh://bad\n"
            "bad_list:\n  - a\n  - b\n"
            "bad_null:\n"
            "bad_int: 42\n"
            "peer1:\n  ssh: peer1@host\n  workspace: /peer1\n"
        ),
    )

    loaded = agent_cli._load_agents()
    assert loaded == {"peer1": {"ssh": "peer1@host", "workspace": "/peer1"}}
    err = capsys.readouterr().err
    assert "ignoring non-mapping agent" in err


def test_load_agents_missing_file_honors_warn_missing(
    registry_workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert agent_cli._load_agents(warn_missing=False) == {}
    assert capsys.readouterr().err == ""

    assert agent_cli._load_agents(warn_missing=True) == {}
    assert "no agent registry" in capsys.readouterr().err


@pytest.mark.parametrize(
    "content",
    [
        "peer1: [unclosed\n",
        "- peer1\n- peer2\n",
        "123:\n  ssh: num@host\n",
        "peer1: not-a-mapping\n",
    ],
)
def test_cli_status_does_not_crash_on_invalid_registry(
    registry_workspace: Path, content: str
) -> None:
    _write_registry(registry_workspace, content)

    result = CliRunner().invoke(agent, ["status"])
    assert result.exit_code == 0, result.output
    assert result.exception is None
    assert "Registry: (none)" in result.stdout
    assert "Warning:" in result.stderr


@pytest.mark.parametrize(
    "content",
    [
        "peer1: [unclosed\n",
        "- peer1\n- peer2\n",
        "123:\n  ssh: num@host\n",
        "peer1: not-a-mapping\n",
    ],
)
def test_cli_send_reports_clean_error_on_invalid_registry(
    registry_workspace: Path, content: str
) -> None:
    _write_registry(registry_workspace, content)

    result = CliRunner().invoke(agent, ["send", "peer1", "Hello", "body"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "unknown agent 'peer1'" in result.stderr
    assert "Warning:" in result.stderr


def test_cli_send_succeeds_for_valid_peer_alongside_invalid_entries(
    registry_workspace: Path,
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
    assert len(list((registry_workspace / "peer1" / "messages" / "inbox").glob("*.md"))) == 1


def test_cli_reply_reports_clean_failure_on_malformed_registry(
    registry_workspace: Path,
) -> None:
    _write_registry(registry_workspace, "peer1: [unclosed\n")
    msg_name = "20260101-000000-peer1-q.md"
    (registry_workspace / "messages" / "inbox" / msg_name).write_text(
        "---\nfrom: peer1\nto: selfagent\ntimestamp: 2026-01-01T00:00:00Z\nsubject: Q\n---\n\nhi\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(agent, ["reply", msg_name, "answer"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Warning:" in result.stderr


@pytest.mark.parametrize(
    "content",
    [
        "peer1: [unclosed\n",
        "peer1: not-a-mapping\n",
        "peer1:\n",
    ],
)
def test_cli_pending_and_pull_keep_json_stdout_clean_on_invalid_registry(
    registry_workspace: Path, content: str
) -> None:
    _write_registry(registry_workspace, content)

    pending_res = CliRunner().invoke(agent, ["pending", "--for", "peer2", "--fleet", "--json"])
    assert pending_res.exit_code == 0, pending_res.output
    assert json.loads(pending_res.stdout) == []
    assert "Warning:" in pending_res.stderr

    pull_res = CliRunner().invoke(agent, ["pull", "--json"])
    assert pull_res.exit_code == 0, pull_res.output
    payload = json.loads(pull_res.stdout)
    assert payload["new_count"] == 0
    assert payload["agents_polled"] == []
    assert "Warning:" in pull_res.stderr


def test_cli_broadcast_and_watch_do_not_crash_on_malformed_registry(
    registry_workspace: Path,
) -> None:
    _write_registry(registry_workspace, "peer1: [unclosed\n")

    broadcast_res = CliRunner().invoke(agent, ["broadcast", "Hi", "body"])
    assert broadcast_res.exit_code == 0, broadcast_res.output
    assert "No other agents in registry." in broadcast_res.stderr
    assert "Warning:" in broadcast_res.stderr

    watch_res = CliRunner().invoke(agent, ["watch"])
    assert watch_res.exit_code == 1
    assert isinstance(watch_res.exception, SystemExit)
    assert "No SSH-reachable agents to watch." in watch_res.stderr
    assert "Warning:" in watch_res.stderr
