"""Receipts and the scope gate see tool-format (function-calling) calls.

A tool-format call carries its arguments in ``kwargs`` with ``args`` and
``content`` both None, so a target read from ``content`` alone was empty and
the scope gate never matched ``gh pr merge`` from such a call.
"""

from __future__ import annotations

import json
import logging

import pytest
from gptme.hooks.types import ToolExecutePreData
from gptme.tools.base import ToolUse
from gptme_action_receipts.hooks.receipt_hook import _receipt_pre

_MERGE = "gh pr merge 1175 --squash --repo gptme/gptme-contrib"


def _setup(tmp_path, monkeypatch):
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        json.dumps({"violation_action": "warn", "scopes": {"merge_repos": ["a/b"]}})
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(tmp_path / "r.jsonl"))


def _run(tool_use, tmp_path):
    list(_receipt_pre(ToolExecutePreData(tool_use=tool_use, workspace=tmp_path)))
    lines = (tmp_path / "r.jsonl").read_text().splitlines()
    return json.loads(lines[-1])


def test_tool_format_shell_target_recorded(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    receipt = _run(ToolUse("shell", None, None, {"command": _MERGE}), tmp_path)
    assert receipt["target"] == _MERGE


def test_tool_format_save_target_is_path(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    tu = ToolUse("save", None, None, {"path": "/etc/hosts", "content": "body"})
    assert _run(tu, tmp_path)["target"] == "/etc/hosts"


def test_patch_many_records_its_files(tmp_path, monkeypatch):
    pytest.importorskip("gptme.tools.patch_many")
    _setup(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    hunk = "<<<<<<< ORIGINAL\nsecret\n=======\nb\n>>>>>>> UPDATED"
    expected = f"{tmp_path / 'a.py'}, {tmp_path / 'b.py'}"
    patches = [{"path": name, "patch": hunk} for name in ("a.py", "b.py")]
    tool_call = ToolUse("patch_many", None, None, {"patches": json.dumps(patches)})
    markdown = ToolUse("patch_many", ["a.py", "b.py"], f"{hunk}\n{hunk}")
    for tool_use in (tool_call, markdown):
        assert _run(tool_use, tmp_path)["target"] == expected


def test_scope_gate_sees_tool_format_merge(tmp_path, monkeypatch, caplog):
    _setup(tmp_path, monkeypatch)
    with caplog.at_level(logging.WARNING):
        _run(ToolUse("shell", None, None, {"command": _MERGE}), tmp_path)
    assert "SCOPE VIOLATION" in caplog.text


def test_scope_gate_checks_past_receipt_truncation(tmp_path, monkeypatch, caplog):
    _setup(tmp_path, monkeypatch)
    padded = "true " + "#" * 600 + "\n" + _MERGE
    with caplog.at_level(logging.WARNING):
        receipt = _run(ToolUse("shell", [], padded), tmp_path)
    assert "SCOPE VIOLATION" in caplog.text
    assert len(receipt["target"]) == 512
