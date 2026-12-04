"""Sweep and immediate calls share exclusion before reading a PR head."""

from __future__ import annotations

import multiprocessing
import os
from types import SimpleNamespace

import pytest
from gptme_review import writer
from gptme_review.sweep import sweep_identity


def _review(repo, number, entered, release, result, force=False):
    io = writer.default_io(sweep_identity("test-reviewer", "test-review"))

    def read_head(*args, **kwargs):
        entered.set()
        assert release.wait(10), "parent did not release inert head reader"
        return {"state": "CLOSED"}

    io.gh_json = read_head
    argv = [repo, str(number)] + (["--force"] if force else [])
    result.put(writer.bind_io(io).review_main(argv))


@pytest.mark.parametrize("first", ["sweep", "kick"])
@pytest.mark.parametrize("force", [False, True])
def test_concurrent_same_pr_defers_before_head_read(
    tmp_path, monkeypatch, first, force
):
    monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(tmp_path / "locks"))
    ctx = multiprocessing.get_context("fork")
    release = ctx.Event()
    entered = [ctx.Event(), ctx.Event()]
    results = [ctx.Queue(), ctx.Queue()]
    processes = [
        ctx.Process(
            target=_review, args=(repo, 7, entered[i], release, results[i], force)
        )
        for i, repo in enumerate(("Example/Repo", "example/repo"))
    ]
    try:
        processes[0].start()
        assert entered[0].wait(5), first
        processes[1].start()
        processes[1].join(2)
        assert not entered[1].is_set(), "second caller read head while first held PR"
        assert not processes[1].is_alive(), "contender queued instead of deferring"
        assert results[1].get(timeout=1) == 75
    finally:
        release.set()
        for process in processes:
            if process.pid:
                process.join(10)
                if process.is_alive():
                    process.kill()
                    process.join()
    assert results[0].get(timeout=1) == 0
    # A later caller can read current state; the lock is not a permanent marker.
    _review("EXAMPLE/REPO", 7, entered[1], release, results[1])
    assert entered[1].is_set()
    assert results[1].get(timeout=1) == 0


def test_independent_prs_proceed(tmp_path, monkeypatch):
    monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(tmp_path / "locks"))
    ctx = multiprocessing.get_context("fork")
    release = ctx.Event()
    entered = [ctx.Event(), ctx.Event()]
    results = [ctx.Queue(), ctx.Queue()]
    processes = [
        ctx.Process(
            target=_review,
            args=("example/repo", i + 1, entered[i], release, results[i]),
        )
        for i in range(2)
    ]
    try:
        for process in processes:
            process.start()
        assert all(event.wait(5) for event in entered)
    finally:
        release.set()
        for process in processes:
            process.join(10)
            if process.is_alive():
                process.kill()
                process.join()
    assert [queue.get(timeout=1) for queue in results] == [0, 0]


def test_process_death_releases_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(tmp_path / "locks"))
    ctx = multiprocessing.get_context("fork")
    entered, release, result = ctx.Event(), ctx.Event(), ctx.Queue()
    process = ctx.Process(
        target=_review, args=("example/repo", 7, entered, release, result)
    )
    process.start()
    try:
        assert entered.wait(5)
    finally:
        process.kill()
        process.join(5)
    # A SIGKILL can strand multiprocessing.Event's own condition lock. Use
    # fresh IPC for the next process; only the file lock is under test.
    next_release, next_result = ctx.Event(), ctx.Queue()
    next_release.set()
    _review("example/repo", 7, ctx.Event(), next_release, next_result)
    assert next_result.get(timeout=1) == 0


def test_later_call_rereads_marker_and_skips(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(tmp_path / "locks"))
    io = writer.default_io(sweep_identity("test-reviewer", "test-review"))
    calls = []
    io.gh_json = lambda *a, **kw: {"state": "OPEN", "headRefOid": "a" * 40}

    def marker(*a, **kw):
        calls.append("marker")
        return {"body": "already done"}

    io.find_marker_comment = marker
    io.marker_state = lambda body: {"sha": "a" * 12}
    bound = writer.bind_io(io)
    for _ in range(2):
        assert bound.review_main(["example/repo", "7"]) == 0
    assert calls == ["marker", "marker"]
    assert capsys.readouterr().out.count("already reviewed") == 2


