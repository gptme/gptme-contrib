"""Tests for the ``gptmail agent`` CLI subgroup (agent_cli).

Step 3 of folding agent-msg into gptmail: the CLI surface over ``AgentTransport``
plus ``ConversationTracker`` stamping. Exercised over a temp ``messages/`` dir
with no network and no git — ``_repo_root`` is patched to the temp workspace and
the SSH deliver hook is replaced with a local-copy stub (single-host delivery).

Parity target: ``scripts/agent-msg.py`` (send/broadcast/list/read/reply/pending).
See task: fold-agent-msg-into-gptmail-single-comms-tool.
"""

import io
import json
import os
import shutil
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from gptmail import agent_cli
from gptmail.agent_cli import agent
from gptmail.communication_utils.state.tracking import ConversationTracker, MessageState
from gptmail.transport.agent import meta_of, stamp_frontmatter_flags

pytestmark = pytest.mark.usefixtures("clean_agent_scanner")


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temp workspace with a messages/ dir, agents.yaml, and patched seams.

    ``alice`` is self; ``bob`` is a peer whose inbox is a local directory so the
    SSH deliver hook can be swapped for a local copy (no network).
    """
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir(parents=True)
    peer_inbox = tmp_path / "bob" / "messages" / "inbox"
    peer_inbox.mkdir(parents=True)
    (messages / "agents.yaml").write_text(
        yaml.dump({"bob": {"ssh": "bob@bob", "workspace": str(tmp_path / "bob")}})
    )

    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)

    # Replace SSH/SCP delivery with a local copy into the peer's inbox.
    def _local_deliver(agents, *, mailbox="default"):
        from gptmail.transport.agent import AgentTransport

        def _deliver(local_path: Path, _recipient: str) -> bool:
            meta = meta_of(local_path) or {}
            target_mailbox = str(meta.get("mailbox", mailbox))
            if target_mailbox == "default":
                destination = peer_inbox
            else:
                destination = tmp_path / "bob" / "messages" / "mailboxes" / target_mailbox / "inbox"
            return AgentTransport.local_deliver(destination)(local_path, _recipient)

        return _deliver

    monkeypatch.setattr(agent_cli, "_ssh_deliver", _local_deliver)
    return tmp_path


def test_doctor_reports_scanner_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_cli, "_scanner_available", lambda: True)
    result = CliRunner().invoke(agent, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "scanner: ok" in result.output


def test_doctor_fails_loudly_without_scanner(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing scanner blocks every send; `doctor` must say so up front
    (gptme-contrib#2051) rather than let the failure surface at send time."""
    monkeypatch.setattr(agent_cli, "_scanner_available", lambda: False)
    result = CliRunner().invoke(agent, ["doctor"])
    assert result.exit_code != 0
    assert "redact" in result.output
    assert "gptmail[secrets]" in result.output


def test_doctor_explains_incompatible_scanner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redact", types.ModuleType("redact"))
    result = CliRunner().invoke(agent, ["doctor"])
    assert result.exit_code == 1
    assert "Outbound secret scanner unavailable" in result.output
    assert "gptmail[secrets]" in result.output
    assert "unrelated" in result.output


