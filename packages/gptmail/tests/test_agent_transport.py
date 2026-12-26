"""Tests for ``AgentTransport`` — filesystem inter-agent messaging.

Step 2 of folding agent-msg into gptmail. These exercise the transport seam over
a temp ``messages/`` dir with no network and no git: the ``deliver`` hook is
either absent (outbox-only) or a local-copy stub. Behavior is checked against the
``agent-msg.py`` shape it replaces (filename IDs, frontmatter, read-stamping,
delivery-failure stamping).

See task: fold-agent-msg-into-gptmail-single-comms-tool.
"""

import sys
from pathlib import Path

import pytest

from gptmail.transport import Transport
from gptmail.transport.agent import (
    SESSION_ID_ENV_VARS,
    AgentTransport,
    meta_of,
    split_frontmatter,
)

pytestmark = pytest.mark.usefixtures("clean_agent_scanner")


def _transport(tmp_path: Path, deliver=None) -> AgentTransport:
    return AgentTransport(tmp_path / "messages", "alice", deliver=deliver)


def _frontmatter(path: Path) -> dict:
    meta = meta_of(path)
    assert meta is not None, f"No valid YAML frontmatter in {path}"
    return meta


def test_satisfies_protocol(tmp_path: Path) -> None:
    assert isinstance(_transport(tmp_path), Transport)


def test_channel_is_agent(tmp_path: Path) -> None:
    assert _transport(tmp_path).channel == "agent"


def test_send_writes_outbox_returns_filename_id(tmp_path: Path) -> None:
    t = _transport(tmp_path)
    mid = t.send("bob", "Hello", "body text")
    assert mid.endswith(".md")
    out = t.outbox / mid
    assert out.exists()
    fm = _frontmatter(out)
    assert fm["from"] == "alice"
    assert fm["to"] == "bob"
    assert fm["subject"] == "Hello"
    assert fm["read"] is False


