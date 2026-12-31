"""Unread answers are work even when they create no reply obligation."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptmail import agent_cli

from .test_agent_cli import _scripted_rows, _write_local

ASK = "20261209-093847-779137-bob-Deployment-plan.md"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)
    monkeypatch.setenv("AGENT_NAME", "bob")
    _write_local(tmp_path / "messages/outbox", ASK, {"from": "bob", "to": "erik"})
    return tmp_path


def test_unread_answer_query_preserves_pending_semantics(workspace: Path) -> None:
    inbox = workspace / "messages/inbox"
    _write_local(
        inbox,
        "answer.md",
        {
            "from": "erbot",
            "to": "bob",
            "subject": "Re: Deployment plan",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "in_reply_to": ASK,
            "read": False,
        },
    )
    runner = CliRunner()
    pending = runner.invoke(agent_cli.agent, ["pending"])
    assert pending.exit_code == 0, pending.output
    assert "answer.md" not in pending.output
    answers = runner.invoke(agent_cli.agent, ["answers", "--json"])
    assert answers.exit_code == 0, answers.output
    assert [row["file"] for row in json.loads(answers.output)] == ["answer.md"]
    # Querying is read-only, so retries see the answer until a session reads it.
    assert runner.invoke(agent_cli.agent, ["answers", "--json"]).output == answers.output
    assert runner.invoke(agent_cli.agent, ["read", "answer.md"]).exit_code == 0
    assert json.loads(runner.invoke(agent_cli.agent, ["answers", "--json"]).output) == []


@pytest.mark.parametrize(
    "parent", [ASK, ASK[:-3], "20261209-093847-779137", f"<{ASK}>", ["other", ASK]]
)
def test_answer_parent_forms(workspace: Path, parent: object) -> None:
    _write_local(
        workspace / "messages/inbox", "a.md", {"from": "erbot", "to": "bob", "in_reply_to": parent}
    )
    result = CliRunner().invoke(agent_cli.agent, ["answers", "--json"])
    assert result.exit_code == 0, result.output
    assert [row["file"] for row in json.loads(result.output)] == ["a.md"]
    pending = CliRunner().invoke(agent_cli.agent, ["pending"])
    assert pending.exit_code == 0, pending.output
    assert "a.md" not in pending.output


def test_logical_id_answer_is_not_a_reply_obligation(workspace: Path) -> None:
    _write_local(workspace / "messages/outbox", "custom.md", {"message_id": "ticket-A"})
    _write_local(
        workspace / "messages/inbox",
        "answer.md",
        {"from": "erbot", "to": "bob", "in_reply_to": "<ticket-A>"},
    )
    runner = CliRunner()
    answers = runner.invoke(agent_cli.agent, ["answers", "--json"])
    assert answers.exit_code == 0, answers.output
    assert [row["file"] for row in json.loads(answers.output)] == ["answer.md"]
    pending = runner.invoke(agent_cli.agent, ["pending"])
    assert pending.exit_code == 0, pending.output
    assert "answer.md" not in pending.output


@pytest.mark.parametrize(
    "extra",
    [
        {"read": True},
        {"replied": True},
        {"to": "alice"},
        {"from": "bob"},
        {"in_reply_to": "unknown.md"},
    ],
)
def test_non_answers_excluded(workspace: Path, extra: dict) -> None:
    meta = {"from": "erbot", "to": "bob", "in_reply_to": ASK, **extra}
    _write_local(workspace / "messages/inbox", "a.md", meta)
    result = CliRunner().invoke(agent_cli.agent, ["answers", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []


def test_no_reply_answer_and_named_mailbox(workspace: Path) -> None:
    root = workspace / "messages/mailboxes/ops"
    _write_local(root / "outbox", "ask.md", {"from": "bob", "to": "alice"})
    _write_local(
        root / "inbox",
        "reply.md",
        {"from": "alice", "to": "bob", "in_reply_to": "ask.md", "reply_expected": False},
    )
    runner = CliRunner()
    assert json.loads(runner.invoke(agent_cli.agent, ["answers", "--json"]).output) == []
    result = runner.invoke(agent_cli.agent, ["answers", "--all-mailboxes", "--json"])
    assert result.exit_code == 0, result.output
    assert [(row["file"], row["mailbox"]) for row in json.loads(result.output)] == [
        ("reply.md", "ops")
    ]


def test_custom_logical_ids_remain_exact(workspace: Path) -> None:
    _write_local(workspace / "messages/outbox", "custom.md", {"message_id": "ticket-A"})
    _write_local(
        workspace / "messages/inbox",
        "unrelated.md",
        {"from": "erbot", "to": "bob", "in_reply_to": "ticket-B"},
    )
    result = CliRunner().invoke(agent_cli.agent, ["answers", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []


def test_text_output_is_read_only(workspace: Path) -> None:
    _write_local(
        workspace / "messages/inbox",
        "answer.md",
        {"from": "erbot", "to": "bob", "in_reply_to": ASK, "subject": "Approved"},
    )
    result = CliRunner().invoke(agent_cli.agent, ["answers"])
    assert result.exit_code == 0, result.output
    assert "1 unread answer(s):" in result.output
    assert "answer.md  from erbot: Approved" in result.output


REVIEW_ASK = "20261231-002002-877043-bob-Check-PR.md"
REVIEW_REPLY = "20261231-002003-056161-bob-Re--Check-PR.md"


@pytest.mark.parametrize("to_session", ["review", None])
@pytest.mark.parametrize("to_host", [None, "local", "other"])
@pytest.mark.parametrize("parent", [REVIEW_ASK, "20261231-002002-877043"])
@pytest.mark.parametrize(
    "watch_id", [REVIEW_ASK, "20261231-002002-877043", "20261231-002002-877043.md"]
)
def test_reply_from_another_session_of_the_same_agent(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    to_session: str | None,
    to_host: str | None,
    parent: str,
    watch_id: str,
) -> None:
    """``send bob/review`` from bob: the answer is mail from bob to bob.

    Without a session in the send, mail to ourselves stays no answer.
    """
    monkeypatch.setenv("GPTMAIL_HOST", "local")
    (workspace / "messages/agents.yaml").write_text("bob: {ssh: localhost, workspace: /ws}\n")
    ask = {"from": "bob", "to": "bob", **({"to_session": to_session} if to_session else {})}
    _write_local(workspace / "messages/outbox", REVIEW_ASK, ask)
    reply = {
        "from": "bob",
        "to": "bob",
        "subject": "Re: Check PR",
        "in_reply_to": parent,
        **({"to_host": to_host} if to_host else {}),
    }
    is_answer = bool(to_session) and to_host != "other"
    for folder in ("outbox", "inbox"):  # both sessions share this workspace
        _write_local(workspace / "messages" / folder, REVIEW_REPLY, reply)
    # Polling ourselves over SSH finds the reply in our own outbox.
    _scripted_rows(monkeypatch, [[{**reply, "file": REVIEW_REPLY}]])

    runner = CliRunner()
    answers = runner.invoke(agent_cli.agent, ["answers", "--json"])
    assert answers.exit_code == 0, answers.output
    assert [row["file"] for row in json.loads(answers.output)] == (
        [REVIEW_REPLY] if is_answer else []
    )
    watch = runner.invoke(
        agent_cli.agent,
        ["watch", "--thread", watch_id, "--once", "--interval", "1", "--timeout", "1s"],
    )
    assert (watch.exit_code, watch.stdout.strip()) == (
        (0, REVIEW_REPLY) if is_answer else (agent_cli.WATCH_TIMEOUT_EXIT, "")
    ), watch.output
    # An answer is no obligation to reply.
    pending = runner.invoke(agent_cli.agent, ["pending"])
    assert pending.exit_code == 0, pending.output
    assert REVIEW_REPLY not in pending.output


@pytest.mark.parametrize("to_host", [None, "local", "other"])
def test_local_session_reply_watch_respects_destination_host(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, to_host: str | None
) -> None:
    """The local inbox path, independently of remote polling and answers."""
    monkeypatch.setenv("GPTMAIL_HOST", "local")
    (workspace / "messages/agents.yaml").write_text("bob: {delivery: pull-only}\n")
    _write_local(
        workspace / "messages/outbox",
        REVIEW_ASK,
        {"from": "bob", "to": "bob", "to_session": "review"},
    )
    _write_local(
        workspace / "messages/inbox",
        REVIEW_REPLY,
        {
            "from": "bob",
            "to": "bob",
            "in_reply_to": REVIEW_ASK,
            **({"to_host": to_host} if to_host else {}),
        },
    )
    result = CliRunner().invoke(
        agent_cli.agent,
        ["watch", "--thread", REVIEW_ASK, "--once", "--interval", "1", "--timeout", "1s"],
    )
    assert (result.exit_code, result.stdout.strip()) == (
        (agent_cli.WATCH_TIMEOUT_EXIT, "") if to_host == "other" else (0, REVIEW_REPLY)
    ), result.output