def _frontmatter(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---", 2)[1])


def _only_outbox_msg(workspace: Path) -> Path:
    files = list((workspace / "messages" / "outbox").glob("*.md"))
    assert len(files) == 1, files
    return files[0]


def test_send_writes_outbox_and_delivers(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["send", "bob", "Hello", "body text"])
    assert result.exit_code == 0, result.output
    assert "Sent to bob: Hello" in result.output

    out = _only_outbox_msg(workspace)
    meta = _frontmatter(out)
    assert meta["from"] == "alice"
    assert meta["to"] == "bob"
    assert meta["subject"] == "Hello"
    assert "delivered" not in meta  # successful delivery leaves no failure stamp

    delivered = list((workspace / "bob" / "messages" / "inbox").glob("*.md"))
    assert len(delivered) == 1


def test_send_dash_reads_stdin(workspace: Path) -> None:
    """'-' is stdin, not a literal body (2026-11-12: a resend arrived as just '-')."""
    result = CliRunner().invoke(agent, ["send", "bob", "Hello", "-"], input="piped body\n")
    assert result.exit_code == 0, result.output
    assert _only_outbox_msg(workspace).read_text().rstrip().endswith("piped body")


@pytest.mark.parametrize(
    ("args", "stdin"),
    [
        (["send", "bob", "Hello", ""], None),
        (["send", "bob", "Hello", "  \n"], None),
        (["send", "bob", "Hello", "-"], ""),
        (["send", "bob", "Hello"], ""),
        (["broadcast", "Hello", "-"], "\n"),
    ],
)
def test_empty_body_is_refused(workspace: Path, args: list[str], stdin: str | None) -> None:
    result = CliRunner().invoke(agent, args, input=stdin)
    assert result.exit_code == 2, result.output
    assert "body is empty" in result.output
    assert not list((workspace / "messages" / "outbox").glob("*.md"))


def test_send_unknown_agent_errors(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["send", "nobody", "Hi", "x"])
    assert result.exit_code == 1
    assert "unknown agent" in result.output.lower()


def test_send_to_self_blocked(workspace: Path) -> None:
    """Self-send is rejected (regression: agent-msg.py had this guard, port lost it)."""
    result = CliRunner().invoke(agent, ["send", "alice", "Hi", "x"])
    assert result.exit_code == 1
    assert "yourself" in result.output.lower()
    # Nothing written to the outbox.
    assert not list((workspace / "messages" / "outbox").glob("*.md"))


def test_send_reports_delivery_failure_and_exits_nonzero(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed delivery must NOT print 'Sent' and must exit non-zero.

    Core-infra reliability: the transport stamps ``delivered: false`` on a failed
    deliver hook; the CLI must surface that rather than reporting false success.
    """

    def _failing_deliver(_agents, *, mailbox="default"):
        def _deliver(_local_path: Path, _recipient: str) -> bool:
            return False

        return _deliver

    monkeypatch.setattr(agent_cli, "_ssh_deliver", _failing_deliver)
    result = CliRunner().invoke(agent, ["send", "bob", "Hello", "body"])
    assert result.exit_code == 1, result.output
    assert "Sent to bob" not in result.output
    assert "failed" in result.output.lower()
    # The message is still saved to the outbox, stamped delivered: false.
    out = _only_outbox_msg(workspace)
    assert _frontmatter(out)["delivered"] is False


def test_reply_reports_delivery_failure_and_keeps_pending(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed reply delivery must NOT mark the original as replied and must exit non-zero.

    Mirror of test_send_reports_delivery_failure_and_exits_nonzero for the reply command.
    The inbox message must stay in ``pending`` so the sender still has a reminder to follow up.
    """

    def _failing_deliver(_agents, *, mailbox="default"):
        def _deliver(_local_path: Path, _recipient: str) -> bool:
            return False

        return _deliver

    name = _seed_inbox(workspace)
    monkeypatch.setattr(agent_cli, "_ssh_deliver", _failing_deliver)
    result = CliRunner().invoke(agent, ["reply", name, "here is my advice"])
    assert result.exit_code == 1, result.output
    assert "Replied to bob" not in result.output
    assert "failed" in result.output.lower()
    # The original inbox message must NOT be marked replied — it stays in pending.
    fm = _frontmatter(workspace / "messages" / "inbox" / name)
    assert not fm.get("replied"), "inbox message must stay unreplied on delivery failure"
    # The ConversationTracker must NOT mark the original as COMPLETED — delivery never happened.
    tracker = ConversationTracker(workspace / "messages" / ".tracking")
    state = tracker.get_message_state("agent:alice|bob", name)
    assert (
        state is None or state.state != MessageState.COMPLETED
    ), "tracker must not mark original as COMPLETED when delivery failed"


def test_reply_to_unknown_sender_does_not_remain_pending(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown sender is permanently undeliverable, not a retryable failure.

    The reply command still fails loudly and preserves the failed outbox record,
    but ``pending`` must treat that record as terminal. Otherwise every agent
    message sweep retries an address that cannot be resolved from agents.yaml.
    """
    name = _seed_inbox(workspace, sender="erb")

    def _unknown_recipient_deliver(_agents, *, mailbox="default"):
        def _deliver(_local_path: Path, _recipient: str) -> bool:
            return False

        return _deliver

    monkeypatch.setattr(agent_cli, "_ssh_deliver", _unknown_recipient_deliver)

    result = CliRunner().invoke(agent, ["reply", name, "Thanks"])

    assert result.exit_code == 1, result.output
    assert _frontmatter(_only_outbox_msg(workspace))["delivered"] is False

    pending = CliRunner().invoke(agent, ["pending"])
    assert pending.exit_code == 0, pending.output
    assert "No messages awaiting reply." in pending.output
    assert name not in pending.output


@pytest.mark.parametrize(
    "entry",
    [
        {"workspace": "/tmp/bob"},  # missing ssh
        {"ssh": "bob@bob"},  # missing workspace
        {"ssh": "", "workspace": "/tmp/bob"},  # present-but-empty ssh
    ],
)
def test_ssh_deliver_missing_key_returns_false(tmp_path: Path, entry: dict) -> None:
    """A registry entry missing (or empty) ssh/workspace returns False, not KeyError.

    Guards the deliver contract: a malformed agents.yaml stamps ``delivered: false``
    rather than raising an uncaught KeyError that aborts the whole send (greptile
    P1, #1097). Covers the empty-value case the bare ``k not in agent`` guard missed.
    """
    deliver = agent_cli._ssh_deliver({"bob": entry})
    msg = tmp_path / "msg.md"
    msg.write_text("---\nto: bob\n---\n")
    assert deliver(msg, "bob") is False


def test_ssh_deliver_pull_only_returns_true(tmp_path: Path) -> None:
    """A pull-only registry entry returns True without any SSH/SCP attempt.

    Pull-only recipients (e.g. Erik, who polls outboxes) have no inbound SSH
    target.  Returning True signals successful 'delivery' so the outbox message
    is NOT stamped ``delivered: false``.
    """
    deliver = agent_cli._ssh_deliver({"erik": {"delivery": "pull-only"}})
    msg = tmp_path / "msg.md"
    msg.write_text("---\nto: erik\n---\n\nbody\n")
    assert deliver(msg, "erik") is True


def test_send_to_pull_only_recipient_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``send`` to a pull-only recipient writes to outbox, exits 0, no failure stamp.

    Regression for the 'unknown agent' exit-1 bug: Erik is registered as pull-only
    (no ssh/workspace keys), so ``send``/``reply`` must write to the outbox and
    return 0 rather than failing with "unknown agent" or stamping delivered:false.
    """
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir(parents=True)
    (messages / "agents.yaml").write_text(yaml.dump({"erik": {"delivery": "pull-only"}}))
    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)
    # Do NOT patch _ssh_deliver — we want the real pull-only path to run.

    result = CliRunner().invoke(agent, ["send", "erik", "Hello Erik", "body text"])
    assert result.exit_code == 0, result.output
    assert "Sent to erik" in result.output

    files = list((messages / "outbox").glob("*.md"))
    assert len(files) == 1
    meta = yaml.safe_load(files[0].read_text().split("---", 2)[1])
    assert meta["to"] == "erik"
    assert "delivered" not in meta  # pull-only returns True → no failure stamp


def test_send_stamps_tracker_channel_agent(workspace: Path) -> None:
    CliRunner().invoke(agent, ["send", "bob", "Hello", "body"])
    tracker = ConversationTracker(workspace / "messages" / ".tracking")
    pending = tracker.get_pending_messages("agent:alice|bob")
    assert len(pending) == 1
    assert pending[0].channel == "agent"


def _seed_inbox(
    workspace: Path,
    sender: str = "bob",
    subject: str = "Q",
    *,
    mailbox: str = "default",
    reply_expected: bool | None = None,
) -> str:
    """Drop a message from ``sender`` into alice's inbox; return its filename."""
    inbox = workspace / "messages" / "inbox"
    if mailbox != "default":
        inbox = workspace / "messages" / "mailboxes" / mailbox / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    name = f"{ts}-{sender}-{subject}.md"
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    reply_expected_line = (
        f"reply_expected: {str(reply_expected).lower()}\n" if reply_expected is not None else ""
    )
    (inbox / name).write_text(
        f"---\nfrom: {sender}\nto: alice\n"
        f"timestamp: {timestamp}\nsubject: {subject}\nread: false\nmailbox: {mailbox}\n"
        f"{reply_expected_line}---\n\nplease advise\n"
    )
    return name


def _seed_outbox(
    workspace: Path,
    recipient: str,
    subject: str,
    *,
    mailbox: str = "default",
    sender: str = "alice",
) -> str:
    """Drop a sent message into the outbox; return its filename."""
    outbox = workspace / "messages" / "outbox"
    if mailbox != "default":
        outbox = workspace / "messages" / "mailboxes" / mailbox / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    name = f"{ts}-000000-{sender}-{subject}.md"
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (outbox / name).write_text(
        f"---\nfrom: {sender}\nto: {recipient}\n"
        f"timestamp: {timestamp}\nsubject: {subject}\nread: false\nmailbox: {mailbox}\n---\n\nbody\n"
    )
    return name


def test_list_shows_inbox(workspace: Path) -> None:
    name = _seed_inbox(workspace)
    result = CliRunner().invoke(agent, ["list"])
    assert result.exit_code == 0
    assert name in result.output
    # Unread messages are prefixed with the agent-msg.py "*" marker and the
    # sender, e.g. ``  * [..] bob: Q  (file.md)``.
    assert "* [" in result.output
    assert "bob: Q" in result.output


def test_list_unread_default_hides_read(workspace: Path) -> None:
    """Default ``list`` mirrors agent-msg.py: only unread messages show."""
    name = _seed_inbox(workspace)
    CliRunner().invoke(agent, ["read", name])  # marks it read
    result = CliRunner().invoke(agent, ["list"])
    assert result.exit_code == 0
    assert name not in result.output
    assert "No unread messages." in result.output


def test_list_all_includes_read(workspace: Path) -> None:
    """``--all`` shows read messages too, with a blank (space) marker."""
    name = _seed_inbox(workspace)
    CliRunner().invoke(agent, ["read", name])
    result = CliRunner().invoke(agent, ["list", "--all"])
    assert result.exit_code == 0
    assert name in result.output
    # Read messages render with a blank marker (no leading "*"): the line is
    # ``    [..] bob: Q  (file.md)`` — agent-msg.py's read-marker convention.
    line = next(ln for ln in result.output.splitlines() if name in ln)
    assert not line.lstrip().startswith("*")


def test_list_rejects_path_traversal_folder(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["list", "../secrets"])
    assert result.exit_code != 0
    assert "Invalid folder name" in result.output


def test_list_rejects_symlink_escaping_messages_dir(workspace: Path) -> None:
    """A plainly-named symlink inside messages/ that points outside is rejected.

    The old ``"/" in folder`` string check passed this (the name has no slash);
    the resolve-based guard follows the link and sees it escapes messages/.
    """
    secret = workspace / "secret"
    secret.mkdir()
    (workspace / "messages" / "escape").symlink_to(secret, target_is_directory=True)
    result = CliRunner().invoke(agent, ["list", "escape"])
    assert result.exit_code != 0
    assert "Invalid folder name" in result.output


def test_read_marks_read(workspace: Path) -> None:
    name = _seed_inbox(workspace)
    result = CliRunner().invoke(agent, ["read", name])
    assert result.exit_code == 0
    assert "please advise" in result.output
    assert _frontmatter(workspace / "messages" / "inbox" / name)["read"] is True


def test_read_marks_read_no_existing_key(workspace: Path) -> None:
    """read on a pull-fetched msg with no read: key stamps read: true (insert-if-missing)."""
    inbox = workspace / "messages" / "inbox"
    name = "20260101-000000-erik-Q.md"
    (inbox / name).write_text(
        "---\nfrom: erik\nto: alice\ntimestamp: 2026-01-01T00:00:00Z\n"
        "subject: Q\n---\n\nplease advise\n"
    )
    result = CliRunner().invoke(agent, ["read", name])
    assert result.exit_code == 0
    assert _frontmatter(workspace / "messages" / "inbox" / name)["read"] is True


def test_reply_marks_read_no_existing_key(workspace: Path) -> None:
    """reply on a pull-fetched msg with no read: key stamps read: true (insert-if-missing)."""
    inbox = workspace / "messages" / "inbox"
    name = "20260101-000000-bob-Q.md"
    (inbox / name).write_text(
        "---\nfrom: bob\nto: alice\ntimestamp: 2026-01-01T00:00:00Z\n"
        "subject: Q\n---\n\nplease advise\n"
    )
    CliRunner().invoke(agent, ["reply", name, "my answer"])
    fm = _frontmatter(workspace / "messages" / "inbox" / name)
    assert fm["read"] is True
    assert fm["replied"] is True


def test_pending_excludes_sender_declared_no_reply_but_list_keeps_it(
    workspace: Path,
) -> None:
    name = _seed_inbox(workspace, reply_expected=False)

    pending = CliRunner().invoke(agent, ["pending"])
    assert pending.exit_code == 0, pending.output
    assert "No messages awaiting reply" in pending.output
    assert name not in pending.output

    listed = CliRunner().invoke(agent, ["list"])
    assert listed.exit_code == 0, listed.output
    assert name in listed.output
    read = CliRunner().invoke(agent, ["read", name])
    assert read.exit_code == 0, read.output
    assert "please advise" in read.output


def test_ack_removes_from_pending_keeps_in_list_and_sends_nothing(
    workspace: Path,
) -> None:
    name = _seed_inbox(workspace)
    outbox = workspace / "messages" / "outbox"
    sent_before = sorted(outbox.glob("*.md")) if outbox.exists() else []

    before = CliRunner().invoke(agent, ["pending"])
    assert name in before.output

    acked = CliRunner().invoke(agent, ["ack", name])
    assert acked.exit_code == 0, acked.output

    after = CliRunner().invoke(agent, ["pending"])
    assert after.exit_code == 0, after.output
    assert name not in after.output
    assert name in CliRunner().invoke(agent, ["list", "--all"]).output
    fm = _frontmatter(workspace / "messages" / "inbox" / name)
    assert fm["replied"] is True
    assert fm["read"] is True
    assert (sorted(outbox.glob("*.md")) if outbox.exists() else []) == sent_before

    again = CliRunner().invoke(agent, ["ack", name])
    assert again.exit_code == 0, again.output


def test_ack_stamps_when_subject_contains_replied(workspace: Path) -> None:
    # Regression: a "replied:" substring elsewhere in frontmatter must not
    # suppress the stamp, or ack reports success while the message stays pending.
    inbox = workspace / "messages" / "inbox"
    name = "20260613-000000-000000-bob-autoreplied.md"
    (inbox / name).write_text(
        "---\nfrom: bob\nto: alice\ntimestamp: 2026-06-13T00:00:00Z\n"
        'subject: "Auto-replied: x"\nread: false\n---\n\nfyi\n'
    )
    result = CliRunner().invoke(agent, ["ack", name])
    assert result.exit_code == 0, result.output
    fm = _frontmatter(inbox / name)
    assert fm["subject"] == "Auto-replied: x"
    assert fm["replied"] is True
    assert name not in CliRunner().invoke(agent, ["pending"]).output


def test_ack_stamps_when_quoted_subject_continues_with_replied(workspace: Path) -> None:
    # A double-quoted scalar may continue on a line that looks like a key. The
    # stamp must edit parsed YAML, not raw lines, or it rewrites the subject
    # and never adds the real key.
    inbox = workspace / "messages" / "inbox"
    name = "20260613-000000-000000-bob-continued.md"
    (inbox / name).write_text(
        "---\nfrom: bob\nto: alice\ntimestamp: 2026-06-13T00:00:00Z\n"
        'subject: "Status\nreplied: soon"\nread: false\n---\n\nfyi\n'
    )
    result = CliRunner().invoke(agent, ["ack", name])
    assert result.exit_code == 0, result.output
    fm = _frontmatter(inbox / name)
    assert fm["subject"] == "Status replied: soon"
    assert fm["replied"] is True
    assert fm["read"] is True
    assert (inbox / name).read_text().endswith("\n\nfyi\n")
    assert name not in CliRunner().invoke(agent, ["pending"]).output


def test_read_stamps_when_quoted_subject_continues_with_read(workspace: Path) -> None:
    inbox = workspace / "messages" / "inbox"
    name = "20260613-000000-000000-bob-continued-read.md"
    (inbox / name).write_text(
        "---\nfrom: bob\nto: alice\ntimestamp: 2026-06-13T00:00:00Z\n"
        'subject: "Status\nread: true\nlater"\nread: false\n---\n\nfyi\n'
    )
    result = CliRunner().invoke(agent, ["read", name])
    assert result.exit_code == 0, result.output
    fm = _frontmatter(inbox / name)
    assert fm["subject"] == "Status read: true later"
    assert fm["read"] is True


def test_stamp_keeps_trailing_comment_on_rewritten_key() -> None:
    # The stamp rewrites only the value, so a comment after it survives.
    content = "---\nfrom: bob\nread: false  # initial state\nreplied:\n---\n\nfyi\n"
    stamped = stamp_frontmatter_flags(content, {"read": True, "replied": True})
    assert stamped == "---\nfrom: bob\nread: true  # initial state\nreplied: true\n---\n\nfyi\n"


def test_ack_fails_when_stamp_cannot_land(workspace: Path) -> None:
    inbox = workspace / "messages" / "inbox"
    name = "20260613-000000-000000-bob-nofm.md"
    (inbox / name).write_text("no frontmatter here\n")
    result = CliRunner().invoke(agent, ["ack", name])
    assert result.exit_code == 1
    assert "Acknowledged" not in result.output


def test_ack_unknown_message_fails(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["ack", "nope.md"])
    assert result.exit_code == 1


def test_pending_excludes_configured_no_reply_subject(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    earnings = _seed_inbox(workspace, subject="EARNINGS - ACME beat")
    escalation = _seed_inbox(workspace, subject="RISK ALERT - action needed")
    monkeypatch.setenv("AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS", r"^EARNINGS")

    result = CliRunner().invoke(agent, ["pending"])
    assert result.exit_code == 0, result.output
    assert earnings not in result.output
    assert escalation in result.output
    assert "1 message(s) awaiting reply" in result.output


def test_no_reply_subject_patterns_support_regex_commas_and_multiple_lines(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    earnings = _seed_inbox(workspace, subject="EARNINGS - ACME beat")
    digest = _seed_inbox(workspace, subject="Daily, digest")
    escalation = _seed_inbox(workspace, subject="RISK ALERT - action needed")
    monkeypatch.setenv(
        "AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS",
        "^EARNINGS\n^Daily.{2,4}digest$",
    )

    result = CliRunner().invoke(agent, ["pending"])
    assert result.exit_code == 0, result.output
    assert earnings not in result.output
    assert digest not in result.output
    assert escalation in result.output
    assert "1 message(s) awaiting reply" in result.output


def test_no_reply_subject_patterns_file_applies_without_env(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace file is the shared policy: no per-unit env var needed."""
    monkeypatch.delenv("AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS", raising=False)
    earnings = _seed_inbox(workspace, subject="EARNINGS - ACME beat")
    digest = _seed_inbox(workspace, subject="Daily digest")
    escalation = _seed_inbox(workspace, subject="RISK ALERT - action needed")
    (workspace / "messages" / "no-reply-subject-patterns").write_text(
        "# market feed\n^EARNINGS\n\n^Daily digest$\n"
    )

    result = CliRunner().invoke(agent, ["pending"])
    assert result.exit_code == 0, result.output
    assert earnings not in result.output
    assert digest not in result.output
    assert escalation in result.output


def test_no_reply_subject_patterns_file_merges_with_env(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    earnings = _seed_inbox(workspace, subject="EARNINGS - ACME beat")
    digest = _seed_inbox(workspace, subject="Daily digest")
    monkeypatch.setenv("AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS", "^EARNINGS")
    (workspace / "messages" / "no-reply-subject-patterns").write_text("^Daily digest$\n")

    result = CliRunner().invoke(agent, ["pending"])
    assert result.exit_code == 0, result.output
    assert earnings not in result.output
    assert digest not in result.output


def test_no_reply_subject_patterns_file_rejects_invalid_regex(workspace: Path) -> None:
    _seed_inbox(workspace)
    (workspace / "messages" / "no-reply-subject-patterns").write_text("[invalid\n")
    result = CliRunner().invoke(agent, ["pending"])
    assert result.exit_code != 0
    assert "Invalid no-reply-subject-patterns regex" in result.output


def test_no_reply_subject_patterns_file_keeps_hash_leading_regex(workspace: Path) -> None:
    """Only "#" / "# ..." lines are comments; "#\\d+" is a real pattern."""
    ticket = _seed_inbox(workspace, subject="TICKET#42 followup")
    other = _seed_inbox(workspace, subject="Real question")
    (workspace / "messages" / "no-reply-subject-patterns").write_text("# ticket feed\n#\\d+\n")

    result = CliRunner().invoke(agent, ["pending"])
    assert result.exit_code == 0, result.output
    assert ticket not in result.output
    assert other in result.output


def test_no_reply_subject_patterns_file_reports_undecodable_bytes(workspace: Path) -> None:
    _seed_inbox(workspace)
    policy = workspace / "messages" / "no-reply-subject-patterns"
    policy.write_bytes(b"^caf\xe9\xff\n")

    result = CliRunner().invoke(agent, ["pending"])
    assert result.exit_code == 1, result.output
    assert f"Cannot read {policy}" in result.output


@pytest.mark.parametrize("command", ["pending", "status"])
@pytest.mark.parametrize("failure", ["directory", "permission"])
def test_no_reply_subject_patterns_file_reports_read_errors(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, command: str, failure: str
) -> None:
    _seed_inbox(workspace)
    policy = workspace / "messages" / "no-reply-subject-patterns"
    if failure == "directory":
        policy.mkdir()
    else:
        policy.write_text("^Daily digest$\n")
        original_read_text = Path.read_text

        def read_text(path: Path, *args, **kwargs) -> str:
            if path == policy:
                raise PermissionError("Permission denied")
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)

    result = CliRunner().invoke(agent, [command])
    assert result.exit_code == 1, result.output
    assert f"Cannot read {policy}" in result.output
    expected_error = "Is a directory" if failure == "directory" else "Permission denied"
    assert expected_error in result.output


@pytest.mark.parametrize("command", ["pending", "status"])
def test_no_reply_subject_filter_rejects_invalid_regex(workspace: Path, command: str) -> None:
    _seed_inbox(workspace)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS", "[invalid")
        result = CliRunner().invoke(agent, [command])
    assert result.exit_code != 0
    assert "Invalid AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS regex" in result.output


def test_send_no_reply_stamps_frontmatter(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["send", "--no-reply", "bob", "FYI", "informational"])
    assert result.exit_code == 0, result.output
    assert _frontmatter(_only_outbox_msg(workspace))["reply_expected"] is False


def test_pending_lists_unanswered_then_clears_on_reply(workspace: Path) -> None:
    name = _seed_inbox(workspace)

    before = CliRunner().invoke(agent, ["pending"])
    assert "1 message(s) awaiting reply" in before.output
    assert name in before.output

    reply = CliRunner().invoke(agent, ["reply", name, "here is my advice"])
    assert reply.exit_code == 0, reply.output
    assert "Replied to bob: Re: Q" in reply.output

    # Inbox stamped replied + reply delivered + threaded.
    assert _frontmatter(workspace / "messages" / "inbox" / name)["replied"] is True
    out = _only_outbox_msg(workspace)
    assert _frontmatter(out)["in_reply_to"] == name

    after = CliRunner().invoke(agent, ["pending"])
    assert "No messages awaiting reply" in after.output


def test_reply_marks_original_completed_in_tracker(workspace: Path) -> None:
    name = _seed_inbox(workspace)
    CliRunner().invoke(agent, ["reply", name, "advice"])
    tracker = ConversationTracker(workspace / "messages" / ".tracking")
    state = tracker.get_message_state("agent:alice|bob", name)
    assert state is not None
    assert state.state == MessageState.COMPLETED


def test_pending_respects_reply_window(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # An old message (well past the 7-day SLA) is not flagged.
    inbox = workspace / "messages" / "inbox"
    (inbox / "old.md").write_text(
        "---\nfrom: bob\nto: alice\ntimestamp: 2020-01-01T00:00:00Z\n"
        "subject: ancient\nread: false\n---\n\nold question\n"
    )
    result = CliRunner().invoke(agent, ["pending"])
    assert "No messages awaiting reply" in result.output


def _seed_stale(workspace: Path) -> str:
    """An unreplied message well past the reply window."""
    name = "old.md"
    (workspace / "messages" / "inbox" / name).write_text(
        "---\nfrom: bob\nto: alice\ntimestamp: 2020-01-01T00:00:00Z\n"
        "subject: ancient\nread: false\n---\n\nold question\n"
    )
    return name


def test_reply_to_spoofed_message_id_does_not_clear_another_senders_message(
    workspace: Path,
) -> None:
    # message_id is sender-chosen. bob names carol's inbox file as his
    # message_id; answering bob must not count as answering carol.
    victim = _seed_inbox(workspace, sender="carol", subject="Carol")
    inbox = workspace / "messages" / "inbox"
    attacker = "20260613-000000-000000-bob-spoof.md"
    (inbox / attacker).write_text(
        "---\nfrom: bob\nto: alice\ntimestamp: 2026-06-13T00:00:00Z\n"
        f"subject: Spoof\nmessage_id: {victim}\nread: false\n---\n\nhi\n"
    )

    reply = CliRunner().invoke(agent, ["reply", attacker, "answer for bob"])
    assert reply.exit_code == 0, reply.output
    assert _frontmatter(_only_outbox_msg(workspace))["in_reply_to"] == victim

    pending = CliRunner().invoke(agent, ["pending"])
    assert pending.exit_code == 0, pending.output
    assert victim in pending.output
    assert attacker not in pending.output


def test_pending_warns_about_aged_out_backlog(workspace: Path) -> None:
    """An aged-out message is not listed, but its existence is never hidden.

    Regression guard: before this, an unreplied message that outlived the SLA
    window vanished from `pending` permanently, so a backlog could accumulate
    silently for months with the queue reporting "No messages awaiting reply".
    """
    _seed_stale(workspace)
    result = CliRunner().invoke(agent, ["pending"])
    assert "No messages awaiting reply" in result.output
    assert "1 unreplied message(s) older than the reply window" in result.output
    assert "--include-stale" in result.output


def test_pending_include_stale_lists_aged_out_messages(workspace: Path) -> None:
    name = _seed_stale(workspace)
    result = CliRunner().invoke(agent, ["pending", "--include-stale"])
    assert "1 message(s) awaiting reply" in result.output
    assert name in result.output
    # No dangling warning when the stale set is already being shown.
    assert "older than the reply window" not in result.output


def test_pending_warning_absent_when_no_stale_backlog(workspace: Path) -> None:
    _seed_inbox(workspace)
    result = CliRunner().invoke(agent, ["pending"])
    assert "1 message(s) awaiting reply" in result.output
    assert "older than the reply window" not in result.output


def test_status_reports_stale_backlog(workspace: Path) -> None:
    _seed_stale(workspace)
    result = CliRunner().invoke(agent, ["status"])
    assert "Pending:  0" in result.output
    assert "Stale:    1" in result.output


def test_pending_excludes_replies_to_my_messages(workspace: Path) -> None:
    """Replies to my own sent messages must not appear in pending.

    If bob replies to something I sent (in_reply_to points at my outbox ID), that
    message is bob answering me — not a new request requiring my reply. Without this
    filter, every ack or response from a peer inflates the pending count.
    """
    # Alice sends first, producing an outbox message.
    CliRunner().invoke(agent, ["send", "bob", "Question", "what do you think?"])
    outbox_files = list((workspace / "messages" / "outbox").glob("*.md"))
    assert len(outbox_files) == 1
    my_msg_id = outbox_files[0].name

    # Bob replies — inbox message whose in_reply_to points at alice's outbox message.
    inbox = workspace / "messages" / "inbox"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    reply_name = "20260613-120000-000000-bob-Re-Question.md"
    (inbox / reply_name).write_text(
        f"---\nfrom: bob\nto: alice\ntimestamp: {now_iso}\n"
        f"subject: Re: Question\nread: false\nin_reply_to: {my_msg_id}\n---\n\nbob's answer\n"
    )

    result = CliRunner().invoke(agent, ["pending"])
    assert "No messages awaiting reply" in result.output, result.output


def test_pending_excludes_consolidated_reply_to_my_messages(workspace: Path) -> None:
    """A peer may close several threads in one reply with a list of parent IDs."""
    for subject in ("Question one", "Question two"):
        result = CliRunner().invoke(agent, ["send", "bob", subject, "thoughts?"])
        assert result.exit_code == 0, result.output
    my_msg_ids = sorted(path.name for path in (workspace / "messages" / "outbox").glob("*.md"))

    inbox = workspace / "messages" / "inbox"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (inbox / "consolidated-reply.md").write_text(
        "---\n"
        "from: bob\n"
        "to: alice\n"
        f"timestamp: {now_iso}\n"
        "subject: Re: both questions\n"
        "read: false\n"
        f"in_reply_to: {json.dumps(my_msg_ids)}\n"
        "---\n\nBoth answers.\n"
    )

    result = CliRunner().invoke(agent, ["pending"])
    assert result.exit_code == 0, result.output
    assert "No messages awaiting reply" in result.output


def test_pending_reply_once_for_pull_based_recipient(workspace: Path) -> None:
    """An undelivered reply to a pull-based recipient satisfies reply-once.

    Regression for the duplicate-reply bug: a recipient absent from the registry
    (e.g. Erik, who polls the outbox) can never be delivered to, so replies stay
    ``delivered: false`` permanently. Counting only delivered replies made every
    poll re-compose a fresh, non-identical reply. A draft reply to a pull-based
    recipient must clear the inbound message from pending.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    inbox = workspace / "messages" / "inbox"
    msg = "20260615-120000-000000-erik-question.md"
    (inbox / msg).write_text(
        f"---\nfrom: erik\nto: alice\ntimestamp: {now_iso}\n"
        "subject: question\nread: false\n---\n\nplease advise\n"
    )
    # We drafted a reply, but delivery is impossible (erik is not in the registry).
    outbox = workspace / "messages" / "outbox"
    (outbox / "20260615-120100-000000-alice-Re-question.md").write_text(
        f"---\nfrom: alice\nto: erik\ntimestamp: {now_iso}\n"
        f"subject: 'Re: question'\nin_reply_to: {msg}\ndelivered: false\n---\n\nmy reply\n"
    )
    result = CliRunner().invoke(agent, ["pending"])
    assert "No messages awaiting reply" in result.output, result.output


def test_pending_keeps_undelivered_reply_to_push_recipient(workspace: Path) -> None:
    """An undelivered reply to a push-reachable recipient stays pending (retry).

    ``bob`` is registered with ssh+workspace, so ``delivered: false`` means a
    transient delivery failure, not a permanent pull-based state — the message
    must remain pending so the next cycle retries delivery.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    inbox = workspace / "messages" / "inbox"
    msg = "20260615-120000-000000-bob-question.md"
    (inbox / msg).write_text(
        f"---\nfrom: bob\nto: alice\ntimestamp: {now_iso}\n"
        "subject: question\nread: false\n---\n\nplease advise\n"
    )
    outbox = workspace / "messages" / "outbox"
    (outbox / "20260615-120100-000000-alice-Re-question.md").write_text(
        f"---\nfrom: alice\nto: bob\ntimestamp: {now_iso}\n"
        f"subject: 'Re: question'\nin_reply_to: {msg}\ndelivered: false\n---\n\nmy reply\n"
    )
    result = CliRunner().invoke(agent, ["pending"])
    assert "1 message(s) awaiting reply" in result.output, result.output
    assert msg in result.output


def test_reply_does_not_corrupt_subject_containing_read_false(workspace: Path) -> None:
    # Regression: _mark_replied must anchor its frontmatter rewrite. A subject
    # containing the literal "read: false" must survive replying intact.
    inbox = workspace / "messages" / "inbox"
    name = "20260613-000000-000000-bob-tricky.md"
    (inbox / name).write_text(
        "---\nfrom: bob\nto: alice\ntimestamp: 2026-06-13T00:00:00Z\n"
        'subject: "Auto-retry if read: false"\nread: false\n---\n\nplease advise\n'
    )
    result = CliRunner().invoke(agent, ["reply", name, "advice"])
    assert result.exit_code == 0, result.output
    fm = _frontmatter(inbox / name)
    assert fm["subject"] == "Auto-retry if read: false"  # subject untouched
    assert fm["read"] is True
    assert fm["replied"] is True


def test_status_reports_counts(workspace: Path) -> None:
    _seed_inbox(workspace)
    result = CliRunner().invoke(agent, ["status"])
    assert result.exit_code == 0
    assert "Agent:    alice" in result.output
    assert "Inbox:    1" in result.output
    assert "Pending:  1" in result.output


def test_send_named_mailbox_writes_mailbox_outbox_and_list_shows_it(
    workspace: Path,
) -> None:
    result = CliRunner().invoke(agent, ["send", "--mailbox", "ops", "bob", "Hello", "body text"])
    assert result.exit_code == 0, result.output

    outbox = workspace / "messages" / "mailboxes" / "ops" / "outbox"
    files = list(outbox.glob("*.md"))
    assert len(files) == 1
    meta = _frontmatter(files[0])
    assert meta["mailbox"] == "ops"

    listed = CliRunner().invoke(agent, ["list", "outbox", "--mailbox", "ops", "--all"])
    assert listed.exit_code == 0, listed.output
    assert files[0].name in listed.output
    assert "[ops]" in listed.output


def test_pending_named_mailbox_reply_preserves_mailbox_and_clears_only_that_mailbox(
    workspace: Path,
) -> None:
    default_msg = _seed_inbox(workspace, subject="Default")
    ops_msg = _seed_inbox(workspace, subject="Ops", mailbox="ops")

    before = CliRunner().invoke(agent, ["pending", "--mailbox", "ops"])
    assert before.exit_code == 0, before.output
    assert ops_msg in before.output
    assert default_msg not in before.output

    reply = CliRunner().invoke(agent, ["reply", ops_msg, "handled"])
    assert reply.exit_code == 0, reply.output
    assert "Replied to bob: Re: Ops" in reply.output

    ops_inbox = workspace / "messages" / "mailboxes" / "ops" / "inbox" / ops_msg
    assert _frontmatter(ops_inbox)["replied"] is True

    ops_outbox = list((workspace / "messages" / "mailboxes" / "ops" / "outbox").glob("*.md"))
    assert len(ops_outbox) == 1
    assert _frontmatter(ops_outbox[0])["mailbox"] == "ops"

    after_ops = CliRunner().invoke(agent, ["pending", "--mailbox", "ops"])
    assert "No messages awaiting reply" in after_ops.output

    after_default = CliRunner().invoke(agent, ["pending"])
    assert default_msg in after_default.output


def test_pending_all_mailboxes_combines_default_and_named(workspace: Path) -> None:
    default_msg = _seed_inbox(workspace, subject="Default")
    ops_msg = _seed_inbox(workspace, subject="Ops", mailbox="ops")

    result = CliRunner().invoke(agent, ["pending", "--all-mailboxes"])
    assert result.exit_code == 0, result.output
    assert "2 message(s) awaiting reply" in result.output
    assert default_msg in result.output
    assert ops_msg in result.output
    assert "[default]" in result.output
    assert "[ops]" in result.output


def test_pending_for_recipient_scans_local_outbox_across_mailboxes(
    workspace: Path,
) -> None:
    default_msg = _seed_outbox(workspace, "erik", "Default")
    ops_msg = _seed_outbox(workspace, "erik", "Ops", mailbox="ops")

    result = CliRunner().invoke(agent, ["pending", "--for", "erik", "--all-mailboxes"])
    assert result.exit_code == 0, result.output
    assert "2 message(s) pending for erik" in result.output
    assert default_msg in result.output
    assert ops_msg in result.output
    assert "[default]" in result.output
    assert "[ops]" in result.output
    assert "alice " in result.output


def test_pending_for_recipient_json_emits_machine_readable_rows(
    workspace: Path,
) -> None:
    default_msg = _seed_outbox(workspace, "erik", "Default")
    ops_msg = _seed_outbox(workspace, "erik", "Ops", mailbox="ops")

    result = CliRunner().invoke(
        agent,
        ["pending", "--for", "erik", "--all-mailboxes", "--json", "--local-only"],
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert [row["file"] for row in rows] == [default_msg, ops_msg]
    assert rows[0]["agent"] == "alice"
    assert rows[0]["workspace"] == str(workspace)
    assert rows[0]["mailbox"] == "default"
    assert rows[1]["mailbox"] == "ops"


def test_pending_for_recipient_ignores_outbox_rows_without_to_field(
    workspace: Path,
) -> None:
    outbox = workspace / "messages" / "outbox"
    malformed = outbox / "20260616-120000-000000-alice-missing-to.md"
    malformed.write_text(
        "---\nfrom: alice\ntimestamp: 2026-06-16T12:00:00Z\nsubject: Missing to\n---\n\nbody\n"
    )

    result = CliRunner().invoke(agent, ["pending", "--for", "erik", "--json", "--local-only"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == []


def test_matches_recipient_normalizes_recipient_argument() -> None:
    assert agent_cli._matches_recipient({"to": ["Erik"]}, "ERIK")


@pytest.mark.parametrize("named_mailbox_exists", [False, True])
def test_pending_for_recipient_fleet_propagates_all_mailboxes(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, named_mailbox_exists: bool
) -> None:
    local_msg = _seed_outbox(workspace, "erik", "Local")
    ops_msg = (
        _seed_outbox(workspace, "erik", "Ops", mailbox="ops") if named_mailbox_exists else None
    )

    def _fake_remote_pending_rows(
        agent_name: str,
        agent_cfg: dict[str, str],
        *,
        recipient: str,
        mailboxes: list[str],
        all_mailboxes: bool,
    ) -> list[dict]:
        assert agent_name == "bob"
        assert recipient == "erik"
        assert mailboxes == (["default", "ops"] if named_mailbox_exists else ["default"])
        assert all_mailboxes is True
        return [
            {
                "agent": "bob",
                "file": "20260616-remote.md",
                "mailbox": "ops",
                "subject": "Remote",
                "timestamp": "2026-06-16T12:00:00Z",
                "to": "erik",
                "workspace": agent_cfg["workspace"],
            }
        ]

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _fake_remote_pending_rows)
    result = CliRunner().invoke(
        agent,
        ["pending", "--for", "erik", "--fleet", "--all-mailboxes", "--json"],
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert {row["agent"] for row in rows} == {"alice", "bob"}
    expected_files = {local_msg, "20260616-remote.md"}
    if ops_msg is not None:
        expected_files.add(ops_msg)
    assert {row["file"] for row in rows} == expected_files


def test_remote_pending_rows_warns_on_missing_transport(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = agent_cli._remote_pending_rows(
        "bob",
        {"workspace": "/tmp/bob"},
        recipient="erik",
        mailboxes=["default"],
        all_mailboxes=False,
    )

    captured = capsys.readouterr()
    assert rows is None
    assert "Warning: skipping bob; missing required key(s): ssh" in captured.err


def test_remote_pending_rows_returns_none_on_invalid_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Result:
        stdout = "not valid json {"

    monkeypatch.setattr(agent_cli.subprocess, "run", lambda *a, **kw: Result())
    rows = agent_cli._remote_pending_rows(
        "bob",
        {"ssh": "bob.example", "workspace": "/srv/bob"},
        recipient="erik",
        mailboxes=["default"],
        all_mailboxes=False,
    )

    captured = capsys.readouterr()
    assert rows is None
    assert "Warning: invalid pending JSON from bob" in captured.err


def test_remote_pending_rows_returns_none_on_non_list_payload(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Result:
        stdout = '{"unexpected": "dict"}'

    monkeypatch.setattr(agent_cli.subprocess, "run", lambda *a, **kw: Result())
    rows = agent_cli._remote_pending_rows(
        "bob",
        {"ssh": "bob.example", "workspace": "/srv/bob"},
        recipient="erik",
        mailboxes=["default"],
        all_mailboxes=False,
    )

    captured = capsys.readouterr()
    assert rows is None
    assert "Warning: invalid pending payload from bob" in captured.err


def test_remote_pending_rows_all_mailboxes_is_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[str] = []

    class Result:
        stdout = "[]"

    def _run(cmd, **kwargs):
        commands.append(cmd[-1])
        return Result()

    monkeypatch.setattr(agent_cli.subprocess, "run", _run)
    agent_cfg = {"ssh": "bob.example", "workspace": "/srv/bob"}

    agent_cli._remote_pending_rows(
        "bob",
        agent_cfg,
        recipient="erik",
        mailboxes=["default"],
        all_mailboxes=True,
    )
    agent_cli._remote_pending_rows(
        "bob",
        agent_cfg,
        recipient="erik",
        mailboxes=["default"],
        all_mailboxes=False,
    )

    assert "--all-mailboxes" in commands[0]
    assert "--mailbox default" in commands[1]


def test_pending_stays_silent_without_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir(parents=True)
    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)

    result = CliRunner().invoke(agent, ["pending"])
    assert result.exit_code == 0
    assert "Warning: no agent registry" not in result.output
    assert "No messages awaiting reply." in result.output


def test_status_warns_once_without_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir(parents=True)
    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)

    result = CliRunner().invoke(agent, ["status"])
    assert result.exit_code == 0
    assert result.output.count("Warning: no agent registry") == 1


@pytest.fixture
def multi_peer_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace with two peers (bob, gordon) plus self (alice) in the registry.

    Delivery is routed locally per-recipient so ``broadcast`` can be exercised
    without SSH or spamming real agents (the task's stated reason it went
    untested live). ``alice`` appears in agents.yaml to verify self-exclusion.
    """
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir(parents=True)

    peers = ["bob", "gordon"]
    inboxes = {}
    registry = {"alice": {"ssh": "alice@alice", "workspace": str(tmp_path)}}
    for name in peers:
        inbox = tmp_path / name / "messages" / "inbox"
        inbox.mkdir(parents=True)
        inboxes[name] = inbox
        registry[name] = {"ssh": f"{name}@{name}", "workspace": str(tmp_path / name)}
    (messages / "agents.yaml").write_text(yaml.dump(registry))

    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)

    def _routing_deliver(_agents, *, mailbox="default"):
        def _deliver(local_path: Path, recipient: str) -> bool:
            dest = inboxes.get(recipient)
            if dest is None:
                return False
            meta = meta_of(local_path) or {}
            target_mailbox = str(meta.get("mailbox", mailbox))
            if target_mailbox == "default":
                final_dest = dest
            else:
                final_dest = (
                    tmp_path / recipient / "messages" / "mailboxes" / target_mailbox / "inbox"
                )
            final_dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_path, final_dest / local_path.name)
            return True

        return _deliver

    monkeypatch.setattr(agent_cli, "_ssh_deliver", _routing_deliver)
    return tmp_path


def test_broadcast_delivers_to_all_peers_except_self(
    multi_peer_workspace: Path,
) -> None:
    """Broadcast reaches every registry peer but not self; outbox has one per peer."""
    result = CliRunner().invoke(agent, ["broadcast", "Standup", "all hands"])
    assert result.exit_code == 0, result.output
    assert "Sent to bob: Standup" in result.output
    assert "Sent to gordon: Standup" in result.output

    # One outbox record per peer (bob + gordon), none addressed to self.
    outbox = list((multi_peer_workspace / "messages" / "outbox").glob("*.md"))
    assert len(outbox) == 2
    recipients = {_frontmatter(f)["to"] for f in outbox}
    assert recipients == {"bob", "gordon"}
    assert "alice" not in recipients

    # Each peer inbox received exactly one message.
    for name in ("bob", "gordon"):
        delivered = list((multi_peer_workspace / name / "messages" / "inbox").glob("*.md"))
        assert len(delivered) == 1, name
        assert "delivered" not in _frontmatter(delivered[0])  # no failure stamp


def test_broadcast_reports_partial_delivery_failure(
    multi_peer_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If one recipient's delivery fails, broadcast exits non-zero and names it.

    Core-infra reliability: a partially-failed broadcast must not look like full
    success. The reachable peer still gets the message; the failed one is stamped
    ``delivered: false`` and surfaced.
    """

    def _bob_only_deliver(_agents, *, mailbox="default"):
        def _deliver(local_path: Path, recipient: str) -> bool:
            if recipient != "bob":
                return False  # gordon unreachable
            meta = meta_of(local_path) or {}
            target_mailbox = str(meta.get("mailbox", mailbox))
            if target_mailbox == "default":
                dest = multi_peer_workspace / "bob" / "messages" / "inbox"
            else:
                dest = (
                    multi_peer_workspace
                    / "bob"
                    / "messages"
                    / "mailboxes"
                    / target_mailbox
                    / "inbox"
                )
                dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_path, dest / local_path.name)
            return True

        return _deliver

    monkeypatch.setattr(agent_cli, "_ssh_deliver", _bob_only_deliver)
    result = CliRunner().invoke(agent, ["broadcast", "Standup", "all hands"])
    assert result.exit_code == 1, result.output
    assert "Sent to bob: Standup" in result.output
    assert "Delivery to gordon FAILED" in result.output
    assert "Broadcast incomplete: 1 delivery failure(s)." in result.output

    # gordon's outbox record is stamped delivered: false; bob's is not.
    by_to = {
        _frontmatter(f)["to"]: _frontmatter(f)
        for f in (multi_peer_workspace / "messages" / "outbox").glob("*.md")
    }
    assert by_to["gordon"]["delivered"] is False
    assert "delivered" not in by_to["bob"]


def test_ssh_control_path_stays_under_socket_limit() -> None:
    """ControlPath must stay under the 107-char Unix domain socket path limit."""
    long_target = f"user@{'x' * 200}.example.com"
    ctl_path = agent_cli._ssh_control_path(long_target)
    assert len(ctl_path) <= 107, f"ControlPath too long: {len(ctl_path)} chars: {ctl_path}"
    basename = os.path.basename(ctl_path)
    assert basename.startswith("ssh-ctl-")
    uid, hash_part = basename.removeprefix("ssh-ctl-").split("-", 1)
    assert uid.isdigit()
    assert len(hash_part) == 32
    int(hash_part, 16)  # must be valid hex


def test_ssh_control_path_deterministic() -> None:
    """Same SSH target must produce the same ControlPath."""
    target = "bob@bob.lxc"
    p1 = agent_cli._ssh_control_path(target)
    p2 = agent_cli._ssh_control_path(target)
    assert p1 == p2


def test_ssh_control_path_different_targets_differ() -> None:
    """Different SSH targets must produce different ControlPaths."""
    p1 = agent_cli._ssh_control_path("alice@alice.lxc")
    p2 = agent_cli._ssh_control_path("bob@bob.lxc")
    assert p1 != p2


# ---------------------------------------------------------------------------
# watch command tests
# ---------------------------------------------------------------------------


def _make_row(filename: str, subject: str, sender: str = "bob", recipient: str = "erik") -> dict:
    return {
        "file": filename,
        "subject": subject,
        "from": sender,
        "to": recipient,
        "timestamp": "2026-09-07T12:00:00Z",
    }


def test_watch_detects_new_message_once(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """watch --once emits a formatted line when a new outbox message appears."""
    calls: list[int] = [0]

    def _fake_remote_rows(
        agent_name: str,
        agent_cfg: dict,
        *,
        recipient: str,
        mailboxes: list,
        all_mailboxes: bool,
    ) -> list[dict]:
        calls[0] += 1
        if calls[0] == 1:
            return []  # baseline: empty
        # First poll: one new message
        return [_make_row("20260907-120000-bob-Hello.md", "Hello from bob")]

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _fake_remote_rows)
    monkeypatch.setattr(agent_cli.time, "sleep", lambda _: None)

    result = CliRunner().invoke(agent, ["watch", "--to", "erik", "--once"])
    assert result.exit_code == 0, result.output
    assert "NEW reply from bob" in result.output
    assert "Hello from bob" in result.output
    assert "20260907-120000-bob-Hello.md" in result.output
    assert "(0 -> 1)" in result.output


def test_watch_emits_count_transition_for_multiple_new_messages(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """watch shows old→new count when multiple messages appear at once."""
    calls: list[int] = [0]

    def _fake_remote_rows(
        agent_name: str,
        agent_cfg: dict,
        *,
        recipient: str,
        mailboxes: list,
        all_mailboxes: bool,
    ) -> list[dict]:
        calls[0] += 1
        if calls[0] == 1:
            return [_make_row("20260907-110000-bob-Earlier.md", "Earlier")]
        return [
            _make_row("20260907-110000-bob-Earlier.md", "Earlier"),
            _make_row("20260907-120000-bob-Later.md", "Later"),
        ]

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _fake_remote_rows)
    monkeypatch.setattr(agent_cli.time, "sleep", lambda _: None)

    result = CliRunner().invoke(agent, ["watch", "--to", "erik", "--once"])
    assert result.exit_code == 0, result.output
    assert "Later" in result.output
    assert "Earlier" not in result.output  # not new
    assert "(1 -> 2)" in result.output


def test_watch_baseline_failure_then_success_no_spurious_event(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If baseline fails, first successful poll establishes baseline (no event)."""
    calls: list[int] = [0]
    stop: list[bool] = [False]

    def _fake_remote_rows(
        agent_name: str,
        agent_cfg: dict,
        *,
        recipient: str,
        mailboxes: list,
        all_mailboxes: bool,
    ) -> list[dict] | None:
        calls[0] += 1
        if calls[0] == 1:
            return None  # baseline probe fails
        if calls[0] == 2:
            stop[0] = True
            return [_make_row("20260907-existing.md", "Existing")]
        return []

    def _fake_sleep(_: int) -> None:
        if stop[0]:
            raise KeyboardInterrupt

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _fake_remote_rows)
    monkeypatch.setattr(agent_cli.time, "sleep", _fake_sleep)

    result = CliRunner().invoke(agent, ["watch", "--to", "erik"])
    assert result.exit_code == 0, result.output
    # The existing message on first successful probe must NOT generate an event.
    assert "NEW reply" not in result.output
    assert "Watch stopped." in result.output


def test_watch_skips_pull_only_agents(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Agents with delivery=pull-only are excluded from the watch set."""
    # Add a pull-only agent to the registry.
    config_path = workspace / "messages" / "agents.yaml"
    registry = yaml.safe_load(config_path.read_text())
    registry["gordon"] = {"delivery": "pull-only"}
    config_path.write_text(yaml.dump(registry))

    probed: list[str] = []

    def _fake_remote_rows(
        agent_name: str,
        agent_cfg: dict,
        *,
        recipient: str,
        mailboxes: list,
        all_mailboxes: bool,
    ) -> list[dict]:
        probed.append(agent_name)
        return []

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _fake_remote_rows)
    monkeypatch.setattr(
        agent_cli.time, "sleep", lambda _: (_ for _ in ()).throw(KeyboardInterrupt())
    )

    result = CliRunner().invoke(agent, ["watch", "--to", "erik"])
    assert result.exit_code == 0, result.output
    assert "gordon" not in probed
    assert "bob" in probed


def test_watch_from_filter_restricts_agents(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--from limits watch to the named agents only."""
    # Add gordon to the registry alongside bob.
    config_path = workspace / "messages" / "agents.yaml"
    registry = yaml.safe_load(config_path.read_text())
    registry["gordon"] = {"ssh": "gordon@gordon", "workspace": "/gordon"}
    config_path.write_text(yaml.dump(registry))

    probed: list[str] = []

    def _fake_remote_rows(
        agent_name: str,
        agent_cfg: dict,
        *,
        recipient: str,
        mailboxes: list,
        all_mailboxes: bool,
    ) -> list[dict]:
        probed.append(agent_name)
        return []

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _fake_remote_rows)
    monkeypatch.setattr(
        agent_cli.time, "sleep", lambda _: (_ for _ in ()).throw(KeyboardInterrupt())
    )

    result = CliRunner().invoke(agent, ["watch", "--to", "erik", "--from", "bob"])
    assert result.exit_code == 0, result.output
    assert "bob" in probed
    assert "gordon" not in probed


def test_watch_warns_unknown_from_agent(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--from with an unknown agent name emits a warning and continues with known ones."""
    probed: list[str] = []

    def _fake_remote_rows(
        agent_name: str,
        agent_cfg: dict,
        *,
        recipient: str,
        mailboxes: list,
        all_mailboxes: bool,
    ) -> list[dict]:
        probed.append(agent_name)
        return []

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _fake_remote_rows)
    monkeypatch.setattr(
        agent_cli.time, "sleep", lambda _: (_ for _ in ()).throw(KeyboardInterrupt())
    )

    result = CliRunner().invoke(agent, ["watch", "--to", "erik", "--from", "bob,nobody"])
    assert result.exit_code == 0, result.output
    assert "unknown agent 'nobody'" in result.output
    assert "bob" in probed


def test_watch_no_ssh_agents_exits_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """watch exits non-zero when there are no SSH-reachable agents to watch."""
    messages = tmp_path / "messages"
    (messages / "inbox").mkdir(parents=True)
    (messages / "outbox").mkdir(parents=True)
    (messages / "agents.yaml").write_text(yaml.dump({"erik": {"delivery": "pull-only"}}))
    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)

    result = CliRunner().invoke(agent, ["watch", "--to", "erik"])
    assert result.exit_code != 0
    assert "No SSH-reachable agents" in result.output


# --- send-site duplicate guard -------------------------------------------------


def _peer_inbox_count(workspace: Path) -> int:
    return len(list((workspace / "bob" / "messages" / "inbox").glob("*.md")))


def test_send_same_subject_to_same_agent_within_ttl_is_skipped(workspace: Path) -> None:
    first = CliRunner().invoke(agent, ["send", "bob", "Status", "one"])
    assert first.exit_code == 0, first.output
    second = CliRunner().invoke(agent, ["send", "bob", "Status", "reworded"])
    assert second.exit_code == 0, second.output
    assert "Skipping" in second.output
    assert _peer_inbox_count(workspace) == 1


def test_send_force_bypasses_outbox_dedup(workspace: Path) -> None:
    CliRunner().invoke(agent, ["send", "bob", "Status", "one"])
    result = CliRunner().invoke(agent, ["send", "bob", "Status", "two", "--force"])
    assert result.exit_code == 0, result.output
    assert _peer_inbox_count(workspace) == 2


def test_send_different_subject_is_not_a_duplicate(workspace: Path) -> None:
    CliRunner().invoke(agent, ["send", "bob", "Status", "one"])
    CliRunner().invoke(agent, ["send", "bob", "Other", "two"])
    assert _peer_inbox_count(workspace) == 2


def test_send_dedup_ignores_expired_and_failed_messages(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    CliRunner().invoke(agent, ["send", "bob", "Status", "one"])
    out = _only_outbox_msg(workspace)
    old = datetime.now(timezone.utc).timestamp() - agent_cli.OUTBOX_DEDUP_TTL - 60
    os.utime(out, (old, old))
    CliRunner().invoke(agent, ["send", "bob", "Status", "two"])
    assert _peer_inbox_count(workspace) == 2

    # A failed delivery must not block the retry.
    local_deliver = agent_cli._ssh_deliver

    def _failing_deliver(_agents, *, mailbox="default"):
        return lambda _path, _recipient: False

    monkeypatch.setattr(agent_cli, "_ssh_deliver", _failing_deliver)
    failed = CliRunner().invoke(agent, ["send", "bob", "Retry", "x"])
    assert failed.exit_code == 1, failed.output
    monkeypatch.setattr(agent_cli, "_ssh_deliver", local_deliver)
    retry = CliRunner().invoke(agent, ["send", "bob", "Retry", "x"])
    assert retry.exit_code == 0, retry.output
    assert "Skipping" not in retry.output
    assert _peer_inbox_count(workspace) == 3


def test_reply_rechecks_replied_under_lock(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sibling that stamps replied:true before we take the lock wins; we skip."""
    name = _seed_inbox(workspace)
    msg_path = workspace / "messages" / "inbox" / name
    real_lock = agent_cli._send_lock

    def lock_after_sibling_replied(transport, key):
        agent_cli._mark_replied(msg_path)  # sibling finished while we waited
        return real_lock(transport, key)

    monkeypatch.setattr(agent_cli, "_send_lock", lock_after_sibling_replied)
    result = CliRunner().invoke(agent, ["reply", name, "late answer"])
    assert result.exit_code == 0, result.output
    assert "already replied" in result.output
    assert _peer_inbox_count(workspace) == 0


def test_ack_that_cannot_be_stamped_reports_an_error(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = _seed_inbox(workspace)

    def locked(path: Path) -> None:
        raise TimeoutError("lock taken")

    monkeypatch.setattr(agent_cli, "_mark_replied", locked)
    result = CliRunner().invoke(agent, ["ack", name])
    assert result.exit_code == 1
    assert f"could not mark {name} replied: lock taken" in result.output


def test_reply_that_cannot_be_stamped_says_it_was_sent(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reply is out by then, so a crash would invite a duplicate."""
    name = _seed_inbox(workspace)

    def locked(path: Path) -> None:
        raise TimeoutError("lock taken")

    monkeypatch.setattr(agent_cli, "_mark_replied", locked)
    result = CliRunner().invoke(agent, ["reply", name, "answer"])
    assert result.exit_code == 0, result.output
    assert "Do not send it again" in result.output
    assert _peer_inbox_count(workspace) == 1


def test_undelivered_reply_that_cannot_be_stamped_still_reports_the_failure(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = _seed_inbox(workspace)

    def locked(path: Path) -> None:
        raise TimeoutError("lock taken")

    monkeypatch.setattr(agent_cli, "_mark_replied", locked)
    monkeypatch.setattr(agent_cli, "reply_mailbox", lambda meta, mailbox: "session")
    monkeypatch.setattr(agent_cli, "_delivery_failed", lambda *args, **kwargs: True)
    monkeypatch.setattr(agent_cli, "_is_push_reachable", lambda *args: False)
    result = CliRunner().invoke(agent, ["reply", name, "answer"])
    assert isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 1
    assert "could not be marked replied (lock taken)" in result.output
    assert "FAILED — saved to outbox" in result.output


@pytest.mark.parametrize("command", ["send", "reply", "broadcast"])
def test_forbidden_cli_output_never_delivered_or_marked_replied(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    import sys
    import types
    from types import SimpleNamespace

    secret = "synthetic-cli-forbidden-literal"
    scanner = types.ModuleType("redact")
    scanner.collect_secret_literals = lambda: {secret}  # type: ignore[attr-defined]
    scanner.redact = lambda text, literals: SimpleNamespace(  # type: ignore[attr-defined]
        blocked=secret in text, block_reasons=["1× literal (critical)"]
    )
    monkeypatch.setitem(sys.modules, "redact", scanner)
    name = _seed_inbox(workspace)
    if command == "reply":
        args = ["reply", name, secret]
    elif command == "broadcast":
        args = ["broadcast", "Hello", secret]
    else:
        args = ["send", "bob", "Hello", secret, "--force"]
    result = CliRunner().invoke(agent, args)
    assert result.exit_code != 0
    assert secret not in result.output
    assert isinstance(result.exception, SystemExit)  # one error line, no traceback
    assert secret not in str(result.exception)
    assert not list((workspace / "messages" / "outbox").glob("*.md"))
    assert not list((workspace / "bob" / "messages" / "inbox").glob("*.md"))
    assert not _frontmatter(workspace / "messages" / "inbox" / name).get("replied")


# ---------------------------------------------------------------------------
# thread-scoped watch / send --watch tests (gptme/gptme-contrib#2082)
# ---------------------------------------------------------------------------


def _send_root(workspace: Path) -> str:
    """Send alice -> bob and return the outbox message ID."""
    result = CliRunner().invoke(agent, ["send", "bob", "Release cross-check", "Is v1 ok?"])
    assert result.exit_code == 0, result.output
    (path,) = (workspace / "messages" / "outbox").glob("*.md")
    return path.name


def _thread_row(filename: str, in_reply_to: object, subject: str = "Re: x") -> dict:
    row = _make_row(filename, subject, sender="bob", recipient="alice")
    if in_reply_to is not None:
        row["in_reply_to"] = in_reply_to
    return row


def _write_local(folder: Path, filename: str, meta: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(f"---\n{yaml.dump(meta)}---\n\nbody\n")


def _mock_delivery_ctime(monkeypatch, timestamp):
    """Stamp simulated deliveries; metadata rewrites exercise real mtime retention."""
    write_text = Path.write_text

    def _write(path, *args, **kwargs):
        result = write_text(path, *args, **kwargs)
        os.utime(path, (timestamp(), timestamp()))
        return result

    monkeypatch.setattr(Path, "write_text", _write)


def _scripted_rows(monkeypatch: pytest.MonkeyPatch, polls: list[list[dict] | None]) -> list[str]:
    """Return successive row lists per probe (last one repeats); records probed agents."""
    probed: list[str] = []

    def _fake(agent_name: str, agent_cfg: dict, **_kw: object) -> list[dict] | None:
        probed.append(agent_name)
        return polls[min(len(probed) - 1, len(polls) - 1)]

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _fake)
    monkeypatch.setattr(agent_cli.time, "sleep", lambda _: None)
    return probed


def test_watch_thread_ignores_unrelated_and_fires_on_direct_reply(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _send_root(workspace)
    unrelated = _thread_row("20990101-000001-bob-Other.md", None, "Unrelated news")
    reply = _thread_row("20990101-000002-bob-Re.md", root, "Re: Release cross-check")
    probed = _scripted_rows(monkeypatch, [[unrelated], [unrelated], [unrelated, reply]])

    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == ["20990101-000002-bob-Re.md"]
    assert "Unrelated news" not in result.output
    # --from defaults to the root message's recipient.
    assert set(probed) == {"bob"}


def test_watch_thread_fires_on_reply_to_a_reply_via_local_chain(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """root -> bob's reply (inbox) -> alice follow-up (outbox) -> bob's 2nd reply."""
    root = _send_root(workspace)
    messages = workspace / "messages"
    _write_local(
        messages / "inbox",
        "20990101-000001-bob-Re1.md",
        {
            "from": "bob",
            "to": "alice",
            "subject": "Re: 1",
            "in_reply_to": root,
            "read": True,
        },
    )
    _write_local(
        messages / "outbox",
        "20990101-000002-alice-Followup.md",
        {
            "from": "alice",
            "to": "bob",
            "subject": "Re: 2",
            "in_reply_to": "20990101-000001-bob-Re1.md",
        },
    )
    second = _thread_row("20990101-000003-bob-Re3.md", "20990101-000002-alice-Followup.md")
    _scripted_rows(monkeypatch, [[], [second]])
    sleeps = [0]

    def _sleep(_: float) -> None:
        sleeps[0] += 1
        if sleeps[0] > 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    result = CliRunner().invoke(agent, ["watch", "--thread", root])
    assert result.exit_code == 0, result.output
    # The first reply already exists (reported at start); the reply-to-a-reply
    # arrives on the next poll and is reported once.
    assert result.stdout.strip().splitlines() == [
        "20990101-000001-bob-Re1.md",
        "20990101-000003-bob-Re3.md",
    ]


def test_watch_thread_accepts_list_in_reply_to_and_bare_ids(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _send_root(workspace)
    bare_root = root.removesuffix(".md")
    reply = _thread_row("20990101-000002-bob-Re.md", ["unrelated.md", bare_root])
    _scripted_rows(monkeypatch, [[reply]])

    result = CliRunner().invoke(agent, ["watch", "--thread", bare_root, "--once"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "20990101-000002-bob-Re.md"


def test_watch_thread_existing_reply_fires_immediately(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply present at baseline is the answer, not history to skip."""
    root = _send_root(workspace)
    reply = _thread_row("20990101-000002-bob-Re.md", root)
    probed = _scripted_rows(monkeypatch, [[reply]])

    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "20990101-000002-bob-Re.md"
    assert len(probed) == 1


def test_watch_thread_fires_on_reply_already_pulled_locally(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Late start: the periodic pull job already took the reply out of the outbox.

    This is the race from gptme/gptme-contrib#2082: a count-baselining watch that
    starts after the reply landed never fires, because the reply is both absent
    from the remote outbox and part of the baseline. Thread mode must check the
    local inbox before it begins polling.
    """
    root = _send_root(workspace)
    _write_local(
        workspace / "messages" / "inbox",
        "20990101-000001-bob-Re.md",
        {
            "from": "bob",
            "to": "alice",
            "subject": "Re: Release cross-check",
            "in_reply_to": root,
            "read": True,
        },
    )
    # Remote outbox is empty -- pull already moved the reply to our inbox.
    probed = _scripted_rows(monkeypatch, [[]])

    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once", "--pull"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "20990101-000001-bob-Re.md"
    # Fired before any blocking SSH probe, even if the sender is offline.
    assert probed == []


@pytest.mark.parametrize("ssh_peer", [False, True])
@pytest.mark.parametrize("already_delivered", [False, True])
@pytest.mark.parametrize("mailbox", ["default", "ops"])
def test_watch_thread_to_override_checks_local_inbox(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    ssh_peer: bool,
    already_delivered: bool,
    mailbox: str,
) -> None:
    """pull --as and watch --to share the workspace inbox, not its env identity."""
    monkeypatch.setenv("AGENT_NAME", "laptop")
    if not ssh_peer:
        (workspace / "messages" / "agents.yaml").write_text(
            yaml.dump({"bob": {"delivery": "pull-only"}})
        )
    root = "ask.md"
    _write_local(
        agent_cli._mailbox_root(mailbox) / "outbox",
        root,
        {"from": "dana", "to": "bob", "subject": "Ask"},
    )
    inbox = agent_cli._mailbox_root(mailbox) / "inbox"
    # Same thread, wrong recipient: broadening local scanning must not accept it.
    _write_local(
        inbox,
        "wrong-recipient.md",
        {"from": "bob", "to": "laptop", "in_reply_to": root},
    )
    probed = _scripted_rows(monkeypatch, [[]])
    clock = [1000.0]
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])

    def _deliver() -> None:
        _write_local(
            inbox,
            "reply.md",
            {"from": "bob", "to": "dana", "in_reply_to": root, "read": True},
        )

    def _sleep(seconds: float) -> None:
        clock[0] += seconds
        _deliver()

    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    if already_delivered:
        _deliver()
    result = CliRunner().invoke(
        agent,
        [
            "watch",
            "--to",
            "DANA",
            "--thread",
            root,
            "--once",
            "--pull",
            "--interval",
            "1",
            "--timeout",
            "2s",
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == ["reply.md"]
    assert probed == ([] if already_delivered or not ssh_peer else ["bob"])


def test_watch_thread_sees_push_delivered_reply_without_ssh(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pull-only peer pushes into our inbox; thread mode needs no SSH target."""
    config_path = workspace / "messages" / "agents.yaml"
    registry = yaml.safe_load(config_path.read_text())
    registry["erik"] = {"delivery": "pull-only"}
    config_path.write_text(yaml.dump(registry))
    root = "20990101-000000-alice-Ask.md"
    _write_local(
        workspace / "messages" / "outbox",
        root,
        {"from": "alice", "to": "erik", "subject": "Ask"},
    )
    probed = _scripted_rows(monkeypatch, [[]])
    inbox = workspace / "messages" / "inbox"

    def _sleep(_: float) -> None:
        _write_local(
            inbox,
            "20990101-000001-erik-Re.md",
            {"from": "erik", "to": "alice", "subject": "Re: Ask", "in_reply_to": root},
        )

    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once", "--pull"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "20990101-000001-erik-Re.md"
    assert probed == []


def test_watch_timeout_exits_nonzero(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _send_root(workspace)
    _scripted_rows(monkeypatch, [[]])
    clock = [1000.0]
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])

    def _sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--timeout", "2m"])
    assert result.exit_code == agent_cli.WATCH_TIMEOUT_EXIT
    assert "Timed out after 2m" in result.output
    assert result.stdout == ""


def test_watch_rejects_invalid_timeout(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["watch", "--timeout", "soon"])
    assert result.exit_code != 0
    assert "invalid duration" in result.output


def test_send_watch_returns_reply_id_after_pull(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows: list[dict] = []

    def _fake(agent_name: str, agent_cfg: dict, **_kw: object) -> list[dict]:
        return list(rows)

    def _sleep(_: float) -> None:
        (root_path,) = (workspace / "messages" / "outbox").glob("*.md")
        rows.append(_thread_row("20990101-000009-bob-Re.md", root_path.name))

    pulls: list[list[str]] = []

    def _pull(cmd: list[str], **_kw: object) -> None:
        pulls.append(list(cmd))
        for row in rows:
            _write_local(workspace / "messages" / "inbox", row["file"], row)

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _fake)
    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    monkeypatch.setattr(agent_cli.subprocess, "run", _pull)

    result = CliRunner().invoke(agent, ["send", "bob", "Cross-check", "ok?", "--watch"])
    assert result.exit_code == 0, result.output
    stdout = result.stdout.strip().splitlines()
    assert stdout[0] == "Sent to bob: Cross-check"
    assert stdout[-1] == "20990101-000009-bob-Re.md"
    assert pulls and pulls[0][-6:] == [
        "--as",
        "alice",
        "--mailbox",
        "default",
        "--from",
        "bob",
    ]


def test_send_prints_watch_hint(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["send", "bob", "Ask", "body"])
    assert result.exit_code == 0, result.output
    assert "gptmail agent watch --thread " in result.stderr
    assert "--once --pull --timeout 2h" in result.stderr
    no_reply = CliRunner().invoke(agent, ["send", "bob", "FYI", "body", "--no-reply"])
    assert "watch --thread" not in no_reply.output


def test_send_watch_rejects_no_reply(workspace: Path) -> None:
    result = CliRunner().invoke(agent, ["send", "bob", "FYI", "body", "--watch", "--no-reply"])
    assert result.exit_code != 0
    assert "cannot be combined with --no-reply" in result.output
    assert not list((workspace / "messages" / "outbox").glob("*.md"))


@pytest.mark.parametrize("duplicate", [False, True])
def test_send_watch_releases_send_lock_before_waiting(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, duplicate: bool
) -> None:
    """Another sender can acquire the same subject lock while a reply is awaited."""
    if duplicate:
        first = CliRunner().invoke(agent, ["send", "bob", "Status", "one"])
        assert first.exit_code == 0, first.output
    watched: list[str] = []

    def _wait(ctx, message_id, recipient, mailbox, timeout, interval):
        lock = agent_cli._send_lock(agent_cli._transport(mailbox=mailbox), "send:bob|Status")
        lock.timeout = 0
        with lock:
            watched.append(message_id)

    monkeypatch.setattr(agent_cli, "_watch_sent_reply", _wait)
    result = CliRunner().invoke(agent, ["send", "bob", "Status", "two", "--watch"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert watched == [_only_outbox_msg(workspace).name]
    assert _peer_inbox_count(workspace) == 1
    assert ("Skipping" in result.output) == duplicate


@pytest.mark.parametrize("from_filter", [None, "bob", "bob,erik"])
def test_watch_thread_filters_local_reply_senders(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, from_filter: str | None
) -> None:
    """Explicit and inferred sender filters also govern push-delivered replies."""
    root = _send_root(workspace)
    config_path = workspace / "messages" / "agents.yaml"
    registry = yaml.safe_load(config_path.read_text())
    registry.update({"charlie": {"delivery": "pull-only"}, "erik": {"delivery": "pull-only"}})
    config_path.write_text(yaml.dump(registry))
    inbox = workspace / "messages" / "inbox"
    _write_local(
        inbox,
        "20990101-000001-charlie-Re.md",
        {
            "from": "charlie",
            "to": "alice",
            "subject": "Wrong sender",
            "in_reply_to": root,
        },
    )
    _scripted_rows(monkeypatch, [[]])

    def _sleep(_: float) -> None:
        _write_local(
            inbox,
            "20990101-000002-bob-Re.md",
            {
                "from": "BOB",
                "to": "alice",
                "subject": "Expected reply",
                "in_reply_to": root,
            },
        )

    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    args = ["watch", "--thread", root, "--once"]
    if from_filter is not None:
        args += ["--from", from_filter]
    result = CliRunner().invoke(agent, args)
    assert result.exit_code == 0, result.output
    assert result.stdout.strip().splitlines() == ["20990101-000002-bob-Re.md"]
    assert "Wrong sender" not in result.output


@pytest.mark.parametrize("all_mailboxes", [False, True])
def test_watch_thread_respects_local_mailbox_scope(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, all_mailboxes: bool
) -> None:
    root = _send_root(workspace)
    ops_inbox = workspace / "messages" / "mailboxes" / "ops" / "inbox"
    _write_local(
        ops_inbox,
        "20990101-000001-bob-Ops.md",
        {"from": "bob", "to": "alice", "subject": "Ops reply", "in_reply_to": root},
    )
    _scripted_rows(monkeypatch, [[]])

    def _sleep(_: float) -> None:
        _write_local(
            workspace / "messages" / "inbox",
            "20990101-000002-bob-Default.md",
            {
                "from": "bob",
                "to": "alice",
                "subject": "Default reply",
                "in_reply_to": root,
            },
        )

    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    scope = ["--all-mailboxes"] if all_mailboxes else ["--mailbox", "default"]
    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once", *scope])
    assert result.exit_code == 0, result.output
    expected = "20990101-000001-bob-Ops.md" if all_mailboxes else "20990101-000002-bob-Default.md"
    assert result.stdout.strip().splitlines() == [expected]


@pytest.mark.parametrize("selected", [None, "default", "ops"])
def test_watch_thread_infers_mailbox_only_when_omitted(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, selected: str | None
) -> None:
    root = "20990101-000000-alice-Ask.md"
    _write_local(
        workspace / "messages" / "mailboxes" / "ops" / "outbox",
        root,
        {"from": "alice", "to": "bob", "subject": "Ask"},
    )
    for mailbox in ("default", "ops"):
        _write_local(
            agent_cli._mailbox_root(mailbox) / "inbox",
            f"reply-{mailbox}.md",
            {"from": "bob", "to": "alice", "in_reply_to": root},
        )
    scopes: list[list[str]] = []

    def _poll(_name: str, _cfg: dict, **kwargs: object) -> list[dict]:
        scopes.append(kwargs["mailboxes"])
        return []

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _poll)
    args = ["watch", "--thread", root, "--once"]
    if selected is not None:
        args += ["--mailbox", selected]
    result = CliRunner().invoke(agent, args)
    expected = selected or "ops"
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == f"reply-{expected}.md"
    assert scopes == []  # A local reply completes without an unnecessary SSH probe.


@pytest.mark.parametrize("failure", ["missing", "timeout", "oserror"])
@pytest.mark.parametrize("mailbox", ["default", "ops"])
def test_watch_thread_retries_until_matching_reply_is_pulled(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, failure: str, mailbox: str
) -> None:
    root = _send_root(workspace)
    reply = _thread_row("reply.md", root)
    reply["mailbox"] = mailbox
    _scripted_rows(monkeypatch, [[reply]])
    pulls: list[list[str]] = []

    def _pull(cmd: list[str], **_kw: object) -> None:
        pulls.append(cmd)
        if len(pulls) == 1:
            if failure == "timeout":
                raise agent_cli.subprocess.TimeoutExpired(cmd, 60)
            if failure == "oserror":
                raise OSError("pull could not start")
            # Even a successful process may fetch an unrelated row, not this reply.
            _write_local(agent_cli._mailbox_root(mailbox) / "inbox", "other.md", {})
            return
        assert len(pulls) == 2
        _write_local(agent_cli._mailbox_root(mailbox) / "inbox", "reply.md", reply)

    monkeypatch.setattr(agent_cli.subprocess, "run", _pull)
    result = CliRunner().invoke(
        agent, ["watch", "--thread", root, "--once", "--pull", "--mailbox", mailbox]
    )
    assert result.exit_code == 0, result.output
    assert len(pulls) == 2
    assert result.stdout.strip().splitlines() == ["reply.md"]
    assert pulls[-1][-4:] == ["--mailbox", mailbox, "--from", "bob"]


def test_watch_thread_failed_pull_times_out_without_reporting_reply(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _send_root(workspace)
    _scripted_rows(monkeypatch, [[_thread_row("reply.md", root)]])
    clock = [1000.0]
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        agent_cli.time,
        "sleep",
        lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    )
    monkeypatch.setattr(agent_cli.subprocess, "run", lambda *_args, **_kw: None)
    result = CliRunner().invoke(
        agent, ["watch", "--thread", root, "--once", "--pull", "--timeout", "2s"]
    )
    assert result.exit_code == agent_cli.WATCH_TIMEOUT_EXIT, result.output
    assert result.stdout == ""


def test_watch_thread_pull_summary_stays_off_stdout(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _send_root(workspace)
    reply = _thread_row("reply.md", root)
    _scripted_rows(monkeypatch, [[reply]])

    def _pull(_cmd: list[str], **kwargs: object) -> None:
        print(
            "1 new message(s) fetched into inbox:",
            file=kwargs.get("stdout", sys.stdout),
        )
        _write_local(workspace / "messages" / "inbox", "reply.md", reply)

    monkeypatch.setattr(agent_cli.subprocess, "run", _pull)
    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once", "--pull"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "reply.md\n"
    assert "1 new message(s)" in result.stderr


def test_watch_does_not_poll_after_sleep_reaches_deadline(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _send_root(workspace)
    probed = _scripted_rows(monkeypatch, [[], [_thread_row("late.md", root)]])
    clock = [1000.0]
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])

    def _sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once", "--timeout", "2s"])
    assert result.exit_code == agent_cli.WATCH_TIMEOUT_EXIT, result.output
    assert result.stdout == ""
    assert len(probed) == 1


@pytest.mark.parametrize("phase", ["baseline", "poll"])
@pytest.mark.parametrize("thread_mode", [True, False])
def test_watch_rejects_probe_results_after_deadline(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, phase: str, thread_mode: bool
) -> None:
    root = _send_root(workspace)
    clock = [1000.0]
    probes: list[str] = []
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(agent_cli.time, "sleep", lambda _: None)
    config = workspace / "messages" / "agents.yaml"
    registry = yaml.safe_load(config.read_text())
    registry["charlie"] = {"ssh": "charlie@charlie", "workspace": "/charlie"}
    config.write_text(yaml.dump(registry))

    def _poll(name: str, _cfg: dict, **_kw: object) -> list[dict]:
        probes.append(name)
        if phase == "baseline" or len(probes) == 3:
            clock[0] += 3
            return [_thread_row("late.md", root)]
        return []

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _poll)
    args = ["watch", "--from", "bob,charlie", "--once", "--timeout", "2s"]
    if thread_mode:
        args += ["--thread", root]
    result = CliRunner().invoke(agent, args)
    assert result.exit_code == agent_cli.WATCH_TIMEOUT_EXIT, result.output
    assert result.stdout == ""
    assert probes == (["bob"] if phase == "baseline" else ["bob", "charlie", "bob"])


def test_watch_caps_real_probe_to_remaining_budget(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _send_root(workspace)
    clock = [1000.0]
    budgets: list[float] = []
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])

    def _run(cmd: list[str], **kw: object) -> None:
        budgets.append(float(kw["timeout"]))
        clock[0] += budgets[-1]
        raise agent_cli.subprocess.TimeoutExpired(cmd, budgets[-1])

    monkeypatch.setattr(agent_cli.subprocess, "run", _run)
    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once", "--timeout", "2s"])
    assert result.exit_code == agent_cli.WATCH_TIMEOUT_EXIT, result.output
    assert budgets == [2.0]
    assert result.stdout == ""


@pytest.mark.parametrize("late", [False, True])
def test_watch_caps_pull_and_rejects_late_reply(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    root = _send_root(workspace)
    clock = [1000.0]
    reply = _thread_row("reply.md", root)
    wall_start = 1000.0
    _mock_delivery_ctime(monkeypatch, lambda: wall_start + (3 if late else 1))
    monkeypatch.setattr(agent_cli.time, "time", lambda: wall_start)
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])

    def _poll(*_args: object, **_kw: object) -> list[dict]:
        clock[0] += 0.5
        return [reply]

    budgets: list[float] = []

    def _pull(_cmd: list[str], **kw: object) -> None:
        budgets.append(float(kw["timeout"]))
        clock[0] += 2 if late else 0.25
        _write_local(workspace / "messages" / "inbox", "reply.md", reply)

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _poll)
    monkeypatch.setattr(agent_cli.subprocess, "run", _pull)
    result = CliRunner().invoke(
        agent, ["watch", "--thread", root, "--once", "--pull", "--timeout", "2s"]
    )
    assert result.exit_code == (agent_cli.WATCH_TIMEOUT_EXIT if late else 0), result.output
    assert result.stdout == ("" if late else "reply.md\n")
    assert budgets == [1.5]


@pytest.mark.parametrize("already_local", [True, False])
def test_watch_checks_local_reply_before_blocking_probe(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, already_local: bool
) -> None:
    root = _send_root(workspace)
    reply = _thread_row("reply.md", root)
    clock = [1000.0]
    probes: list[str] = []
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])

    def _deliver() -> None:
        _write_local(workspace / "messages" / "inbox", "reply.md", reply)

    def _poll(name: str, _cfg: dict, **_kw: object) -> list[dict]:
        probes.append(name)
        if already_local or len(probes) > 1:
            clock[0] += 3  # An offline peer must not hide a locally delivered reply.
        return []

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _poll)
    monkeypatch.setattr(agent_cli.time, "sleep", lambda _: _deliver())
    if already_local:
        _deliver()
    result = CliRunner().invoke(
        agent, ["watch", "--thread", root, "--once", "--pull", "--timeout", "2s"]
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == "reply.md\n"
    assert probes == ([] if already_local else ["bob"])


@pytest.mark.parametrize("phase", ["baseline", "poll", "sleep"])
@pytest.mark.parametrize("late", [False, True])
def test_watch_checks_push_delivery_at_deadline(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, phase: str, late: bool
) -> None:
    root = _send_root(workspace)
    reply = _thread_row("reply.md", root)
    clock = [1000.0]
    wall_start = 1000.0
    _mock_delivery_ctime(monkeypatch, lambda: wall_start + (3 if late else 1))
    monkeypatch.setattr(agent_cli.time, "time", lambda: wall_start)
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])
    probes: list[str] = []

    def _deliver() -> None:
        path = workspace / "messages" / "inbox" / "reply.md"
        _write_local(path.parent, path.name, reply)
        # The delivery boundary has already stamped receiver-local mtime.
        clock[0] += 3

    def _poll(name: str, _cfg: dict, **_kw: object) -> None:
        probes.append(name)
        if phase == "baseline" or (phase == "poll" and len(probes) == 2):
            _deliver()
        return None

    def _sleep(_seconds: float) -> None:
        if phase == "sleep":
            _deliver()

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _poll)
    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    result = CliRunner().invoke(
        agent, ["watch", "--thread", root, "--once", "--pull", "--timeout", "2s"]
    )
    assert result.exit_code == (agent_cli.WATCH_TIMEOUT_EXIT if late else 0), result.output
    assert result.stdout == ("" if late else "reply.md\n")
    assert len(probes) == (2 if phase == "poll" else 1)


