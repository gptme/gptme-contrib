"""``gptodo add`` must not block on a non-tty stdin that carries no body."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

import click

from gptodo.cli import _read_fd_bounded, _read_piped_body, cli


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "tasks").mkdir()
    (tmp_path / "gptme.toml").write_text('[agent]\nname = "Bob"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GPTODO_AGENT_NAME", raising=False)
    return tmp_path


def test_open_empty_pipe_returns_promptly(workspace: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-m", "gptodo", "add", "Task filed from a harness pipe"],
        cwd=workspace,
        stdin=subprocess.PIPE,  # never written, never closed: the harness shape
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        out, err = _wait(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, err
    created = workspace / "tasks" / "task-filed-from-a-harness-pipe.md"
    assert created.exists()
    assert "## " not in created.read_text()
    assert out == f"{created.stem}\n"
    assert "✓ Created task:" in err


def _wait(proc: subprocess.Popen[str]) -> tuple[str, str]:
    # Do not close stdin: the point is that the child must finish while the
    # pipe stays open with no writer activity.
    proc.wait(timeout=20)
    assert proc.stdout is not None and proc.stderr is not None
    return proc.stdout.read(), proc.stderr.read()


def test_piped_body_is_still_read(workspace: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "gptodo", "add", "Task with body"],
        cwd=workspace,
        input="## Steps\n- [ ] one\n",
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "- [ ] one" in (workspace / "tasks" / "task-with-body.md").read_text()


@pytest.mark.parametrize(
    "title",
    ["Short task", "verify-the-task-authoring-interface-handles-a-deliberately-long-title"],
)
@pytest.mark.parametrize("malformed_config", [False, True])
def test_add_stdout_can_be_chained_into_edit(
    workspace: Path, title: str, malformed_config: bool
) -> None:
    """Capture stdout exactly as TASK_ID=$(gptodo add ... </dev/null) does."""
    if malformed_config:
        (workspace / "gptme.toml").write_text("[agent\n")
    result = subprocess.run(
        [sys.executable, "-m", "gptodo", "add", title],
        cwd=workspace,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    # Shell command substitution strips trailing newlines, not other output.
    task_id = result.stdout.rstrip("\n")
    edit_result = subprocess.run(
        [sys.executable, "-m", "gptodo", "edit", task_id, "--set", "priority", "high"],
        cwd=workspace,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert edit_result.returncode == 0, edit_result.stdout + edit_result.stderr
    created = next((workspace / "tasks").glob("*.md"))
    assert result.stdout == f"{created.stem}\n"
    assert "✓ Created task:" in result.stderr
    if malformed_config:
        assert "Warning: Failed to load" in result.stderr
        assert "assigned_to: agent" in created.read_text()
    assert "priority: high" in created.read_text()


def test_read_piped_body_without_fileno_falls_back_to_read() -> None:
    assert _read_piped_body(io.StringIO("hello\n")) == "hello"


def test_read_piped_body_dev_null_is_empty() -> None:
    with open(os.devnull, encoding="utf-8") as devnull:
        assert _read_piped_body(devnull) == ""


def test_read_piped_body_reads_a_regular_file(tmp_path: Path) -> None:
    body_path = tmp_path / "body.txt"
    body_path.write_text("body\n")
    with open(body_path, encoding="utf-8") as stream:
        assert _read_piped_body(stream) == "body"


def test_read_piped_body_reads_a_full_pipe_body() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"line one\nline two\n")
        os.close(write_fd)
        with os.fdopen(read_fd) as stream:
            assert _read_piped_body(stream, timeout=0.2) == "line one\nline two"
    finally:
        try:
            os.close(write_fd)
        except OSError:
            pass


def test_read_piped_body_does_not_block_on_an_idle_open_pipe() -> None:
    # The harness shape: a pipe that never receives data and never reaches EOF.
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(read_fd) as stream:
            assert _read_piped_body(stream, timeout=0.2) == ""
    finally:
        os.close(write_fd)


def test_read_piped_body_rejects_an_incomplete_body() -> None:
    # An idle gap is not EOF: never save a silently truncated task body.
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"## Steps\n")
        with os.fdopen(read_fd) as stream:
            started = time.monotonic()
            with pytest.raises(click.ClickException, match="--body-stdin"):
                _read_piped_body(stream, timeout=0.2)
            assert time.monotonic() - started < 2.0
    finally:
        os.close(write_fd)


def test_incomplete_body_does_not_create_task(workspace: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-m", "gptodo", "add", "Incomplete"],
        cwd=workspace,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None
        proc.stdin.write("first chunk\n")
        proc.stdin.flush()
        _, err = _wait(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate()
    assert proc.returncode != 0
    assert "--body-stdin" in err
    assert not list((workspace / "tasks").glob("*.md"))


def test_explicit_stdin_waits_for_delayed_and_slow_body(workspace: Path) -> None:
    import threading

    proc = subprocess.Popen(
        [sys.executable, "-m", "gptodo", "add", "Slow body", "--body-stdin"],
        cwd=workspace,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def write_body() -> None:
        assert proc.stdin is not None
        time.sleep(1)
        proc.stdin.write("first chunk\n")
        proc.stdin.flush()
        time.sleep(0.8)
        proc.stdin.write("last chunk\n")
        proc.stdin.close()

    writer = threading.Thread(target=write_body, daemon=True)
    writer.start()
    try:
        _, err = _wait(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
        writer.join(timeout=3)
    assert proc.returncode == 0, err
    body = (workspace / "tasks" / "slow-body.md").read_text()
    assert "first chunk\nlast chunk" in body


def test_read_cap_rejects_incomplete_body() -> None:
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"partial")
        with pytest.raises(click.ClickException, match="--body-stdin"):
            _read_fd_bounded(read_fd, timeout=1, idle=1, cap=0.1)
    finally:
        os.close(write_fd)
        os.close(read_fd)


def test_cli_runner_input_still_becomes_body(workspace: Path) -> None:
    result = CliRunner().invoke(cli, ["add", "Runner task"], input="body line\n")
    assert result.exit_code == 0, result.output
    assert "body line" in (workspace / "tasks" / "runner-task.md").read_text()


def test_read_piped_body_without_fileno_handles_bytes_stream() -> None:
    # Click's CliRunner._make_input wraps bytes input in io.BytesIO; the
    # fallback must decode, never embed the bytes repr as the body.
    assert _read_piped_body(io.BytesIO(b"hello")) == "hello"


def test_unpublished_first_byte_is_not_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    # A body whose first byte is already in the kernel buffer when the
    # empty-detection check fires, but which the reader thread has not yet
    # published under the lock, must surface as an explicit --body-stdin
    # error, never as an empty body. Force the race: the reader thread is
    # still inside its first (slowed) read when the deadline hits.
    import gptodo.cli as cli_module

    real_read = os.read

    def slow_read(fd: int, n: int) -> bytes:
        time.sleep(0.3)
        return real_read(fd, n)

    monkeypatch.setattr(cli_module.os, "read", slow_read)
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"## Steps\n")
        with os.fdopen(read_fd) as stream:
            with pytest.raises(click.ClickException, match="--body-stdin"):
                _read_piped_body(stream, timeout=0.2)
    finally:
        os.close(write_fd)


def test_consumed_but_unpublished_first_byte_is_not_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    real_read = os.read
    consumed = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    read_fd, write_fd = os.pipe()

    def paused_read(fd: int, n: int) -> bytes:
        chunk = real_read(fd, n)
        if fd == read_fd and chunk:
            consumed.set()
            release.wait(timeout=3)
            finished.set()
        return chunk

    monkeypatch.setattr(os, "read", paused_read)
    try:
        os.write(write_fd, b"body already consumed")
        with pytest.raises(click.ClickException, match="--body-stdin"):
            _read_fd_bounded(read_fd, timeout=0.05, idle=0.05, cap=0.2)
        assert consumed.is_set()
    finally:
        release.set()
        os.close(write_fd)
        if consumed.is_set():
            assert finished.wait(timeout=3)
        os.close(read_fd)


def test_unsupported_readiness_rejects_unknown_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import select

    def unsupported(*args: object) -> None:
        raise OSError("select only supports sockets")

    monkeypatch.setattr(select, "select", unsupported)
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(click.ClickException, match="empty file"):
            _read_fd_bounded(read_fd, timeout=0.05, idle=0.05, cap=0.2)
    finally:
        os.close(write_fd)
        os.close(read_fd)


def test_unsupported_readiness_still_reads_finite_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import select

    def unsupported(*args: object) -> None:
        raise OSError("select only supports sockets")

    monkeypatch.setattr(select, "select", unsupported)
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"complete body")
        os.close(write_fd)
        assert _read_fd_bounded(read_fd, timeout=0.2) == "complete body"
    finally:
        os.close(read_fd)
