"""Call-scoped lookup_runner: FIFO, receipts, hangup, three-arm comparison."""

from __future__ import annotations

import asyncio
import json
import stat
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from gptme_voice.realtime.call_scoped_lookup import (
    MAX_WAITING,
    CallScopedLookup,
    CompanionIdentity,
    HangupPolicy,
    RequestState,
    maybe_wrap_lookup_runner,
    receipt_dir_for,
)
from gptme_voice.realtime.conversation_link import ConversationLookup
from gptme_voice.realtime.tool_bridge import ToolResult

TOKEN_FILE = "secret.txt"
TOKEN = "maple-42"
Q1 = f"Read {TOKEN_FILE} and remember the token."
Q2 = "What token did you just read?"


@dataclass
class _Clock:
    t: float = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def _identity(**overrides: str) -> CompanionIdentity:
    data = {
        "workspace": "/ws",
        "call_group_id": "group-1",
        "conversation_id": "conv-1",
    }
    data.update(overrides)
    return CompanionIdentity(**data)


class _FakeLookup:
    """Synthetic executor used by the three arms.

    Arm ``fresh_subprocess``: new process id, transcript tail only.
    Arm ``conversation_lookup``: new session each query, shared conversation.
    Arm ``call_scoped``: retained session plus conversation history.
    """

    def __init__(
        self,
        arm: str,
        files: dict[str, str],
        *,
        delay_s: float = 0.0,
        clock: _Clock | None = None,
        session_ids: list[str] | None = None,
    ) -> None:
        self.arm = arm
        self.files = files
        self.delay_s = delay_s
        self.clock = clock or _Clock()
        self.conversation: list[tuple[str, str]] = []
        self.transcript_tail: list[tuple[str, str]] = []
        self.session_ids: list[str] = []
        self.session_id: str | None = None
        self.session_replaced = False
        self.started: list[float] = []
        self.calls = 0
        self._issued = list(session_ids or [])
        self._n = 0
        self.inflight = 0
        self.max_inflight = 0
        self.current_query: str | None = None

    def _next_session(self) -> str:
        if self._n < len(self._issued):
            sid = self._issued[self._n]
        else:
            sid = f"{self.arm}-{self._n}"
        self._n += 1
        return sid

    async def __call__(
        self,
        task: str,
        mode: str = "fast",
        on_started=None,
        on_progress=None,
        on_completed=None,
    ) -> ToolResult:
        self.calls += 1
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        self.current_query = task
        try:
            if self.arm == "fresh_subprocess":
                self.session_id = self._next_session()
                self.session_replaced = False
                context = list(self.transcript_tail)
            elif self.arm == "conversation_lookup":
                previous = self.session_id
                self.session_id = self._next_session()
                self.session_replaced = bool(previous and previous != self.session_id)
                context = list(self.conversation)
            else:
                if self.session_id is None:
                    self.session_id = self._next_session()
                    self.session_replaced = False
                elif self._n < len(self._issued):
                    replacement = self._next_session()
                    self.session_replaced = replacement != self.session_id
                    if self.session_replaced:
                        self.session_id = replacement
                else:
                    self.session_replaced = False
                context = list(self.conversation)
            self.session_ids.append(self.session_id or "")
            started = self.clock()
            self.started.append(started)
            if on_started is not None:
                on_started(started)
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            answer = self._answer(task, context)
            if on_progress is not None:
                on_progress(answer, self.clock())
            self.conversation.append(("user", task))
            self.conversation.append(("assistant", answer))
            if on_completed is not None:
                on_completed(0, self.clock())
            return ToolResult(success=True, output=answer)
        finally:
            self.inflight -= 1
            self.current_query = None

    def _answer(self, task: str, context: list[tuple[str, str]]) -> str:
        blob = "\n".join(f"{role}: {text}" for role, text in context)
        if TOKEN_FILE in task:
            return f"token={self.files[TOKEN_FILE]}"
        if "token" in task.lower():
            if TOKEN in blob or f"token={TOKEN}" in blob:
                return f"token={TOKEN}"
            return "I do not know the token."
        return f"echo:{task}"


def _adapter(
    tmp_path: Path,
    inner,
    *,
    clock: _Clock | None = None,
    policy: HangupPolicy = HangupPolicy.COMPLETE_ACTIVE,
    identity: CompanionIdentity | None = None,
    hangup_grace_s: float = 1.0,
) -> CallScopedLookup:
    return CallScopedLookup(
        identity=identity or _identity(),
        inner=inner,
        receipt_dir=tmp_path / "receipts",
        hangup_policy=policy,
        clock=clock or _Clock(),
        hangup_grace_s=hangup_grace_s,
        transcript_boundary=lambda: 2,
    )


