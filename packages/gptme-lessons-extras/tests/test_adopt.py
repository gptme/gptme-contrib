"""Regression tests for lesson adoption ledger safety (#2362 E5)."""

import builtins
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "src" / "gptme_lessons_extras"
sys.path.insert(0, str(PKG))  # adopt.py falls back to `import review`

from gptme_lessons_extras import adopt  # noqa: E402


def _ledger(lessons: Path) -> Path:
    return lessons.parent / "knowledge" / "meta" / "lesson-adoptions.json"


def _dump_then_enospc(obj, fp, **kw):
    fp.write(json.dumps(obj, **kw)[:30])  # partial write, then disk full
    raise OSError(28, "No space left on device")


def test_failed_ledger_write_keeps_previous_adoptions(tmp_path, monkeypatch):
    lessons = tmp_path / "ws" / "lessons"
    lessons.mkdir(parents=True)
    for i in range(3):
        adopt.record_adoption(f"a-tools-l{i}", "a", "2026-01-01T00:00:00", lessons)

    monkeypatch.setattr(adopt.json, "dump", _dump_then_enospc)
    with pytest.raises(OSError):
        adopt.record_adoption("a-tools-l3", "a", "2026-01-02T00:00:00", lessons)
    monkeypatch.undo()

    data = json.loads(_ledger(lessons).read_text())
    assert len(data["adoptions"]) == 3
    assert not list(_ledger(lessons).parent.glob("*.tmp"))


def test_adoption_failing_on_ledger_is_retryable(tmp_path, monkeypatch):
    net = tmp_path / "network"
    (net / "alice" / "tools").mkdir(parents=True)
    (net / "alice" / "tools" / "git.md").write_text(
        "---\nnetwork:\n  lesson_id: alice-tools-git\n  agent_origin: alice\n"
        "  adoption_count: 0\nmatch:\n  keywords: [git]\n---\n# Git\nbody\n"
    )
    meta = {
        "network": {"lesson_id": "alice-tools-git", "agent_origin": "alice"},
        "_file": "alice/tools/git.md",
    }
    lessons = tmp_path / "ws" / "lessons"
    lessons.mkdir(parents=True)

    monkeypatch.setattr(adopt.json, "dump", _dump_then_enospc)
    ok, msg = adopt.adopt_lesson(meta, net, lessons)
    monkeypatch.undo()
    assert not ok, msg
    assert not (lessons / "tools" / "git.md").exists()

    ok, msg = adopt.adopt_lesson(meta, net, lessons)
    assert ok, msg
    assert (lessons / "tools" / "git.md").exists()
    assert len(json.loads(_ledger(lessons).read_text())["adoptions"]) == 1


def _network_lesson(tmp_path: Path) -> tuple[dict, Path]:
    net = tmp_path / "network"
    (net / "alice" / "tools").mkdir(parents=True)
    (net / "alice" / "tools" / "git.md").write_text(
        "---\nnetwork:\n  lesson_id: alice-tools-git\n  agent_origin: alice\n"
        "  adoption_count: 0\nmatch:\n  keywords: [git]\n---\n# Git\nbody\n"
    )
    meta = {
        "network": {"lesson_id": "alice-tools-git", "agent_origin": "alice"},
        "_file": "alice/tools/git.md",
    }
    return meta, net


def test_failed_lesson_write_keeps_existing_lesson(tmp_path, monkeypatch):
    """A failed lesson write must not truncate the lesson under --force."""
    meta, net = _network_lesson(tmp_path)
    lessons = tmp_path / "ws" / "lessons"
    local = lessons / "tools" / "git.md"
    local.parent.mkdir(parents=True)
    local.write_text("ORIGINAL LESSON\n")

    real_open, real_fdopen = builtins.open, os.fdopen

    class _FailingWrite:
        """Handle whose body write raises ENOSPC (after any truncation)."""

        def __init__(self, f):
            self._f = f

        def write(self, _s):
            raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self._f, name)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self._f.close()
            return False

    def failing_open(file, mode="r", *args, **kwargs):
        f = real_open(file, mode, *args, **kwargs)
        if "w" in mode and "git.md" in str(file):
            return _FailingWrite(f)
        return f

    real_mkstemp = tempfile.mkstemp
    lesson_fds: set[int] = set()

    def recording_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        if "git.md" in str(name):
            lesson_fds.add(fd)
        return fd, name

    def failing_fdopen(fd, mode="r", *args, **kwargs):
        f = real_fdopen(fd, mode, *args, **kwargs)
        if "w" in mode and fd in lesson_fds:
            return _FailingWrite(f)
        return f

    monkeypatch.setattr(adopt.tempfile, "mkstemp", recording_mkstemp)
    monkeypatch.setattr(builtins, "open", failing_open)
    monkeypatch.setattr(os, "fdopen", failing_fdopen)
    ok, msg = adopt.adopt_lesson(meta, net, lessons, force=True)
    monkeypatch.undo()

    assert not ok, msg
    assert local.read_text() == "ORIGINAL LESSON\n"
    assert not list(local.parent.glob("*.tmp"))
    assert not list(local.parent.glob(".*.previous"))
    assert not _ledger(lessons).exists()


