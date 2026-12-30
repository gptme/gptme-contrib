"""A new --out file gets the mode open() would give it, without os.umask()."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from redact.cli import _write_atomic

pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs POSIX file modes")


def test_new_file_does_not_touch_the_process_umask(tmp_path, monkeypatch):
    calls: list[int] = []

    def record(mask: int) -> int:
        calls.append(mask)
        return 0o022

    monkeypatch.setattr(os, "umask", record)
    _write_atomic(tmp_path / "out.txt", "body\n")

    assert calls == []
    assert [p.name for p in tmp_path.iterdir()] == ["out.txt"]


@pytest.mark.parametrize(
    ("umask", "mode"), [(0o077, 0o600), (0o022, 0o644), (0o002, 0o664)]
)
def test_new_file_mode_follows_the_umask(tmp_path, umask, mode):
    # The umask belongs to the whole process, so only a child process sets it.
    out = tmp_path / "out.txt"
    code = (
        "import os, sys; from pathlib import Path; from redact.cli import _write_atomic; "
        "os.umask(int(sys.argv[2], 8)); _write_atomic(Path(sys.argv[1]), 'body\\n')"
    )
    subprocess.run([sys.executable, "-c", code, str(out), oct(umask)], check=True)

    assert stat.S_IMODE(out.stat().st_mode) == mode
    assert out.read_text() == "body\n"


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores directory modes"
)
def test_new_file_in_a_read_only_directory_is_refused(tmp_path):
    target = tmp_path / "ro"
    target.mkdir()
    target.chmod(0o555)
    try:
        with pytest.raises(PermissionError):
            _write_atomic(Path(target / "out.txt"), "body\n")
        assert list(target.iterdir()) == []
    finally:
        target.chmod(0o755)
