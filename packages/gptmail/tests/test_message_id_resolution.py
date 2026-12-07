"""Message-id resolution must not let a peer-chosen filename capture a reference."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from gptmail import agent_cli
from gptmail.agent_cli import agent

from .test_agent_cli import _write_local


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "messages" / "inbox").mkdir(parents=True)
    (tmp_path / "messages" / "outbox").mkdir(parents=True)
    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)
    return tmp_path


def test_bare_id_matching_a_file_and_a_prefix_is_ambiguous(workspace: Path) -> None:
    _write_local(workspace / "messages" / "inbox", "target-followup.md", {})
    inbox = agent_cli._mailbox_root("ops") / "inbox"
    _write_local(inbox, "target.md", {})
    assert agent_cli._resolve_message("target") is None
    assert agent_cli._resolve_message("target", mailbox="ops") == ("ops", inbox / "target.md")


def test_peer_named_file_does_not_capture_a_prefix_reply(workspace: Path) -> None:
    inbox = workspace / "messages" / "inbox"
    _write_local(inbox, "20261207-1015.md", {"from": "x", "to": "alice", "subject": "x"})
    victim = "20261207-101533-482911-y-deploy.md"
    _write_local(inbox, victim, {"from": "y", "to": "alice", "subject": "y"})

    assert agent_cli._resolve_message("20261207-1015") is None
    result = CliRunner().invoke(agent, ["reply", "20261207-1015", "secret"])
    assert result.exit_code == 1
    assert "ambiguous" in result.output
    assert not list((workspace / "messages" / "outbox").glob("*.md"))
    # Full names still resolve to exactly the named message.
    by_stem = agent_cli._resolve_message(victim.removesuffix(".md"))
    assert by_stem is not None and by_stem[1].name == victim
    by_name = agent_cli._resolve_message("20261207-1015.md")
    assert by_name is not None and by_name[1].name == "20261207-1015.md"


def test_file_without_md_suffix_never_resolves(workspace: Path) -> None:
    inbox = workspace / "messages" / "inbox"
    _write_local(inbox, "20261207-1015", {"from": "x", "to": "alice", "subject": "x"})
    victim = "20261207-101533-482911-y-deploy.md"
    _write_local(inbox, victim, {"from": "y", "to": "alice", "subject": "y"})

    resolved = agent_cli._resolve_message("20261207-1015")
    assert resolved is not None and resolved[1].name == victim


def test_missing_full_filename_does_not_fall_back_to_prefix(workspace: Path) -> None:
    inbox = workspace / "messages" / "inbox"
    _write_local(inbox, "20261207-1200-absent.md-other.md", {"from": "x", "subject": "x"})
    assert agent_cli._resolve_message("20261207-1200-absent.md") is None
