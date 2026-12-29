"""Concurrent inbox stamps must not erase each other (gptme/gptme-contrib#3782)."""

import os
import stat
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from gptmail import agent_cli
from gptmail.communication_utils.state.locks import FileLock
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


# The reader looks at the text twice: before taking the lock and again under it.
@pytest.mark.parametrize("pause_at_look", [1, 2])
@pytest.mark.parametrize("read", [_cli_read, _transport_read])
def test_read_stamp_does_not_erase_a_concurrent_replied_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[Path], None],
    pause_at_look: int,
) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "m.md"
    path.write_text(MESSAGE)

    reader_has_text = threading.Event()
    replied_done = threading.Event()
    looks = 0
    original = transport_agent.stamp_frontmatter_flags

    def paused(content: str, flags: dict[str, bool]) -> str | None:
        nonlocal looks
        if "replied" not in flags:
            looks += 1
            if looks == pause_at_look:
                # The reader holds the old text; let the replier run now. Under
                # the lock it cannot finish yet, so there this wait times out.
                reader_has_text.set()
                replied_done.wait(timeout=0.5)
        return original(content, flags)

    monkeypatch.setattr(transport_agent, "stamp_frontmatter_flags", paused)
    # Without the shared helper, agent_cli stamps through its own import.
    monkeypatch.setattr(agent_cli, "stamp_frontmatter_flags", paused, raising=False)

    def reply() -> None:
        reader_has_text.wait(timeout=2)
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
    assert [p.name for p in inbox.glob("*.md")] == ["m.md"]


