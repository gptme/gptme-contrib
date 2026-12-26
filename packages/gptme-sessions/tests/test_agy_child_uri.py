"""``logAbsoluteUri`` resolves only to transcripts inside a brain directory."""

from pathlib import Path

import pytest

from gptme_sessions.agy import resolve_agy_child_path


def _transcript(root: Path, conversation_id: str) -> Path:
    path = root / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('{"type": "USER_INPUT"}\n')
    return path


@pytest.fixture
def brain(tmp_path: Path) -> Path:
    return tmp_path / "brain"


@pytest.fixture
def parent(brain: Path) -> Path:
    return _transcript(brain, "parent")


def test_uri_beside_the_parent_resolves(brain: Path, parent: Path) -> None:
    child = _transcript(brain, "child")
    assert resolve_agy_child_path(parent, None, child.as_uri()) == child


def test_uri_in_the_explicit_brain_dir_resolves(tmp_path: Path, parent: Path) -> None:
    child = _transcript(tmp_path / "other", "child")
    uri = child.as_uri()
    assert resolve_agy_child_path(parent, None, uri, brain_dir=tmp_path / "other") == child
    assert resolve_agy_child_path(parent, None, uri) is None


def test_uri_in_the_configured_brain_dir_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parent copied elsewhere still finds a child in the live brain."""
    child = _transcript(tmp_path / "live", "child")
    copied = tmp_path / "copy.jsonl"
    copied.write_text("{}\n")
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "live"))
    assert resolve_agy_child_path(copied, None, child.as_uri()) == child


def test_other_files_do_not_resolve(tmp_path: Path, brain: Path, parent: Path) -> None:
    outside = tmp_path / "outside.jsonl"
    outside.write_text("{}\n")
    in_brain = brain / "child" / "notes.jsonl"
    in_brain.parent.mkdir()
    in_brain.write_text("{}\n")
    nested = _transcript(brain / "a", "b")
    for uri in (
        outside.as_uri(),
        in_brain.as_uri(),
        nested.as_uri(),
        f"{brain.as_uri()}/child/../../outside.jsonl",
        f"{brain.as_uri()}/child/%2e%2e/%2e%2e/outside.jsonl",
        "file:///.system_generated/logs/transcript.jsonl",
        f"{brain.as_uri()}/a%00b",
    ):
        assert resolve_agy_child_path(parent, None, uri, brain_dir=brain) is None, uri


def test_symlink_out_of_the_brain_does_not_resolve(
    tmp_path: Path, brain: Path, parent: Path
) -> None:
    outside = tmp_path / "outside.jsonl"
    outside.write_text("{}\n")
    link = brain / "child" / ".system_generated" / "logs" / "transcript.jsonl"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    assert resolve_agy_child_path(parent, None, link.as_uri()) is None


def test_symlinked_brain_dir_still_resolves(tmp_path: Path, brain: Path, parent: Path) -> None:
    child = _transcript(brain, "child")
    alias = tmp_path / "alias"
    alias.symlink_to(brain)
    aliased = alias / child.relative_to(brain)
    assert resolve_agy_child_path(alias / parent.relative_to(brain), None, aliased.as_uri())
