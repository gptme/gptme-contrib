"""Tests for the action-receipts pre-tool hook."""

from __future__ import annotations

import json
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from gptme.hooks import HookType, clear_hooks, get_hooks
from gptme.llm.models import set_default_model
from gptme.logmanager import LogManager
from gptme.plugins.plugin import GptmePlugin
from gptme_action_receipts import plugin
from gptme_action_receipts.hooks import register
from gptme_action_receipts.hooks.receipt_hook import (
    _make_receipt,
    _receipt_pre,
)


@dataclass
class _MockToolUse:
    tool: str
    content: str
    args: list[str] = field(default_factory=list)
    kwargs: dict = field(default_factory=dict)


@dataclass
class _MockPreData:
    tool_use: _MockToolUse | None = None
    workspace: Path | None = None
    log: object = None


class TestMakeReceipt:
    def test_fields_present(self):
        r = _make_receipt("shell", "ls -la", Path("/workspace"), "ses-001")
        assert r["action_type"] == "shell"
        assert r["target"] == "ls -la"
        assert r["workspace"] == "/workspace"
        assert r["session_id"] == "ses-001"
        assert r["timestamp"]
        assert r["receipt_hash"].startswith("sha256:")

    def test_hash_is_deterministic(self):
        timestamp = "2026-07-04T18:00:00+00:00"
        r1 = _make_receipt("shell", "ls", None, "s1", timestamp=timestamp)
        r2 = _make_receipt("shell", "ls", None, "s1", timestamp=timestamp)
        # Hashes must be identical for the same inputs.
        assert r1["receipt_hash"] == r2["receipt_hash"]

    def test_hash_changes_on_different_target(self):
        r1 = _make_receipt("shell", "ls", None, "s1")
        r2 = _make_receipt("shell", "rm -rf /", None, "s1")
        assert r1["receipt_hash"] != r2["receipt_hash"]

    def test_long_target_truncated_by_caller(self):
        long_cmd = "x" * 600
        r = _make_receipt("shell", long_cmd[:512], None, "s1")
        assert len(r["target"]) == 512

    def test_no_workspace(self):
        r = _make_receipt("save", "file.py", None, "s1")
        assert r["workspace"] is None

    def test_prefers_gptme_model_env(self, monkeypatch):
        monkeypatch.setenv("GPTME_MODEL", "gptme-model")
        monkeypatch.setenv("CC_MODEL", "claude-code-model")

        r = _make_receipt("shell", "ls", None, "s1")

        assert r["model"] == "gptme-model"

    def test_terminal_session_is_named(self, tmp_path, monkeypatch):
        # As in the terminal: no session ID from a server, nothing in the env.
        # CC_MODEL names the Claude Code session that started gptme, if any.
        for name in ("GPTME_SESSION_ID", "GPTME_MODEL"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("CC_MODEL", "claude-code-model")

        def in_conversation() -> dict:
            LogManager(logdir=tmp_path / "2027-01-01-my-chat", lock=False)
            set_default_model("openai/gpt-4o")
            return _make_receipt("shell", "ls", None, None)

        # A copied context keeps the log and the model out of other tests.
        r = copy_context().run(in_conversation)
        assert r["session_id"] == "2027-01-01-my-chat"
        assert r["model"] == "openai/gpt-4o"

    def test_a_failed_lookup_still_gives_a_receipt(self, monkeypatch):
        for name in ("GPTME_SESSION_ID", "GPTME_MODEL", "CC_MODEL"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.delattr(LogManager, "get_current_log")
        monkeypatch.delattr("gptme.llm.models.get_default_model")
        r = _make_receipt("shell", "ls", None, None)
        assert (r["session_id"], r["model"]) == ("unknown", "unknown")


def test_plugin_manifest_defers_hook_registration():
    clear_hooks()

    assert isinstance(plugin, GptmePlugin)
    assert plugin.name == "action_receipts"
    assert plugin.register_hooks is register
    assert get_hooks(HookType.TOOL_EXECUTE_PRE) == []

    plugin.register_hooks()

    hooks = get_hooks(HookType.TOOL_EXECUTE_PRE)
    assert len(hooks) == 1
    assert hooks[0].name == "action_receipts.pre"


class TestReceiptPreHook:
    def test_writes_receipt_to_ledger(self, tmp_path, monkeypatch):
        ledger = tmp_path / "receipts.jsonl"
        monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(ledger))

        data = _MockPreData(
            tool_use=_MockToolUse(tool="shell", content="echo hello"),
            workspace=tmp_path,
        )
        list(_receipt_pre(data))  # exhaust generator

        assert ledger.exists()
        lines = ledger.read_text().strip().splitlines()
        assert len(lines) == 1
        receipt = json.loads(lines[0])
        assert receipt["action_type"] == "shell"
        assert receipt["target"] == "echo hello"

    def test_no_crash_on_unwritable_ledger(self, tmp_path, monkeypatch):
        unwritable = tmp_path / "no_perms" / "receipts.jsonl"
        # Parent dir doesn't exist and we make it unwritable.
        (tmp_path / "no_perms").mkdir()
        (tmp_path / "no_perms").chmod(0o444)
        monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(unwritable))

        data = _MockPreData(
            tool_use=_MockToolUse(tool="shell", content="ls"),
        )
        # Must not raise — the hook falls back to a warning.
        list(_receipt_pre(data))

    def test_noop_when_tool_use_is_none(self, tmp_path, monkeypatch):
        ledger = tmp_path / "receipts.jsonl"
        monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(ledger))

        data = _MockPreData(tool_use=None)
        list(_receipt_pre(data))

        assert not ledger.exists()

    def test_multiple_tool_calls_append(self, tmp_path, monkeypatch):
        ledger = tmp_path / "receipts.jsonl"
        monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(ledger))

        for cmd in ("ls", "pwd", "echo hi"):
            data = _MockPreData(
                tool_use=_MockToolUse(tool="shell", content=cmd),
            )
            list(_receipt_pre(data))

        lines = ledger.read_text().strip().splitlines()
        assert len(lines) == 3
        targets = [json.loads(line)["target"] for line in lines]
        assert targets == ["ls", "pwd", "echo hi"]

    def test_content_truncated_to_512_chars(self, tmp_path, monkeypatch):
        ledger = tmp_path / "receipts.jsonl"
        monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(ledger))

        long_cmd = "a" * 1000
        data = _MockPreData(
            tool_use=_MockToolUse(tool="shell", content=long_cmd),
        )
        list(_receipt_pre(data))

        receipt = json.loads(ledger.read_text().strip())
        assert len(receipt["target"]) == 512

    def test_file_write_target_uses_path_not_content(self, tmp_path, monkeypatch):
        ledger = tmp_path / "receipts.jsonl"
        monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(ledger))

        data = _MockPreData(
            tool_use=_MockToolUse(
                tool="save",
                args=[".env"],
                content="API_KEY=secret-token\n",
            ),
        )
        list(_receipt_pre(data))

        receipt = json.loads(ledger.read_text().strip())
        assert receipt["target"] == ".env"
        assert "secret-token" not in receipt["target"]


