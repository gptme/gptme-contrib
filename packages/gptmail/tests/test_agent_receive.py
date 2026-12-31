"""Tests for the receive-only transport (``gptmail agent receive``).

Covers the recipient trust boundary (bounded read, frontmatter validation,
per-key sender binding, atomic no-clobber publication) and the sender side
(one ``ssh`` invocation with the message on stdin, no scp/mkdir).

No network and no git: the SSH call in the sender tests is a recorded stub, and
the CLI runs against a temp workspace with ``_repo_root`` patched.
"""

from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptmail import agent_cli
from gptmail.agent_cli import agent
from gptmail.transport.agent import AgentTransport
from gptmail.transport.receive import (
    ReceiveError,
    check_original_command,
    message_filename,
    publish_message,
)


def _message(
    sender: str = "alice",
    recipient: str = "bob",
    subject: str = "Hello",
    body: str = "Hi Bob.",
) -> str:
    return (
        "---\n"
        f"from: {sender}\n"
        f"to: {recipient}\n"
        "timestamp: 2026-11-13T10:00:00Z\n"
        f"subject: {subject}\n"
        "read: false\n"
        "mailbox: default\n"
        "---\n\n"
        f"{body}\n"
    )


# -- receiver trust boundary -------------------------------------------------


def test_publish_writes_valid_message_atomically(tmp_path: Path) -> None:
    inbox = tmp_path / "messages" / "inbox"
    published = publish_message(_message(), inbox)

    assert published.parent == inbox
    assert published.name.endswith("-alice-Hello.md")
    assert published.read_text() == _message()
    # No staging file may survive a successful publication.
    assert not [p for p in inbox.iterdir() if p.name.startswith(".receive-")]


@pytest.mark.parametrize("newline", ["\r", "\r\n"])
@pytest.mark.parametrize("body_only", [True, False])
def test_publish_normalizes_legacy_line_endings(
    tmp_path: Path, newline: str, body_only: bool
) -> None:
    canonical = _message(body="one\ntwo\nthree")
    raw = (
        _message(body=newline.join(["one", "two", "three"]))
        if body_only
        else canonical.replace("\n", newline)
    )
    published = publish_message(raw, tmp_path / "inbox", expected_sender="alice", self_name="bob")
    # Check stored bytes, not read_text(): universal newlines could hide a
    # validate/store mismatch by normalizing the output a second time.
    assert published.read_bytes() == canonical.encode("utf-8")


@pytest.mark.parametrize("newline", ["\r", "\r\n"])
def test_publish_checks_sender_after_normalizing_line_endings(tmp_path: Path, newline: str) -> None:
    # Readers parse stored messages with universal newlines, so a CR changes
    # which frontmatter they see; the validator must judge the same text.
    decoy = newline.join(["---", "from: alice", "to: bob", "subject: Hi", "---", ""])
    raw = decoy + _message(sender="mallory")
    inbox = tmp_path / "inbox"
    with pytest.raises(ReceiveError, match="bound to sender 'mallory', message claims 'alice'"):
        publish_message(raw, inbox, expected_sender="mallory")
    assert not inbox.exists() or not list(inbox.iterdir())


def test_sender_normalizes_carriage_returns_to_deliverable_text(tmp_path: Path) -> None:
    # A body pasted with CRLF or a lone CR is emitted as the same LF-only text
    # that the receiver stores and readers see.
    rendered = AgentTransport._format("alice", "bob", "Sub\rject", "one\r\ntwo\rthree")
    assert "\r" not in rendered
    assert "one\ntwo\nthree" in rendered
    inbox = tmp_path / "inbox"
    publish_message(rendered, inbox, expected_sender="alice")
    assert len(list(inbox.iterdir())) == 1


@pytest.mark.parametrize(
    "raw, match",
    [
        ("no frontmatter here\n", "no valid YAML frontmatter"),
        ("---\nfrom: alice\n---\n\nbody\n", "no 'to' field"),
        ("---\nto: bob\n---\n\nbody\n", "no 'from' field"),
        ("---\nfrom: alice\nto: bob\n---\n\nbody\n", "no 'subject' field"),
        (_message(body="   "), "empty body"),
        (_message().replace("from: alice", "from: ../etc"), "invalid sender name"),
        (_message() + "\x00", "NUL byte"),
    ],
)
def test_publish_rejects_invalid_messages(tmp_path: Path, raw: str, match: str) -> None:
    inbox = tmp_path / "inbox"
    with pytest.raises(ReceiveError, match=match):
        publish_message(raw, inbox)
    assert not inbox.exists() or not list(inbox.iterdir())


@pytest.mark.parametrize(
    "subject",
    [
        r"Hi\nthere",
        r"Hi\x1bthere",
        r"Hi\x85there",
        r"Hi\u2028there",
        r"Hi\u2028",
        r"\x85Hi",
        r"\nHi",
        r"Hi\n\n",
    ],
)
def test_publish_refuses_control_characters_in_subject(tmp_path: Path, subject: str) -> None:
    raw = f'---\nfrom: alice\nto: bob\nsubject: "{subject}"\n---\n\nbody\n'
    with pytest.raises(ReceiveError, match="line break or control character"):
        publish_message(raw, tmp_path / "inbox")


@pytest.mark.parametrize("subject", ['"Hi\\tthere"', "Hi\n  there", "|\n  Hi"])
def test_publish_accepts_harmless_subject_whitespace(tmp_path: Path, subject: str) -> None:
    # A tab, a folded plain scalar, and a block scalar's trailing newline.
    raw = f"---\nfrom: alice\nto: bob\nsubject: {subject}\n---\n\nbody\n"
    assert publish_message(raw, tmp_path / "inbox").is_file()


def test_expected_sender_binding_is_per_key(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    with pytest.raises(ReceiveError, match="bound to sender 'bob'"):
        publish_message(_message(sender="alice"), inbox, expected_sender="bob")
    published = publish_message(_message(sender="alice"), inbox, expected_sender="Alice")
    assert published.exists()


def test_message_addressed_elsewhere_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ReceiveError, match="addressed to 'carol'"):
        publish_message(_message(recipient="carol"), tmp_path, self_name="bob")
    published = publish_message(_message(recipient="Bob"), tmp_path, self_name="bob")
    assert published.exists()


@pytest.mark.parametrize(
    "original, accepted",
    [
        (None, True),
        ("", True),
        ("gptmail agent receive", True),
        ("gptmail agent receive --mailbox work", True),
        ("uv run gptmail agent receive", True),
        ("AGENT_NAME=bob gptmail agent receive", True),
        ("AGENT_NAME=bob uv run gptmail agent receive --expect-sender alice", True),
        ("AGENT_NAME=bob ls", False),
        ("ls", False),
        ("rm -rf /", False),
        ("gptmail agent receive; rm -rf /", False),
        ("gptmail agent pending", False),
    ],
)
def test_original_command_check(original: str | None, accepted: bool) -> None:
    if accepted:
        check_original_command(original)
    else:
        with pytest.raises(ReceiveError, match="receive-only endpoint"):
            check_original_command(original)