def test_continuity_three_arms(tmp_path: Path) -> None:
    files = {TOKEN_FILE: TOKEN}
    reports = {}
    for arm in ("fresh_subprocess", "conversation_lookup", "call_scoped"):
        inner = _FakeLookup(arm, files)
        if arm == "call_scoped":
            runner = _adapter(tmp_path / arm, inner)
        else:
            runner = inner

        async def run(r=runner):
            q1 = await r(Q1)
            q2 = await r(Q2)
            return q1, q2

        q1, q2 = asyncio.run(run())
        reports[arm] = {
            "q1": q1.output,
            "q2": q2.output,
            "q2_correct": TOKEN in (q2.output or ""),
            "session_ids": list(inner.session_ids),
        }

    assert reports["fresh_subprocess"]["q1"].endswith(TOKEN)
    assert reports["fresh_subprocess"]["q2_correct"] is False
    assert reports["conversation_lookup"]["q2_correct"] is True
    assert reports["call_scoped"]["q2_correct"] is True
    assert (
        reports["conversation_lookup"]["session_ids"][0]
        != reports["conversation_lookup"]["session_ids"][1]
    )
    assert (
        reports["call_scoped"]["session_ids"][0]
        == reports["call_scoped"]["session_ids"][1]
    )


def test_queue_latency_three_arms(tmp_path: Path) -> None:
    """Long work then two shorts: only the call-scoped arm owns a FIFO."""

    async def run_arm(arm: str) -> dict:
        inner = _FakeLookup(arm, {TOKEN_FILE: TOKEN}, delay_s=0.05)
        runner: CallScopedLookup | _FakeLookup
        if arm == "call_scoped":
            runner = CallScopedLookup(
                identity=_identity(),
                inner=inner,
                receipt_dir=tmp_path / arm / "receipts",
                hangup_policy=HangupPolicy.COMPLETE_ACTIVE,
                clock=time.monotonic,
                hangup_grace_s=2.0,
            )
        else:
            runner = inner
        long = asyncio.create_task(runner("long-work"))
        await asyncio.sleep(0.01)
        t0 = asyncio.get_event_loop().time()
        short1 = asyncio.create_task(runner("short-1"))
        short2 = asyncio.create_task(runner("short-2"))
        results = await asyncio.gather(long, short1, short2)
        elapsed = [asyncio.get_event_loop().time() - t0]
        return {
            "max_inflight": inner.max_inflight,
            "outputs": [r.output for r in results],
            "elapsed": elapsed[0],
            "inspect": runner.inspect() if isinstance(runner, CallScopedLookup) else [],
        }

    reports = {
        arm: asyncio.run(run_arm(arm))
        for arm in ("fresh_subprocess", "conversation_lookup", "call_scoped")
    }
    assert reports["fresh_subprocess"]["max_inflight"] > 1
    assert reports["conversation_lookup"]["max_inflight"] > 1
    assert reports["call_scoped"]["max_inflight"] == 1
    queued = [
        row
        for row in reports["call_scoped"]["inspect"]
        if row.query.startswith("short-")
    ]
    assert {row.queue_position for row in queued} <= {0, 1, 2}
    assert any((row.queue_wait_s or 0) > 0 for row in queued)


def test_busy_when_fifo_full(tmp_path: Path) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        if on_started:
            on_started(0.0)
        started.set()
        await release.wait()
        return ToolResult(success=True, output=task)

    adapter = _adapter(tmp_path, inner)

    async def run():
        first = asyncio.create_task(adapter("active"))
        await started.wait()
        waiting = [
            asyncio.create_task(adapter(f"wait-{i}")) for i in range(MAX_WAITING)
        ]
        await asyncio.sleep(0.01)
        busy = await adapter("overflow")
        release.set()
        await first
        await asyncio.gather(*waiting)
        return busy

    busy = asyncio.run(run())
    assert busy.success is False
    assert busy.error and busy.error.startswith("busy:")
    overflow = [row for row in adapter.inspect() if row.query == "overflow"]
    assert overflow and overflow[0].state is RequestState.BUSY


def test_retry_reuses_request_identity(tmp_path: Path) -> None:
    calls: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        calls.append(task)
        started.set()
        await release.wait()
        return ToolResult(success=True, output="once")

    adapter = _adapter(tmp_path, inner)

    async def run():
        first = asyncio.create_task(adapter.submit("same", request_id="req-0007"))
        await started.wait()
        second = asyncio.create_task(adapter.submit("same", request_id="req-0007"))
        release.set()
        return await asyncio.gather(first, second)

    a, b = asyncio.run(run())
    assert calls == ["same"]
    assert a.output == b.output == "once"


