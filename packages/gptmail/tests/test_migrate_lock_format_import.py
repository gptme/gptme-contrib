"""Importing the one-off migration script must not read or rewrite lock files."""

import importlib
import json
import sys


def test_import_has_no_side_effects(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no email/locks/email.json here
    sys.modules.pop("gptmail.migrate_lock_format", None)
    mod = importlib.import_module("gptmail.migrate_lock_format")
    assert callable(mod.main)


def test_main_migrates_old_entries(tmp_path, capsys):
    from gptmail.migrate_lock_format import main

    lock = tmp_path / "email.json"
    lock.write_text(json.dumps({"messages": {"a": {"message_id": "m1", "state": "done"}}}))
    main(lock)
    data = json.loads(lock.read_text())
    assert any(e.get("platform_message_id") == "m1" for e in data["messages"].values())
    assert (tmp_path / "email.json.backup2").exists()
