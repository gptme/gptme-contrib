"""``alias_of`` registry entries route send and reply to the alias target."""

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from gptmail.agent_cli import agent
from tests import test_agent_cli as base

_frontmatter = base._frontmatter
_only_outbox_msg = base._only_outbox_msg
workspace = base.workspace  # the shared temp-workspace fixture

pytestmark = pytest.mark.usefixtures("clean_agent_scanner")


def _add_alias(workspace: Path, name: str, target: str) -> None:
    registry = workspace / "messages" / "agents.yaml"
    agents = yaml.safe_load(registry.read_text())
    agents[name] = {"alias_of": target}
    registry.write_text(yaml.dump(agents))


def test_send_to_alias_lands_on_its_target(workspace: Path) -> None:
    """Mail to a legacy alias must be addressed to the name the peer pulls."""
    _add_alias(workspace, "bobby", "bob")
    result = CliRunner().invoke(agent, ["send", "bobby", "Hello", "body"])
    assert result.exit_code == 0, result.output
    assert _frontmatter(_only_outbox_msg(workspace))["to"] == "bob"
    assert list((workspace / "bob" / "messages" / "inbox").glob("*.md"))


def test_reply_to_alias_sender_goes_to_its_target(workspace: Path) -> None:
    """A message from a legacy alias is answered at the alias's target."""
    _add_alias(workspace, "bobby", "bob")
    name = "20260101-000000-bobby-Q.md"
    (workspace / "messages" / "inbox" / name).write_text(
        "---\nfrom: bobby\nto: alice\ntimestamp: 2026-01-01T00:00:00Z\n"
        "subject: Q\n---\n\nplease advise\n"
    )
    result = CliRunner().invoke(agent, ["reply", name, "my answer"])
    assert result.exit_code == 0, result.output
    assert _frontmatter(_only_outbox_msg(workspace))["to"] == "bob"


def test_alias_of_unknown_agent_errors(workspace: Path) -> None:
    _add_alias(workspace, "bobby", "nobody")
    result = CliRunner().invoke(agent, ["send", "bobby", "Hello", "body"])
    assert result.exit_code == 1
    assert "alias of unknown agent" in result.output
    assert not list((workspace / "messages" / "outbox").glob("*.md"))


def test_broadcast_skips_aliases(workspace: Path) -> None:
    _add_alias(workspace, "bobby", "bob")
    result = CliRunner().invoke(agent, ["broadcast", "Hello", "body"])
    assert result.exit_code == 0, result.output
    assert "Sent to bob:" in result.output
    assert "bobby" not in result.output
    assert len(list((workspace / "messages" / "outbox").glob("*.md"))) == 1
