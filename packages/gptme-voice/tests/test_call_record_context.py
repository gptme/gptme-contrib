"""Durable links from recorded realtime tools to their subagent logs."""

import asyncio

from gptme_voice.realtime.tool_bridge import GptmeToolBridge


def test_tool_call_records_provider_call_id_and_subagent_log():
    async def scenario():
        bridge = GptmeToolBridge(call_group_id="group/private")
        gate = asyncio.Event()

        async def execute(*args, **kwargs):
            await gate.wait()

        bridge._execute = execute
        try:
            result = await bridge.handle_function_call(
                "subagent", {"task": "q"}, call_id="provider-123"
            )
            item = bridge.get_tool_calls()[0]
            assert item["call_id"] == "provider-123"
            assert item["log"] == bridge.subagent_log_name(result["task_id"])
            assert "/" not in item["log"]
            assert item["log"].startswith("voice-")
        finally:
            for task in list(bridge._pending_tasks.values()):
                task.task.cancel()
            await asyncio.sleep(0)

    asyncio.run(scenario())


def test_conversation_lookup_does_not_claim_a_subprocess_log():
    async def inner(*args, **kwargs):
        await asyncio.sleep(0)

    async def scenario():
        bridge = GptmeToolBridge(lookup_runner=inner)
        await bridge.handle_function_call("subagent", {"task": "q"})
        assert "log" not in bridge.get_tool_calls()[0]
        for task in list(bridge._pending_tasks.values()):
            task.task.cancel()
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_subprocess_command_contains_the_recorded_name(monkeypatch):
    from gptme_voice.realtime import tool_bridge

    from .test_tool_bridge import _FakeProcess

    async def scenario():
        captured = {}

        async def spawn(*args, **kwargs):
            captured["args"] = args
            return _FakeProcess(returncode=0)

        monkeypatch.setattr(tool_bridge, "_spawn_subagent", spawn)
        bridge = GptmeToolBridge(call_group_id="group-1")
        name = bridge.subagent_log_name("task-1")
        await bridge._execute("q", log_name=name)
        args = captured["args"]
        assert args[args.index("--name") + 1] == name

    asyncio.run(scenario())


def test_provider_event_passes_id_to_bridge_but_keeps_callback_compatibility(
    monkeypatch,
):
    import json

    from gptme_voice.realtime.openai_client import OpenAIRealtimeClient

    from .voice_fakes import _FakeWebSocket

    async def scenario():
        ws = _FakeWebSocket()

        async def connect(*args, **kwargs):
            return ws

        monkeypatch.setattr(
            "gptme_voice.realtime.openai_client.websockets.connect", connect
        )
        bridge = GptmeToolBridge()
        client = OpenAIRealtimeClient(
            api_key="test-key", on_function_call=bridge.handle_function_call
        )
        await client.connect()
        try:
            await client._handle_event({"type": "session.updated"})
            await client._handle_event(
                {
                    "type": "response.function_call_arguments.done",
                    "call_id": "provider-status-1",
                    "name": "subagent_status",
                    "arguments": json.dumps({}),
                }
            )
            assert bridge.get_tool_calls()[0]["call_id"] == "provider-status-1"
        finally:
            await client.disconnect()

    asyncio.run(scenario())


def test_active_resumed_leg_keeps_group_after_resume_deadline(tmp_path):
    import json
    import time

    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    async def scenario():
        server = VoiceServer()
        server.state_dir = tmp_path
        server.post_call_command = None
        caller = "+46700000022"
        await server._on_call_end(
            caller_id=caller,
            source="twilio",
            transcript=[TranscriptTurn(role="user", text="first")],
            metadata={},
        )
        group = server._pending_call_groups[caller]
        manifest_path = server._call_group_manifest_path(group)
        manifest = json.loads(manifest_path.read_text())
        manifest["closes_at"] = time.time() - 1
        manifest_path.write_text(json.dumps(manifest))
        bridge = GptmeToolBridge(call_group_id=group)
        await server._on_call_end(
            caller_id=caller,
            source="twilio",
            transcript=[TranscriptTurn(role="user", text="resumed")],
            metadata={},
            tool_bridge=bridge,
        )
        assert server._pending_call_groups[caller] == group

    asyncio.run(scenario())
