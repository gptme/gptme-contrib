"""Regression tests for null JSON fields in linear-webhook-server.py."""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

SCRIPT_DIR = Path(__file__).parent.parent / "scripts" / "linear"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

LINEAR_WEBHOOK_PATH = SCRIPT_DIR / "linear-webhook-server.py"


def load_webhook_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Import linear-webhook-server.py with isolated temp environment."""
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_NAME", "test-agent")
    monkeypatch.setenv("AGENT_WORKSPACE", str(workspace))
    monkeypatch.setenv("DEFAULT_BRANCH", "master")
    # The server creates and writes to these; the caller's own values must not leak in.
    monkeypatch.setenv("NOTIFICATIONS_DIR", str(tmp_path / "notifications"))
    monkeypatch.setenv("WORKTREE_BASE", str(tmp_path / "worktrees"))
    monkeypatch.setenv("LINEAR_WEBHOOK_SECRET", "test-secret")
    monkeypatch.setenv("LINEAR_ACCESS_TOKEN", "test-token")

    spec = importlib.util.spec_from_file_location(
        "linear_webhook_server_null_test", LINEAR_WEBHOOK_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sign_payload(body: bytes, secret: str = "test-secret") -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_webhook_handles_null_agent_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_webhook_module(tmp_path, monkeypatch)
    client = mod.app.test_client()
    body = json.dumps(
        {"type": "Issue", "action": "update", "agentSession": None}
    ).encode()
    resp = client.post(
        "/webhook",
        data=body,
        content_type="application/json",
        headers={"Linear-Signature": sign_payload(body)},
    )
    assert resp.status_code == 200


def test_webhook_handles_null_issue_in_agent_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_webhook_module(tmp_path, monkeypatch)
    monkeypatch.setattr(
        mod.threading,
        "Thread",
        lambda *a, **kw: type("T", (), {"start": lambda self: None})(),
    )
    client = mod.app.test_client()
    body = json.dumps(
        {
            "type": "AgentSessionEvent",
            "action": "created",
            "agentSession": {"id": "sess-1", "issue": None},
        }
    ).encode()
    resp = client.post(
        "/webhook",
        data=body,
        content_type="application/json",
        headers={"Linear-Signature": sign_payload(body)},
    )
    assert resp.status_code == 200


def test_store_notification_handles_null_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_webhook_module(tmp_path, monkeypatch)
    path1 = mod.store_notification({"type": "Issue", "agentSession": None})
    path2 = mod.store_notification(
        {"type": "AgentSessionEvent", "agentSession": {"id": "sess-2", "issue": None}}
    )
    assert path1.exists()
    assert path2.exists()


@pytest.mark.parametrize(
    ("graphql_payload", "expected"),
    [
        ({"data": None, "errors": [{"message": "boom"}]}, False),
        ({"data": {"agentActivityCreate": None}}, False),
        (
            {"data": {"agentActivityCreate": {"success": True, "agentActivity": None}}},
            True,
        ),
    ],
)
def test_emit_activity_handles_null_graphql_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    graphql_payload: dict[str, Any],
    expected: bool,
) -> None:
    mod = load_webhook_module(tmp_path, monkeypatch)

    class DummyResp:
        def json(self) -> dict[str, Any]:
            return graphql_payload

    monkeypatch.setattr(mod.httpx, "post", lambda *a, **kw: DummyResp())
    assert mod.emit_activity("sess-1", "hello") is expected


def test_process_agent_session_event_handles_null_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_webhook_module(tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "ensure_valid_token", lambda: False)

    notif_file = tmp_path / "notif.json"
    notif_file.write_text(json.dumps({"processed": False}), encoding="utf-8")

    # Null agentSession returns early without raising
    mod.process_agent_session_event({"agentSession": None}, notif_file)

    # Null issue inside agentSession does not raise AttributeError
    mod.process_agent_session_event(
        {"action": "created", "agentSession": {"id": "sess-3", "issue": None}},
        notif_file,
    )


def test_build_gptme_prompt_handles_null_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_webhook_module(tmp_path, monkeypatch)
    prompt = mod.build_gptme_prompt(
        {"session_id": "sess-4", "action": "created", "issue": None}
    )
    assert "unknown" in prompt


def test_sessions_without_an_issue_do_not_clean_up_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two issue-less sessions must not share one active_issues entry."""
    mod = load_webhook_module(tmp_path, monkeypatch)
    first_running = threading.Event()
    let_first_finish = threading.Event()
    running: set[str] = set()
    cleaned_while_running: list[str] = []

    def create_worktree(session_id: str) -> Path:
        path = tmp_path / session_id
        path.mkdir()
        return path

    def spawn_gptme(worktree_path: Path, prompt: str, session_id: str) -> int:
        running.add(session_id)
        if session_id == "first":
            first_running.set()
            let_first_finish.wait(10)
        running.discard(session_id)
        return 0

    def cleanup_worktree(session_id: str, worktree_path: Path) -> None:
        if session_id in running:
            cleaned_while_running.append(session_id)

    monkeypatch.setattr(mod, "ensure_valid_token", lambda: True)
    monkeypatch.setattr(mod, "emit_activity", lambda *a, **kw: True)
    monkeypatch.setattr(mod, "create_worktree", create_worktree)
    monkeypatch.setattr(mod, "spawn_gptme", spawn_gptme)
    monkeypatch.setattr(mod, "cleanup_worktree", cleanup_worktree)

    notif_file = tmp_path / "notif.json"
    notif_file.write_text("{}", encoding="utf-8")

    def event(session_id: str) -> dict[str, Any]:
        return {
            "action": "created",
            "agentSession": {"id": session_id, "issue": None},
        }

    first = threading.Thread(
        target=mod.process_agent_session_event, args=(event("first"), notif_file)
    )
    first.start()
    try:
        assert first_running.wait(10)
        mod.process_agent_session_event(event("second"), notif_file)
    finally:
        let_first_finish.set()
        first.join(10)

    assert cleaned_while_running == []
    assert mod.active_issues == {}