@pytest.mark.parametrize("mode", ["fast", "smart"])
def test_bridge_identical_calls_have_independent_cancellation(
    tmp_path: Path, mode: str
) -> None:
    """The bridge passes text, not a retry id: equal text is independent work."""
    from gptme_voice.realtime.tool_bridge import GptmeToolBridge

    async def run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[str] = []

        async def inner(task: str, **kwargs) -> ToolResult:
            calls.append(task)
            started.set()
            await release.wait()
            return ToolResult(success=True, output=f"done:{task}")

        adapter = _adapter(tmp_path, inner)
        bridge = GptmeToolBridge(workspace="/ws", lookup_runner=adapter)
        arguments = {"task": "same", "mode": mode}
        first = await bridge.handle_function_call("subagent", arguments)
        await started.wait()
        second = await bridge.handle_function_call("subagent", arguments)
        await asyncio.sleep(0)
        first_task = bridge._pending_tasks[first["task_id"]].task
        second_task = bridge._pending_tasks[second["task_id"]].task
        assert first["task_id"] != second["task_id"]
        cancelled = await bridge.handle_function_call(
            "subagent_cancel", {"task_id": first["task_id"]}
        )
        release.set()
        await asyncio.wait_for(
            asyncio.gather(first_task, second_task, return_exceptions=True), timeout=2
        )
        assert cancelled["status"] == "cancelled"
        rows = adapter.inspect()
        assert [row.state for row in rows] == [
            RequestState.CANCELLED,
            RequestState.COMPLETED,
        ]
        assert calls == ["same", "same"]
        assert rows[1].result == "done:same"
        adapter.close()

    asyncio.run(run())


def test_hangup_wrap_up_cancels_active_and_defers_queue(tmp_path: Path) -> None:
    started = asyncio.Event()

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        if on_progress:
            on_progress("partial-from-long", 0.0)
        started.set()
        await asyncio.sleep(30)
        return ToolResult(success=True, output="done")

    adapter = _adapter(tmp_path, inner, policy=HangupPolicy.WRAP_UP)

    async def run():
        active = asyncio.create_task(adapter("long"))
        await started.wait()
        queued = asyncio.create_task(adapter("queued"))
        await asyncio.sleep(0.01)
        await adapter.hangup()
        return await asyncio.gather(active, queued, return_exceptions=True)

    asyncio.run(run())
    states = {row.query: row.state for row in adapter.inspect()}
    assert states["long"] is RequestState.CANCELLED
    assert states["queued"] is RequestState.DEFERRED
    long = next(row for row in adapter.inspect() if row.query == "long")
    assert long.partial is True
    assert adapter.status_snapshot()["admission_open"] is False


def test_hangup_complete_active_finishes_running_and_defers_queue(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        started.set()
        await asyncio.sleep(0.05)
        return ToolResult(success=True, output=f"done:{task}")

    adapter = _adapter(
        tmp_path, inner, policy=HangupPolicy.COMPLETE_ACTIVE, hangup_grace_s=1.0
    )

    async def run():
        active = asyncio.create_task(adapter("long"))
        await started.wait()
        queued = asyncio.create_task(adapter("queued"))
        await asyncio.sleep(0.01)
        await adapter.hangup()
        return await asyncio.gather(active, queued)

    active_result, queued_result = asyncio.run(run())
    assert active_result.success and active_result.output == "done:long"
    assert queued_result.success is False
    states = {row.query: row.state for row in adapter.inspect()}
    assert states["long"] is RequestState.COMPLETED
    assert states["queued"] is RequestState.DEFERRED


def test_transport_drop_is_not_hangup(tmp_path: Path) -> None:
    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="ok")

    adapter = _adapter(tmp_path, inner)

    async def run():
        await adapter.hangup(transport_drop=True)
        return await adapter("after-drop")

    result = asyncio.run(run())
    assert result.success
    assert adapter.status_snapshot()["admission_open"] is True


def test_persisted_receipts_use_wall_clock(tmp_path: Path) -> None:
    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="ok")

    before = time.time()
    adapter = CallScopedLookup(
        identity=_identity(), inner=inner, receipt_dir=tmp_path / "receipts"
    )
    asyncio.run(adapter("once"))
    after = time.time()
    row = adapter.inspect()[0]
    assert before <= (row.queued_at or 0) <= after
    assert before <= (row.started_at or 0) <= after
    assert before <= (row.completed_at or 0) <= after
    assert (row.execution_s or 0) >= 0


def test_caller_cancel_reraises_after_persisting_receipt(tmp_path: Path) -> None:
    started = asyncio.Event()
    completed: list[int] = []

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        if on_started:
            on_started(0.0)
        started.set()
        await asyncio.sleep(30)
        return ToolResult(success=True, output="done")

    adapter = _adapter(tmp_path, inner)

    async def run():
        lookup = asyncio.create_task(
            adapter("long", on_completed=lambda code, _t: completed.append(code))
        )
        await started.wait()
        lookup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lookup
        return adapter.inspect()

    rows = asyncio.run(run())
    assert rows[0].state is RequestState.CANCELLED
    assert rows[0].error == "cancelled"
    assert completed == []


def test_foreign_identity_receipts_do_not_reuse_request_ids(tmp_path: Path) -> None:
    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir()
    (receipt_dir / "req-0001.json").write_text(
        json.dumps(
            {
                **_identity(call_group_id="other-group").as_dict(),
                "request_id": "req-0001",
                "query": "other-call",
                "state": "completed",
                "queued_at": 1.0,
                "started_at": 1.1,
                "completed_at": 1.2,
                "result": "keep-me",
            }
        )
    )

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="new")

    adapter = CallScopedLookup(
        identity=_identity(), inner=inner, receipt_dir=receipt_dir, clock=_Clock()
    )
    asyncio.run(adapter("mine"))
    foreign = json.loads((receipt_dir / "req-0001.json").read_text())
    assert foreign["query"] == "other-call"
    assert foreign["result"] == "keep-me"
    mine = [row for row in adapter.inspect() if row.query == "mine"]
    assert mine and mine[0].request_id == "req-0002"


