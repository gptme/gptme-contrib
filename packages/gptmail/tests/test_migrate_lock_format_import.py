"""Importing the one-off migration script must not read or rewrite lock files."""

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_import_has_no_side_effects(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no email/locks/email.json here
    sys.modules.pop("gptmail.migrate_lock_format", None)
    mod = importlib.import_module("gptmail.migrate_lock_format")
    assert callable(mod.main)


def test_main_migrates_old_entries(tmp_path, capsys):
    from gptmail.migrate_lock_format import main

    lock = tmp_path / "email.json"
    original = b'{"messages": {"a": {"message_id": "m1", "state": "done"}}}\n'
    lock.write_bytes(original)
    main(lock)
    data = json.loads(lock.read_text())
    assert any(e.get("platform_message_id") == "m1" for e in data["messages"].values())
    assert (tmp_path / "email.json.backup2").read_bytes() == original


@pytest.mark.parametrize("existing_backup", [False, True])
def test_module_entry_point_preserves_backup(tmp_path, existing_backup):
    import gptmail

    lock = tmp_path / "email" / "locks" / "email.json"
    lock.parent.mkdir(parents=True)
    original = b'{"messages": {"a": {"message_id": "m1", "state": "done"}}}\n'
    lock.write_bytes(original)
    backup = lock.with_name("email.json.backup2")
    previous_backup = b'{"messages": {}}\n'
    if existing_backup:
        backup.write_bytes(previous_backup)

    # Exercise the actual __main__ call with its cwd-relative default lock path.
    env = dict(os.environ, PYTHONPATH=str(Path(gptmail.__file__).parent.parent))
    result = subprocess.run(
        [sys.executable, "-m", "gptmail.migrate_lock_format"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    if existing_backup:
        assert result.returncode != 0
        assert "FileExistsError" in result.stderr
        assert backup.read_bytes() == previous_backup
        assert lock.read_bytes() == original
    else:
        assert result.returncode == 0, result.stderr
        assert backup.read_bytes() == original
        entries = json.loads(lock.read_bytes())["messages"].values()
        assert any(e.get("platform_message_id") == "m1" for e in entries)

        migrated = lock.read_bytes()
        rerun = subprocess.run(
            [sys.executable, "-m", "gptmail.migrate_lock_format"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert rerun.returncode == 0, rerun.stderr
        assert "No old entries to migrate" in rerun.stdout
        assert backup.read_bytes() == original
        assert lock.read_bytes() == migrated