def test_publication_never_clobbers_an_existing_message(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    first = inbox / "20260101-000000-000000-alice-Hello.md"
    first.write_text("original\n")
    staged = tmp_path / "staged"
    staged.write_text("second\n")

    # The receiver's own naming is timestamped; this exercises the no-clobber
    # rule directly (a same-name message must never be replaced).
    from gptmail.transport.receive import _link_no_clobber

    published = _link_no_clobber(staged, inbox, first.name)
    assert published.name == "20260101-000000-000000-alice-Hello-2.md"
    assert first.read_text() == "original\n"
    assert published.read_text() == "second\n"


def test_publication_stamps_receiver_arrival(tmp_path: Path) -> None:
    old = 1_000_000_000
    raw = _message()
    inbox = tmp_path / "inbox"
    published = publish_message(raw, inbox)
    os.utime(published, (old, old))
    republished = publish_message(_message(subject="Second"), inbox)
    assert republished.stat().st_mtime > old


def test_message_filename_is_path_safe() -> None:
    name = message_filename({"from": "../../etc", "subject": "a/b\nc" + "d" * 100}, now=None)
    assert "/" not in name and "\\" not in name and "\n" not in name
    assert name.endswith(".md")
    assert len(name) <= 100


def test_receive_accepts_a_sender_rendered_message(
    tmp_path: Path, clean_agent_scanner: None
) -> None:
    """Integration: bytes the real sender renders must pass the receiver.

    The unit cases use a hand-written message; this feeds the exact output of
    ``AgentTransport.send`` (session id, reply_expected, a subject containing
    separators) through the receiver and then reads it back with a recipient
    transport, so the two halves cannot drift.
    """
    from gptmail.transport.agent import AgentTransport

    sender = AgentTransport(tmp_path / "alice" / "messages", "alice")
    message_id = sender.send(
        "bob", "Release / check: v1.2 & notes", "Line one.\n\n---\n\nLine two.\n"
    )
    raw = (sender.outbox / message_id).read_text()

    published = publish_message(raw, tmp_path / "bob" / "messages" / "inbox", self_name="bob")
    recipient = AgentTransport(tmp_path / "bob" / "messages", "bob")
    assert [name for name, _s, _t in recipient.list_inbox()] == [published.name]
    body = recipient.read(published.name)
    assert "Release / check: v1.2 & notes" in body
    assert "Line two." in body


def test_mailbox_name_traversal_is_refused(tmp_path: Path) -> None:
    from gptmail.transport.receive import mailbox_inbox

    with pytest.raises(ReceiveError, match="invalid mailbox"):
        mailbox_inbox(tmp_path, "../../etc")
    assert mailbox_inbox(tmp_path, "work") == tmp_path / "mailboxes" / "work" / "inbox"


@pytest.mark.parametrize("field", ["from", "to", "subject"])
@pytest.mark.parametrize("value", ["[alice, bob]", "{name: alice}", "42", "true"])
def test_receive_requires_text_fields(tmp_path: Path, field: str, value: str) -> None:
    raw = _message().replace(
        {"from": "from: alice", "to": "to: bob", "subject": "subject: Hello"}[field],
        f"{field}: {value}",
    )
    with pytest.raises(ReceiveError, match="must be a string"):
        publish_message(raw, tmp_path / "inbox")
    assert not (tmp_path / "inbox").exists()


@pytest.mark.parametrize("field", ["from", "to", "subject"])
def test_receive_rejects_aliased_collection_before_stringifying(tmp_path: Path, field: str) -> None:
    # A modest expansion reproduces the coercion bug without exhausting the host.
    aliases = "a0: &a0 [x, x]\n" + "".join(
        f"a{n}: &a{n} [*a{n - 1}, *a{n - 1}]\n" for n in range(1, 10)
    )
    raw = (
        _message()
        .replace("---\n", "---\n" + aliases, 1)
        .replace(
            {"from": "from: alice", "to": "to: bob", "subject": "subject: Hello"}[field],
            f"{field}: *a9",
        )
    )
    with pytest.raises(ReceiveError, match="YAML aliases"):
        publish_message(raw, tmp_path / "inbox")


@pytest.mark.parametrize("field,value", [("from", " alice "), ("to", " bob ")])
def test_receive_refuses_unroutable_whitespace_addresses(
    tmp_path: Path, field: str, value: str
) -> None:
    raw = _message().replace("from: alice" if field == "from" else "to: bob", f"{field}: '{value}'")
    with pytest.raises(ReceiveError, match="surrounding whitespace"):
        publish_message(raw, tmp_path / "inbox", expected_sender="alice", self_name="bob")
    assert not (tmp_path / "inbox").exists()


@pytest.mark.parametrize("value", ["[question.md]", "{id: question.md}", "42", "true"])
def test_receive_refuses_non_text_reply_parent(tmp_path: Path, value: str) -> None:
    raw = _message().replace("from: alice", f"in_reply_to: {value}\nfrom: alice")
    with pytest.raises(ReceiveError, match="'in_reply_to' must be a string"):
        publish_message(raw, tmp_path / "inbox")
    assert not (tmp_path / "inbox").exists()


def test_receive_redelivery_sender_case_preserves_acknowledgment(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    raw = _message(sender="Alice").replace("from: Alice", "message_id: original.md\nfrom: Alice")
    original = publish_message(raw, inbox, expected_sender="alice")
    agent_cli._mark_replied(original)
    acknowledged = original.read_text()
    duplicate = publish_message(
        raw.replace("from: Alice", "from: alice"), inbox, expected_sender="alice"
    )
    assert duplicate == original
    assert original.read_text() == acknowledged
    assert list(inbox.glob("*.md")) == [original]
    # A different authenticated sender may legitimately use the same logical ID.
    different = publish_message(
        raw.replace("from: Alice", "from: carol"), inbox, expected_sender="carol"
    )
    assert different != original


def test_concurrent_redelivery_of_one_message_id_publishes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two retries of one push racing each other must not both publish.

    The message-id dedupe scan and the link are one step: if retry 2 could
    scan while retry 1 sits between its scan and its link, both would miss each
    other and the inbox would hold the message twice (gptme/gptme-contrib#2972).
    """
    import threading

    from gptmail.transport import receive

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    raw = _message().replace("from: alice", "message_id: original.md\nfrom: alice")
    real_link = receive._link_no_clobber
    in_link = threading.Event()
    release = threading.Event()
    links: list[str] = []

    def gated_link(staged: Path, dest: Path, filename: str) -> Path:
        links.append(filename)
        if len(links) == 1:  # retry 1 passed its dedupe scan, paused before linking
            in_link.set()
            assert release.wait(10)
        return real_link(staged, dest, filename)

    monkeypatch.setattr(receive, "_link_no_clobber", gated_link)
    results: list[Path] = []
    first = threading.Thread(target=lambda: results.append(publish_message(raw, inbox)))
    second_done = threading.Event()

    def publish_second() -> None:
        results.append(publish_message(raw, inbox))
        second_done.set()

    second = threading.Thread(target=publish_second)
    first.start()
    assert in_link.wait(10)
    second.start()
    assert not second_done.wait(0.5), "retry 2 scanned for duplicates mid-publication"
    release.set()
    first.join(10)
    second.join(10)
    assert second_done.is_set()
    assert len(links) == 1
    assert len(set(results)) == 1
    assert list(inbox.glob("*.md")) == results[:1]


# -- CLI surface -------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "messages" / "inbox").mkdir(parents=True)
    (tmp_path / "messages" / "outbox").mkdir(parents=True)
    monkeypatch.setenv("AGENT_NAME", "bob")
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND", raising=False)
    monkeypatch.delenv("GPTMAIL_SENDER", raising=False)
    monkeypatch.delenv("GPTMAIL_RECEIVE_MAILBOX", raising=False)
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)
    return tmp_path


def test_receive_publishes_stdin_message(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["receive"], input=_message())
    assert result.exit_code == 0, result.output
    published = workspace / "messages" / "inbox" / result.output.strip()
    assert published.exists()
    assert published.read_text() == _message()


def test_receive_refuses_foreign_ssh_command(workspace: Path, monkeypatch) -> None:
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "ls -la")
    result = CliRunner().invoke(agent, ["receive"], input="")
    assert result.exit_code == 1
    assert "refused command" in result.output
    assert not list((workspace / "messages" / "inbox").iterdir())


def test_receive_enforces_byte_limit(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["receive", "--max-bytes", "20"], input=_message())
    assert result.exit_code == 1
    assert "exceeds the 20-byte receive limit" in result.output
    assert not list((workspace / "messages" / "inbox").iterdir())


def test_receive_rejects_invalid_utf8(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["receive"], input=b"---\nfrom: \xff\n---\n")
    assert result.exit_code == 1
    assert "not valid UTF-8" in result.output


def test_receive_empty_stdin_is_refused(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["receive"], input="")
    assert result.exit_code == 1
    assert "no message on stdin" in result.output


def test_receive_honours_expect_sender_and_mailbox(workspace: Path) -> None:
    result = CliRunner().invoke(
        agent,
        ["receive", "--expect-sender", "carol", "--mailbox", "work"],
        input=_message(sender="alice"),
    )
    assert result.exit_code == 1
    assert "bound to sender 'carol'" in result.output

    result = CliRunner().invoke(
        agent,
        ["receive", "--expect-sender", "alice", "--mailbox", "work"],
        input=_message(sender="alice"),
    )
    assert result.exit_code == 0, result.output
    published = workspace / "messages" / "mailboxes" / "work" / "inbox" / result.output.strip()
    assert published.exists()


# -- sender side: one ssh invocation, no scp/mkdir ---------------------------


def _capture_subprocess(monkeypatch: pytest.MonkeyPatch, *, returncode: int = 0) -> list[list]:
    calls: list[list] = []

    def fake_run(argv, **kwargs):
        calls.append({"argv": list(argv), "stdin": kwargs.get("stdin"), "kwargs": kwargs})
        return subprocess.CompletedProcess(argv, returncode, stdout=b"", stderr=b"nope")

    monkeypatch.setattr(agent_cli.subprocess, "run", fake_run)
    return calls


def test_receive_only_delivery_is_a_single_ssh_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = tmp_path / "msg.md"
    message.write_text(_message())
    calls = _capture_subprocess(monkeypatch)

    deliver = agent_cli._ssh_deliver({"bob": {"ssh": "bob@bob", "delivery": "receive-only"}})
    assert deliver(message, "bob") is True

    assert len(calls) == 1
    argv = calls[0]["argv"]
    assert argv[0] == "ssh"
    assert argv[-1] == "gptmail agent receive"
    # No remote path, mkdir, scp or cleanup command is needed or sent.
    assert not {"mkdir", "scp", "rm"} & set(argv)
    assert calls[0]["stdin"] is not None


def test_receive_only_delivery_reports_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    message = tmp_path / "msg.md"
    message.write_text(_message())
    _capture_subprocess(monkeypatch, returncode=1)

    deliver = agent_cli._ssh_deliver({"bob": {"ssh": "bob@bob", "delivery": "receive-only"}})
    assert deliver(message, "bob") is False
    err = capsys.readouterr().err
    assert "receive-only endpoint refused" in err


def test_receive_only_delivery_uses_configured_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = tmp_path / "msg.md"
    message.write_text(_message())
    calls = _capture_subprocess(monkeypatch)

    deliver = agent_cli._ssh_deliver(
        {
            "bob": {
                "ssh": "bob@bob",
                "delivery": "receive-only",
                "receive_command": "uv run gptmail agent receive",
            }
        }
    )
    assert deliver(message, "bob") is True
    assert calls[0]["argv"][-1] == "uv run gptmail agent receive"


def test_pending_fleet_skips_receive_only_peers(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pending --fleet`` must not SSH (or warn) at a shell-less peer."""
    import json

    import yaml

    (workspace / "messages" / "agents.yaml").write_text(
        yaml.dump({"carol": {"ssh": "carol@carol", "delivery": "receive-only"}})
    )
    calls: list[tuple] = []
    monkeypatch.setattr(agent_cli, "_remote_pending_rows", lambda *a, **k: calls.append(a) or [])

    result = CliRunner().invoke(agent, ["pending", "--for", "erik", "--fleet", "--json"])
    assert result.exit_code == 0, result.output
    assert calls == []
    assert "missing required key" not in result.output
    assert json.loads(result.stdout) == []


def test_legacy_delivery_still_requires_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = tmp_path / "msg.md"
    message.write_text(_message())
    calls = _capture_subprocess(monkeypatch)

    deliver = agent_cli._ssh_deliver({"bob": {"ssh": "bob@bob"}})
    assert deliver(message, "bob") is False
    assert calls == []


def test_receive_only_round_trip_preserves_thread_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_agent_scanner: None
) -> None:
    from gptmail.transport.agent import AgentTransport, meta_of

    alice_root = tmp_path / "alice"
    bob_root = tmp_path / "bob"
    alice = AgentTransport(alice_root / "messages", "alice")
    original_id = alice.send("bob", "Question", "Original question")
    original = publish_message(
        (alice.outbox / original_id).read_text(), bob_root / "messages" / "inbox"
    )
    assert original.name != original_id
    monkeypatch.setenv("AGENT_NAME", "bob")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: bob_root)
    monkeypatch.setattr(agent_cli, "_load_agents", lambda **kw: {})
    monkeypatch.setattr(agent_cli, "_ssh_deliver", lambda *a, **kw: lambda *a: True)
    result = CliRunner().invoke(agent, ["reply", original.name, "Answer"])
    assert result.exit_code == 0, result.output
    bob = AgentTransport(bob_root / "messages", "bob")
    reply_path = next(bob.outbox.glob("*.md"))
    assert meta_of(reply_path)["in_reply_to"] == original_id
    received_reply = publish_message(reply_path.read_text(), alice.inbox)
    assert "Original question" in alice.read(received_reply.name, include_thread=True)
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: alice_root)
    parents, messages = agent_cli._local_thread_messages(["default"])
    target = agent_cli._thread_key(original_id)
    assert any(agent_cli._reaches_thread(key, target, parents) for key, _, _ in messages)