@pytest.mark.parametrize("same_reply", [True, False])
@pytest.mark.parametrize("late", [False, True])
def test_watch_checks_push_delivery_during_pull(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, same_reply: bool, late: bool
) -> None:
    root = _send_root(workspace)
    remote = _thread_row("remote.md", root)
    pushed = remote if same_reply else _thread_row("pushed.md", root)
    clock = [1000.0]
    wall_start = 1000.0
    _mock_delivery_ctime(monkeypatch, lambda: wall_start + (3 if late else 1))
    monkeypatch.setattr(agent_cli.time, "time", lambda: wall_start)
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])
    _scripted_rows(monkeypatch, [[remote]])

    def _pull(cmd: list[str], **_kw: object) -> None:
        _write_local(workspace / "messages" / "inbox", pushed["file"], pushed)
        clock[0] += 3
        raise agent_cli.subprocess.TimeoutExpired(cmd, 2)

    monkeypatch.setattr(agent_cli.subprocess, "run", _pull)
    result = CliRunner().invoke(
        agent, ["watch", "--thread", root, "--once", "--pull", "--timeout", "2s"]
    )
    assert result.exit_code == (agent_cli.WATCH_TIMEOUT_EXIT if late else 0), result.output
    assert result.stdout == ("" if late else f"{pushed['file']}\n")