def test_crashed_in_flight_receipt_is_interrupted_not_complete(tmp_path: Path) -> None:
    identity = _identity()
    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir()
    (receipt_dir / "req-0003.json").write_text(
        json.dumps(
            {
                **identity.as_dict(),
                "request_id": "req-0003",
                "query": "was-running",
                "state": "running",
                "queued_at": 1.0,
                "started_at": 1.1,
            }
        )
    )

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="new")

    adapter = CallScopedLookup(
        identity=identity, inner=inner, receipt_dir=receipt_dir, clock=_Clock()
    )
    recovered = {row.request_id: row for row in adapter.inspect()}
    assert recovered["req-0003"].state is RequestState.INTERRUPTED
    assert recovered["req-0003"].partial is True
    assert "restarted" in (recovered["req-0003"].error or "")


def test_inspect_does_not_rerun(tmp_path: Path) -> None:
    calls: list[str] = []

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        calls.append(task)
        return ToolResult(success=True, output="ok")

    adapter = _adapter(tmp_path, inner)
    asyncio.run(adapter("once"))
    rows = adapter.inspect()
    assert len(rows) == 1
    adapter.inspect()
    assert calls == ["once"]


def test_cross_identity_reattach_fails(tmp_path: Path) -> None:
    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="ok")

    adapter = _adapter(tmp_path, inner)
    assert adapter.allows(_identity()) is True
    assert adapter.allows(_identity(call_group_id="other-group")) is False
    assert adapter.allows(_identity(conversation_id="conv-other")) is False
    assert adapter.allows(_identity(workspace="/other")) is False


def test_session_replacement_is_recorded(tmp_path: Path) -> None:
    inner = _FakeLookup(
        "call_scoped",
        {TOKEN_FILE: TOKEN},
        session_ids=["s-live", "s-replaced"],
    )
    adapter = _adapter(tmp_path, inner)

    async def run():
        await adapter("first")
        return await adapter("second")

    asyncio.run(run())
    rows = {row.query: row for row in adapter.inspect()}
    assert rows["first"].session_id == "s-live"
    assert rows["second"].session_replaced is True
    assert rows["second"].session_id == "s-replaced"


def test_receipts_are_durable_across_adapter_restart(tmp_path: Path) -> None:
    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="fact")

    first = _adapter(tmp_path, inner)
    asyncio.run(first("remember"))
    second = _adapter(tmp_path, inner)
    rows = second.inspect()
    assert rows[0].query == "remember"
    assert rows[0].state is RequestState.COMPLETED
    assert rows[0].result == "fact"


def test_maybe_wrap_is_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="x")

    monkeypatch.delenv("GPTME_VOICE_LOOKUP_MODE", raising=False)
    assert (
        maybe_wrap_lookup_runner(
            inner,
            workspace="/ws",
            conversation_id="c",
            call_group_id="g",
            receipt_dir=tmp_path / "a",
        )
        is inner
    )
    monkeypatch.setenv("GPTME_VOICE_LOOKUP_MODE", "call_scoped")
    wrapped = maybe_wrap_lookup_runner(
        inner,
        workspace="/ws",
        conversation_id="c",
        call_group_id="g",
        receipt_dir=tmp_path / "b",
    )
    assert isinstance(wrapped, CallScopedLookup)


def test_conversation_lookup_retains_session_id_on_reconnect() -> None:
    issued = ["s-keep", "s-keep"]
    seen_params: list[dict[str, str]] = []
    queues: list[asyncio.Queue] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/events"):
            seen_params.append(dict(request.url.params))
            sid = issued[min(len(queues), len(issued) - 1)]

            async def body():
                queue: asyncio.Queue = asyncio.Queue()
                queues.append(queue)
                yield _sse(
                    {"type": "connected", "session_id": sid, "generating": False}
                )
                while (event := await queue.get()) is not None:
                    yield _sse(event)

            return httpx.Response(200, content=body())
        payload = json.loads(request.content)
        kind = path.rsplit("/", 1)[-1]
        queue = queues[-1]
        if kind == "conv-1":
            queue.put_nowait(
                {
                    "type": "message_added",
                    "message": {"role": "user", "content": payload["content"]},
                }
            )
        elif kind == "step":
            queue.put_nowait({"type": "generation_started"})
            queue.put_nowait(
                {
                    "type": "message_added",
                    "message": {"role": "assistant", "content": "ok"},
                }
            )
            queue.put_nowait({"type": "step_complete"})
            queue.put_nowait(None)
        return httpx.Response(200, json={})

    async def run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            lookup = ConversationLookup(
                server_url="http://server",
                api_key="key",
                conversation_id="conv-1",
                client=client,
                retain_session=True,
            )
            first = await lookup("one")
            second = await lookup("two")
            return first, second, lookup.session_id, lookup.session_replaced

    first, second, session_id, replaced = asyncio.run(run())
    assert first.success and second.success
    assert session_id == "s-keep"
    assert replaced is False
    assert seen_params[0] == {}
    assert seen_params[1] == {"session_id": "s-keep"}


