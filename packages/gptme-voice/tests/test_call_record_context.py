"""Durable links from recorded realtime tools to their subagent logs."""

import asyncio
import time

import pytest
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
        server = VoiceServer(workspace=str(tmp_path))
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


def test_custom_wrapper_keeps_legacy_argv_and_records_no_uncreated_log(
    monkeypatch, tmp_path
):
    """Exercise the real dispatch with a strict wrapper accepting the old argv."""
    wrapper = tmp_path / "strict-wrapper"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import argparse\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--non-interactive', action='store_true')\n"
        "p.add_argument('--context')\n"
        "p.add_argument('task')\n"
        "p.parse_args()\n"
    )
    wrapper.chmod(0o700)
    monkeypatch.setenv("GPTME_VOICE_SUBAGENT_PATH", str(wrapper))
    monkeypatch.delenv("GPTME_VOICE_SUBAGENT_LOG_NAME_MODE", raising=False)

    async def scenario():
        bridge = GptmeToolBridge()
        bridge.model_smart = None
        result = await bridge.handle_function_call(
            "subagent", {"task": "q", "mode": "smart"}
        )
        pending = bridge._pending_tasks[result["task_id"]]
        await pending.task
        item = bridge.get_tool_calls()[0]
        assert item["status"] == "ok"
        assert bridge._recent_completions[-1]["status"] == "success"
        assert "log" not in item

    asyncio.run(scenario())


def test_wrapper_can_opt_into_recorded_log_name(monkeypatch):
    from gptme_voice.realtime import tool_bridge

    from .test_tool_bridge import _FakeProcess

    monkeypatch.setenv("GPTME_VOICE_SUBAGENT_PATH", "/custom/wrapper")
    monkeypatch.setenv("GPTME_VOICE_SUBAGENT_LOG_NAME_MODE", "flags")

    async def scenario():
        captured = {}

        async def spawn(*args, **kwargs):
            captured["args"] = args
            return _FakeProcess(returncode=0)

        monkeypatch.setattr(tool_bridge, "_spawn_subagent", spawn)
        bridge = GptmeToolBridge()
        result = await bridge.handle_function_call("subagent", {"task": "q"})
        await bridge._pending_tasks[result["task_id"]].task
        args = captured["args"]
        assert args[args.index("--name") + 1] == bridge.get_tool_calls()[0]["log"]

    asyncio.run(scenario())


def test_expired_call_does_not_seed_new_bridge_with_previous_group(tmp_path):
    import time

    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    async def scenario():
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path
        server.post_call_command = None
        caller = "+46700000023"
        await server._on_call_end(
            caller_id=caller,
            source="twilio",
            transcript=[TranscriptTurn(role="user", text="first")],
            metadata={},
        )
        old_group = server._pending_call_groups[caller]
        recent = server._load_recent_call(caller)
        recent.ended_at = time.time() - server.resume_window_seconds - 1
        server._save_recent_call(recent)
        # A configured post-call dispatcher retains this archive batch.
        server._pending_archive_records[caller] = [tmp_path / "old.json"]
        assert await server._consume_recent_call(caller, consume=False) is None
        assert server._pending_call_groups[caller] == old_group
        assert await server._consume_recent_call(caller) is None
        assert caller not in server._pending_archive_records
        bridge = GptmeToolBridge(call_group_id=server._start_bridge_call_group(caller))
        assert bridge.call_group_id != old_group
        await server._on_call_end(
            caller_id=caller,
            source="twilio",
            transcript=[TranscriptTurn(role="user", text="new call")],
            metadata={},
            tool_bridge=bridge,
        )
        assert server._load_recent_call(caller).call_group_id == bridge.call_group_id

    asyncio.run(scenario())


def test_provider_preserves_registered_bridge_callback(monkeypatch):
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
        seen = []

        class LegacyBridge(GptmeToolBridge):
            async def handle_function_call(self, name, arguments):
                seen.append((name, arguments))
                return {"ok": True}

            async def custom_callback(self, name, arguments):
                seen.append(("custom", arguments))
                return {"ok": True}

        bridge = LegacyBridge()
        for callback, expected in [
            (bridge.handle_function_call, "subagent_status"),
            (bridge.custom_callback, "custom"),
        ]:
            client = OpenAIRealtimeClient(api_key="test-key", on_function_call=callback)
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
                assert seen[-1] == (expected, {})
            finally:
                await client.disconnect()

    asyncio.run(scenario())