@pytest.mark.parametrize(
    "unsafe",
    [
        "mode-755",
        "mode-777",
        "symlink",
        "foreign-owner",
        "file",
        "dangling-symlink",
        "file-parent",
        "unwritable-parent",
        "read-only-filesystem",
        "relative",
    ],
)
def test_unsafe_lock_directory_defers_before_head_read(
    tmp_path, monkeypatch, capsys, unsafe
):
    directory = tmp_path / "locks"
    monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(directory))
    if unsafe == "relative":
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", "locks")
    elif unsafe == "file":
        directory.write_text("do not replace")
    elif unsafe == "dangling-symlink":
        directory.symlink_to(tmp_path / "missing", target_is_directory=True)
    elif unsafe == "file-parent":
        parent = tmp_path / "parent"
        parent.write_text("do not replace")
        directory = parent / "locks"
        monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(directory))
    elif unsafe == "unwritable-parent":
        real_mkdir = type(directory).mkdir

        def denied_mkdir(path, *args, **kwargs):
            if path == directory:
                raise PermissionError("inert unwritable parent")
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(type(directory), "mkdir", denied_mkdir)
    elif unsafe == "read-only-filesystem":
        import errno

        directory.mkdir(mode=0o700)
        real_open = type(directory).open

        def read_only_open(path, *args, **kwargs):
            if path.parent == directory:
                raise OSError(errno.EROFS, "inert read-only filesystem", str(path))
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(type(directory), "open", read_only_open)
    elif unsafe == "symlink":
        target = tmp_path / "target"
        target.mkdir(mode=0o700)
        directory.symlink_to(target, target_is_directory=True)
    else:
        directory.mkdir(mode=0o700)
        if unsafe.startswith("mode-"):
            directory.chmod(int(unsafe.removeprefix("mode-"), 8))
        else:
            real_lstat = type(directory).lstat

            def foreign_lstat(path, *args, **kwargs):
                result = real_lstat(path, *args, **kwargs)
                if path == directory:
                    return SimpleNamespace(
                        st_uid=os.getuid() + 1, st_mode=result.st_mode
                    )
                return result

            monkeypatch.setattr(type(directory), "lstat", foreign_lstat)

    io = writer.default_io(sweep_identity("test-reviewer", "test-review"))

    def no_head_read(*a, **kw):
        pytest.fail("unsafe lock directory allowed a head read")

    io.gh_json = no_head_read
    assert writer.bind_io(io).review_main(["example/repo", "7"]) == 75
    assert "unsafe review execution lock directory" in capsys.readouterr().err
    assert not list(directory.glob("*.lock"))
    if unsafe == "file":
        assert directory.read_text() == "do not replace"
    elif unsafe == "dangling-symlink":
        assert directory.is_symlink()
        assert not directory.exists()
    elif unsafe == "relative":
        assert not directory.exists()


def test_private_lock_directory_reused(tmp_path, monkeypatch):
    from gptme_review import execution_lock

    directory = tmp_path / "locks"
    monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(directory))
    directory.mkdir(mode=0o700)
    with execution_lock.execution_lock("example/repo", 7) as acquired:
        assert acquired
    with execution_lock.execution_lock("EXAMPLE/REPO", 7) as acquired:
        assert acquired
    assert len(list(directory.glob("*.lock"))) == 1


@pytest.mark.parametrize("state_home", ["custom-state", "relative-state", ""])
def test_lock_directory_ignores_xdg_paths(tmp_path, monkeypatch, state_home):
    """Cron/ssh and systemd callers agree despite differing XDG environments."""
    from gptme_review import execution_lock

    monkeypatch.delenv("GPTME_REVIEW_LOCK_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    state = str(tmp_path / state_home) if state_home == "custom-state" else state_home
    monkeypatch.setenv("XDG_STATE_HOME", state)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    with_xdg = execution_lock.lock_directory()
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.chdir(tmp_path)
    assert execution_lock.lock_directory() == with_xdg
    assert with_xdg == tmp_path / ".local" / "state" / "gptme-review" / "locks"


def test_exception_releases_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("GPTME_REVIEW_LOCK_DIR", str(tmp_path / "locks"))
    io = writer.default_io(sweep_identity("test-reviewer", "test-review"))

    def fail(*a, **kw):
        raise RuntimeError("inert head read failed")

    io.gh_json = fail
    bound = writer.bind_io(io)
    with pytest.raises(RuntimeError, match="inert head read failed"):
        bound.review_main(["example/repo", "7"])
    io.gh_json = lambda *a, **kw: {"state": "CLOSED"}
    assert bound.review_main(["example/repo", "7"]) == 0