def test_symlinked_lesson_is_written_through(tmp_path):
    """A symlinked lesson must stay a symlink, as the in-place write did."""
    meta, net = _network_lesson(tmp_path)
    lessons = tmp_path / "ws" / "lessons"
    (lessons / "tools").mkdir(parents=True)
    # Target stays inside lessons_dir: adopt_lesson rejects symlinks that
    # escape it, so only an in-tree link can reach this path.
    shared = lessons / "shared-git.md"
    shared.write_text("SHARED LESSON\n")
    local = lessons / "tools" / "git.md"
    local.symlink_to(shared)

    ok, msg = adopt.adopt_lesson(meta, net, lessons, force=True)

    assert ok, msg
    assert local.is_symlink()
    assert shared.read_text() != "SHARED LESSON\n"
    assert not list(shared.parent.glob("*.tmp"))


def test_ledger_keeps_its_mode(tmp_path):
    """Rewriting the ledger must not narrow a shared ledger to owner-only."""
    lessons = tmp_path / "ws" / "lessons"
    lessons.mkdir(parents=True)
    adopt.record_adoption("a-tools-l0", "a", "2026-01-01T00:00:00", lessons)
    ledger = _ledger(lessons)
    # Not 0644: under the common umask 022 that is the default a fresh file
    # gets anyway, so the assertion would not discriminate "keep the mode"
    # from "always use the umask default".
    ledger.chmod(0o640)

    adopt.record_adoption("a-tools-l1", "a", "2026-01-02T00:00:00", lessons)

    assert ledger.stat().st_mode & 0o777 == 0o640
    assert len(json.loads(ledger.read_text())["adoptions"]) == 2


def test_force_rollback_restores_without_rewriting(tmp_path, monkeypatch):
    """The undo must be a rename: rewriting the old lesson needs free space."""
    meta, net = _network_lesson(tmp_path)
    lessons = tmp_path / "ws" / "lessons"
    local = lessons / "tools" / "git.md"
    local.parent.mkdir(parents=True)
    local.write_text("ORIGINAL LESSON\n")

    real_atomic = adopt._atomic_write
    lesson_writes = 0

    def counting_atomic(path):
        nonlocal lesson_writes
        if Path(path).name == "git.md":
            lesson_writes += 1
            if lesson_writes > 1:
                # A restore that rewrites the content would hit this too.
                raise OSError(28, "No space left on device")
        return real_atomic(path)

    monkeypatch.setattr(adopt, "_atomic_write", counting_atomic)
    monkeypatch.setattr(adopt.json, "dump", _dump_then_enospc)
    ok, msg = adopt.adopt_lesson(meta, net, lessons, force=True)
    monkeypatch.undo()

    assert not ok, msg
    assert local.read_text() == "ORIGINAL LESSON\n"
    assert lesson_writes == 1
    assert not list(local.parent.glob("*.tmp"))
    assert not list(local.parent.glob(".*.previous"))


