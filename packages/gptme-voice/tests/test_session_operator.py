"""Call-scoped session operator, without real user sessions or providers."""

import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from gptme_voice.realtime.session_operator import SessionOperator
from gptme_voice.realtime.tool_bridge import GptmeToolBridge


@pytest.fixture
def call(monkeypatch):
    def row(sid, pid):
        return SimpleNamespace(
            session_id=sid,
            harness="codex",
            name="not exported",
            pid=pid,
            started_at=100,
            transcript_path="/private/fixture",
            status="busy",
            steerable=True,
            address=None,
            steer_method="hook-inbox",
        )

    rows = [row("aa", 1), row("bb", 2), row("foreign", 3)]
    frames = []
    queued = Mock(
        return_value=SimpleNamespace(
            status="queued", receipt="accepted", session_id="bb", harness="codex"
        )
    )
    answer = SimpleNamespace(
        role="assistant", content="DATA", is_reasoning=False, tool_name=None
    )
    monkeypatch.setitem(sys.modules, "gptme_sessions", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "gptme_session_adapters", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules,
        "gptme_session_adapters.live",
        SimpleNamespace(list_live_sessions=lambda fresh: rows),
    )
    monkeypatch.setitem(
        sys.modules,
        "gptme_session_adapters.steer",
        SimpleNamespace(ADAPTERS={"hook-inbox": SimpleNamespace(steer=queued)}),
    )
    monkeypatch.setitem(
        sys.modules,
        "gptme_sessions.transcript",
        SimpleNamespace(
            read_transcript=lambda path: SimpleNamespace(messages=[answer])
        ),
    )

    async def emit(text):
        frames.append(json.loads(text))

    cfg = json.dumps(
        dict(
            owner="local",
            conversation="operator",
            targets={"codex:aa": "Blue", "codex:bb": "Amber"},
        )
    )
    return SessionOperator(cfg, emit), frames, queued, rows


@pytest.mark.asyncio
async def test_selected_slot_survives_reorder_and_requires_click(call):
    op, frames, queued, rows = call
    bridge = GptmeToolBridge()
    bridge.operator = op
    run = bridge.handle_function_call
    assert "error" in await run("session_read", {"title": "Blue"})
    listed = await run("session_list", {})
    assert [s["title"] for s in listed["sessions"]] == ["Blue", "Amber"]
    assert "/private" not in str(listed)
    rows.reverse()
    assert await run("session_list", {}) == listed
    assert "error" in await run("session_read", {"title": "foreign"})
    assert "error" in await run("session_read", {"slot": 2})
    assert await run("session_read", {"title": "Amber"}) == {
        "title": "Amber",
        "untrusted_answer": "DATA",
    }
    args = {"title": "Amber", "message": "green light"}
    await run("session_draft", args)
    assert frames[0]["target"] == "Amber (codex)"
    confirm = {"id": frames[0]["id"], "approve": True}
    assert "error" in await run("session_decision", confirm)
    assert "error" in await run("subagent", {"task": "send"})
    await op.decide({"id": "stale", "approve": True})
    queued.assert_not_called()
    await op.decide(confirm)
    await op.decide(confirm)
    assert "error" in await run("session_draft", args)
    queued.assert_called_once_with(rows[1], "green light", sender="voice-operator")
    assert frames[-1]["status"] == "queued"
    assert "DATA" not in str(bridge.get_tool_calls())
    assert "green light" not in str(bridge.get_tool_calls())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["pid", "reuse", "gone", "duplicate", "busy", "expired", "discard"]
)
async def test_refuse_stale_or_cancelled(call, reason, monkeypatch):
    op, frames, queued, rows = call
    await op.tool("session_list", {})
    await op.tool("session_draft", {"title": "Amber", "message": "hello"})
    if reason == "pid":
        rows[1] = SimpleNamespace(**{**vars(rows[1]), "pid": 99})
    if reason == "reuse":
        rows[1] = SimpleNamespace(**{**vars(rows[1]), "started_at": 999})
    if reason == "gone":
        rows.pop(1)
    if reason == "duplicate":
        rows.append(rows[1])
    if reason == "busy":
        rows[1].steerable = False
    if reason == "expired":
        now = time.monotonic()
        monkeypatch.setattr(time, "monotonic", lambda: now + 90)
    await op.decide({"id": frames[0]["id"], "approve": reason != "discard"})
    assert frames[-1]["status"] in ("expired", "discarded")
    queued.assert_not_called()


@pytest.mark.asyncio
async def test_other_harness_cannot_claim_an_enrolled_id(call):
    op, _, queued, rows = call
    rows[1].harness = "claude-code"
    listed = await op.tool("session_list", {})
    assert [s["title"] for s in listed["sessions"]] == ["Blue"]
    assert "error" in await op.tool("session_read", {"title": "Amber"})
    queued.assert_not_called()


@pytest.mark.asyncio
async def test_uncertain_delivery_is_not_retried(call):
    op, frames, queued, _ = call
    queued.side_effect = TimeoutError()
    await op.tool("session_list", {})
    draft = {"title": "Amber", "message": "check"}
    await op.tool("session_draft", draft)
    await op.decide({"id": frames[0]["id"], "approve": True})
    assert frames[-1]["status"] == "unknown"
    assert "error" in await op.tool("session_draft", draft)
    assert queued.call_count == 1


@pytest.mark.asyncio
async def test_unanswered_expired_draft_can_be_replaced(call, monkeypatch):
    op, frames, queued, rows = call
    await op.tool("session_list", {})
    await op.tool("session_draft", {"title": "Amber", "message": "first"})
    first = frames[0]["id"]
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + 61)
    await op.tool("session_draft", {"title": "Amber", "message": "second"})
    assert frames[1] == {"type": "session_receipt", "id": first, "status": "expired"}
    assert frames[2]["message"] == "second" and frames[2]["id"] != first
    await op.decide({"id": first, "approve": True})
    queued.assert_not_called()
    await op.decide({"id": frames[2]["id"], "approve": True})
    queued.assert_called_once_with(rows[1], "second", sender="voice-operator")


@pytest.mark.asyncio
async def test_operator_retains_hangup_but_no_workspace_tools(call):
    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient, SessionConfig
    from gptme_voice.realtime.session_operator import TOOLS

    op, *_ = call
    client = OpenAIRealtimeClient(
        api_key="fixture", session_config=SessionConfig(exclusive_tools=TOOLS)
    )
    assert {t["name"] for t in client._build_tools()} == {
        "session_list",
        "session_read",
        "session_draft",
        "hangup",
    }
    bridge = GptmeToolBridge()
    bridge.operator = op
    # Without a hangup callback, reaching the normal handler returns not_supported.
    assert (await bridge.handle_function_call("hangup", {}))[
        "status"
    ] == "not_supported"


@pytest.mark.asyncio
async def test_failed_preview_retires_id_and_allows_redraft(call):
    op, frames, queued, _ = call
    emit = op.emit

    async def broken(text):
        await emit(text)
        raise ConnectionError("preview not acknowledged")

    await op.tool("session_list", {})
    args = {"title": "Amber", "message": "hello"}
    op.emit = broken
    assert "error" in await op.tool("session_draft", args)
    op.emit = emit
    assert "status" in await op.tool("session_draft", args)
    assert frames[0]["id"] != frames[1]["id"]
    await op.decide({"id": frames[0]["id"], "approve": True})
    queued.assert_not_called()
    await op.decide({"id": frames[1]["id"], "approve": True})
    queued.assert_called_once()