def test_bridge_group_start_discards_expired_archive_batch(tmp_path):
    import time

    from gptme_voice.realtime.server import VoiceServer

    server = VoiceServer(workspace=str(tmp_path))
    server.state_dir = tmp_path
    caller = "webui:conv-1"
    old_record = tmp_path / "old.json"
    server._pending_call_groups[caller] = "old-group"
    server._pending_archive_records[caller] = [old_record]
    server._write_call_group_manifest(
        caller_id=caller,
        call_group_id="old-group",
        record_paths=[old_record],
        closes_at=time.time() - 1,
    )
    fresh = server._start_bridge_call_group(caller)
    assert fresh != "old-group"
    assert caller not in server._pending_archive_records
    assert server._start_bridge_call_group(caller) == fresh


def test_expired_group_leaves_previous_schedule_independent(tmp_path):
    import time

    from gptme_voice.realtime.server import VoiceServer

    server = VoiceServer(workspace=str(tmp_path))
    server.state_dir = tmp_path
    caller = "local"
    server._pending_call_groups[caller] = "old-group"
    server._pending_post_calls[caller] = "old-unit"
    server._write_call_group_manifest(
        caller_id=caller,
        call_group_id="old-group",
        record_paths=[],
        closes_at=time.time() - 1,
    )
    server._start_bridge_call_group(caller)
    assert caller not in server._pending_post_calls


def test_overlapping_leg_archives_under_its_own_bridge_group(tmp_path):
    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    async def scenario():
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path
        server.post_call_command = None
        server._pending_call_groups["local"] = "newer-group"
        bridge = GptmeToolBridge(call_group_id="active-group")
        await server._on_call_end(
            caller_id="local",
            source="local",
            transcript=[TranscriptTurn(role="user", text="first leg")],
            metadata={},
            tool_bridge=bridge,
        )
        assert server._load_recent_call("local").call_group_id == "active-group"

    asyncio.run(scenario())


def test_older_resumed_leg_restores_manifest_records_for_followup(tmp_path):
    import time

    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    async def scenario():
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path
        server.post_call_command = "fake-dispatch"
        server._pending_call_groups["local"] = "newer-group"
        old_record = tmp_path / "previous-leg.json"
        old_record.write_text("{}")
        server._write_call_group_manifest(
            caller_id="local",
            call_group_id="active-group",
            record_paths=[old_record],
            closes_at=time.time() - 1,
        )
        seen = []

        async def dispatch(caller, paths, **kwargs):
            seen.extend(paths)

        server._run_post_call_command = dispatch
        await server._on_call_end(
            caller_id="local",
            source="local",
            transcript=[TranscriptTurn(role="user", text="resumed")],
            metadata={},
            tool_bridge=GptmeToolBridge(call_group_id="active-group"),
        )
        assert old_record in seen
        assert len(seen) == 2

    asyncio.run(scenario())


def test_resumed_group_cannot_expire_until_active_leg_ends(tmp_path, monkeypatch):
    from gptme_voice.realtime import server as server_module
    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    async def scenario():
        clock = [1000.0]
        monkeypatch.setattr(server_module.time, "time", lambda: clock[0])
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path
        server.resume_window_seconds = 300
        server.post_call_delay_seconds = 300
        server.post_call_command = "fake-dispatch"
        dispatched = []
        cancelled = []

        async def dispatch(caller, paths, **kwargs):
            dispatched.append(list(paths))

        server._run_post_call_command = dispatch
        server._cancel_post_call_schedule = cancelled.append
        caller = "+46700000024"
        first_bridge = GptmeToolBridge(
            call_group_id=server._start_bridge_call_group(caller)
        )
        await server._on_call_end(
            caller_id=caller,
            source="twilio",
            transcript=[TranscriptTurn(role="user", text="first leg")],
            metadata={},
            tool_bridge=first_bridge,
        )
        first_record = server._load_recent_call(caller)
        first_unit = first_record.pending_post_call_unit
        group = first_record.call_group_id
        old_deadline = server._read_call_group_manifest(group)["closes_at"]
        clock[0] = old_deadline - 10
        assert await server._consume_recent_call(caller) is not None
        assert cancelled == [first_unit]
        resumed_bridge = GptmeToolBridge(
            call_group_id=server._start_bridge_call_group(caller)
        )
        assert resumed_bridge.call_group_id == group
        # The polling post-call consumer uses this manifest predicate, not
        # the cancelled systemd timer. It must remain false past the old hold.
        clock[0] = old_deadline + 600
        manifest = server._read_call_group_manifest(group)
        assert not server._call_group_is_closed(manifest)
        assert len(dispatched) == 1
        await server._on_call_end(
            caller_id=caller,
            source="twilio",
            transcript=[TranscriptTurn(role="user", text="resumed leg")],
            metadata={},
            tool_bridge=resumed_bridge,
        )
        final = server._load_recent_call(caller)
        assert final.call_group_id == group
        assert len(dispatched[-1]) == 2
        assert final.archive_record_paths == [str(p) for p in dispatched[-1]]
        manifest = server._read_call_group_manifest(group)
        assert manifest["status"] == "open"
        assert manifest["closes_at"] == clock[0] + 300
        assert not server._call_group_is_closed(manifest)
        assert server._call_group_is_closed(manifest, now=clock[0] + 300)

    asyncio.run(scenario())


