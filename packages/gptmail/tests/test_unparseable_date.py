"""A Date that cannot be parsed must rank as oldest, not as arriving now.

Regression for gptme/gptme-contrib#3779: garbage ``Date`` headers sorted as the
newest mail, so ``list --limit`` hid the real newest message.
"""

from pathlib import Path

import pytest
from click.testing import CliRunner
from gptmail.cli import cli
from gptmail.lib import AgentEmail

GARBAGE = "Wed, 99 Foo 2026 10:00:00 +0000"


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentEmail:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_EMAIL", "bob@example.com")
    workspace = tmp_path / "workspace"
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (workspace / "email" / folder).mkdir(parents=True)
    inbox = workspace / "email" / "inbox"
    for name, date, extra in [
        ("root", "Wed, 23 Dec 2026 10:00:00 +0000", ""),
        ("bad", GARBAGE, "In-Reply-To: <root@example.com>\n"),
    ]:
        (inbox / f"{name}_at_example.com.md").write_text(
            f"From: alice@example.com\nTo: bob@example.com\nSubject: {name}\n"
            f"Date: {date}\nMessage-ID: <{name}@example.com>\n{extra}\nbody\n"
        )
    monkeypatch.setattr("gptmail.cli.get_workspace_dir", lambda *, quiet=False: workspace)
    return AgentEmail(workspace, "bob@example.com")


def test_unparseable_date_ranks_oldest_in_list_and_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _setup(tmp_path, monkeypatch)

    listed = [subject for _, subject, _ in agent.list_messages("inbox")]
    assert listed == ["bad", "root"]
    thread = [m["id"] for m in agent.get_thread_messages("<root@example.com>")]
    # a reply with a garbage Date stays after the message it answers
    assert thread == ["<root@example.com>", "<bad@example.com>"]


def test_thread_structure_shows_raw_unparseable_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)

    result = CliRunner().invoke(cli, ["thread", "<root@example.com>", "--structure"])

    assert result.exit_code == 0, result.output
    assert f"{GARBAGE[:16]} | alice@example.com" in result.output


def test_thread_structure_shows_unknown_for_empty_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)
    bad = tmp_path / "workspace" / "email" / "inbox" / "bad_at_example.com.md"
    bad.write_text(bad.read_text().replace(f"Date: {GARBAGE}\n", "Date:\n"))

    result = CliRunner().invoke(cli, ["thread", "<root@example.com>", "--structure"])

    assert result.exit_code == 0, result.output
    assert "| alice@example.com" in result.output
    assert "[inbox  ] Unknown | alice@example.com" in result.output


def test_thread_stats_leaves_unparseable_date_out_of_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch)

    result = CliRunner().invoke(cli, ["thread", "<root@example.com>", "--stats"])

    assert result.exit_code == 0, result.output
    assert "Date range: 2026-12-23 to 2026-12-23" in result.output