def test_watch_all_mailboxes_includes_newly_created_inbox(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _send_root(workspace)
    reply = _thread_row("reply.md", root)
    clock = [1000.0]
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])
    (workspace / "messages" / "agents.yaml").write_text(
        yaml.dump({"bob": {"delivery": "pull-only"}})
    )

    def _sleep(seconds: float) -> None:
        _write_local(workspace / "messages" / "mailboxes" / "ops" / "inbox", "reply.md", reply)
        clock[0] += seconds

    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    result = CliRunner().invoke(
        agent,
        [
            "watch",
            "--thread",
            root,
            "--all-mailboxes",
            "--once",
            "--interval",
            "1",
            "--timeout",
            "2s",
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == "reply.md\n"


@pytest.mark.parametrize("phase", ["baseline", "poll"])
def test_watch_matches_remote_reply_before_probing_next_peer(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    root = _send_root(workspace)
    config = workspace / "messages" / "agents.yaml"
    registry = yaml.safe_load(config.read_text())
    registry["charlie"] = {"ssh": "charlie@charlie", "workspace": "/charlie"}
    config.write_text(yaml.dump(registry))
    clock = [1000.0]
    probes: list[str] = []
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(agent_cli.time, "sleep", lambda _: None)

    def _poll(name: str, _cfg: dict, **_kw: object) -> list[dict]:
        probes.append(name)
        if phase == "poll" and len(probes) <= 2:
            return []
        clock[0] += 0.5 if name == "bob" else 3
        return [_thread_row("reply.md", root)] if name == "bob" else []

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _poll)
    result = CliRunner().invoke(
        agent,
        [
            "watch",
            "--from",
            "bob,charlie",
            "--thread",
            root,
            "--once",
            "--timeout",
            "2s",
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == "reply.md\n"
    assert probes == (["bob"] if phase == "baseline" else ["bob", "charlie", "bob"])


@pytest.mark.parametrize("all_mailboxes", [False, True])
def test_watch_pull_only_contacts_the_matching_sender(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, all_mailboxes: bool
) -> None:
    root = _send_root(workspace)
    registry = {"offline": {"ssh": "offline@offline", "workspace": "/offline"}}
    registry.update(yaml.safe_load((workspace / "messages" / "agents.yaml").read_text()))
    (workspace / "messages" / "agents.yaml").write_text(yaml.dump(registry, sort_keys=False))
    reply = _thread_row("reply.md", root)
    reply["mailbox"] = "ops" if all_mailboxes else "default"
    probes: list[str] = []

    def _poll(name: str, _cfg: dict, **_kw: object) -> list[dict]:
        probes.append(name)
        assert name == "bob", "An unrelated offline agent must not delay reply delivery"
        return [reply]

    def _run(cmd: list[str], **kwargs: object) -> None:
        if cmd[0] == "ssh":
            message = kwargs["stdout"]
            assert isinstance(message, io.BufferedWriter)
            message.write(f"---\n{yaml.dump(reply)}---\nbody\n".encode())
        else:
            # Exercise the real pull CLI, including its registry iteration.
            result = CliRunner().invoke(agent, cmd[cmd.index("pull") :])
            assert result.exit_code == 0, result.output

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _poll)
    monkeypatch.setattr(agent_cli.subprocess, "run", _run)
    args = ["watch", "--thread", root, "--once", "--pull", "--timeout", "2s"]
    if all_mailboxes:
        args.append("--all-mailboxes")
    result = CliRunner().invoke(agent, args)
    assert result.exit_code == 0, result.output
    assert result.stdout == "reply.md\n"
    assert probes == ["bob", "bob"]
    assert (agent_cli._mailbox_root(reply["mailbox"]) / "inbox" / "reply.md").is_file()


@pytest.mark.parametrize("delivery", ["local", "remote", "pull", "slow-second-pull"])
def test_watch_thread_once_stops_after_first_matching_reply(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, delivery: str
) -> None:
    root = _send_root(workspace)
    replies = [_thread_row(f"reply-{number}.md", root) for number in (1, 2)]
    clock = [1000.0]
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])
    _scripted_rows(monkeypatch, [replies])
    if delivery == "local":
        for reply in replies:
            _write_local(workspace / "messages" / "inbox", reply["file"], reply)
    pulls: list[list[str]] = []

    def _pull(cmd: list[str], **_kw: object) -> None:
        pulls.append(cmd)
        if delivery == "slow-second-pull" and len(pulls) == 2:
            clock[0] += 3
            raise agent_cli.subprocess.TimeoutExpired(cmd, 2)
        # A sender-scoped pull may deliver the entire batch, not just one reply.
        for reply in replies:
            _write_local(workspace / "messages" / "inbox", reply["file"], reply)

    monkeypatch.setattr(agent_cli.subprocess, "run", _pull)
    args = ["watch", "--thread", root, "--once", "--timeout", "2s"]
    if delivery in ("pull", "slow-second-pull"):
        args.append("--pull")
    result = CliRunner().invoke(agent, args)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["reply-1.md"]
    assert len(pulls) == (1 if "pull" in delivery else 0)


def test_watch_thread_continuous_reports_every_match_once(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _send_root(workspace)
    replies = [_thread_row(f"reply-{number}.md", root) for number in (1, 2)]
    _scripted_rows(monkeypatch, [replies])
    sleeps = [0]

    def _sleep(_seconds: float) -> None:
        sleeps[0] += 1
        if sleeps[0] == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(agent_cli.time, "sleep", _sleep)
    result = CliRunner().invoke(agent, ["watch", "--thread", root])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["reply-1.md", "reply-2.md"]
    assert sleeps[0] == 2  # The repeated batch is polled without duplicate output.


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("long_name", [False, True])
def test_ssh_push_publishes_only_complete_messages(
    tmp_path: Path, monkeypatch, failure: bool, long_name: bool
) -> None:
    """Exercise the actual remote shell commands locally, inspecting mid-SCP visibility."""
    import shlex

    inbox = tmp_path / "peer" / "messages" / "inbox"
    filename = (
        agent_cli.AgentTransport._make_filename("𐐀" * 15, "𐐀" * 33) if long_name else "reply.md"
    )
    assert len(filename.encode()) <= 255
    source = tmp_path / filename
    source.write_text("---\nfrom: bob\nto: alice\nin_reply_to: ask.md\n---\n\ncomplete body\n")
    run = agent_cli.subprocess.run

    def _run(cmd, **kwargs):
        assert cmd[0] == "ssh"
        if not cmd[-1].startswith("umask 077; cat "):
            return run(["sh", "-c", cmd[-1]], **kwargs)
        destination = Path(shlex.split(cmd[-1])[-1])
        destination.write_text(
            "---\nfrom: bob\nto: alice\nin_reply_to: ask.md\n---\n", encoding="utf-8"
        )
        assert not list(inbox.glob("*.md")), "partial transfer must not be an inbox message"
        if failure:
            raise agent_cli.subprocess.CalledProcessError(1, cmd)
        destination.write_text(source.read_text(), encoding="utf-8")
        return agent_cli.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(agent_cli.subprocess, "run", _run)
    deliver = agent_cli._ssh_deliver(
        {"alice": {"ssh": "alice@peer", "workspace": str(tmp_path / "peer")}}
    )
    assert deliver(source, "alice") is (not failure)
    if failure:
        assert not list(inbox.glob("*.md"))
    else:
        assert (inbox / source.name).read_text() == source.read_text()
    assert not list(inbox.glob(".*")), "staging files must be cleaned after success or failure"


@pytest.mark.parametrize("mailbox", ["default", "ops"])
def test_ssh_push_racing_pull_preserves_delivery_and_send_dedup(tmp_path, monkeypatch, mailbox):
    """Run the remote publication shell locally after pull wins the delivery race."""
    import shlex

    from gptmail.transport.agent import AgentTransport

    messages = tmp_path / "messages"
    messages.mkdir()
    peer = tmp_path / "peer with spaces"
    (messages / "agents.yaml").write_text(
        yaml.safe_dump({"bob": {"ssh": "bob@peer", "workspace": str(peer)}})
    )
    inbox = peer / "messages"
    if mailbox != "default":
        inbox = inbox / "mailboxes" / mailbox
    inbox = inbox / "inbox"
    monkeypatch.setenv("AGENT_NAME", "alice")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: tmp_path)
    run = agent_cli.subprocess.run
    received = []

    def _run(cmd, **kwargs):
        assert cmd[0] == "ssh"
        if not cmd[-1].startswith("umask 077; cat "):
            return run(["sh", "-c", cmd[-1]], **kwargs)
        source = Path(kwargs["stdin"].name)
        staged = Path(shlex.split(cmd[-1])[-1])
        shutil.copyfile(source, staged)
        # Periodic pull publishes the complete message before push's ln runs.
        assert AgentTransport.local_deliver(inbox)(source, "bob")
        destination = inbox / source.name
        agent_cli._mark_read(destination)
        received.append((destination, destination.read_bytes(), destination.stat().st_ino))
        return agent_cli.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(agent_cli.subprocess, "run", _run)
    args = ["send", "bob", "Race", "complete body", "--mailbox", mailbox]
    first = CliRunner().invoke(agent, args)
    assert first.exit_code == 0, first.output
    outbox = agent_cli._mailbox_root(mailbox) / "outbox"
    (sent,) = outbox.glob("*.md")
    assert (meta_of(sent) or {}).get("delivered") is not False
    second = CliRunner().invoke(agent, args)
    assert second.exit_code == 0, second.output
    assert "Skipping" in second.output
    assert len(received) == 1
    destination, contents, inode = received[0]
    assert destination.read_bytes() == contents
    assert destination.stat().st_ino == inode
    assert (meta_of(destination) or {}).get("read") is True
    assert list(outbox.glob("*.md")) == [sent]
    # No delivery temporaries; the stamp lock file stays by design.
    assert {p.name for p in inbox.glob(".*")} <= {".stamp.lock"}


@pytest.mark.parametrize("failure", ["directory", "link"])
def test_ssh_push_publication_failure_is_not_success(tmp_path, monkeypatch, failure):
    """Only an existing message file settles a failed link; other failures stay failures."""
    import shlex

    inbox = tmp_path / "peer" / "messages" / "inbox"
    source = tmp_path / "reply.md"
    source.write_text("complete body")
    run = agent_cli.subprocess.run

    def _run(cmd, **kwargs):
        assert cmd[0] == "ssh"
        if cmd[-1].startswith("python3 ") and failure == "link":
            raise agent_cli.subprocess.CalledProcessError(1, cmd)
        if not cmd[-1].startswith("umask 077; cat "):
            return run(["sh", "-c", cmd[-1]], **kwargs)
        staged = Path(shlex.split(cmd[-1])[-1])
        shutil.copyfile(source, staged)
        if failure == "directory":
            (inbox / source.name).mkdir()
        return agent_cli.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(agent_cli.subprocess, "run", _run)
    deliver = agent_cli._ssh_deliver(
        {"alice": {"ssh": "alice@peer", "workspace": str(tmp_path / "peer")}}
    )
    assert deliver(source, "alice") is False
    assert not list(inbox.glob(".*"))
    if failure == "directory":
        assert list((inbox / source.name).iterdir()) == []


@pytest.mark.parametrize("update", ["read", "mark_read", "mark_replied"])
def test_watch_retains_delivery_time_after_metadata_update(workspace, monkeypatch, update):
    root = _send_root(workspace)
    reply = _thread_row("reply.md", root)
    path = workspace / "messages" / "inbox" / "reply.md"
    clock = [1000.0]
    arrival = [1001.0]
    _mock_delivery_ctime(monkeypatch, lambda: arrival[0])
    monkeypatch.setattr(agent_cli.time, "time", lambda: 1000.0)
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])

    def _poll(*args, **kwargs):
        _write_local(path.parent, path.name, reply)
        clock[0] = 1003.0
        if update == "read":
            assert CliRunner().invoke(agent, ["read", path.name]).exit_code == 0
        elif update == "mark_read":
            agent_cli._mark_read(path)
        else:
            agent_cli._mark_replied(path)
        arrival[0] = 1003.0  # Later writes must not change the retained arrival.
        return None

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _poll)
    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once", "--timeout", "2s"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "reply.md\n"


