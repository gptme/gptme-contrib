"""Concurrent inbox stamps must not erase each other (gptme/gptme-contrib#3782)."""

import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from gptmail import agent_cli
from gptmail.transport import agent as transport_agent
from gptmail.transport.agent import AgentTransport, meta_of

MESSAGE = (
    "---\nmessage_id: m.md\nfrom: alice\nto: bob\nsubject: hi\n"
    "read: false\nreplied: false\n---\n\nbody\n"
)


def _cli_read(path: Path) -> None:
    agent_cli._mark_read(path)


def _transport_read(path: Path) -> None:
    AgentTransport(path.parent.parent, "bob").read(path.name)


@pytest.mark.parametrize("read", [_cli_read, _transport_read])
def test_read_stamp_does_not_erase_a_concurrent_replied_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: Callable[[Path], None]
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "m.md"
    path.write_text(MESSAGE)

    reader_has_text = threading.Event()
    replied_done = threading.Event()
    original = transport_agent.stamp_frontmatter_flags

    def paused(content: str, flags: dict[str, bool]) -> str | None:
        if "replied" not in flags and not reader_has_text.is_set():
            # The reader holds the old text; let the replier run now. Under the
            # lock it cannot finish until the reader is done, so this times out.
            reader_has_text.set()
            replied_done.wait(timeout=0.5)
        return original(content, flags)

    monkeypatch.setattr(transport_agent, "stamp_frontmatter_flags", paused)
    # Without the shared helper, agent_cli stamps through its own import.
    monkeypatch.setattr(agent_cli, "stamp_frontmatter_flags", paused, raising=False)

    def reply() -> None:
        reader_has_text.wait(timeout=5)
        agent_cli._mark_replied(path)
        replied_done.set()

    threads = [threading.Thread(target=read, args=(path,)), threading.Thread(target=reply)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    meta = meta_of(path)
    assert meta is not None
    assert (meta["read"], meta["replied"]) == (True, True)
    assert [p.name for p in inbox.iterdir()] == ["m.md"]
