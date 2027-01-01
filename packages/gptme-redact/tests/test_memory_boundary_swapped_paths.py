"""The audit reads what it checked, even if the path changes in between."""

from __future__ import annotations

import os
import signal
from collections.abc import Callable
from pathlib import Path

import pytest
from redact.memory_boundary import AuditResult, audit_workspace, classify_file

pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs POSIX file types")

NOTE = "---\nname: {name}\nstatus: active\n---\nbody\n"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "root" / "workspace"
    (ws / "notes").mkdir(parents=True)
    (ws / "notes" / "note.md").write_text(NOTE.format(name="inside"))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "note.md").write_text(NOTE.format(name="outside"))
    return ws


def _audit_with_swap(
    ws: Path, monkeypatch: pytest.MonkeyPatch, swap: Callable[[Path], None]
) -> AuditResult:
    """Audit ``ws``, calling ``swap`` right after the note's symlink check."""
    note = ws / "notes" / "note.md"
    is_symlink = Path.is_symlink
    swapped: list[Path] = []

    def check_then_swap(self: Path) -> bool:
        answer = is_symlink(self)
        if self == note and not swapped:
            swapped.append(self)
            swap(note)
        return answer

    def give_up(*_: object) -> None:
        # Not an OSError: the audit would report that as an unreadable file.
        raise AssertionError("the audit is waiting on a FIFO")

    monkeypatch.setattr(Path, "is_symlink", check_then_swap)
    previous = signal.signal(signal.SIGALRM, give_up)
    signal.alarm(5)
    try:
        result = audit_workspace(ws.parent)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert swapped
    return result


def _assert_refused(result: AuditResult) -> None:
    (verdict,) = result.verdicts
    assert verdict.path == "workspace/notes/note.md"
    assert verdict.classification == "ambiguous_leakage"
    assert verdict.provenance["name"] == "note"
    assert verdict.provenance["inspected"] is False
    assert verdict.migration_preview["action"] == "refuse"


def test_file_replaced_by_symlink_is_refused(workspace: Path, monkeypatch):
    def swap(note: Path) -> None:
        note.unlink()
        note.symlink_to(workspace.parents[1] / "outside" / "note.md")

    _assert_refused(_audit_with_swap(workspace, monkeypatch, swap))


def test_parent_directory_replaced_by_symlink_is_refused(workspace: Path, monkeypatch):
    def swap(note: Path) -> None:
        note.parent.rename(workspace.parents[1] / "moved")
        note.parent.symlink_to(workspace.parents[1] / "outside")

    _assert_refused(_audit_with_swap(workspace, monkeypatch, swap))


def test_file_replaced_by_fifo_is_refused_without_waiting(workspace: Path, monkeypatch):
    def swap(note: Path) -> None:
        note.unlink()
        os.mkfifo(note)

    _assert_refused(_audit_with_swap(workspace, monkeypatch, swap))


def test_refused_where_a_file_cannot_be_opened_from_its_directory(
    workspace: Path, monkeypatch
):
    """Windows: a check by name says nothing about the file that was opened."""
    monkeypatch.setattr(os, "supports_dir_fd", set())
    _assert_refused(audit_workspace(workspace.parent))
    verdict = classify_file(workspace / "notes" / "note.md")
    assert verdict.provenance["inspected"] is False


def test_file_behind_a_linked_directory_is_refused(workspace: Path):
    (workspace / "linked").symlink_to(workspace.parents[1] / "outside")
    verdict = classify_file(workspace / "linked" / "note.md", root=workspace)
    assert verdict.migration_preview["action"] == "refuse"
    assert verdict.provenance["inspected"] is False


def test_symlinked_root_is_still_audited(workspace: Path):
    link = workspace.parents[1] / "link"
    link.symlink_to(workspace.parent)

    (verdict,) = audit_workspace(link).verdicts
    assert verdict.provenance["name"] == "inside"


def test_file_outside_the_given_root_is_still_classified(
    workspace: Path, tmp_path: Path
):
    verdict = classify_file(tmp_path / "outside" / "note.md", root=workspace)
    assert verdict.path == "note.md"
    assert verdict.provenance["name"] == "outside"


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="needs O_PATH")
def test_root_that_can_be_searched_but_not_listed(workspace: Path):
    workspace.parent.chmod(0o311)
    try:
        (verdict,) = audit_workspace(workspace.parent).verdicts
    finally:
        workspace.parent.chmod(0o755)
    assert verdict.provenance["name"] == "inside"


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc")
def test_audit_leaves_no_open_files(workspace: Path, monkeypatch):
    def swap(note: Path) -> None:
        note.unlink()
        os.mkfifo(note)

    before = len(os.listdir("/proc/self/fd"))
    audit_workspace(workspace.parent)
    _audit_with_swap(workspace, monkeypatch, swap)
    assert len(os.listdir("/proc/self/fd")) == before