def test_ssh_publication_works_without_gnu_ln(tmp_path, monkeypatch):
    """A BSD-like ln rejects GNU -T; publication must still work."""
    import shlex

    tools = tmp_path / "bin"
    tools.mkdir()
    ln = tools / "ln"
    ln.write_text(
        '#!/bin/sh\nfor arg do\n case "$arg" in -T) exit 64;; esac\ndone\nexec /bin/ln "$@"\n'
    )
    ln.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    source = tmp_path / "reply.md"
    source.write_text("complete body")
    run = agent_cli.subprocess.run

    def _run(cmd, **kwargs):
        result = run(["sh", "-c", cmd[-1]], **kwargs)
        if cmd[-1].startswith("umask 077; cat > "):
            # Publishing must set the arrival time itself.
            os.utime(shlex.split(cmd[-1])[-1], (1, 1))
        return result

    monkeypatch.setattr(agent_cli.subprocess, "run", _run)
    deliver = agent_cli._ssh_deliver(
        {"alice": {"ssh": "alice@peer", "workspace": str(tmp_path / "peer")}}
    )
    assert deliver(source, "alice") is True
    received = tmp_path / "peer/messages/inbox/reply.md"
    assert received.read_text() == "complete body"
    assert received.stat().st_mtime > 1


def test_watch_rejects_sender_supplied_arrival_time(workspace, monkeypatch):
    root = _send_root(workspace)
    reply = _thread_row("reply.md", root)
    reply["_local_received_at"] = 0
    clock = [1000.0]
    _mock_delivery_ctime(monkeypatch, lambda: 1003.0)
    monkeypatch.setattr(agent_cli.time, "time", lambda: 1000.0)
    monkeypatch.setattr(agent_cli.time, "monotonic", lambda: clock[0])

    def _poll(*args, **kwargs):
        _write_local(workspace / "messages/inbox", "reply.md", reply)
        agent_cli._mark_read(workspace / "messages/inbox/reply.md")
        clock[0] = 1003.0
        return []

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _poll)
    result = CliRunner().invoke(agent, ["watch", "--thread", root, "--once", "--timeout", "2s"])
    assert result.exit_code == agent_cli.WATCH_TIMEOUT_EXIT, result.output
    assert result.stdout == ""