def test_failed_receive_only_reply_stays_pending(workspace: Path) -> None:
    from gptmail.transport.agent import AgentTransport, meta_of

    inbox = workspace / "messages" / "inbox"
    original = publish_message(_message(), inbox)
    transport = AgentTransport(workspace / "messages", "bob")
    reply = transport.outbox / "reply.md"
    reply.write_text(
        "---\nfrom: bob\nto: alice\nsubject: 'Re: Hello'\n"
        f"in_reply_to: {original.name}\ndelivered: false\n---\n\nAnswer\n"
    )
    reply_meta = meta_of(reply)
    assert reply_meta is not None
    assert reply_meta["in_reply_to"] == original.name
    assert reply_meta["delivered"] is False
    assert agent_cli._is_push_reachable(
        "alice", {"alice": {"ssh": "alice@alice", "delivery": "receive-only"}}
    )
    pending = agent_cli._pending_messages(
        workspace / "messages",
        "bob",
        0,
        agents={"alice": {"ssh": "alice@alice", "delivery": "receive-only"}},
        no_reply_subject_patterns=[],
    )
    assert [message["file"] for message in pending] == [original.name]
    # Control: this same parseable reply suppresses pending once delivered.
    reply.write_text(reply.read_text().replace("delivered: false", "delivered: true"))
    assert (
        agent_cli._pending_messages(
            workspace / "messages",
            "bob",
            0,
            agents={"alice": {"ssh": "alice@alice", "delivery": "receive-only"}},
            no_reply_subject_patterns=[],
        )
        == []
    )


