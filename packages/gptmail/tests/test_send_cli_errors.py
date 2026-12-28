"""A send that cannot go out ends with one error line, not a traceback."""

import subprocess
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from gptmail import agent_cli
from gptmail.cli import cli
from gptmail.lib import AgentEmail

SECRET = "synthetic-forbidden-literal"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    for name in ["inbox", "sent", "archive", "drafts", "filters"]:
        (tmp_path / "email" / name).mkdir(parents=True)
    (tmp_path / "messages").mkdir()
    (tmp_path / "messages" / "agents.yaml").write_text("dana:\n  delivery: pull-only\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)
    agent_cli._repo_root.cache_clear()
    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setenv("AGENT_EMAIL", "agent@example.com")
    monkeypatch.setenv("EMAIL_SEND_ALLOWLIST", "you@example.com")
    scanner = types.ModuleType("redact")
    scanner.collect_secret_literals = lambda: {SECRET}  # type: ignore[attr-defined]
    scanner.redact = lambda text, literals: SimpleNamespace(  # type: ignore[attr-defined]
        blocked=SECRET in text, block_reasons=["1x literal"] if SECRET in text else []
    )
    monkeypatch.setitem(sys.modules, "redact", scanner)
    yield tmp_path
    agent_cli._repo_root.cache_clear()


def _draft(workspace: Path) -> Path:
    path = workspace / "email" / "drafts" / "hello.md"
    path.write_text("From: agent@example.com\nTo: you@example.com\nSubject: Hello\n\nHi\n")
    return path


def _msmtp(workspace: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    bin_dir = workspace / "bin"
    bin_dir.mkdir()
    (bin_dir / "msmtp").write_text(f"#!/bin/sh\n{script}\n")
    (bin_dir / "msmtp").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")


def _assert_clean_failure(result, text: str) -> None:
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert text in result.output


def test_send_without_a_working_msmtp_says_what_to_do(workspace: Path, monkeypatch) -> None:
    draft = _draft(workspace)
    _msmtp(workspace, monkeypatch, "exit 127")
    result = CliRunner().invoke(cli, ["send", "hello"])
    _assert_clean_failure(result, "install msmtp and set up an account in ~/.msmtprc")
    assert draft.exists()


def test_send_that_msmtp_refuses_shows_its_reason(workspace: Path, monkeypatch) -> None:
    draft = _draft(workspace)
    _msmtp(
        workspace,
        monkeypatch,
        '[ "$1" = --version ] && exit 0\ncat >/dev/null\necho "account default not found" >&2; exit 78',
    )
    result = CliRunner().invoke(cli, ["send", "hello"])
    _assert_clean_failure(result, "account default not found")
    assert draft.exists()
    assert not list((workspace / "email" / "sent").iterdir())


def test_send_that_times_out_does_not_claim_the_mail_stayed_here(workspace: Path, monkeypatch):
    draft = _draft(workspace)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("msmtp", 30)

    monkeypatch.setattr(AgentEmail, "send", timeout)
    result = CliRunner().invoke(cli, ["send", "hello"])
    _assert_clean_failure(result, "may or may not have gone out")
    assert draft.exists()


@pytest.mark.parametrize("command", [["send", "dana"], ["broadcast"]])
def test_blocked_agent_message_is_refused_without_a_traceback(
    workspace: Path, command: list[str]
) -> None:
    result = CliRunner().invoke(cli, ["agent", *command, "Hello", SECRET])
    _assert_clean_failure(result, "blocked by secret policy")
    assert not list((workspace / "messages").glob("outbox/*.md"))


def test_blocked_reply_is_refused_and_the_message_stays_open(workspace: Path) -> None:
    inbox = workspace / "messages" / "inbox"
    inbox.mkdir()
    parent = inbox / "parent.md"
    parent.write_text("---\nfrom: dana\nto: alice\nsubject: Question\n---\n\nHow?\n")
    result = CliRunner().invoke(cli, ["agent", "reply", "parent.md", SECRET])
    _assert_clean_failure(result, "blocked by secret policy")
    assert "replied: true" not in parent.read_text()