@pytest.mark.parametrize("brk", [" ", " ", "\x85", "\r"])
def test_stamp_survives_yaml_line_breaks_that_split_does_not_count(brk: str) -> None:
    # PyYAML counts these as line breaks; a "\n"-split line index then lands one
    # line late and corrupts the frontmatter.
    content = f'---\nfrom: bob\nsubject: "a{brk}b"\nread: false\n---\n\nfyi\n'
    stamped = stamp_frontmatter_flags(content, {"read": True})
    assert stamped == f'---\nfrom: bob\nsubject: "a{brk}b"\nread: true\n---\n\nfyi\n'
    assert stamped is not None
    assert yaml.safe_load(stamped.split("---")[1])["read"] is True


# --- forgiving message-id resolution -------------------------------------
# Callers usually hold a stem or a timestamp prefix (from a journal, task file,
# or agent-mail notification) rather than the exact inbox filename. Exact-only
# resolution made those messages unreachable even though they were on disk
# (friction ledger 2026-11-27: "cannot find a visible on-disk Erik message by
# timestamp or full stem"). Resolution stays containment-checked and refuses
# ambiguous prefixes rather than guessing.


def test_resolve_message_accepts_exact_filename(workspace: Path) -> None:
    name = _seed_inbox(workspace, subject="exact")
    resolved = agent_cli._resolve_message(name)
    assert resolved is not None
    mailbox_name, path = resolved
    assert mailbox_name == "default"
    assert path.name == name


