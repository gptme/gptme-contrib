"""The local mic/speaker client against a real WebSocket server that ends the call."""

import asyncio
from unittest.mock import MagicMock

import pytest
import websockets
from gptme_voice.realtime import client as client_module
from gptme_voice.realtime.client import LocalVoiceTest
from gptme_voice.realtime.local_caller import MAX_CLIENT_CONTEXT_CHARS


@pytest.fixture
def local_client(monkeypatch):
    """A client whose microphone returns silence and whose speaker does nothing."""
    monkeypatch.setattr(client_module, "PYAUDIO_AVAILABLE", False)
    monkeypatch.setattr(client_module, "pyaudio", MagicMock(), raising=False)
    client = LocalVoiceTest()
    client.audio = MagicMock()
    client.audio.open.return_value.read.return_value = b"\0\0" * client.CHUNK_SIZE
    return client


def _call(client: LocalVoiceTest, close_code: int) -> list[dict]:
    """Run one call that the server ends, and return unhandled asyncio errors."""
    unhandled: list[dict] = []

    async def hang_up(ws):
        await ws.recv()
        await ws.close(close_code)

    async def run():
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: unhandled.append(context)
        )
        async with websockets.serve(hang_up, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            client.server_url = client_module._with_context(
                f"ws://127.0.0.1:{port}", getattr(client, "note", "")
            )
            await asyncio.wait_for(client.run(), timeout=10)

    asyncio.run(run())
    return unhandled


def test_server_hangup_ends_the_call_quietly(local_client, capsys):
    assert _call(local_client, 1000) == []

    out = capsys.readouterr().out
    assert "Call ended." in out
    assert "Error" not in out
    assert local_client.audio.open.return_value.close.call_count == 2


def test_client_and_server_cut_the_note_at_the_same_length():
    assert client_module.MAX_CLIENT_CONTEXT_CHARS == MAX_CLIENT_CONTEXT_CHARS


def test_a_very_long_note_does_not_block_the_call(local_client, capsys):
    local_client.note = "\N{GRINNING FACE}" * 5000
    assert _call(local_client, 1000) == []
    assert "Call ended." in capsys.readouterr().out


def test_lost_connection_is_reported(local_client, capsys):
    assert _call(local_client, 1011) == []

    out = capsys.readouterr().out
    assert "Error" in out
    assert "Call ended." not in out