class TestDefaultLedgerPath:
    def test_empty_xdg_data_home_falls_back_to_home(self, monkeypatch):
        """Empty XDG_DATA_HOME must not produce a CWD-relative ledger path."""
        monkeypatch.setenv("XDG_DATA_HOME", "")
        # Re-import to pick up the env var change — or verify the fallback directly.
        import importlib

        import gptme_action_receipts.hooks.receipt_hook as mod

        importlib.reload(mod)
        assert (
            mod._DEFAULT_LEDGER.is_absolute()
        ), f"Expected absolute path, got: {mod._DEFAULT_LEDGER}"
        assert str(mod._DEFAULT_LEDGER).endswith("gptme/receipts.jsonl")

    def test_set_xdg_data_home_is_used(self, tmp_path, monkeypatch):
        """A valid XDG_DATA_HOME value is honoured."""
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        import importlib

        import gptme_action_receipts.hooks.receipt_hook as mod

        importlib.reload(mod)
        assert str(mod._DEFAULT_LEDGER) == str(tmp_path / "gptme" / "receipts.jsonl")


@dataclass
class _MockDenyingPreData(_MockPreData):
    """Pre-data with the gptme 0.37+ deny seam, independent of installed gptme."""

    denials: list[str] = field(default_factory=list)

    def deny(self, reason: str) -> None:
        self.denials.append(reason)

    @property
    def denied(self) -> bool:
        return bool(self.denials)