def test_resolve_message_accepts_stem_without_suffix(workspace: Path) -> None:
    name = _seed_inbox(workspace, subject="stem")
    stem = name.removesuffix(".md")
    resolved = agent_cli._resolve_message(stem)
    assert resolved is not None
    assert resolved[1].name == name


def test_resolve_message_accepts_unique_timestamp_prefix(workspace: Path) -> None:
    name = _seed_inbox(workspace, subject="prefix")
    prefix = name.split("-bob-", 1)[0]  # the timestamp part only
    assert prefix != name
    resolved = agent_cli._resolve_message(prefix)
    assert resolved is not None
    assert resolved[1].name == name


def test_resolve_message_refuses_ambiguous_prefix(workspace: Path) -> None:
    inbox = workspace / "messages" / "inbox"
    for suffix in ("one", "two"):
        (inbox / f"20260101-000000-000000-bob-shared-{suffix}.md").write_text(
            f"---\nfrom: bob\nto: alice\nsubject: {suffix}\nread: false\n---\n\nhi\n"
        )
    # Two candidates share the prefix; guessing one would reply to the wrong thread.
    assert agent_cli._resolve_message("20260101-000000-000000-bob-shared") is None
    # An empty id must never match everything.
    assert agent_cli._resolve_message("") is None


