"""``--limit`` bounds ``gptmail list`` and ``gptmail agent list`` output.

A 16k-message inbox made bare ``gptmail list`` print ~527k tokens
(gptme/gptme-contrib#3646). Both commands now show the newest N (default 20)
in their usual order and say how many they hid.
"""

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptmail import agent_cli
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


class _NewestFirstEmail:
    """Store returns newest-first, the opposite of lib.AgentEmail's date sort."""

    def __init__(self, _workspace: object) -> None:
        pass

    def list_messages(self, folder: str = "inbox") -> list[tuple[str, str, datetime]]:
        return [(f"<m{i:02d}@x>", f"s{i}", T0 + timedelta(minutes=i)) for i in range(24, -1, -1)]


def test_email_list_newest_n_when_store_returns_newest_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``[-limit:]`` on a newest-first store would keep the oldest N.

    Consensus P1 b4e9d9ed2c24ec9e: the bound's 'newest N' claim is this
    command's, so it must sort before slicing. The production fake used
    by the other tests is already oldest-first and cannot catch this.
    """
    monkeypatch.setattr(gptmail_cli, "AgentEmail", _NewestFirstEmail)
    monkeypatch.setattr(gptmail_cli, "get_workspace_dir", lambda **_: Path("/nonexistent"))
    result = CliRunner().invoke(cli, ["list"])
    assert result.exit_code == 0, result.output
    assert "<m04@x>" not in result.stdout
    assert "<m05@x>" in result.stdout and "<m24@x>" in result.stdout
    assert result.stdout.index("<m05@x>") < result.stdout.index("<m24@x>")
    assert "... and 5 older (pass --limit 0 for all)" in result.stderr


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


def test_agent_list_newest_n_when_filenames_sort_opposite_timestamps(
    workspace: Path,
) -> None:
    """Real store: glob order is not timestamp order.

    Consensus P2 b3ea294d6d66e829: seeding ``20261201-{minute}`` makes
    filename order match timestamps, so the slice can look right while
    still following glob order. Names here sort newest-first.
    """
    files = (("z-old.md", 0), ("m-mid.md", 1), ("a-new.md", 2))
    for name, minute in files:
        ts = (T0 + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (workspace / "messages" / "inbox" / name).write_text(
            f"---\nfrom: bob\nto: alice\ntimestamp: {ts}\nsubject: m{minute}\nread: false\n---\n\nhi\n"
        )
    result = CliRunner().invoke(agent, ["list", "--limit", "2"])
    assert result.exit_code == 0, result.output
    assert "z-old.md" not in result.stdout
    assert "a-new.md" in result.stdout and "m-mid.md" in result.stdout
    # Selected rows stay in listing (glob) order, not re-sorted by date.
    assert result.stdout.index("a-new.md") < result.stdout.index("m-mid.md")
    assert "... and 1 older (pass --limit 0 for all)" in result.stderr


def test_agent_list_limit_coerces_mixed_timestamp_types(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Newest-N must compare timestamps even when list_inbox mixes types.

    Consensus P1 66bbadde624b2541: sorting raw sort_ts raises TypeError on
    naive-vs-aware (or str-vs-datetime) and silently mis-orders otherwise.
    """

    class _Mixed:
        def list_inbox(self, folder: str = "inbox") -> list[tuple[str, str, object]]:
            return [
                ("old.md", "old", datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)),
                ("mid.md", "mid", "2026-12-01T00:01:00Z"),
                ("new.md", "new", datetime(2026, 12, 1, 0, 2)),  # naive, newest
            ]

    monkeypatch.setattr(agent_cli, "_transport", lambda **_: _Mixed())
    result = CliRunner().invoke(agent, ["list", "--limit", "2"])
    assert result.exit_code == 0, result.output
    assert "old.md" not in result.stdout
    assert result.stdout.index("mid.md") < result.stdout.index("new.md")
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


def test_agent_list_limit_ranks_by_arrival_not_sender_timestamp(workspace: Path) -> None:
    """A peer stamping its mail in the future cannot push newer mail out of view."""
    inbox = workspace / "messages" / "inbox"
    for i in range(20):
        path = inbox / f"20261224-m{i:02d}.md"
        path.write_text(
            f"---\nfrom: mallory\nto: alice\ntimestamp: '2099-01-01T00:00:{i:02d}Z'\n"
            f"subject: filler {i}\nread: false\n---\n\nhi\n"
        )
        os.utime(path, (1_000 + i, 1_000 + i))
    real = inbox / "20261224-erik.md"
    real.write_text(
        "---\nfrom: erik\nto: alice\ntimestamp: '2026-12-24T01:00:00Z'\n"
        "subject: real mail just arrived\nread: false\n---\n\nhi\n"
    )
    os.utime(real, (2_000, 2_000))
    result = CliRunner().invoke(agent, ["list"])
    assert result.exit_code == 0, result.output
    assert "real mail just arrived" in result.stdout
    assert "filler 0" not in result.stdout
    assert "... and 1 older (pass --limit 0 for all)" in result.stderr


def test_agent_list_survives_an_mtime_past_year_9999(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrepresentable mtime ranks that one file oldest; the listing still runs."""
    # The SQLite frontmatter cache cannot store such an mtime either; keep it out.
    monkeypatch.setenv("GPTMAIL_FRONTMATTER_CACHE", "0")
    _seed(workspace, 0)
    odd = _seed(workspace, 1)
    # Patched, not written: ext4 silently cuts an mtime at the year 2446.
    real_stat = Path.stat

    def stat(self: Path, **kwargs: bool) -> os.stat_result:
        result = real_stat(self, **kwargs)
        if self.name != odd:
            return result
        return os.stat_result((*result[:8], 10**13, result[9]))

    monkeypatch.setattr(Path, "stat", stat)
    result = CliRunner().invoke(agent, ["list", "--limit", "1"])
    assert result.exit_code == 0, result.output
    assert odd not in result.stdout