def test_pending_messages_skips_old_outbox_stats_while_preserving_old_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old outbox files are not stat'd when only recent replies can match, while
    replies to old outbox threads (by filename or custom message_id) still work.
    """
    from datetime import datetime, timedelta, timezone

    messages = tmp_path / "messages"
    inbox = messages / "inbox"
    outbox = messages / "outbox"
    inbox.mkdir(parents=True)
    outbox.mkdir(parents=True)

    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_prefix = (now - timedelta(hours=1)).strftime("%Y%m%d-%H%M%S")
    old_outbox_name = "20260101-120000-bob-old-thread.md"
    old_outbox = outbox / old_outbox_name
    old_outbox.write_text(
        "---\nfrom: bob\nto: alice\nsubject: Old thread\ntimestamp: 2026-01-01T12:00:00Z\n---\n\nHi\n"
    )
    old_custom = outbox / "20260102-120000-bob-custom.md"
    old_custom.write_text(
        "---\nfrom: bob\nto: alice\nsubject: Custom\n"
        "message_id: custom-old-id\ntimestamp: 2026-01-02T12:00:00Z\n---\n\nHi\n"
    )

    # 1) Recent inbox reply to an old outbox filename: eliminated without stat'ing any outbox file.
    thread_reply = inbox / f"{recent_prefix}-alice-re-old.md"
    thread_reply.write_text(
        f"---\nfrom: alice\nto: bob\nsubject: 'Re: Old thread'\n"
        f"timestamp: {recent_ts}\nin_reply_to: {old_outbox_name}\n---\n\nAck\n"
    )
    seen_outbox: list[str] = []
    real_meta_of = agent_cli.meta_of

    def spy_meta_of(path: Path) -> dict | None:
        if path.parent == outbox:
            seen_outbox.append(path.name)
        return real_meta_of(path)

    monkeypatch.setattr(agent_cli, "meta_of", spy_meta_of)
    assert (
        agent_cli._pending_messages(messages, "bob", 7, agents={}, no_reply_subject_patterns=[])
        == []
    )
    assert seen_outbox == []

    # 2) Recent inbox ask + recent outbox reply: only recent outbox file is stat'd, not old ones.
    recent_ask_name = f"{recent_prefix}-alice-fresh-ask.md"
    (inbox / recent_ask_name).write_text(
        f"---\nfrom: alice\nto: bob\nsubject: Fresh ask\ntimestamp: {recent_ts}\n---\n\nPlease do X\n"
    )
    recent_reply_name = f"{recent_prefix}-bob-re-fresh-ask.md"
    (outbox / recent_reply_name).write_text(
        f"---\nfrom: bob\nto: alice\nsubject: 'Re: Fresh ask'\n"
        f"timestamp: {recent_ts}\nin_reply_to: {recent_ask_name}\n---\n\nDone\n"
    )
    seen_outbox.clear()
    assert (
        agent_cli._pending_messages(messages, "bob", 7, agents={}, no_reply_subject_patterns=[])
        == []
    )
    assert seen_outbox == [recent_reply_name]

    # 3) Recent inbox reply to an old outbox custom message_id: falls back to scanning outbox.
    (inbox / f"{recent_prefix}-alice-re-custom.md").write_text(
        f"---\nfrom: alice\nto: bob\nsubject: 'Re: Custom'\n"
        f"timestamp: {recent_ts}\nin_reply_to: custom-old-id\n---\n\nAck\n"
    )
    seen_outbox.clear()
    assert (
        agent_cli._pending_messages(messages, "bob", 7, agents={}, no_reply_subject_patterns=[])
        == []
    )
    assert old_custom.name in seen_outbox


@pytest.mark.parametrize("reply_age_days", [0, 4])
@pytest.mark.parametrize("window", [0, 7])
def test_pending_messages_keeps_replies_to_future_dated_sender_mail(
    tmp_path: Path, reply_age_days: int, window: int
) -> None:
    """SCP/pull keeps the sender's clock in both filename and frontmatter."""
    from datetime import datetime, timedelta, timezone

    messages = tmp_path / "messages"
    inbox = messages / "inbox"
    outbox = messages / "outbox"
    inbox.mkdir(parents=True)
    outbox.mkdir()
    now = datetime.now(timezone.utc)
    sender_time = now + timedelta(days=3)
    ask_name = f"{sender_time:%Y%m%d-%H%M%S}-alice-question.md"
    (inbox / ask_name).write_text(
        "---\nfrom: alice\nto: bob\nsubject: Question\n"
        f"timestamp: {sender_time.isoformat()}\n---\n\nPlease do X\n"
    )
    reply_time = now - timedelta(days=reply_age_days)
    reply = outbox / f"{reply_time:%Y%m%d-%H%M%S}-bob-answer.md"
    reply.write_text(
        "---\nfrom: bob\nto: alice\nsubject: Answer\n"
        f"timestamp: {reply_time.isoformat()}\nin_reply_to: {ask_name}\n"
        "delivered: true\n---\n\nDone\n"
    )
    assert (
        agent_cli._pending_messages(
            messages, "bob", window, agents={}, no_reply_subject_patterns=[]
        )
        == []
    )
    # The un-stamped inbox message really is pending if the outbox reply is absent.
    reply.unlink()
    assert [
        m["file"]
        for m in agent_cli._pending_messages(
            messages, "bob", window, agents={}, no_reply_subject_patterns=[]
        )
    ] == [ask_name]


