"""Every recorded tool call ends with a terminal status, however dispatch exits."""

import asyncio

import pytest
from gptme_voice.realtime.tool_bridge import GptmeToolBridge


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (RuntimeError("boom"), "error"),
        (KeyboardInterrupt(), "error"),
        (SystemExit(1), "error"),
    ],
)
def test_raising_dispatch_records_terminal_status(exc, status):
    bridge = GptmeToolBridge()

    async def dispatch(name, arguments):
        raise exc

    bridge._dispatch_function_call = dispatch  # type: ignore[method-assign]
    with pytest.raises(type(exc)):
        asyncio.run(bridge.handle_function_call("look", {"prompt": "x"}))
    assert [c["status"] for c in bridge.get_tool_calls()] == [status]