def _sse(event: dict) -> bytes:
    return f"data: {json.dumps(event)}\n\n".encode()


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "record_error",
        "record_cancel",
        "bad_list",
        "bad_field",
        "bad_turn_boundary_infinity",
        "bad_queue_position_infinity",
        "unsafe_dir",
        "transport_drop",
    ],
)
@pytest.mark.parametrize(
    ("context_workspace", "context_workspace_known", "expected_workspace"),
    [
        # Unknown workspace: the handler substitutes a fresh temp dir for
        # tool_workspace; that dir must not become the receipt identity.
        (None, False, ""),
        # Known workspace: the real path is the receipt identity.
        ("/srv/known-ws", True, "/srv/known-ws"),
    ],
)
def test_browser_call_opt_in_uses_call_scoped_adapter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    context_workspace: str | None,
    context_workspace_known: bool,
    expected_workspace: str,
    fault: str | None,
) -> None:
    from gptme_voice.realtime.conversation_link import ConversationContext
    from gptme_voice.realtime.server import VoiceServer

    from .voice_fakes import _DummyBrowserWebSocket, _FakeRealtimeClient

    monkeypatch.setenv("GPTME_VOICE_LOOKUP_MODE", "call_scoped")
    monkeypatch.setenv("GPTME_VOICE_STATE_DIR", str(tmp_path / "voice-state"))
    server = VoiceServer(enable_browser_transport=True)
    server.browser_secret = "s3cret"
    server.gptme_server_url = "http://127.0.0.1:5700"
    server.gptme_server_key = "k"

    async def _fetch(*args, **kwargs):
        return ConversationContext(
            instructions=None,
            workspace=context_workspace,
            workspace_known=context_workspace_known,
        )

    bridges: list[dict] = []

    class _RecordingBridge:
        def __init__(self, *args, **kwargs) -> None:
            bridges.append(kwargs)

        async def handle_function_call(self, _name: str, _args: dict) -> None:
            return None

        def pending_task_ids(self) -> list[str]:
            return []

        def get_timings(self) -> list[dict[str, object]]:
            return []

        def get_tool_calls(self) -> list[dict[str, object]]:
            return []

    async def _build(*, caller_id: str, handoff_id: str | None, **_kw) -> str:
        return "You are Bob."

    websocket = _DummyBrowserWebSocket([{"type": "websocket.disconnect"}])
    websocket.query_params = {"conversation_id": "conv-1"}
    websocket.headers = {"x-gptme-voice-secret": "s3cret"}
    websocket.client = None
    if fault == "transport_drop":
        websocket = _DummyBrowserWebSocket(
            [{"type": "websocket.disconnect", "code": 1006}]
        )
        websocket.query_params = {"conversation_id": "conv-1", "resumable": "1"}
        websocket.headers = {"x-gptme-voice-secret": "s3cret"}
        websocket.client = None
    monkeypatch.setattr(
        "gptme_voice.realtime.server.fetch_conversation_context", _fetch
    )
    monkeypatch.setattr(server, "_build_session_instructions", _build)
    monkeypatch.setattr(
        server, "_make_client", lambda _cfg, **_kw: _FakeRealtimeClient()
    )
    monkeypatch.setattr("gptme_voice.realtime.server.GptmeToolBridge", _RecordingBridge)
    directory = receipt_dir_for(server.state_dir, "webui:conv-1")
    if fault in {
        "bad_list",
        "bad_field",
        "bad_turn_boundary_infinity",
        "bad_queue_position_infinity",
    }:
        directory.mkdir(parents=True)
        payload = {
            "bad_list": [],
            "bad_field": {"turn_boundary": {"invalid": True}},
            "bad_turn_boundary_infinity": {"turn_boundary": float("inf")},
            "bad_queue_position_infinity": {"queue_position": float("inf")},
        }[fault]
        (directory / "req-0001.json").write_text(json.dumps(payload))
    elif fault == "unsafe_dir":
        directory.parent.mkdir(parents=True)
        target = tmp_path / "foreign"
        target.mkdir()
        directory.symlink_to(target, target_is_directory=True)

    async def record(*args, **kwargs):
        if fault == "record_error":
            raise ValueError("call record failed")
        if fault == "record_cancel":
            raise asyncio.CancelledError()

    monkeypatch.setattr("gptme_voice.realtime.server.LiveTranscriptSink.close", record)
    if fault in {"record_error", "record_cancel"}:
        error = ValueError if fault == "record_error" else asyncio.CancelledError
        with pytest.raises(error):
            asyncio.run(server.handle_browser_websocket(websocket))
    elif fault == "transport_drop":

        async def rejoin():
            call = asyncio.create_task(server.handle_browser_websocket(websocket))
            try:
                for _ in range(10):
                    await asyncio.sleep(0.001)
                    if bridges:
                        break
                assert not call.done()
                assert bridges[0]["lookup_runner"]._admission_open
                token = next(iter(server.gateway_resumes))
                replacement = _DummyBrowserWebSocket(
                    [{"type": "websocket.disconnect", "code": 1000}]
                )
                replacement.query_params = {"resume": token}
                replacement.headers = {"x-gptme-voice-secret": "s3cret"}
                replacement.client = None
                await asyncio.wait_for(server.handle_browser_websocket(replacement), 1)
                await asyncio.wait_for(call, 1)
                assert len(bridges) == 1
            finally:
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

        asyncio.run(rejoin())
    else:
        asyncio.run(server.handle_browser_websocket(websocket))
    assert bridges  # The provider and tool bridge still start with bad storage.
    runner = bridges[0]["lookup_runner"]
    if fault in {
        "bad_list",
        "bad_field",
        "bad_turn_boundary_infinity",
        "bad_queue_position_infinity",
        "unsafe_dir",
    }:
        assert isinstance(runner, ConversationLookup)
        assert not runner._retain_session
        return
    assert isinstance(runner, CallScopedLookup)
    assert runner._closed  # Even when call recording raises or is cancelled.
    assert runner.identity.conversation_id == "conv-1"
    assert runner.identity.call_group_id == "webui:conv-1"
    # An unknown workspace is a fresh mkdtemp per call; it must never reach
    # the receipt identity, or earlier receipts for this conversation vanish
    # from inspect() and crashed ones are never marked interrupted.
    assert runner.identity.workspace == expected_workspace


