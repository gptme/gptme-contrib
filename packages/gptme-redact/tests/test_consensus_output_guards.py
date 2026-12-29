"""Caller-level regressions for the #4109 output review."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="POSIX stream/filesystem integration"
)


@pytest.mark.parametrize(
    "mode", [[], ["--report"], ["--json"], ["sanitize-doc", "--report"]]
)
def test_cli_preserves_preceding_text_output(mode: list[str]) -> None:
    """Embedding the real CLI must not move pending text after its byte writes."""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from redact.cli import main; "
            "print('before'); rc = main(sys.argv[1:]); "
            "print('after'); sys.exit(rc)",
            *mode,
            "-",
        ],
        input=b"hello\n",
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith(b"before\n"), proc.stdout
    assert proc.stdout.endswith(b"after\n"), proc.stdout


@pytest.mark.parametrize("mode", [[], ["--report"]])
def test_cli_latin1_redaction_does_not_transcode(mode: list[str]) -> None:
    """A masked preview must not change the encoding of unrelated Latin-1 text."""
    proc = subprocess.run(
        [sys.executable, "-m", "redact.cli", "--no-env", *mode, "-"],
        input=b"caf\xe9 /home/user/verysecretproject/file.txt\n",
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "latin-1:strict"},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    if not mode:
        assert proc.stdout.startswith(b"caf\xe9 "), proc.stdout
    else:
        assert b"\\u2026" in proc.stdout, proc.stdout
    assert b"\xc3\xa9" not in proc.stdout
    assert b"\xe2\x80\xa6" not in proc.stdout


def test_cli_warns_before_write_only_fallback(tmp_path: Path) -> None:
    """Use actual permissions and the CLI --out caller, not only the helper."""
    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX permissions")
    directory = tmp_path / "readonly"
    directory.mkdir()
    target = directory / "out.txt"
    target.write_bytes(b"old")
    target.chmod(0o200)
    directory.chmod(0o555)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "redact.cli", "--no-env", "--out", str(target), "-"],
            input=b"new\n",
            capture_output=True,
            check=False,
        )
    finally:
        directory.chmod(0o755)
        target.chmod(0o600)
    assert proc.returncode == 0, proc.stderr
    assert target.read_bytes() == b"new\n"
    assert b"warning:" in proc.stderr
    assert b"cannot restore" in proc.stderr


def test_cli_latin1_artifact_refuses_unrepresentable_file(tmp_path: Path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("snowman: \u2603\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "redact.cli", "--no-env", str(source)],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "latin-1:strict"},
        check=False,
    )
    assert proc.returncode == 2, proc.stderr
    assert proc.stdout == b""
    assert b"stdout encoding cannot represent artifact" in proc.stderr


def test_cli_symlink_to_device_preserves_device(tmp_path: Path) -> None:
    target = tmp_path / "device"
    target.symlink_to("/dev/null")
    before = os.stat("/dev/null")
    proc = subprocess.run(
        [sys.executable, "-m", "redact.cli", "--no-env", "--out", str(target), "-"],
        input=b"hello\n",
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert target.is_symlink()
    after = os.stat("/dev/null")
    assert (after.st_ino, after.st_mode, after.st_rdev) == (
        before.st_ino,
        before.st_mode,
        before.st_rdev,
    )


def test_cli_symlink_to_fifo_preserves_fifo(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    target = tmp_path / "link"
    target.symlink_to(fifo)
    fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "redact.cli", "--no-env", "--out", str(target), "-"],
            input=b"hello\n",
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert os.read(fd, 100) == b"hello\n"
        assert target.is_symlink()
        import stat

        assert stat.S_ISFIFO(fifo.stat().st_mode)
    finally:
        os.close(fd)


def test_cli_overlong_symlink_chain_refuses_without_replacing(tmp_path: Path) -> None:
    destination = Path("/dev/null")
    links = []
    for i in range(42):
        link = tmp_path / f"link{i}"
        link.symlink_to(destination)
        links.append(link)
        destination = link
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "redact.cli",
            "--no-env",
            "--out",
            str(destination),
            "-",
        ],
        input=b"hello\n",
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 2, proc.stderr
    assert b"cannot write" in proc.stderr
    assert all(link.is_symlink() for link in links)


def test_cli_write_only_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Inject ENOSPC after the real truncation and verify the CLI fails loudly."""
    import builtins
    import errno
    import io

    from redact.cli import main

    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX permissions")
    directory = tmp_path / "readonly"
    directory.mkdir()
    target = directory / "out.txt"
    target.write_bytes(b"old")
    target.chmod(0o200)
    directory.chmod(0o555)
    real_open = builtins.open

    class FailedWrite:
        def __enter__(self):
            self.file = real_open(target, "wb")
            return self

        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

        def __exit__(self, *args):
            self.file.close()

    def open_with_full_disk(file, mode="r", *args, **kwargs):
        if file == target and mode == "wb":
            return FailedWrite()
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_with_full_disk)
    monkeypatch.setattr(sys, "stdin", io.StringIO("new\n"))
    try:
        rc = main(["--no-env", "--out", str(target), "-"])
    finally:
        directory.chmod(0o755)
        target.chmod(0o600)
    assert rc == 2
    captured = capsys.readouterr()
    assert "cannot restore" in captured.err
    assert "cannot write" in captured.err
    assert captured.out == ""
    assert target.read_bytes() == b""


@pytest.mark.parametrize("command", ["redact", "memory"])
def test_cli_report_on_bufferless_ascii_stream(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from redact.cli import main
    from redact.memory_boundary import main as memory_main

    class AsciiText:
        encoding = "ascii"

        def __init__(self):
            self.data = b""

        def write(self, text):
            encoded = text.encode(self.encoding)
            self.data += encoded
            return len(text)

        def flush(self):
            return None

    stream = AsciiText()
    monkeypatch.setattr(sys, "stdout", stream)
    if command == "redact":
        import io

        monkeypatch.setattr(
            sys, "stdin", io.StringIO("/home/user/verysecretproject/file.txt")
        )
        rc = main(["--no-env", "--report", "-"])
    else:
        (tmp_path / "notes_\u00e9.md").write_text("hello\n", encoding="utf-8")
        rc = memory_main([str(tmp_path)])
    assert rc == 0
    assert stream.data


def test_memory_cli_preserves_preceding_text_output(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("hello\n", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from redact.memory_boundary import main; "
            "print('before'); rc = main(sys.argv[1:]); "
            "print('after'); sys.exit(rc)",
            str(tmp_path),
        ],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith(b"before\n"), proc.stdout
    assert proc.stdout.endswith(b"after\n"), proc.stdout