def test_overlapping_active_legs_delay_followup_until_last_hangup(
    tmp_path, monkeypatch
):
    from gptme_voice.realtime import server as server_module
    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    async def scenario():
        clock = [1000.0]
        monkeypatch.setattr(server_module.time, "time", lambda: clock[0])
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path
        server.resume_window_seconds = 300
        server.post_call_command = "fake-dispatch"
        dispatched = []

        async def dispatch(caller, paths, **kwargs):
            dispatched.append(list(paths))

        server._run_post_call_command = dispatch
        caller = "+46700000025"
        first = GptmeToolBridge(call_group_id=server._start_bridge_call_group(caller))
        second = GptmeToolBridge(call_group_id=server._start_bridge_call_group(caller))
        assert first.call_group_id == second.call_group_id
        await server._on_call_end(
            caller_id=caller,
            source="twilio",
            transcript=[TranscriptTurn(role="user", text="first overlap")],
            metadata={},
            tool_bridge=first,
        )
        clock[0] += 600
        manifest = server._read_call_group_manifest(first.call_group_id)
        assert not server._call_group_is_closed(manifest)
        assert dispatched == []
        # A third connection's bootstrap must not discard the active group's
        # batch just because its most recently completed leg is old.
        assert await server._consume_recent_call(caller) is None
        third = GptmeToolBridge(call_group_id=server._start_bridge_call_group(caller))
        assert third.call_group_id == first.call_group_id
        await server._on_call_end(
            caller_id=caller,
            source="twilio",
            transcript=[TranscriptTurn(role="user", text="third overlap")],
            metadata={},
            tool_bridge=third,
        )
        clock[0] += 1
        assert dispatched == []
        await server._on_call_end(
            caller_id=caller,
            source="twilio",
            transcript=[TranscriptTurn(role="user", text="second overlap")],
            metadata={},
            tool_bridge=second,
        )
        assert len(dispatched) == 1
        assert len(dispatched[0]) == 3
        final = server._load_recent_call(caller)
        assert final.call_group_id == first.call_group_id
        manifest = server._read_call_group_manifest(final.call_group_id)
        assert manifest["closes_at"] == clock[0] + server._call_group_hold_seconds()
        assert server._call_group_is_closed(manifest, now=manifest["closes_at"])

    asyncio.run(scenario())


def test_resumed_group_write_failure_does_not_abort_bridge(tmp_path, monkeypatch):
    from pathlib import Path

    from gptme_voice.realtime.server import VoiceServer

    server = VoiceServer(workspace=str(tmp_path))
    server.state_dir = tmp_path
    caller = "+46700000026"
    group = "existing-group"
    server._pending_call_groups[caller] = group
    manifest_path = server._write_call_group_manifest(
        caller_id=caller, call_group_id=group, record_paths=[]
    )
    original = Path.write_text

    def unwritable(path, *args, **kwargs):
        if path == manifest_path:
            raise PermissionError("read-only manifest")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", unwritable)
    assert server._start_bridge_call_group(caller) == group
    assert server._active_call_group_legs[group] == 1


@pytest.mark.parametrize(
    "failure", [RuntimeError("no systemctl"), asyncio.CancelledError()]
)
def test_browser_group_start_releases_leg_when_schedule_cancel_fails(tmp_path, failure):
    from gptme_voice.realtime.server import VoiceServer

    server = VoiceServer(workspace=str(tmp_path))
    server.state_dir = tmp_path
    caller = "+46700000027"
    server._pending_post_calls[caller] = "pending-unit"

    def failing_cancel(unit):
        raise failure

    server._cancel_post_call_schedule = failing_cancel  # type: ignore[method-assign]

    async def scenario():
        with pytest.raises(type(failure)):
            await server._start_browser_bridge_call_group(caller)

    asyncio.run(scenario())
    assert server._active_call_group_legs == {}