def test_cancelled_queued_submit_leaves_no_phantom_active(tmp_path: Path) -> None:
    """Cancelling a queued caller must not leave a request nobody will run."""

    async def run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def inner(task: str, **_: object) -> ToolResult:
            started.set()
            await release.wait()
            return ToolResult(success=True, output=f"done:{task}")

        adapter = _adapter(tmp_path, inner)
        first = asyncio.create_task(adapter("first"))
        await started.wait()
        second = asyncio.create_task(adapter("second"))
        for _ in range(50):
            if adapter.status_snapshot()["waiting_count"] == 1:
                break
            await asyncio.sleep(0)
        assert adapter.status_snapshot()["waiting_count"] == 1

        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second

        assert adapter.status_snapshot()["waiting_count"] == 0
        cancelled = [row for row in adapter.inspect() if row.query == "second"]
        assert [row.state for row in cancelled] == [RequestState.CANCELLED]

        release.set()
        assert (await first).success
        # The active slot was freed: a later submit runs instead of hanging.
        third = await asyncio.wait_for(adapter("third"), timeout=2)
        assert third.success
        adapter.close()

    asyncio.run(run())


def test_wrap_up_before_start_does_not_deadlock(tmp_path: Path) -> None:
    """The early wrap_up return must not await _finish_cancelled under the lock."""

    async def run() -> None:
        async def inner(task: str, **_: object) -> ToolResult:
            return ToolResult(success=True, output="should not run")

        adapter = _adapter(tmp_path, inner, policy=HangupPolicy.WRAP_UP)
        # Simulate a hangup that lands between admission and _run's first lock.
        adapter._hung_up = True
        result = await asyncio.wait_for(adapter("after-hangup"), timeout=2)
        assert result.success is False
        assert [row.state for row in adapter.inspect()] == [RequestState.CANCELLED]
        adapter.close()

    asyncio.run(run())


def test_live_sibling_adapter_does_not_interrupt_running_receipt(
    tmp_path: Path,
) -> None:
    """A second adapter for the same conversation shares receipts, not crashes."""

    async def run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def inner(task: str, **_: object) -> ToolResult:
            started.set()
            await release.wait()
            return ToolResult(success=True, output=f"ok:{task}")

        first = _adapter(tmp_path, inner)
        task1 = asyncio.create_task(first("live"))
        await started.wait()

        second = _adapter(tmp_path, inner)
        live = [row for row in second.inspect() if row.query == "live"]
        assert [row.state for row in live] == [RequestState.RUNNING]

        task2 = asyncio.create_task(second("second"))
        for _ in range(50):
            if second.status_snapshot()["active"] is not None:
                break
            await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(task1, task2)
        assert all(result.success for result in results)

        rows = first.inspect()
        assert len({row.request_id for row in rows}) == 2
        assert not [row for row in rows if row.state is RequestState.INTERRUPTED]
        first.close()
        second.close()

    asyncio.run(run())


