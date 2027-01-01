"""Every conversation's state stays in its own file inside the state directory."""

import json
import os
from pathlib import Path

import pytest

from gptmail.communication_utils.state.tracking import ConversationTracker, MessageState


def _files(root: Path) -> set[Path]:
    return {p for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "conversation_id",
    [
        "../outside",
        "agent:bob|x/../../../outside",
        "nested/name",
        "back\\slash",
        "nul\0byte",
        "line\nbreak",
        "escaped\udc80byte",
        "lone\ud800surrogate",
        "..",
        "",
        "agent:" + "n" * 300,
        "å" * 150,
    ],
    ids=lambda value: ascii(value[:30]),
)
def test_state_stays_in_state_dir(tmp_path: Path, conversation_id: str) -> None:
    state_dir = tmp_path / "a" / "b" / "state"
    tracker = ConversationTracker(state_dir)

    tracker.track_message(conversation_id, "msg1")
    assert [m.message_id for m in tracker.get_pending_messages(conversation_id)] == ["msg1"]
    tracker.set_message_state(conversation_id, "msg1", MessageState.COMPLETED)

    info = tracker.get_message_state(conversation_id, "msg1")
    assert info is not None
    assert info.state is MessageState.COMPLETED
    assert info.conversation_id == conversation_id
    assert [m.message_id for m in tracker.get_completed_messages(conversation_id)] == ["msg1"]

    written = _files(tmp_path)
    assert len(written) == 2  # state and lock
    assert {p.parent for p in written} == {state_dir}
    assert [p for p in tmp_path.rglob("*") if p.is_dir() and p.parent == state_dir] == []


def test_absolute_id_stays_in_state_dir(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    ConversationTracker(state_dir).track_message(str(tmp_path / "outside"), "msg1")
    assert {p.parent for p in _files(tmp_path)} == {state_dir}


@pytest.mark.parametrize(
    "conversation_id",
    [
        "email",
        "agent:alice|bob",
        "agent:chat-1:alice|bob",
        "back\\slash",
        "line\nbreak",
        "sha256-example",
        "sha256-example=value",
        "sha256-" + "0" * 64,
        "n" * 236,  # the longest that ever worked
    ],
    ids=lambda value: ascii(value[:30]),
)
def test_usable_ids_keep_their_file_name(tmp_path: Path, conversation_id: str) -> None:
    """Existing state must still be found after an upgrade."""
    ConversationTracker(tmp_path).track_message(conversation_id, "msg1")
    assert _files(tmp_path) == {
        tmp_path / f"{conversation_id}.json",
        tmp_path / f"{conversation_id}.lock",
    }


def test_different_unsafe_ids_do_not_share_state(tmp_path: Path) -> None:
    tracker = ConversationTracker(tmp_path)
    tracker.track_message("a/b", "msg1")
    tracker.track_message("a//b", "msg2")
    assert [m.message_id for m in tracker.get_pending_messages("a/b")] == ["msg1"]
    assert [m.message_id for m in tracker.get_pending_messages("a//b")] == ["msg2"]


def test_id_that_looks_like_a_hashed_name_does_not_share_state(tmp_path: Path) -> None:
    tracker = ConversationTracker(tmp_path)
    tracker.track_message("a/b", "msg1")
    (hashed,) = tmp_path.glob("*.hashed")
    for look_alike in (hashed.name, hashed.stem, f"sha256-{hashed.stem}"):
        assert tracker.get_pending_messages(look_alike) == []
        tracker.track_message(look_alike, "msg2")
    assert [m.message_id for m in tracker.get_pending_messages("a/b")] == ["msg1"]
    assert len(_files(tmp_path)) == 8  # state and lock of four conversations


def test_cleanup_removes_old_hashed_state(tmp_path: Path) -> None:
    tracker = ConversationTracker(tmp_path)
    for conversation_id in ("a/b", "c/d", "plain"):
        tracker.track_message(conversation_id, "msg1")
    for path in _files(tmp_path):
        if json.loads(path.read_text() or "{}").get("conversation_id") != "c/d":
            os.utime(path, (0, 0))
    assert tracker.cleanup_old_conversations() == 2
    assert [m.message_id for m in tracker.get_pending_messages("c/d")] == ["msg1"]
    assert len(_files(tmp_path)) == 2