@pytest.mark.parametrize(
    "failure", [RuntimeError("no systemctl"), asyncio.CancelledError()]
)
@pytest.mark.parametrize("overlapping", [False, True])
def test_browser_group_cancel_failure_restores_manifest_deadline(
    tmp_path, failure, overlapping
):
    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    async def scenario():
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path
        server.post_call_command = None
        caller = "local"
        await server._on_call_end(
            caller_id=caller,
            source="local",
            transcript=[TranscriptTurn(role="user", text="archived leg")],
            metadata={},
        )
        group = server._pending_call_groups[caller]
        archived = server._read_call_group_manifest(group)["archive_record_paths"]
        if overlapping:
            server._start_bridge_call_group(caller)
        server._pending_post_calls[caller] = "pending-unit"

        def failing_cancel(unit):
            raise failure

        server._cancel_post_call_schedule = failing_cancel
        with pytest.raises(type(failure)):
            await server._start_browser_bridge_call_group(caller)
        manifest = server._read_call_group_manifest(group)
        assert manifest["archive_record_paths"] == archived
        if overlapping:
            assert manifest["closes_at"] is None
            assert server._active_call_group_legs == {group: 1}
        else:
            assert isinstance(manifest["closes_at"], int | float)
            assert server._call_group_is_closed(manifest, now=manifest["closes_at"])
            assert server._active_call_group_legs == {}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure", [RuntimeError("no systemctl"), asyncio.CancelledError()]
)
@pytest.mark.parametrize("newer_unit", [None, "newer-unit"])
def test_browser_group_cancel_failure_retains_pending_unit(
    tmp_path, failure, newer_unit
):
    from gptme_voice.realtime.server import VoiceServer

    async def scenario():
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path
        caller = "local"
        server._pending_post_calls[caller] = "pending-unit"

        def failing_cancel(unit):
            assert unit == "pending-unit"
            if newer_unit:
                server._pending_post_calls[caller] = newer_unit
            raise failure

        server._cancel_post_call_schedule = failing_cancel
        with pytest.raises(type(failure)):
            await server._start_browser_bridge_call_group(caller)
        assert server._pending_post_calls[caller] == (newer_unit or "pending-unit")

    asyncio.run(scenario())


def test_manifest_write_failure_preserves_final_archive_and_recent(
    tmp_path, monkeypatch
):
    from pathlib import Path

    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    async def scenario():
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path
        caller = "local"
        group = server._start_bridge_call_group(caller)
        manifest_path = server._write_call_group_manifest(
            caller_id=caller, call_group_id=group, record_paths=[]
        )
        original = Path.write_text

        def unwritable(path, *args, **kwargs):
            if path == manifest_path:
                raise PermissionError("read-only manifest")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", unwritable)
        try:
            await server._on_call_end(
                caller_id=caller,
                source="local",
                transcript=[TranscriptTurn(role="user", text="keep my final words")],
                metadata={},
                tool_bridge=GptmeToolBridge(call_group_id=group),
            )
        except PermissionError:
            pass  # An optional scheduling write must never precede archival.
        recent = server._load_recent_call(caller)
        assert recent is not None
        assert recent.transcript[0].text == "keep my final words"
        assert recent.call_group_id == group
        import json

        archive = json.loads(server._call_record_path(recent).read_text())
        assert archive["transcript"][0]["text"] == "keep my final words"

    asyncio.run(scenario())