def test_receive_selects_workspace_without_git_or_login_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.chdir(home)
    monkeypatch.setenv("AGENT_NAME", "bob")
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "gptmail agent receive")
    result = CliRunner().invoke(
        agent,
        ["receive", "--workspace", str(root), "--expect-sender", "alice", "--mailbox", "default"],
        input=_message(),
    )
    assert result.exit_code == 0, result.output
    assert (root / "messages" / "inbox" / result.output.strip()).exists()
    assert not (home / "messages").exists()


def test_general_watch_observes_new_receive_only_push(workspace: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        agent_cli,
        "_load_agents",
        lambda: {"alice": {"ssh": "alice@alice", "delivery": "receive-only"}},
    )

    def arrive(_seconds):
        publish_message(_message(), workspace / "messages" / "inbox")

    monkeypatch.setattr(agent_cli.time, "sleep", arrive)
    result = CliRunner().invoke(agent, ["watch", "--once", "--pull", "--timeout", "1s"])
    assert result.exit_code == 0, result.output
    assert "Hello" in result.output


def test_pull_skips_logical_id_already_received(workspace: Path, monkeypatch) -> None:
    raw = _message().replace("from: alice", "message_id: original.md\nfrom: alice")
    original = publish_message(raw, workspace / "messages" / "inbox")
    agent_cli._mark_replied(original)
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *a, **kw: [
            {"file": "original.md", "from": "alice", "to": "bob", "mailbox": "default"}
        ],
    )

    def no_copy(*a, **kw):
        pytest.fail("Already-received logical ID must not be fetched again")

    monkeypatch.setattr(agent_cli.subprocess, "run", no_copy)
    new, failed, unreachable = agent_cli._fetch_from_agent(
        "alice",
        {"ssh": "alice@alice", "workspace": "/srv/alice"},
        self_name="bob",
        mailboxes=["default"],
        all_mailboxes=False,
    )
    assert new == [] and not failed and not unreachable
    assert len(list(original.parent.glob("*.md"))) == 1


def test_watch_local_filename_recognizes_logical_ancestor(workspace: Path, monkeypatch) -> None:
    original = publish_message(
        _message().replace("from: alice", "message_id: original.md\nfrom: alice"),
        workspace / "messages" / "inbox",
    )
    (workspace / "messages" / "outbox" / "reply.md").write_text(
        "---\nfrom: bob\nto: alice\nsubject: Re\nin_reply_to: original.md\n---\n\nAnswer\n"
    )
    followup = publish_message(
        _message(subject="Followup").replace("from: alice", "in_reply_to: reply.md\nfrom: alice"),
        original.parent,
    )
    monkeypatch.setattr(
        agent_cli,
        "_load_agents",
        lambda: {"alice": {"ssh": "alice@alice", "delivery": "receive-only"}},
    )
    result = CliRunner().invoke(
        agent, ["watch", "--thread", original.name, "--once", "--timeout", "0.01s"]
    )
    assert result.exit_code == 0, result.output
    assert followup.name in result.output


def test_receive_only_refuses_implicit_named_mailbox_routing(tmp_path: Path, monkeypatch) -> None:
    message = tmp_path / "message.md"
    message.write_text(_message())
    calls = _capture_subprocess(monkeypatch)
    deliver = agent_cli._ssh_deliver(
        {"bob": {"ssh": "bob@bob", "delivery": "receive-only"}}, mailbox="ops"
    )
    assert deliver(message, "bob") is False
    assert calls == []


def test_receive_preserves_existing_logical_message_and_ack(tmp_path: Path) -> None:
    from gptmail.transport.agent import meta_of

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    raw = _message().replace("from: alice", "message_id: original.md\nfrom: alice")
    existing = inbox / "original.md"
    existing.write_text(raw)
    agent_cli._mark_replied(existing)
    result = publish_message(raw, inbox)
    assert result == existing
    assert meta_of(result)["replied"] is True
    assert list(inbox.glob("*.md")) == [existing]


def test_general_watch_keeps_timely_push_at_deadline(workspace: Path, monkeypatch) -> None:
    import time

    now = [time.monotonic()]
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        agent_cli,
        "_load_agents",
        lambda: {"alice": {"ssh": "alice@alice", "delivery": "receive-only"}},
    )

    def arrive(seconds):
        publish_message(_message(), workspace / "messages" / "inbox")
        now[0] += seconds

    monkeypatch.setattr(agent_cli.time, "sleep", arrive)
    result = CliRunner().invoke(agent, ["watch", "--once", "--timeout", "1s"])
    assert result.exit_code == 0, result.output
    assert "Hello" in result.output


@pytest.mark.parametrize("do_pull", [False, True])
def test_mixed_watch_reports_each_transport_once(workspace: Path, monkeypatch, do_pull) -> None:
    monkeypatch.setattr(
        agent_cli,
        "_load_agents",
        lambda: {
            "alice": {"ssh": "alice@alice", "delivery": "receive-only"},
            "carol": {"ssh": "carol@carol", "workspace": "/srv/carol"},
        },
    )
    polls = []

    def remote_rows(name, config, **kwargs):
        polls.append(name)
        if len(polls) == 1:
            return []
        return [{"file": "legacy.md", "from": "carol", "to": "bob", "subject": "Legacy arrival"}]

    sleeps = []

    def arrive(seconds):
        if sleeps:
            raise KeyboardInterrupt
        sleeps.append(seconds)
        publish_message(_message(subject="Push arrival"), workspace / "messages" / "inbox")
        (workspace / "messages" / "inbox" / "legacy.md").write_text(
            _message(sender="carol", subject="Legacy arrival")
        )

    pulls = []
    monkeypatch.setattr(agent_cli, "_remote_pending_rows", remote_rows)
    monkeypatch.setattr(agent_cli.time, "sleep", arrive)
    monkeypatch.setattr(agent_cli.subprocess, "run", lambda *a, **kw: pulls.append(a))
    result = CliRunner().invoke(agent, ["watch"] + (["--pull"] if do_pull else []))
    assert result.exit_code == 0, result.output
    assert result.stdout.count("Push arrival") == 1
    assert result.stdout.count("Legacy arrival") == 1
    assert polls == ["carol", "carol"]
    assert len(pulls) == int(do_pull)


@pytest.mark.parametrize("field", ["timestamp", "message_id", "in_reply_to", "extra"])
def test_receive_rejects_alias_graph_in_any_metadata(tmp_path: Path, field: str) -> None:
    aliases = "a0: &a0 [x, x]\n" + "".join(
        f"a{n}: &a{n} [*a{n - 1}, *a{n - 1}]\n" for n in range(1, 10)
    )
    raw = _message().replace("---\n", f"---\n{aliases}{field}: *a9\n", 1)
    with pytest.raises(ReceiveError, match="aliased collections"):
        publish_message(raw, tmp_path / "inbox")
    assert not (tmp_path / "inbox").exists()