def test_resolve_message_refuses_path_traversal(workspace: Path) -> None:
    _seed_outbox(workspace, recipient="bob", subject="escape")
    outbox_name = _only_outbox_msg(workspace).name
    assert agent_cli._resolve_message(f"../outbox/{outbox_name}") is None


def test_reply_finds_message_by_stem(workspace: Path) -> None:
    name = _seed_inbox(workspace, subject="stem-reply")
    stem = name.removesuffix(".md")
    result = CliRunner().invoke(agent, ["reply", stem, "thanks"])
    assert result.exit_code == 0, result.output
    assert "not found" not in result.output


def test_ambiguous_prefix_error_names_the_candidate_count(workspace: Path) -> None:
    """A bare 'not found' for a shared prefix hides the real cause."""
    inbox = workspace / "messages" / "inbox"
    for suffix in ("one", "two"):
        (inbox / f"20260101-000000-000000-bob-dup-{suffix}.md").write_text(
            f"---\nfrom: bob\nto: alice\nsubject: {suffix}\nread: false\n---\n\nhi\n"
        )
    result = CliRunner().invoke(agent, ["reply", "20260101-000000-000000-bob-dup", "hi"])
    assert result.exit_code == 1
    assert "ambiguous" in result.output
    assert "matches 2 message(s)" in result.output


def test_read_resolves_stem_and_marks_it_read(workspace: Path) -> None:
    """`read` must pass the resolved filename to the transport, not the stem."""
    name = _seed_inbox(workspace, subject="read-by-stem")
    stem = name.removesuffix(".md")
    result = CliRunner().invoke(agent, ["read", stem])
    assert result.exit_code == 0, result.output
    assert _frontmatter(workspace / "messages" / "inbox" / name)["read"] is True


@pytest.mark.parametrize("default_count", [1, 2])
def test_prefix_ambiguity_spans_mailboxes(workspace: Path, default_count: int) -> None:
    for i in range(default_count):
        _write_local(workspace / "messages" / "inbox", f"shared-default-{i}.md", {})
    _write_local(agent_cli._mailbox_root("ops") / "inbox", "shared-ops.md", {})
    assert agent_cli._resolve_message("shared") is None
    result = CliRunner().invoke(agent, ["ack", "shared"])
    assert result.exit_code == 1
    assert f"matches {default_count + 1} message(s)" in result.output
    resolved = agent_cli._resolve_message("shared", mailbox="ops")
    assert resolved is not None and resolved[1].name == "shared-ops.md"


def test_full_filename_beats_other_mailbox_prefix(workspace: Path) -> None:
    _write_local(workspace / "messages" / "inbox", "target.md-followup.md", {})
    inbox = agent_cli._mailbox_root("ops") / "inbox"
    _write_local(inbox, "target.md", {})
    assert agent_cli._resolve_message("target.md") == ("ops", inbox / "target.md")


@pytest.mark.parametrize("short_form", ["stem", "prefix"])
def test_short_reply_keeps_canonical_parent(workspace: Path, short_form: str) -> None:
    name = _seed_inbox(workspace, subject="threaded")
    reference = name.removesuffix(".md") if short_form == "stem" else name.split("-bob-")[0]
    result = CliRunner().invoke(agent, ["reply", reference, "thanks"])
    assert result.exit_code == 0, result.output
    assert _frontmatter(_only_outbox_msg(workspace))["in_reply_to"] == name
    assert _frontmatter(workspace / "messages" / "inbox" / name)["replied"] is True
    # Another spelling of the same id must not create a second reply.
    again = CliRunner().invoke(agent, ["reply", name, "thanks again"])
    assert again.exit_code == 0 and "already replied" in again.output
    _only_outbox_msg(workspace)


@pytest.mark.parametrize("has_exact", [False, True])
def test_thread_root_does_not_guess_prefix(workspace: Path, has_exact: bool) -> None:
    _write_local(workspace / "messages" / "outbox", "target-followup.md", {"subject": "wrong"})
    if has_exact:
        _write_local(workspace / "messages" / "inbox", "target.md", {"subject": "right"})
    root = agent_cli._find_thread_root("target")
    if has_exact:
        assert root is not None and root[1]["subject"] == "right"
    else:
        assert root is None


@pytest.mark.parametrize("reference", ["duplicate", "duplicate.md"])
def test_duplicate_exact_ids_require_mailbox(workspace: Path, reference: str) -> None:
    for mailbox in ("default", "ops"):
        _write_local(agent_cli._mailbox_root(mailbox) / "inbox", "duplicate.md", {})
    assert agent_cli._resolve_message(reference) is None
    result = CliRunner().invoke(agent, ["ack", reference])
    assert result.exit_code == 1 and "pass --mailbox" in result.output
    assert agent_cli._resolve_message(reference, mailbox="ops") is not None


def test_prefix_matches_are_literal_and_contained(workspace: Path) -> None:
    inbox = workspace / "messages" / "inbox"
    _write_local(inbox, "literal-other.md", {})
    assert agent_cli._resolve_message("literal*") is None
    _write_local(inbox, "literal*-target.md", {})
    resolved = agent_cli._resolve_message("literal*")
    assert resolved is not None and resolved[1].name == "literal*-target.md"
    outside = workspace / "escape.md"
    outside.write_text("outside")
    (inbox / "escape-link.md").symlink_to(outside)
    assert agent_cli._resolve_message("escape") is None


def test_short_reply_preserves_wire_message_id(workspace: Path) -> None:
    name = _seed_inbox(workspace, subject="wire")
    path = workspace / "messages" / "inbox" / name
    path.write_text(
        path.read_text().replace("from: bob", "from: bob\nmessage_id: sender-original.md")
    )
    result = CliRunner().invoke(agent, ["reply", name.split("-bob-")[0], "thanks"])
    assert result.exit_code == 0, result.output
    assert _frontmatter(_only_outbox_msg(workspace))["in_reply_to"] == "sender-original.md"


@pytest.mark.parametrize("has_message", [False, True])
def test_prefix_ignores_non_message_files(workspace: Path, has_message: bool) -> None:
    inbox = workspace / "messages" / "inbox"
    _write_local(inbox, "target.md.orig", {})
    if has_message:
        _write_local(inbox, "target.md", {})
    resolved = agent_cli._resolve_message("tar")
    assert resolved == (("default", inbox / "target.md") if has_message else None)


@pytest.mark.parametrize("reference_form", ["exact", "stem", "prefix"])
def test_wire_reply_completes_local_tracker_entry(workspace: Path, reference_form: str) -> None:
    name = _seed_inbox(workspace, subject="tracked-wire")
    path = workspace / "messages" / "inbox" / name
    path.write_text(path.read_text().replace("from: bob", "from: bob\nmessage_id: remote.md"))
    tracker = ConversationTracker(workspace / "messages" / ".tracking")
    tracker.track_message("agent:alice|bob", name, channel="agent")
    reference = {
        "exact": name,
        "stem": name.removesuffix(".md"),
        "prefix": name.split("-bob-")[0],
    }[reference_form]
    result = CliRunner().invoke(agent, ["reply", reference, "thanks"])
    assert result.exit_code == 0, result.output
    assert _frontmatter(_only_outbox_msg(workspace))["in_reply_to"] == "remote.md"
    state = tracker.get_message_state("agent:alice|bob", name)
    assert state is not None and state.state == MessageState.COMPLETED
    assert tracker.get_message_state("agent:alice|bob", "remote.md") is None
    sent_state = tracker.get_message_state("agent:alice|bob", _only_outbox_msg(workspace).name)
    assert sent_state is not None and sent_state.in_reply_to == name


def test_exact_ambiguity_count_excludes_prefix_siblings(workspace: Path) -> None:
    for mailbox in ("default", "ops"):
        _write_local(agent_cli._mailbox_root(mailbox) / "inbox", "duplicate.md", {})
    _write_local(workspace / "messages" / "inbox", "duplicate.md-followup.md", {})
    result = CliRunner().invoke(agent, ["ack", "duplicate.md"])
    assert result.exit_code == 1
    assert "matches 2 message(s)" in result.output


def test_empty_message_id_does_not_resolve_hidden_file(workspace: Path) -> None:
    _write_local(workspace / "messages" / "inbox", ".md", {})
    assert agent_cli._resolve_message("") is None


def test_prefix_reports_unreadable_mailbox(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = workspace / "messages" / "inbox"
    original_iterdir = Path.iterdir

    def iterdir(path: Path):
        if path == inbox:
            raise PermissionError("Permission denied")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    result = CliRunner().invoke(agent, ["ack", "missing"])
    assert result.exit_code == 1
    assert "Cannot read" in result.output and "Permission denied" in result.output


@pytest.mark.parametrize("use_symlink", [False, True])
def test_nested_message_keeps_relative_id(workspace: Path, use_symlink: bool) -> None:
    inbox = workspace / "messages" / "inbox"
    name = _seed_inbox(workspace, subject="nested")
    nested = inbox / "sub" / name
    nested.parent.mkdir()
    (inbox / name).rename(nested)
    reference = f"sub/{name}"
    if use_symlink:
        (inbox / "alias.md").symlink_to(nested)
        reference = "alias.md"
    result = CliRunner().invoke(agent, ["read", reference])
    assert result.exit_code == 0, result.output
    assert "nested" in result.output
    tracker = ConversationTracker(workspace / "messages" / ".tracking")
    tracker.track_message("agent:alice|bob", f"sub/{name}", channel="agent")
    result = CliRunner().invoke(agent, ["reply", reference, "thanks"])
    assert result.exit_code == 0, result.output
    assert _frontmatter(_only_outbox_msg(workspace))["in_reply_to"] == f"sub/{name}"
    state = tracker.get_message_state("agent:alice|bob", f"sub/{name}")
    assert state is not None and state.state == MessageState.COMPLETED


def test_suffixless_file_does_not_precede_stem_expansion(workspace: Path) -> None:
    inbox = workspace / "messages" / "inbox"
    _write_local(inbox, "target", {"subject": "not a message"})
    ops_inbox = agent_cli._mailbox_root("ops") / "inbox"
    _write_local(ops_inbox, "target.md", {"subject": "stem"})
    assert agent_cli._resolve_message("target") == ("ops", ops_inbox / "target.md")