def _core_has_deny() -> bool:
    from gptme.hooks.types import ToolExecutePreData

    return hasattr(ToolExecutePreData, "deny")


class TestDeniedCalls:
    """Block mode denies the call, and receipts record whether it was denied."""

    # A repo that does not exist: if deny() or the get_tool patch ever stops
    # holding, test_blocked_call_does_not_execute must not merge a real PR.
    _MERGE = "gh pr merge 1 --squash --repo example-invalid/not-a-repo"

    def _scope(self, tmp_path, monkeypatch, action: str) -> None:
        manifest = tmp_path / "scope.yaml"
        manifest.write_text(
            json.dumps({"violation_action": action, "scopes": {"merge_repos": ["a/b"]}})
        )
        monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
        monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(tmp_path / "r.jsonl"))

    def _receipts(self, tmp_path) -> list[dict]:
        lines = (tmp_path / "r.jsonl").read_text().splitlines()
        return [json.loads(line) for line in lines]

    def test_block_mode_denies_out_of_scope_call(self, tmp_path, monkeypatch):
        self._scope(tmp_path, monkeypatch, "block")
        data = _MockDenyingPreData(tool_use=_MockToolUse("shell", self._MERGE))
        list(_receipt_pre(data))

        assert data.denied
        assert data.denials[0].startswith("[scope-gate] ")
        assert self._receipts(tmp_path)[0]["denied"] is True

    def test_warn_mode_does_not_deny(self, tmp_path, monkeypatch):
        self._scope(tmp_path, monkeypatch, "warn")
        data = _MockDenyingPreData(tool_use=_MockToolUse("shell", self._MERGE))
        list(_receipt_pre(data))

        assert not data.denied
        assert self._receipts(tmp_path)[0]["denied"] is False

    def test_receipt_marks_call_denied_by_earlier_hook(self, tmp_path, monkeypatch):
        self._scope(tmp_path, monkeypatch, "warn")
        data = _MockDenyingPreData(tool_use=_MockToolUse("shell", "ls"))
        data.deny("guardrail")
        list(_receipt_pre(data))

        assert self._receipts(tmp_path)[0]["denied"] is True

    def test_block_mode_without_deny_seam_does_not_crash(
        self, tmp_path, monkeypatch, caplog
    ):
        # gptme < 0.37 has no deny(): the violation is logged, not raised.
        self._scope(tmp_path, monkeypatch, "block")
        data = _MockPreData(tool_use=_MockToolUse("shell", self._MERGE))
        list(_receipt_pre(data))

        assert self._receipts(tmp_path)[0]["denied"] is False
        assert "call not blocked" in caplog.text

    @pytest.mark.skipif(not _core_has_deny(), reason="needs gptme 0.37+ deny()")
    def test_blocked_call_does_not_execute(self, tmp_path, monkeypatch):
        from gptme.hooks import HookRegistry, get_registry, set_registry
        from gptme.message import Message
        from gptme.tools.base import ToolSpec, ToolUse

        ran: list[str] = []

        def _execute(code, args, kwargs):
            ran.append(code)
            yield Message("system", "ran")

        spec = ToolSpec(name="shell", desc="", execute=_execute, block_types=["shell"])
        monkeypatch.setattr("gptme.tools.get_tool", {"shell": spec}.get)
        self._scope(tmp_path, monkeypatch, "block")
        old = get_registry()
        set_registry(HookRegistry())
        register()
        try:
            msgs = list(ToolUse("shell", [], self._MERGE).execute(workspace=tmp_path))
        finally:
            set_registry(old)

        assert ran == []
        assert any((m.metadata or {}).get("tool_status") == "denied" for m in msgs)