@pytest.mark.parametrize(
    "original",
    [
        "/home/bob/.local/bin/gptmail agent receive",
        "/usr/local/bin/uv run /srv/mail/bin/gptmail agent receive",
        "AGENT_NAME=bob /srv/mail/bin/gptmail agent receive --workspace /srv/bob",
    ],
)
def test_receive_accepts_absolute_executable_request(original: str) -> None:
    check_original_command(original)


def test_thread_watch_reports_logical_reply_once_across_push_and_remote(
    workspace: Path, monkeypatch
) -> None:
    (workspace / "messages" / "outbox" / "question.md").write_text(
        _message(sender="bob", recipient="alice", subject="Question")
    )
    publish_message(
        _message(subject="Answer").replace(
            "from: alice", "message_id: answer.md\nin_reply_to: question.md\nfrom: alice"
        ),
        workspace / "messages" / "inbox",
    )
    monkeypatch.setattr(
        agent_cli,
        "_load_agents",
        lambda: {"alice": {"ssh": "alice@alice", "workspace": "/srv/alice"}},
    )
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *a, **kw: [
            {
                "file": "answer.md",
                "message_id": "answer.md",
                "in_reply_to": "question.md",
                "from": "alice",
                "to": "bob",
                "subject": "Answer",
            }
        ],
    )

    def stop(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(agent_cli.time, "sleep", stop)
    result = CliRunner().invoke(agent, ["watch", "--thread", "question.md"])
    assert result.exit_code == 0, result.output
    assert result.stderr.count("reply from alice: Answer") == 1


def test_receive_refuses_yaml_merge_alias_before_construction(tmp_path: Path) -> None:
    raw = _message().replace(
        "---\n", "---\na: &a {x: 1}\nb: &b [*a, *a]\nc: &c [*b, *b]\n<<: *c\n", 1
    )
    with pytest.raises(ReceiveError, match="YAML aliases"):
        publish_message(raw, tmp_path / "inbox")
    assert not (tmp_path / "inbox").exists()


def test_receive_allows_alias_syntax_in_body(tmp_path: Path) -> None:
    raw = _message(body="YAML example: &anchor [*anchor].")
    assert publish_message(raw, tmp_path / "inbox").read_text() == raw


@pytest.mark.parametrize(
    "original",
    [
        "/tmp/evil;gptmail agent receive",
        "/tmp/gptmail agent receive; ls",
        "/tmp/gptmail agent pending",
        "/tmp/ls agent receive",
        "/tmp/uv run /tmp/gptmail agent receive && ls",
    ],
)
def test_absolute_receive_request_still_refuses_other_commands(original: str) -> None:
    with pytest.raises(ReceiveError, match="refused command"):
        check_original_command(original)


# -- reply fencing (gptme-contrib#2797) --------------------------------------


def _fenced_reply(fence: object, *, parent: str | None = "orig.md", body: str = "Answer") -> str:
    lines = ["---", "from: alice", "to: bob", "subject: 'Re: Question'"]
    if parent is not None:
        lines.append(f"in_reply_to: {parent}")
    lines.append(f"reply_fence: {fence}")
    return "\n".join(lines) + f"\n---\n\n{body}\n"


def test_stale_reply_fence_is_refused_after_newer_holder(tmp_path: Path) -> None:
    """The laptop that slept past its lease (fence 1) cannot reply after the
    workstation's takeover reply (fence 2) has landed."""
    inbox = tmp_path / "inbox"
    publish_message(_fenced_reply(2, body="Workstation answer"), inbox)
    with pytest.raises(ReceiveError, match="stale reply fence 1"):
        publish_message(_fenced_reply(1, body="Late laptop answer"), inbox)
    assert [p.read_text().count("Workstation") for p in inbox.glob("*.md")] == [1]


def test_reply_fence_is_held_through_inbox_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A higher fence cannot be admitted while a lower one is mid-publication.

    Otherwise fence 2 could land in the inbox before fence 1, so the reader
    sees the superseded holder's reply as the newest one.
    """
    import threading

    from gptmail.transport import receive

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    real_link = receive._link_no_clobber
    in_link = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def gated_link(staged: Path, dest: Path, filename: str) -> Path:
        calls.append(staged.read_text(encoding="utf-8"))
        if len(calls) == 1:  # fence 1 is admitted and paused before linking
            in_link.set()
            assert release.wait(10)
        return real_link(staged, dest, filename)

    monkeypatch.setattr(receive, "_link_no_clobber", gated_link)
    first = threading.Thread(target=publish_message, args=(_fenced_reply(1, body="One"), inbox))
    second_done = threading.Event()

    def publish_second() -> None:
        publish_message(_fenced_reply(2, body="Two"), inbox)
        second_done.set()

    second = threading.Thread(target=publish_second)
    first.start()
    assert in_link.wait(10)
    second.start()
    assert not second_done.wait(0.5), "fence 2 was admitted mid-publication of fence 1"
    release.set()
    first.join(10)
    second.join(10)
    assert second_done.is_set()
    assert ["One" in c for c in calls] == [True, False]


def test_reply_fence_equal_or_higher_passes(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    publish_message(_fenced_reply(1, body="First"), inbox)
    publish_message(_fenced_reply(1, body="Follow-up from same holder"), inbox)
    publish_message(_fenced_reply(3, body="Newer holder"), inbox)
    assert len(list(inbox.glob("*.md"))) == 3


def test_reply_fence_is_scoped_per_parent_and_sender(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    publish_message(_fenced_reply(5, parent="a.md"), inbox)
    publish_message(_fenced_reply(1, parent="b.md"), inbox)
    carol = _fenced_reply(1, parent="a.md").replace("from: alice", "from: carol")
    publish_message(carol, inbox)
    assert len(list(inbox.glob("*.md"))) == 3


def test_unfenced_reply_is_unaffected_by_the_ledger(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    publish_message(_fenced_reply(4), inbox)
    unfenced = _fenced_reply(4).replace("reply_fence: 4\n", "")
    publish_message(unfenced, inbox)
    assert len(list(inbox.glob("*.md"))) == 2


@pytest.mark.parametrize(
    ("fence", "parent", "match"),
    [
        ("true", "orig.md", "must be an integer"),
        ("'2'", "orig.md", "must be an integer"),
        ("1.5", "orig.md", "must be an integer"),
        ("0", "orig.md", "out of range"),
        (str(2**63), "orig.md", "out of range"),
        ("1", None, "requires 'in_reply_to'"),
    ],
)
def test_malformed_reply_fence_is_refused(
    tmp_path: Path, fence: str, parent: str | None, match: str
) -> None:
    inbox = tmp_path / "inbox"
    with pytest.raises(ReceiveError, match=match):
        publish_message(_fenced_reply(fence, parent=parent), inbox)
    assert not inbox.exists() or not list(inbox.glob("*.md"))


def test_unreadable_reply_fence_ledger_fails_closed(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / ".reply-fences.json").write_text("{not json")
    with pytest.raises(ReceiveError, match="ledger unreadable"):
        publish_message(_fenced_reply(1), inbox)
    assert not list(inbox.glob("*.md"))


def test_reply_cli_carries_fence_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_agent_scanner: None
) -> None:
    """``agent reply --fence N`` renders a fence the real receiver enforces."""
    from gptmail.transport.agent import AgentTransport, meta_of

    alice_root = tmp_path / "alice"
    bob_root = tmp_path / "bob"
    alice = AgentTransport(alice_root / "messages", "alice")
    original_id = alice.send("bob", "Question", "Original question")
    original = publish_message(
        (alice.outbox / original_id).read_text(), bob_root / "messages" / "inbox"
    )
    monkeypatch.setenv("AGENT_NAME", "bob")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: bob_root)
    monkeypatch.setattr(agent_cli, "_load_agents", lambda **kw: {})
    monkeypatch.setattr(agent_cli, "_ssh_deliver", lambda *a, **kw: lambda *a: True)
    result = CliRunner().invoke(agent, ["reply", original.name, "Answer", "--fence", "2"])
    assert result.exit_code == 0, result.output
    reply_path = next((bob_root / "messages" / "outbox").glob("*.md"))
    assert meta_of(reply_path)["reply_fence"] == 2
    publish_message(reply_path.read_text(), alice.inbox)
    stale = reply_path.read_text().replace("reply_fence: 2", "reply_fence: 1")
    stale = stale.replace(meta_of(reply_path)["message_id"], "stale-copy.md")
    with pytest.raises(ReceiveError, match="stale reply fence 1"):
        publish_message(stale, alice.inbox)


def test_reply_cli_rejects_non_positive_fence(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["reply", "whatever.md", "Answer", "--fence", "0"])
    assert result.exit_code == 2
    assert "--fence" in result.output


def test_corrupt_reply_fence_entry_fails_closed(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / ".reply-fences.json").write_text('{"alice\\norig.md": "9"}')
    with pytest.raises(ReceiveError, match="corrupt"):
        publish_message(_fenced_reply(1), inbox)
    assert not list(inbox.glob("*.md"))


# -- reply-detection equivalence with the pre-optimisation full scan ---------


def _reference_pending_messages(
    messages_dir: Path,
    self_name: str,
    window: int,
    agents: dict[str, dict[str, str]] | None = None,
    no_reply_subject_patterns: list[re.Pattern[str]] | None = None,
) -> list[str]:
    """Verbatim pre-optimisation ``_pending_messages``, returning pending filenames.

    The perf change (``perf(gptmail): avoid stat'ing old outbox files``) only
    reorders the same filters and bounds which outbox files get stat'd. This copy
    is the behavioural oracle: every fixture below must produce the same answer
    from both implementations.
    """
    from gptmail.agent_cli import (
        _addressed_to,
        _age_days,
        _is_push_reachable,
        _reply_expected,
        entry_key,
        is_own_message,
        meta_of,
        normalize_message_id,
    )

    inbox = messages_dir / "inbox"
    outbox = messages_dir / "outbox"
    now = datetime.now(timezone.utc)
    if agents is None:
        agents = {}
    if no_reply_subject_patterns is None:
        no_reply_subject_patterns = []

    replied_to: set[tuple[str, str, str]] = set()
    my_outbox_ids: set[str] = set()
    if outbox.exists():
        for f in outbox.glob("*.md"):
            m = meta_of(f)
            if m and m.get("in_reply_to") and not m.get("receipt_for"):
                recipient = str(m.get("to") or "")
                delivered_ok = m.get("delivered") is not False
                key = entry_key(agents, recipient.strip().lower(), m.get("to_host"))
                if delivered_ok or not _is_push_reachable(key, agents):
                    replied_to.add(
                        (
                            recipient.strip().lower(),
                            str(m["in_reply_to"]),
                            str(m.get("to_host") or "").strip().lower(),
                        )
                    )
            my_outbox_ids.add(normalize_message_id(f.name))
            if m and m.get("message_id"):
                my_outbox_ids.add(normalize_message_id(m["message_id"]))

    pending: list[str] = []
    if not inbox.exists():
        return pending
    for f in sorted(inbox.glob("*.md")):
        m = meta_of(f)
        if not m:
            continue
        if m.get("from") is None or (is_own_message(m, self_name) and not m.get("to_session")):
            continue
        if m.get("receipt_for"):
            continue
        if not _addressed_to(m, self_name):
            continue
        if not _reply_expected(m, no_reply_subject_patterns):
            continue
        if m.get("replied"):
            continue
        sender = str(m.get("from")).strip().lower()
        sent_from = str(m.get("from_host") or "").strip().lower()
        if any(
            (sender, mid, host) in replied_to
            for mid in (f.name, str(m.get("message_id") or ""))
            for host in {"", sent_from}
        ):
            continue
        in_reply_to = m.get("in_reply_to")
        thread_ids = in_reply_to if isinstance(in_reply_to, list) else [in_reply_to]
        if any(normalize_message_id(tid) in my_outbox_ids for tid in thread_ids):
            continue
        if window > 0:
            age = _age_days(m, now)
            if age is not None and age > window:
                continue
        pending.append(f.name)
    return pending


PUSH_REACHABLE = {"alice": {"ssh": "alice@alice", "workspace": "/tmp/alice"}}


def _mailbox(tmp_path: Path, outbox_entries: list[tuple[str, str]]) -> Path:
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir()
    for name, text in outbox_entries:
        (messages / "outbox" / name).write_text(text)
    return messages


def _inbox_message(
    messages: Path,
    name: str,
    *,
    sender: str = "alice",
    timestamp: str = "2026-12-30T10:00:00Z",
    in_reply_to: str | None = None,
    message_id: str | None = None,
) -> str:
    frontmatter = f"---\nfrom: {sender}\nto: bob\nsubject: Ask\ntimestamp: {timestamp}\n"
    if in_reply_to is not None:
        frontmatter += f"in_reply_to: {in_reply_to}\n"
    if message_id is not None:
        frontmatter += f"message_id: {message_id}\n"
    (messages / "inbox" / name).write_text(frontmatter + "---\n\nPlease do X\n")
    return name


def _both(messages: Path, window: int, agents: dict | None = None) -> tuple[list[str], list[str]]:
    kwargs = {
        "agents": PUSH_REACHABLE if agents is None else agents,
        "no_reply_subject_patterns": [],
    }
    fast = sorted(m["file"] for m in agent_cli._pending_messages(messages, "bob", window, **kwargs))
    reference = sorted(_reference_pending_messages(messages, "bob", window, **kwargs))
    return fast, reference


@pytest.mark.parametrize(
    "outbox_entries",
    [
        pytest.param([], id="empty-outbox"),
        pytest.param(
            [
                (
                    "20260101-120000-bob-old-thread.md",
                    "---\nfrom: bob\nto: alice\nsubject: Old thread\n"
                    "timestamp: 2026-01-01T12:00:00Z\ndelivered: true\n---\n\nHi\n",
                )
            ],
            id="old-thread-filename",
        ),
        pytest.param(
            [
                (
                    "20260101-120000-bob-old-thread.md",
                    "---\nfrom: bob\nto: alice\nsubject: Old thread\n"
                    "timestamp: 2026-01-01T12:00:00Z\ndelivered: false\n---\n\nHi\n",
                )
            ],
            id="old-thread-filename-undelivered",
        ),
        pytest.param(
            [
                (
                    "20260101-120000-bob-receipt.md",
                    "---\nfrom: bob\nto: alice\nsubject: Receipt\n"
                    "timestamp: 2026-01-01T12:00:00Z\nreceipt_for: ask-message-id\n---\n\nOk\n",
                )
            ],
            id="old-receipt-only",
        ),
        pytest.param(
            [
                (
                    "20260102-120000-bob-custom.md",
                    "---\nfrom: bob\nto: alice\nsubject: Custom\n"
                    "message_id: custom-old-id\ntimestamp: 2026-01-02T12:00:00Z\n---\n\nHi\n",
                )
            ],
            id="old-custom-message-id",
        ),
    ],
)
@pytest.mark.parametrize("window", [0, 7])
def test_pending_messages_matches_pre_optimisation_full_scan(
    tmp_path: Path, outbox_entries: list[tuple[str, str]], window: int
) -> None:
    """Reply detection is unchanged by the outbox-stat optimisation.

    Covers the cases the perf rewrite makes non-obvious: an empty outbox, an ask
    whose ``in_reply_to`` names an old outbox filename (delivered or not), a
    receipt-only outbox, and a custom ``message_id`` that only frontmatter reveals.
    """
    messages = _mailbox(tmp_path, outbox_entries)
    _inbox_message(
        messages,
        "20261230-100000-alice-ask.md",
        in_reply_to="20260101-120000-bob-old-thread.md",
        message_id="ask-message-id",
    )
    _inbox_message(messages, "20261230-100001-alice-plain.md")
    fast, reference = _both(messages, window)
    assert fast == reference


def test_empty_outbox_still_reports_pending_messages(tmp_path: Path) -> None:
    """An empty outbox is an early return in the fast path; it must stay pending."""
    messages = _mailbox(tmp_path, [])
    ask = _inbox_message(messages, "20261230-100000-alice-ask.md")
    assert _both(messages, 7) == ([ask], [ask])


def test_reply_to_old_undelivered_outbox_filename_matches_prior_behaviour(
    tmp_path: Path,
) -> None:
    """The filename seed drops the thread whatever the old reply's ``delivered`` flag says.

    Both the fast path and the pre-change full scan treat a thread named by an
    outbox filename as already answered, so the ask is not pending either way.
    """
    messages = _mailbox(
        tmp_path,
        [
            (
                "20260101-120000-bob-old-thread.md",
                "---\nfrom: bob\nto: alice\nsubject: Old thread\n"
                "timestamp: 2026-01-01T12:00:00Z\ndelivered: false\n---\n\nHi\n",
            )
        ],
    )
    _inbox_message(
        messages,
        "20261230-100000-alice-re-old.md",
        in_reply_to="20260101-120000-bob-old-thread.md",
    )
    assert _both(messages, 7) == ([], [])


def test_reply_to_old_frontmatter_message_id_matches_prior_behaviour(
    tmp_path: Path,
) -> None:
    """An ask answered by an old outbox whose *frontmatter* id matches it is cleared.

    Only a stat reveals that ``message_id``, and the file's filename is older
    than any cutoff the candidate timestamp could justify, so the fast path must
    fall back to the full outbox scan instead of bounding by mtime-like names.
    """
    messages = _mailbox(
        tmp_path,
        [
            (
                "20260102-120000-bob-custom.md",
                "---\nfrom: bob\nto: alice\nsubject: Custom\n"
                "message_id: custom-old-id\ntimestamp: 2026-01-02T12:00:00Z\n---\n\nHi\n",
            )
        ],
    )
    _inbox_message(
        messages,
        "20261230-100000-alice-re-custom.md",
        in_reply_to="custom-old-id",
    )
    assert _both(messages, 7) == ([], [])


def test_recent_reply_still_clears_the_ask_with_the_cutoff_active(tmp_path: Path) -> None:
    """The bounded scan keeps working: a reply inside the window clears its ask."""
    messages = _mailbox(
        tmp_path,
        [
            (
                "20261230-110000-bob-re.md",
                "---\nfrom: bob\nto: alice\nsubject: Re\n"
                "timestamp: 2026-12-30T11:00:00Z\n"
                "in_reply_to: ask-message-id\n---\n\nDone\n",
            ),
            (
                "20250101-110000-bob-ancient.md",
                "---\nfrom: bob\nto: alice\nsubject: Ancient\n"
                "timestamp: 2025-01-01T11:00:00Z\n---\n\nOld\n",
            ),
        ],
    )
    _inbox_message(
        messages,
        "20261230-100000-alice-ask.md",
        message_id="ask-message-id",
    )
    assert _both(messages, 7) == ([], [])


@pytest.mark.parametrize("window", [0, 7])
def test_pending_messages_clears_fast_skewed_ask_after_its_stamp_becomes_past(
    tmp_path: Path, window: int
) -> None:
    """A fast sender clock cannot make the local reply look older than the ask.

    ``pull`` keeps the sender's clock in the inbox *filename* and names the file
    by it, so neither the filename stamp nor the frontmatter stamp bounds when we
    replied. Only the local arrival mtime does, and ``pull`` sets exactly that
    (``os.utime(..., arrival)``). Once the sender's stamp stops being future, the
    bounded outbox scan must still find the reply written at real arrival + 1h.
    """
    messages = _mailbox(tmp_path, [])
    now = datetime.now(timezone.utc)
    arrival = now - timedelta(days=6)
    sender_ts = arrival + timedelta(days=5)  # sender clock 5 days fast; now past
    ask_name = f"{sender_ts:%Y%m%d-%H%M%S}-alice-question.md"
    (messages / "inbox" / ask_name).write_text(
        "---\nfrom: alice\nto: bob\nsubject: Question\n"
        f"timestamp: {sender_ts:%Y-%m-%dT%H:%M:%SZ}\n---\n\nPlease do X\n"
    )
    stamp = arrival.timestamp()
    os.utime(messages / "inbox" / ask_name, (stamp, stamp))

    reply_time = arrival + timedelta(hours=1)
    (messages / "outbox" / f"{reply_time:%Y%m%d-%H%M%S}-bob-answer.md").write_text(
        "---\nfrom: bob\nto: alice\nsubject: Answer\n"
        f"timestamp: {reply_time:%Y-%m-%dT%H:%M:%SZ}\nin_reply_to: {ask_name}\n"
        "delivered: true\n---\n\nDone\n"
    )
    assert _both(messages, window) == ([], [])