def test_send_reports_missing_scanner_instead_of_a_secret_policy_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing ``redact`` dependency must not be reported as a blocked secret."""
    # A sentinel, not a deletion: deleting would let a real installed `redact`
    # be imported, so the test could pass or fail depending on the host env.
    monkeypatch.setitem(sys.modules, "redact", None)
    t = _transport(tmp_path)

    with pytest.raises(ValueError) as excinfo:
        t.send("bob", "Hello", "body text")

    message = str(excinfo.value)
    assert "redact" in message
    assert "not installed" in message
    assert "secret policy" not in message
    assert not list(t.outbox.glob("*.md"))


def test_send_records_reply_to(tmp_path: Path) -> None:
    t = _transport(tmp_path)
    mid = t.send("bob", "Re: x", "reply body", reply_to="parent.md")
    assert _frontmatter(t.outbox / mid)["in_reply_to"] == "parent.md"


def test_send_stamps_sender_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in SESSION_ID_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CC_SESSION_ID", "cc-fallback")
    monkeypatch.setenv("AGENT_SESSION_ID", "agent-sess-1234")
    t = _transport(tmp_path)
    mid = t.send("bob", "Hi", "body")
    # Earlier vars in the chain win, matching the Git-Session-Id commit hook.
    assert _frontmatter(t.outbox / mid)["session_id"] == "agent-sess-1234"


def test_send_omits_session_id_when_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in SESSION_ID_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    t = _transport(tmp_path)
    mid = t.send("bob", "Hi", "body")
    assert "session_id" not in _frontmatter(t.outbox / mid)


def test_send_named_mailbox_writes_under_mailbox_root(tmp_path: Path) -> None:
    t = AgentTransport(tmp_path / "messages", "alice", mailbox="ops")
    mid = t.send("bob", "Hello", "body text")
    out = tmp_path / "messages" / "mailboxes" / "ops" / "outbox" / mid
    assert out.exists()
    assert _frontmatter(out)["mailbox"] == "ops"


def test_send_with_deliver_hook_places_in_recipient_inbox(tmp_path: Path) -> None:
    bob_inbox = tmp_path / "bob" / "messages" / "inbox"
    t = _transport(tmp_path, deliver=AgentTransport.local_deliver(bob_inbox))
    mid = t.send("bob", "Hi", "hello")
    assert (bob_inbox / mid).exists()
    # Successful delivery leaves no delivered:false stamp.
    assert "delivered" not in _frontmatter(t.outbox / mid)


def test_send_stamps_delivery_failure(tmp_path: Path) -> None:
    t = _transport(tmp_path, deliver=lambda path, recipient: False)
    mid = t.send("bob", "task delivered: complete", "hello")
    meta = _frontmatter(t.outbox / mid)
    assert meta["delivered"] is False
    assert meta["subject"] == "task delivered: complete"


def test_list_inbox_returns_id_subject_timestamp(tmp_path: Path) -> None:
    t = _transport(tmp_path)
    # Deliver a message into alice's own inbox to list it.
    deliver = AgentTransport.local_deliver(t.inbox)
    sender = AgentTransport(tmp_path / "messages", "bob", deliver=deliver)
    mid = sender.send("alice", "Question", "?")
    listed = t.list_inbox()
    assert len(listed) == 1
    msg_id, subject, ts = listed[0]
    assert msg_id == mid
    assert subject == "Question"
    assert ts.year >= 2026


def test_list_inbox_empty_when_no_folder(tmp_path: Path) -> None:
    assert _transport(tmp_path).list_inbox("archive") == []


def test_list_inbox_rejects_path_traversal(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("---\nsubject: nope\ntimestamp: 2026-01-01T00:00:00Z\n---\n")
    with pytest.raises(ValueError):
        _transport(tmp_path).list_inbox("../../outside")


def test_read_marks_message_read(tmp_path: Path) -> None:
    t = _transport(tmp_path)
    bob = AgentTransport(
        tmp_path / "messages", "bob", deliver=AgentTransport.local_deliver(t.inbox)
    )
    mid = bob.send("alice", "Yo", "content here")
    assert _frontmatter(t.inbox / mid)["read"] is False
    content = t.read(mid)
    assert "content here" in content
    assert _frontmatter(t.inbox / mid)["read"] is True


def test_read_only_updates_read_field(tmp_path: Path) -> None:
    t = _transport(tmp_path)
    bob = AgentTransport(
        tmp_path / "messages", "bob", deliver=AgentTransport.local_deliver(t.inbox)
    )
    mid = bob.send("alice", "read: false alarm", "content here")
    t.read(mid)
    meta = _frontmatter(t.inbox / mid)
    assert meta["read"] is True
    assert meta["subject"] == "read: false alarm"


def test_read_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        _transport(tmp_path).read("nope.md")


def test_read_rejects_path_traversal(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        _transport(tmp_path).read("../../etc/passwd")


def test_read_include_thread_prepends_ancestor(tmp_path: Path) -> None:
    # Realistic thread: bob sends an original then a reply, both delivered into
    # alice's inbox. Delivery preserves filenames, so the reply's in_reply_to
    # (bob's outbox filename = parent id) resolves in alice's inbox.
    alice = _transport(tmp_path)
    bob = AgentTransport(
        tmp_path / "bob-messages",
        "bob",
        deliver=AgentTransport.local_deliver(alice.inbox),
    )
    parent_id = bob.send("alice", "Original", "the original question")
    reply_id = bob.send("alice", "Re: Original", "the answer", reply_to=parent_id)

    threaded = alice.read(reply_id, include_thread=True)
    assert "the original question" in threaded
    assert "the answer" in threaded
    # ancestor comes first
    assert threaded.index("the original question") < threaded.index("the answer")


def test_read_include_thread_rejects_parent_path_traversal(tmp_path: Path) -> None:
    alice = _transport(tmp_path)
    bob = AgentTransport(
        tmp_path / "bob-messages",
        "bob",
        deliver=AgentTransport.local_deliver(alice.inbox),
    )
    (tmp_path / "secret.md").write_text("TOP SECRET\n")
    reply_id = bob.send("alice", "Re: Original", "the answer", reply_to="../../secret.md")

    threaded = alice.read(reply_id, include_thread=True)
    assert "the answer" in threaded
    assert "TOP SECRET" not in threaded


def test_conversation_id_is_order_free_pair(tmp_path: Path) -> None:
    t = _transport(tmp_path)
    mid = t.send("bob", "Hi", "body")  # from alice to bob, in outbox
    assert t.conversation_id_for(mid) == "agent:alice|bob"


def test_conversation_id_is_scoped_by_named_mailbox(tmp_path: Path) -> None:
    root = tmp_path / "messages"
    a = AgentTransport(root, "alice", mailbox="cgpt-aaa")
    b = AgentTransport(root, "alice", mailbox="cgpt-bbb")
    mid_a = a.send("bob", "Hi", "body")
    mid_b = b.send("bob", "Hi", "body")
    assert a.conversation_id_for(mid_a) == "agent:cgpt-aaa:alice|bob"
    assert b.conversation_id_for(mid_b) == "agent:cgpt-bbb:alice|bob"


def test_conversation_id_default_mailbox_is_unchanged(tmp_path: Path) -> None:
    t = AgentTransport(tmp_path / "messages", "alice", mailbox="default")
    mid = t.send("bob", "Hi", "body")
    assert t.conversation_id_for(mid) == "agent:alice|bob"


def test_conversation_id_falls_back_when_unknown(tmp_path: Path) -> None:
    assert _transport(tmp_path).conversation_id_for("ghost.md") == "agent:ghost.md"


# -- Regression: naive str.split("---") splits inside YAML values ------------


def test_meta_of_survives_dashes_in_in_reply_to(tmp_path: Path) -> None:
    """meta_of must not be confused by '---' appearing inside a YAML value.

    Inbox filenames are sanitised from message subjects and can contain long
    runs of dashes (e.g. '...blog-candidate----gptma.md').  Storing such a
    filename in the ``in_reply_to`` field and then splitting the whole file
    content on the literal string '---' truncates the value and corrupts
    threading.  The fix: split only on '---' that occupies an entire line.
    """
    tricky_id = "20260615-120000-000000-erik-ty-vs-mypy-eval--blog-candidate----gptma.md"
    msg_path = tmp_path / "tricky.md"
    msg_path.write_text(
        f"---\nfrom: bob\nto: alice\ntimestamp: 2026-06-15T12:00:00Z\n"
        f"subject: Reply\nread: false\nin_reply_to: {tricky_id}\n---\n\nbody\n"
    )
    meta = meta_of(msg_path)
    assert meta is not None
    assert (
        meta["in_reply_to"] == tricky_id
    ), f"in_reply_to was truncated: {meta.get('in_reply_to')!r}"
    assert meta["from"] == "bob"


def test_split_frontmatter_keeps_body_of_a_horizontal_rule_pair() -> None:
    """A leading '---' is frontmatter only when it wraps a YAML mapping.

    A body that begins with a '---' horizontal rule and contains a second one is
    not frontmatter — ``yaml.safe_load`` on the enclosed text yields a string,
    not a mapping — so nothing is stripped. This is the same rule ``meta_of``
    applies, and it is why the ChatGPT bridge reuses ``split_frontmatter``
    instead of splitting on fences alone.
    """
    content = "---\nfirst\n---\nsecond"
    meta, body = split_frontmatter(content)
    assert meta is None
    assert body == content


def test_split_frontmatter_returns_meta_and_body() -> None:
    meta, body = split_frontmatter("---\nsubject: Hi\n---\n\nBody line\n")
    assert meta == {"subject": "Hi"}
    assert body == "Body line"


def test_delivery_failure_stamp_survives_dashes_in_in_reply_to(tmp_path: Path) -> None:
    """_stamp_delivery_failed must not corrupt frontmatter with '---' in values."""
    tricky_id = "20260615-120000-000000-erik-ty-vs-mypy-eval--blog-candidate----gptma.md"
    t = _transport(tmp_path)
    # Write a pre-formed outbox file with the tricky in_reply_to
    out_path = t.outbox / "reply.md"
    out_path.write_text(
        f"---\nfrom: alice\nto: bob\ntimestamp: 2026-06-15T12:00:00Z\n"
        f"subject: Reply\nread: false\nin_reply_to: {tricky_id}\n---\n\nbody\n"
    )
    t._stamp_delivery_failed(out_path)
    meta = _frontmatter(out_path)
    assert (
        meta["in_reply_to"] == tricky_id
    ), f"in_reply_to was corrupted: {meta.get('in_reply_to')!r}"
    assert meta["delivered"] is False


def test_mark_read_survives_dashes_in_in_reply_to(tmp_path: Path) -> None:
    """_mark_read must not corrupt frontmatter with '---' inside a value."""
    tricky_id = "20260615-120000-000000-erik-ty-vs-mypy-eval--blog-candidate----gptma.md"
    t = _transport(tmp_path)
    # Manually place a message with the tricky in_reply_to in alice's inbox
    inbox_path = t.inbox / "tricky.md"
    inbox_path.write_text(
        f"---\nfrom: bob\nto: alice\ntimestamp: 2026-06-15T12:00:00Z\n"
        f"subject: Reply\nread: false\nin_reply_to: {tricky_id}\n---\n\nbody\n"
    )
    content = t.read("tricky.md")
    assert "body" in content
    meta = _frontmatter(inbox_path)
    assert meta["read"] is True
    assert (
        meta["in_reply_to"] == tricky_id
    ), f"in_reply_to was corrupted: {meta.get('in_reply_to')!r}"


def test_local_delivery_does_not_publish_partial_message(tmp_path: Path, monkeypatch) -> None:
    from gptmail.transport import agent as transport_module

    source = tmp_path / "reply.md"
    source.write_text("---\nfrom: bob\n---\ncomplete body\n")
    inbox = tmp_path / "inbox"
    copy = transport_module.shutil.copy2

    def _copy(src, dest):
        Path(dest).write_text("---\nfrom: bob\n---\n", encoding="utf-8")
        assert not list(inbox.glob("*.md"))
        return copy(src, dest)

    monkeypatch.setattr(transport_module.shutil, "copy2", _copy)
    assert AgentTransport.local_deliver(inbox)(source, "alice") is True
    assert (inbox / source.name).read_text() == source.read_text()
    assert not list(inbox.glob(".*"))


def test_local_delivery_rejects_directory_collision(tmp_path: Path) -> None:
    source = tmp_path / "reply.md"
    source.write_text("complete body")
    inbox = tmp_path / "inbox"
    (inbox / source.name).mkdir(parents=True)
    assert AgentTransport.local_deliver(inbox)(source, "alice") is False
    assert list((inbox / source.name).iterdir()) == []
    assert not list(inbox.glob(".*"))


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o660])
@pytest.mark.parametrize("filename", ["reply.md", "r" * 250 + ".md"])
def test_metadata_update_preserves_permissions_and_long_filename(tmp_path, mode, filename):
    import os
    import stat

    from gptmail.transport.agent import local_delivery_time, write_inbox_metadata

    path = tmp_path / filename
    path.write_text("original body")
    path.chmod(mode)
    os.utime(path, (1000, 1000))
    write_inbox_metadata(path, "updated body")
    assert path.read_text() == "updated body"
    assert stat.S_IMODE(path.stat().st_mode) == mode
    assert local_delivery_time(path) == 1000
    assert not list(tmp_path.glob(".*"))


def test_metadata_update_writes_utf8_whatever_the_locale(tmp_path):
    """Readers decode as UTF-8, so the writer must not use the locale encoding.
    An EncodingWarning (promoted to an error) fires on any text open() that
    leaves the encoding out."""
    import subprocess

    path = tmp_path / "reply.md"
    path.write_text("original body", encoding="utf-8")
    code = (
        "import sys; from pathlib import Path; "
        "from gptmail.transport.agent import write_inbox_metadata; "
        "write_inbox_metadata(Path(sys.argv[1]), 'caf\\u00e9 \\u2713')"
    )
    subprocess.run(
        [
            sys.executable,
            "-X",
            "warn_default_encoding",
            "-W",
            "error::EncodingWarning",
            "-c",
            code,
            str(path),
        ],
        check=True,
    )
    assert path.read_bytes() == "caf\u00e9 \u2713".encode()


def test_local_delivery_accepts_long_filename(tmp_path):
    source = tmp_path / ("r" * 250 + ".md")
    source.write_text("complete body")
    inbox = tmp_path / "inbox"
    assert AgentTransport.local_deliver(inbox)(source, "alice")
    assert (inbox / source.name).read_text() == "complete body"
    assert not list(inbox.glob(".*"))


def test_local_delivery_resets_sender_mtime_and_ignores_yaml_arrival(
    tmp_path: Path,
) -> None:
    import os
    import time

    from gptmail.transport.agent import local_delivery_time, write_inbox_metadata

    source = tmp_path / "reply.md"
    source.write_text("---\nfrom: bob\n_local_received_at: 0\n---\ncomplete body")
    os.utime(source, (1, 1))
    inbox = tmp_path / "inbox"
    before = time.time()
    assert AgentTransport.local_deliver(inbox)(source, "alice")
    received = inbox / source.name
    arrival = local_delivery_time(received)
    assert before <= arrival <= time.time()
    write_inbox_metadata(
        received, received.read_text().replace("from: bob", "from: bob\nread: true")
    )
    assert local_delivery_time(received) == arrival
    assert meta_of(received)["read"] is True


def test_meta_of_returns_none_for_undecodable_file(tmp_path: Path) -> None:
    """gptme/gptme-contrib#2972: a non-UTF-8 inbox file is skipped, not raised."""
    path = tmp_path / "bad.md"
    path.write_bytes(b"---\nfrom: x\n---\n\xff\xfe body")
    assert meta_of(path) is None
