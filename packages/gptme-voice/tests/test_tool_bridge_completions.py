"""Full-answer and truncation regressions for subagent_status completions."""

import asyncio

import gptme_voice.realtime.tool_bridge as tool_bridge
import pytest
from gptme_voice.realtime.tool_bridge import GptmeToolBridge

from .test_tool_bridge import _FakeProcess


def test_subagent_status_completion_carries_answer_past_200_chars() -> None:
    """A finished lookup read through subagent_status keeps its late facts.

    On a live call the realtime model read a completed answer through
    subagent_status, got a 200-char preview, and told the caller it could not
    give the deadline that sat later in the same answer.
    """
    answer = "Background. " * 20 + "The delivery commitment is December 13."
    assert len(answer) > 200

    async def _exercise() -> None:
        async def _fake_create_subprocess_exec(*_args, **_kwargs):
            return _FakeProcess(returncode=0, stdout=answer + "\n")

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(tool_bridge, "_spawn_subagent", _fake_create_subprocess_exec)
            bridge = GptmeToolBridge(workspace="/fake/workspace", timeout=10)
            await bridge.handle_function_call(
                "subagent", {"task": "release deadline", "mode": "fast"}
            )
            for _ in range(20):
                await asyncio.sleep(0)

            status = await bridge.handle_function_call("subagent_status", {})
            (entry,) = status["recent_completions"]
            assert "December 13" in entry["output"]

    asyncio.run(_exercise())


@pytest.mark.parametrize("runner", ["subprocess", "lookup"])
@pytest.mark.parametrize("length", [2000, 3500])
def test_subagent_status_completion_bounds_output_with_truncation_notice(
    runner: str, length: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = "x" * length

    async def _exercise() -> None:
        async def _fake_spawn(*_args, **_kwargs):
            return _FakeProcess(returncode=0, stdout=answer + "\n")

        async def _lookup(*_args, **_kwargs):
            return tool_bridge.ToolResult(success=True, output=answer)

        monkeypatch.setattr(tool_bridge, "_spawn_subagent", _fake_spawn)
        lookup = _lookup if runner == "lookup" else None
        bridge = GptmeToolBridge(workspace="/fake/workspace", lookup_runner=lookup)
        await bridge._run_subagent("task-1", "long lookup")
        status = await bridge.handle_function_call("subagent_status", {})
        (entry,) = status["recent_completions"]
        output = entry["output"]
        assert len(output) <= tool_bridge._MAX_OUTPUT_LEN
        if length > tool_bridge._MAX_OUTPUT_LEN:
            assert output.endswith(f"\n... (truncated, {length} total chars)")
        else:
            assert output == answer

    asyncio.run(_exercise())