def test_restart_recovers_suspended_group_without_touching_finite_or_closed(tmp_path):
    from gptme_voice.realtime.server import TranscriptTurn, VoiceServer

    async def scenario():
        first = VoiceServer(workspace=str(tmp_path))
        first.state_dir = tmp_path
        caller = "local"
        bridge = GptmeToolBridge(call_group_id=first._start_bridge_call_group(caller))
        await first._on_call_end(
            caller_id=caller,
            source="local",
            transcript=[TranscriptTurn(role="user", text="archived leg")],
            metadata={},
            tool_bridge=bridge,
        )
        recent = first._load_recent_call(caller)
        assert await first._consume_recent_call(caller) is not None
        first._start_bridge_call_group(caller)
        suspended = first._read_call_group_manifest(bridge.call_group_id)
        assert suspended["closes_at"] is None
        finite_path = first._write_call_group_manifest(
            caller_id="other",
            call_group_id="finite",
            record_paths=[],
            closes_at=123,
        )
        closed_path = first._write_call_group_manifest(
            caller_id="closed",
            call_group_id="closed",
            record_paths=[],
            status="closed",
        )
        untouched = [finite_path.read_text(), closed_path.read_text()]
        replacement = VoiceServer(workspace=str(tmp_path))
        replacement.state_dir = tmp_path
        async with replacement._lifespan(replacement.app):
            manifest = replacement._read_call_group_manifest(bridge.call_group_id)
            assert replacement._call_group_is_closed(manifest)
            assert manifest["archive_record_paths"] == recent.archive_record_paths
            assert [finite_path.read_text(), closed_path.read_text()] == untouched

    asyncio.run(scenario())


def test_local_disconnect_failure_still_archives_and_releases_active_leg(
    tmp_path, monkeypatch
):
    from gptme_voice.realtime.server import VoiceServer

    from .voice_fakes import _FakeRealtimeClient, _PeerWebSocket

    async def scenario():
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path

        class FailedReceiveClient(_FakeRealtimeClient):
            async def disconnect(self, **kwargs):
                raise RuntimeError("receive task: cannot send on closed websocket")

        async def instructions(**kwargs):
            return "You are Bob."

        monkeypatch.setattr(server, "_build_session_instructions", instructions)
        monkeypatch.setattr(
            server, "_make_client", lambda *a, **k: FailedReceiveClient()
        )
        websocket = _PeerWebSocket("127.0.0.1", incoming=[])
        try:
            await server.handle_local_websocket(websocket)
        except RuntimeError:
            pass
        assert server._active_call_group_legs == {}
        assert server._load_recent_call("local") is not None

    asyncio.run(scenario())


async def _dispatch_and_finish(execute, *, cancel=False):
    """Dispatch a subagent call, let its task end, return the tool-call record."""
    bridge = GptmeToolBridge()
    bridge._execute = execute
    result = await bridge.handle_function_call("subagent", {"task": "q"})
    item = bridge.get_tool_calls()[0]
    assert item["status"] == "in_progress"
    pending = bridge._pending_tasks[result["task_id"]]
    if cancel:
        await asyncio.sleep(0.01)  # a caller cancels a task that is running
        pending.task.cancel()
    try:
        await pending.task
    except asyncio.CancelledError:
        pass
    return bridge.get_tool_calls()[0]


@pytest.mark.parametrize(
    ("returncode", "success", "status"),
    [(0, True, "ok"), (1, False, "error"), (124, False, "timed_out")],
)
def test_dispatched_subagent_record_takes_the_task_outcome(returncode, success, status):
    from gptme_voice.realtime.tool_bridge import ToolResult

    async def execute(task, *, on_completed=None, **kwargs):
        await asyncio.sleep(0.05)
        if on_completed:
            on_completed(returncode, time.monotonic())
        return ToolResult(success=success, output="answer", error="boom")

    item = asyncio.run(_dispatch_and_finish(execute))
    assert item["status"] == status
    assert item["duration_s"] >= 0.05


def test_cancelled_subagent_record_reads_cancelled():
    async def execute(*args, **kwargs):
        await asyncio.sleep(10)

    item = asyncio.run(_dispatch_and_finish(execute, cancel=True))
    assert item["status"] == "cancelled"


def test_record_of_a_raising_lookup_runner_reads_error():
    async def runner(*args, **kwargs):
        raise RuntimeError("conversation is gone")

    async def scenario():
        bridge = GptmeToolBridge(lookup_runner=runner)
        result = await bridge.handle_function_call("subagent", {"task": "q"})
        task = bridge._pending_tasks[result["task_id"]].task
        with pytest.raises(RuntimeError):
            await task
        return bridge.get_tool_calls()[0]

    assert asyncio.run(scenario())["status"] == "error"


def test_record_of_a_subagent_cancelled_before_it_starts_reads_cancelled():
    async def scenario():
        bridge = GptmeToolBridge()
        result = await bridge.handle_function_call("subagent", {"task": "q"})
        task = bridge._pending_tasks[result["task_id"]].task
        task.cancel()  # its coroutine has not run yet
        with pytest.raises(asyncio.CancelledError):
            await task
        return bridge.get_tool_calls()[0]

    assert asyncio.run(scenario())["status"] == "cancelled"