def test_reading_an_already_read_message_writes_nothing(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "m.md"
    path.write_text(MESSAGE.replace("read: false", "read: true"))
    assert "body" in transport_agent.stamp_inbox_flags(path, {"read": True})
    assert [p.name for p in inbox.iterdir()] == ["m.md"]


@pytest.mark.parametrize(
    ("inbox_mode", "lock_mode"), [(0o700, 0o600), (0o755, 0o600), (0o2775, 0o660)]
)
def test_stamp_lock_has_the_access_of_its_inbox(
    tmp_path: Path, inbox_mode: int, lock_mode: int
) -> None:
    """Everyone who can replace a message in a shared inbox can take its lock."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    inbox.chmod(inbox_mode)
    path = inbox / "m.md"
    path.write_text(MESSAGE)

    umask = os.umask(0o077)
    try:
        transport_agent.stamp_inbox_flags(path, {"read": True})
    finally:
        os.umask(umask)

    assert stat.S_IMODE((inbox / ".stamp.lock").stat().st_mode) == lock_mode
    assert "read: true" in path.read_text()


def test_stamp_lock_made_while_private_is_widened_when_the_inbox_is_shared(
    tmp_path: Path,
) -> None:
    """A 0600 lock left from the private phase must not lock out a group."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    inbox.chmod(0o700)
    path = inbox / "m.md"
    path.write_text(MESSAGE)
    transport_agent.stamp_inbox_flags(path, {"read": True})
    assert stat.S_IMODE((inbox / ".stamp.lock").stat().st_mode) == 0o600

    inbox.chmod(0o2775)
    transport_agent.stamp_inbox_flags(path, {"replied": True})

    assert stat.S_IMODE((inbox / ".stamp.lock").stat().st_mode) == 0o660
    assert sorted(p.name for p in inbox.iterdir()) == [".stamp.lock", "m.md"]


@pytest.mark.parametrize("private_first", [False, True])
def test_stamp_lock_gets_the_group_of_an_inbox_without_setgid(
    tmp_path: Path, private_first: bool
) -> None:
    """Otherwise only the first stamper's own group could open the lock."""
    shared = next((g for g in os.getgroups() if g != os.getegid()), None)
    if shared is None:
        pytest.skip("needs a supplementary group")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "m.md"
    path.write_text(MESSAGE)
    if private_first:
        inbox.chmod(0o700)
        transport_agent.stamp_inbox_flags(path, {"read": True})
    os.chown(inbox, -1, shared)
    inbox.chmod(0o775)

    transport_agent.stamp_inbox_flags(path, {"replied": True})

    lock = (inbox / ".stamp.lock").stat()
    assert (lock.st_gid, stat.S_IMODE(lock.st_mode)) == (shared, 0o660)


def test_stamp_lock_that_is_a_symlink_is_refused_and_its_target_untouched(
    tmp_path: Path,
) -> None:
    """Another inbox user must not turn the lock into a chmod of our own file."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    inbox.chmod(0o2775)
    path = inbox / "m.md"
    path.write_text(MESSAGE)
    victim = tmp_path / "private.txt"
    victim.write_text("secret")
    victim.chmod(0o600)
    (inbox / ".stamp.lock").symlink_to(victim)

    with pytest.raises(OSError):
        transport_agent.stamp_inbox_flags(path, {"read": True})

    assert stat.S_IMODE(victim.stat().st_mode) == 0o600
    assert victim.read_text() == "secret"
    assert "read: false" in path.read_text()


def test_stamp_returns_the_text_under_the_lock_not_the_one_read_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent ``replied`` stamp is in the text the reader gets back."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "m.md"
    path.write_text(MESSAGE)

    looks = 0
    original = transport_agent.stamp_frontmatter_flags

    def paused(content: str, flags: dict[str, bool]) -> str | None:
        nonlocal looks
        looks += 1
        if looks == 1:
            # The reader holds the old text; a reply lands before it takes the lock.
            agent_cli._mark_replied(path)
        return original(content, flags)

    monkeypatch.setattr(transport_agent, "stamp_frontmatter_flags", paused)

    returned = transport_agent.stamp_inbox_flags(path, {"read": True})

    assert "replied: true" in returned
    assert "read: true" in returned
    assert returned == path.read_text()


def test_stamp_lock_that_is_a_fifo_is_refused_not_waited_on(tmp_path: Path) -> None:
    """A planted FIFO must not hang every stamper on a blocking open."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "m.md"
    path.write_text(MESSAGE)
    os.mkfifo(inbox / ".stamp.lock")

    failed: list[BaseException] = []

    def stamp() -> None:
        try:
            transport_agent.stamp_inbox_flags(path, {"read": True})
        except OSError as err:
            failed.append(err)

    thread = threading.Thread(target=stamp, daemon=True)
    thread.start()
    thread.join(timeout=5)

    assert not thread.is_alive(), "stamping hung on a FIFO lock file"
    assert len(failed) == 1
    assert "read: false" in path.read_text()


def test_a_message_is_still_read_when_it_cannot_be_stamped(tmp_path: Path) -> None:
    """A lock this user cannot take must not hide the message text."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "m.md"
    path.write_text(MESSAGE)
    (inbox / ".stamp.lock").symlink_to(tmp_path / "elsewhere")

    assert "body" in AgentTransport(tmp_path, "bob").read("m.md")
    assert "read: false" in path.read_text()


def test_a_held_stamp_lock_is_an_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The inbox watcher retries on OSError; any other exception would end it."""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    path = inbox / "m.md"
    path.write_text(MESSAGE)
    monkeypatch.setattr(transport_agent, "STAMP_LOCK_TIMEOUT", 0.1)

    with transport_agent.FileLock(inbox / ".stamp.lock"):
        with pytest.raises(TimeoutError):
            transport_agent.stamp_inbox_flags(path, {"read": True})
        assert "body" in AgentTransport(tmp_path, "bob").read("m.md")
    assert "read: false" in path.read_text()


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_a_lock_file_swapped_after_the_check_is_refused(tmp_path: Path, kind: str) -> None:
    """``FileLock`` opens the path again, so it must refuse what the check refuses."""
    target = tmp_path / "target"
    target.write_text("keep me")
    lock = tmp_path / ".stamp.lock"
    if kind == "symlink":
        lock.symlink_to(target)
    else:
        os.mkfifo(lock)

    with pytest.raises(OSError):
        FileLock(lock, timeout=0).acquire()
    assert target.read_text() == "keep me"


def test_stamp_lock_that_is_a_hard_link_is_not_shared(tmp_path: Path) -> None:
    """Another inbox user may link a file of ours into place as the lock."""
    secret = tmp_path / "secret"
    secret.write_text("keep me")
    secret.chmod(0o600)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    inbox.chmod(0o2775)
    os.link(secret, inbox / ".stamp.lock")
    path = inbox / "m.md"
    path.write_text(MESSAGE)

    with pytest.raises(OSError, match="hard link"):
        transport_agent.stamp_inbox_flags(path, {"read": True})

    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert secret.read_text() == "keep me"


def test_taking_a_lock_does_not_empty_the_file(tmp_path: Path) -> None:
    """A lock path may be a hard link to a file that matters."""
    lock = tmp_path / ".stamp.lock"
    lock.write_text("keep me")

    with FileLock(lock):
        pass

    assert lock.read_text() == "keep me"


def test_stamp_lock_gives_no_group_access_when_the_group_cannot_be_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The group bits are meant for the inbox's group, not the creator's own."""
    shared = next((g for g in os.getgroups() if g != os.getegid()), None)
    if shared is None:
        pytest.skip("needs a supplementary group")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    os.chown(inbox, -1, shared)
    inbox.chmod(0o775)
    path = inbox / "m.md"
    path.write_text(MESSAGE)

    def not_a_member(*args: object) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "fchown", not_a_member)
    transport_agent.stamp_inbox_flags(path, {"read": True})

    assert stat.S_IMODE((inbox / ".stamp.lock").stat().st_mode) == 0o600
    assert "read: true" in path.read_text()


def _sticky_inbox(tmp_path: Path, mode: int = 0o1777) -> Path:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    inbox.chmod(mode)
    path = inbox / "m.md"
    path.write_text(MESSAGE)
    return path


@pytest.mark.parametrize("mode", [0o1777, 0o1770])
def test_sticky_inbox_users_cannot_block_stamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    """They can create and hold ``.stamp.lock`` in the inbox, but not replace mail."""
    path = _sticky_inbox(tmp_path, mode)
    monkeypatch.setattr(transport_agent, "STAMP_LOCK_TIMEOUT", 0.1)

    with FileLock(path.parent / ".stamp.lock"):
        transport_agent.stamp_inbox_flags(path, {"read": True})

    assert "read: true" in path.read_text()
    lock = tmp_path / ".inbox.stamp.lock"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600


def test_sticky_inbox_stampers_share_one_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither the environment nor a symlinked path may select another lock."""
    path = _sticky_inbox(tmp_path)
    lock = transport_agent._stamp_lock_file(path.parent)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = elsewhere / "mail"
    link.symlink_to(path.parent)
    monkeypatch.setenv("XDG_CACHE_HOME", str(elsewhere))
    monkeypatch.setenv("HOME", str(elsewhere))
    monkeypatch.setattr(transport_agent, "STAMP_LOCK_TIMEOUT", 0.1)

    with FileLock(lock), pytest.raises(TimeoutError):
        transport_agent.stamp_inbox_flags(link / path.name, {"read": True})
    assert "read: false" in path.read_text()


def test_only_the_owner_stamps_a_sticky_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _sticky_inbox(tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: path.parent.stat().st_uid + 1)

    with pytest.raises(PermissionError, match="only the owner"):
        transport_agent.stamp_inbox_flags(path, {"read": True})
    assert "read: false" in path.read_text()


def test_root_leaves_the_sticky_lock_to_the_inbox_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _sticky_inbox(tmp_path)
    owner = path.parent.stat().st_uid
    if owner == 0:
        pytest.skip("needs an inbox that root does not own")
    chowned: list[int] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: chowned.append(uid))

    transport_agent.stamp_inbox_flags(path, {"read": True})

    assert owner in chowned