def test_backup_cleanup_failure_is_not_a_failed_adoption(tmp_path, monkeypatch):
    """Dropping the backup is cleanup; it must not report a landed adoption as failed."""
    meta, net = _network_lesson(tmp_path)
    lessons = tmp_path / "ws" / "lessons"
    local = lessons / "tools" / "git.md"
    local.parent.mkdir(parents=True)
    local.write_text("ORIGINAL LESSON\n")

    real_unlink = os.unlink

    def failing_unlink(path, *args, **kwargs):
        # Only the post-success cleanup sees an existing backup: the
        # stale-backup sweep at the start targets a path that is not there yet.
        if str(path).endswith(".previous") and os.path.exists(path):
            raise OSError(13, "Permission denied", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", failing_unlink)
    ok, msg = adopt.adopt_lesson(meta, net, lessons, force=True)
    monkeypatch.undo()

    assert ok, msg
    assert local.read_text() != "ORIGINAL LESSON\n"
    assert len(json.loads(_ledger(lessons).read_text())["adoptions"]) == 1


def test_backup_from_crashed_run_survives_next_adoption(tmp_path, monkeypatch):
    """After a crash the backup is the only copy of the old lesson; keep it."""
    meta, net = _network_lesson(tmp_path)
    lessons = tmp_path / "ws" / "lessons"
    local = lessons / "tools" / "git.md"
    local.parent.mkdir(parents=True)
    local.write_text("ORIGINAL LESSON\n")

    def crash(**_kwargs):
        raise KeyboardInterrupt  # not an Exception: no rollback, as in a crash

    monkeypatch.setattr(adopt, "record_adoption", crash)
    with pytest.raises(KeyboardInterrupt):
        adopt.adopt_lesson(meta, net, lessons, force=True)
    monkeypatch.undo()

    ok, msg = adopt.adopt_lesson(meta, net, lessons, force=True)

    assert ok, msg
    (backup,) = local.parent.glob(".*.previous")
    assert backup.read_text() == "ORIGINAL LESSON\n"


def test_wrong_shaped_ledger_is_set_aside_not_blocking(tmp_path, capsys):
    """Valid JSON of the wrong shape must not block adoptions either."""
    lessons = tmp_path / "ws" / "lessons"
    lessons.mkdir(parents=True)
    ledger = _ledger(lessons)
    ledger.parent.mkdir(parents=True)
    ledger.write_text('["not", "a", "ledger"]')

    adopt.record_adoption("a-tools-new", "a", "2026-01-02T00:00:00", lessons)

    data = json.loads(ledger.read_text())
    assert [a["lesson_id"] for a in data["adoptions"]] == ["a-tools-new"]
    assert list(ledger.parent.glob(f"{ledger.name}.corrupt-*"))
    assert "unexpected ledger shape" in capsys.readouterr().err


def test_read_only_lesson_is_not_overwritten(tmp_path):
    """A 0444 lesson keeps refusing --force, as the in-place write did."""
    if os.geteuid() == 0:
        pytest.skip("root can write a 0444 file; the refusal is uid-dependent")
    meta, net = _network_lesson(tmp_path)
    lessons = tmp_path / "ws" / "lessons"
    local = lessons / "tools" / "git.md"
    local.parent.mkdir(parents=True)
    local.write_text("PROTECTED\n")
    local.chmod(0o444)
    try:
        ok, msg = adopt.adopt_lesson(meta, net, lessons, force=True)
    finally:
        local.chmod(0o644)

    assert not ok, msg
    assert local.read_text() == "PROTECTED\n"
    assert not list(local.parent.glob(".*.previous"))


def test_corrupt_ledger_is_set_aside_not_blocking(tmp_path, capsys):
    lessons = tmp_path / "ws" / "lessons"
    lessons.mkdir(parents=True)
    ledger = _ledger(lessons)
    ledger.parent.mkdir(parents=True)
    truncated = '{"adoptions": [{"lesson_id": "a-to'
    ledger.write_text(truncated)

    adopt.record_adoption("a-tools-new", "a", "2026-01-02T00:00:00", lessons)

    data = json.loads(ledger.read_text())
    assert [a["lesson_id"] for a in data["adoptions"]] == ["a-tools-new"]
    (backup,) = ledger.parent.glob(f"{ledger.name}.corrupt-*")
    assert backup.read_text() == truncated
    assert str(backup) in capsys.readouterr().err


def test_new_ledger_does_not_touch_the_process_umask(tmp_path, monkeypatch):
    """os.umask() is shared by all threads, so a new file must not set it."""
    lessons = tmp_path / "ws" / "lessons"
    lessons.mkdir(parents=True)
    plain = tmp_path / "plain"
    plain.touch()
    calls: list[int] = []

    def record(mask: int) -> int:
        calls.append(mask)
        return 0o022

    monkeypatch.setattr(os, "umask", record)
    adopt.record_adoption("a-tools-l0", "a", "2026-01-01T00:00:00", lessons)

    ledger = _ledger(lessons)
    assert calls == []
    assert ledger.stat().st_mode & 0o777 == plain.stat().st_mode & 0o777
    assert [p.name for p in ledger.parent.iterdir() if p.name.startswith(".")] == []


def test_adopt_imports_with_only_the_standard_library():
    """Run from its own directory, adopt.py must not need other packages."""
    code = "import sys; sys.path.insert(0, sys.argv[1]); import adopt"
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", code, str(PKG)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