def test_inner_exception_releases_active_and_wakes_waiters(tmp_path: Path) -> None:
    """A non-ToolResult exception must not wedge the active slot.

    The inner lookup only converts a known set of errors; anything else (a
    streaming RuntimeError, a raising progress callback) used to leave
    ``_active`` pointing at a dead request, so every later submit queued on a
    gate that was never set and duplicate waiters hung forever.
    """
    calls: list[str] = []

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        calls.append(task)
        if len(calls) == 1:
            raise RuntimeError("stream closed")
        return ToolResult(success=True, output="ok")

    adapter = _adapter(tmp_path, inner)

    async def run():
        first = asyncio.create_task(adapter.submit("q1", request_id="req-0001"))
        for _ in range(50):
            if adapter.status_snapshot()["active"] is not None:
                break
            await asyncio.sleep(0)
        duplicate = asyncio.create_task(adapter.submit("q1", request_id="req-0001"))
        with pytest.raises(RuntimeError, match="stream closed"):
            await asyncio.wait_for(first, timeout=2)
        duplicate_result = await asyncio.wait_for(duplicate, timeout=2)
        second = await asyncio.wait_for(adapter("q2"), timeout=2)
        return duplicate_result, second

    duplicate_result, second = asyncio.run(run())
    assert duplicate_result.success is False
    assert "RuntimeError" in (duplicate_result.error or "")
    assert second.success is True
    rows = {row.request_id: row for row in adapter.inspect()}
    assert rows["req-0001"].state is RequestState.UNKNOWN
    assert rows["req-0001"].completed_at is not None
    assert "RuntimeError" in (rows["req-0001"].error or "")


def test_workspace_change_keeps_receipt_scope(tmp_path: Path) -> None:
    """Receipts belong to the call, not to a workspace path.

    An unknown workspace is a fresh temp dir per call and a configured one can
    change between calls; filtering on it hid earlier receipts from inspect()
    and left crashed in-flight rows marked running.
    """
    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir()
    for request_id, state, extra in (
        ("req-0001", "completed", {"result": "earlier-answer"}),
        ("req-0002", "running", {}),
    ):
        (receipt_dir / f"{request_id}.json").write_text(
            json.dumps(
                {
                    **_identity(workspace="/old-ws").as_dict(),
                    "request_id": request_id,
                    "query": f"q-{request_id}",
                    "state": state,
                    "queued_at": 1.0,
                    "started_at": 1.1,
                    **extra,
                }
            )
        )

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="new")

    adapter = CallScopedLookup(
        identity=_identity(workspace="/new-ws"),
        inner=inner,
        receipt_dir=receipt_dir,
        clock=_Clock(),
    )
    recovered = {row.request_id: row for row in adapter.inspect()}
    assert recovered["req-0001"].state is RequestState.COMPLETED
    assert recovered["req-0001"].result == "earlier-answer"
    assert recovered["req-0002"].state is RequestState.INTERRUPTED


def test_receipt_files_are_owner_only(tmp_path: Path) -> None:
    """Receipts quote lookup queries/results; /tmp state must be 0700/0600."""

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="ok")

    state_dir = tmp_path / "voice-state"
    receipt_dir = receipt_dir_for(state_dir, "group-1")
    adapter = CallScopedLookup(
        identity=_identity(), inner=inner, receipt_dir=receipt_dir, clock=_Clock()
    )
    asyncio.run(adapter("q"))
    assert stat.S_IMODE(receipt_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((state_dir / "companion-receipts").stat().st_mode) == 0o700
    receipts = sorted(receipt_dir.glob("req-*.json"))
    assert receipts
    for path in receipts:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_planted_tmp_symlink_is_not_followed(tmp_path: Path) -> None:
    """A predictable .tmp path let another local user redirect our write.

    Pre-create the receipt directory world-writable and plant the old
    predictable temp path as a symlink; the receipt write must neither follow
    it nor leave the directory world-accessible.
    """
    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir()
    receipt_dir.chmod(0o777)
    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-touch")
    (receipt_dir / "req-0001.json.tmp").symlink_to(victim)

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="ok")

    adapter = CallScopedLookup(
        identity=_identity(), inner=inner, receipt_dir=receipt_dir, clock=_Clock()
    )
    asyncio.run(adapter.submit("q", request_id="req-0001"))
    assert victim.read_text() == "do-not-touch"
    assert stat.S_IMODE(receipt_dir.stat().st_mode) == 0o700
    receipt = json.loads((receipt_dir / "req-0001.json").read_text())
    assert receipt["result"] == "ok"


def test_state_dir_does_not_touch_existing_ancestors(tmp_path: Path) -> None:
    """A missing state dir must not chmod or ownership-check its ancestors.

    The documented default is /tmp/gptme-voice-call-state: if it does not
    exist yet, the ancestor is /tmp (root-owned), and chmodding or rejecting
    it either aborts the call or mutates an unrelated directory.
    """

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        return ToolResult(success=True, output="ok")

    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(0o755)
    receipt_dir = parent / "state" / "companion-receipts" / "group-1"
    adapter = CallScopedLookup(
        identity=_identity(), inner=inner, receipt_dir=receipt_dir, clock=_Clock()
    )
    asyncio.run(adapter("q"))
    assert stat.S_IMODE(receipt_dir.stat().st_mode) == 0o700
    # The pre-existing ancestor keeps its mode.
    assert stat.S_IMODE(parent.stat().st_mode) == 0o755


