"""In-container provider transport over the single driver's stdio."""

import asyncio
import base64
import json
import sys
from pathlib import Path

from websockets.asyncio.server import serve


def emit(kind, payload):
    print(json.dumps([kind, payload]), flush=True)


async def start_live():
    voice = asyncio.Queue()
    replies = asyncio.Queue()
    one = asyncio.Lock()

    async def pump():
        reader = asyncio.StreamReader(limit=4 * 1024 * 1024)
        await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
        )
        while line := await reader.readline():
            kind, payload = json.loads(line)
            if kind == "ws" and json.loads(payload)["type"] == "session.updated":
                Path("provider.ready").touch()
            await (voice if kind == "ws" else replies).put(payload)
        import os

        os._exit(2)  # driver gone; kill disposable container too

    async def realtime(ws):
        async def upstream():
            async for raw in ws:
                emit("ws", raw)

        send = asyncio.create_task(upstream())
        try:
            while True:
                await ws.send(await voice.get())
        finally:
            send.cancel()

    async def lookup(reader, writer):
        try:
            async with one:
                headers = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
                if not headers[0].startswith("POST /v1/responses "):
                    writer.write(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
                    return
                size = next(
                    int(h.split(":")[1])
                    for h in headers
                    if h.lower().startswith("content-length:")
                )
                emit("lookup", json.loads(await reader.readexactly(size)))
                writer.write(base64.b64decode(await replies.get()))
                await writer.drain()
        finally:
            writer.close()

    return (
        asyncio.create_task(pump()),
        await serve(realtime, "127.0.0.1", 9310),
        await asyncio.start_server(lookup, "127.0.0.1", 9311),
    )
