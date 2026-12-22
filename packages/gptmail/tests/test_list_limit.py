"""``--limit`` bounds ``gptmail list`` and ``gptmail agent list`` output.

A 16k-message inbox made bare ``gptmail list`` print ~527k tokens
(gptme/gptme-contrib#3646). Both commands now show the newest N (default 20)
in their usual order and say how many they hid.
"""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptmail import cli as gptmail_cli
from gptmail.agent_cli import agent
from gptmail.cli import cli

from . import test_agent_cli as base

workspace = base.workspace

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


class _FakeEmail:
    def __init__(self, _workspace: object) -> None:
        pass

    def list_messages(self, folder: str = "inbox") -> list[tuple[str, str, datetime]]:
        return [(f"<m{i:02d}@x>", f"s{i}", T0 + timedelta(minutes=i)) for i in range(25)]


@pytest.fixture
def fake_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gptmail_cli, "AgentEmail", _FakeEmail)
    monkeypatch.setattr(gptmail_cli, "get_workspace_dir", lambda **_: Path("/nonexistent"))


def test_email_list_defaults_to_newest_20(fake_email: None) -> None:
    result = CliRunner().invoke(cli, ["list"])
    assert result.exit_code == 0, result.output
    assert "<m04@x>" not in result.output
    assert "<m05@x>" in result.output and "<m24@x>" in result.output
    assert result.stdout.index("<m05@x>") < result.stdout.index("<m24@x>")
    assert "... and 5 older (pass --limit 0 for all)" in result.stderr
    # The table on stdout stays rows: header, rule, then one line per message.
    assert "older" not in result.stdout


def test_email_list_limit_zero_shows_all(fake_email: None) -> None:
    result = CliRunner().invoke(cli, ["list", "--limit", "0"])
    assert result.exit_code == 0, result.output
    assert "<m00@x>" in result.output
    assert "older" not in result.output


def _seed(workspace: Path, minute: int) -> str:
    name = f"20261201-{minute:04d}-bob-m{minute}.md"
    ts = (T0 + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (workspace / "messages" / "inbox" / name).write_text(
        f"---\nfrom: bob\nto: alice\ntimestamp: {ts}\nsubject: m{minute}\nread: false\n---\n\nhi\n"
    )
    return name


def test_agent_list_limit_keeps_newest(workspace: Path) -> None:
    names = [_seed(workspace, m) for m in range(3)]
    result = CliRunner().invoke(agent, ["list", "--limit", "2"])
    assert result.exit_code == 0, result.output
    assert names[0] not in result.output
    assert result.stdout.index(names[1]) < result.stdout.index(names[2])
    assert "... and 1 older (pass --limit 0 for all)" in result.stderr


# The row shape ``agent list`` documents as its agent-msg.py drop-in contract.
ROW_RE = re.compile(r"^  [ *] \[[^]]*\] [^:]*: .*  \(.*\)$")


def test_agent_list_stdout_is_rows_only_over_the_limit(workspace: Path) -> None:
    """A line-oriented consumer must see only rows, even when output is cut.

    The footer shares the two-space indent of the message rows. On stdout a
    consumer parsing every line would read it as one more (malformed) row, and
    the 20-default makes every over-limit caller hit it (#3648 review).
    """
    for m in range(25):
        _seed(workspace, m)
    result = CliRunner().invoke(agent, ["list"])
    assert result.exit_code == 0, result.output
    rows = result.stdout.splitlines()
    assert len(rows) == 20, rows
    assert all(ROW_RE.match(row) for row in rows), rows
    assert "and 5 older" in result.stderr


def test_agent_list_under_limit_has_no_footer(workspace: Path) -> None:
    names = [_seed(workspace, m) for m in range(3)]
    result = CliRunner().invoke(agent, ["list"])
    assert result.exit_code == 0, result.output
    assert all(n in result.output for n in names)
    assert "older" not in result.output