def test_hangup_before_inner_start_defers_promoted_request(tmp_path: Path) -> None:
    """A request promoted just before hangup must not run after the call.

    hangup() sees ``inner_task is None`` for a promoted-but-not-yet-started
    request and returns; _run must then defer it instead of running a full
    lookup whose receipt a redial would later rewrite as interrupted.
    """
    calls: list[str] = []

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        calls.append(task)
        return ToolResult(success=True, output="late")

    adapter = _adapter(tmp_path, inner)

    async def run():
        req = adapter._admit_locked("promoted", None)
        await adapter.hangup()
        result = await adapter._run(req, "fast", None, None, None)
        return result

    result = asyncio.run(run())
    assert calls == []
    assert result.success is False
    rows = {row.request_id: row for row in adapter.inspect()}
    assert next(iter(rows.values())).state is RequestState.DEFERRED


@pytest.mark.parametrize("failure_at", [1, 2, 3, 4, 5, 6])
def test_receipt_write_error_does_not_wedge_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_at: int
) -> None:
    """Use lookup_runner's real entry point, including retry and FIFO waiters."""
    from gptme_voice.realtime import call_scoped_lookup

    original = call_scoped_lookup.write_receipt
    writes = 0

    def fail_once(*args, **kwargs):
        nonlocal writes
        writes += 1
        if writes == failure_at:
            raise OSError(28, "No space left on device")
        return original(*args, **kwargs)

    monkeypatch.setattr(call_scoped_lookup, "write_receipt", fail_once)

    async def run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def inner(task: str, **kwargs) -> ToolResult:
            started.set()
            await release.wait()
            return ToolResult(success=True, output=task)

        adapter = _adapter(tmp_path, inner)
        first = asyncio.create_task(adapter.submit("one", request_id="req-0001"))
        try:
            await asyncio.wait_for(started.wait(), 0.2)
            retry = asyncio.create_task(adapter.submit("one", request_id="req-0001"))
            second = asyncio.create_task(adapter("two"))
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.wait_for(asyncio.gather(first, retry, second), 0.5)
            assert all(result.success for result in results)
            assert adapter._active is None
            assert not adapter._waiting
            assert writes >= failure_at
        finally:
            release.set()
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            adapter.close()

    asyncio.run(run())


def test_reservation_failure_still_executes_lookup(tmp_path, monkeypatch):
    import os

    original = os.open

    def no_reservation(path, flags, *args, **kwargs):
        if str(path).endswith(".json") and flags & os.O_EXCL:
            raise OSError(28, "No space left on device")
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(
        "gptme_voice.realtime.call_scoped_lookup.os.open", no_reservation
    )

    async def run():
        async def inner(task, **kwargs):
            return ToolResult(success=True, output=task)

        adapter = _adapter(tmp_path, inner)
        try:
            assert (await adapter("ordinary browser lookup")).success
            assert (await adapter("another browser lookup")).success
            assert len(adapter.inspect()) == 2
        finally:
            adapter.close()

    asyncio.run(run())


def test_inspection_prefers_memory_after_completion_write_failure(
    tmp_path, monkeypatch
):
    async def run():
        async def inner(task, **kwargs):
            return ToolResult(success=True, output=task)

        adapter = _adapter(tmp_path, inner)
        write = adapter._write_receipt

        def fail_completion(receipt):
            if receipt.state is RequestState.COMPLETED:
                raise OSError(28, "No space left on device")
            write(receipt)

        monkeypatch.setattr(adapter, "_write_receipt", fail_completion)
        try:
            assert (await adapter("answer")).success
            assert adapter.inspect()[0].state is RequestState.COMPLETED
            assert adapter.inspect()[0].result == "answer"
        finally:
            adapter.close()

    asyncio.run(run())


def test_cancelled_complete_active_hangup_reraises_after_cancelling_inner(
    tmp_path: Path,
) -> None:
    """Shutdown cancelling the hangup must not be swallowed.

    Only the grace timeout is absorbed; an outer cancel cancels the active
    lookup and then propagates, so the awaiting handler sees it too.
    """
    started = asyncio.Event()
    inner_cancelled = asyncio.Event()

    async def inner(
        task, mode="fast", on_started=None, on_progress=None, on_completed=None
    ):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            inner_cancelled.set()
            raise
        return ToolResult(success=True, output="never")  # pragma: no cover

    adapter = _adapter(
        tmp_path, inner, policy=HangupPolicy.COMPLETE_ACTIVE, hangup_grace_s=30.0
    )

    async def run():
        active = asyncio.create_task(adapter("long"))
        await started.wait()
        hangup = asyncio.create_task(adapter.hangup())
        await asyncio.sleep(0.01)
        hangup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await hangup
        await asyncio.wait_for(inner_cancelled.wait(), 1)
        await asyncio.gather(active, return_exceptions=True)

    asyncio.run(run())
