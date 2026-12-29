#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = ["aiohttp"]
# ///
"""A small stand-in for the servers of Telegram and Discord.

It serves the few calls the bots make, prints its port, and is driven over HTTP:
``POST /inject`` delivers a user's message to the connected bot, and
``GET /sent`` lists what the bot sent back.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import time

from aiohttp import web

PHOTO = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
BOT = {
    "id": "999",
    "username": "standin_bot",
    "discriminator": "0",
    "avatar": None,
    "bot": True,
}
ids = itertools.count(1000)
sent: list[str] = []
updates: list[dict] = []  # kept until the bot confirms them, as Telegram does
events: asyncio.Queue = asyncio.Queue()
slow = ["comes next"]  # the first message with this in it takes a second
typing = itertools.cycle([1, 0])  # so does every other typing indicator


async def receive(text: str) -> None:
    if slow and slow[0] in text:
        slow.clear()
        await asyncio.sleep(1)
    sent.append(text)


async def inject(request: web.Request) -> web.Response:
    message = await request.json()
    number, user = next(ids), message.get("user", 42)
    base = f"http://{request.host}"
    if message["app"] == "telegram":
        data = {
            "message_id": number,
            "date": int(time.time()),
            "chat": {"id": user, "type": "private"},
            "from": {"id": user, "is_bot": False, "first_name": "U"},
        }
        text = message.get("text", "")
        if message.get("photo"):
            data["photo"] = [
                {"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}
            ]
            data["caption"] = text
            if message.get("album"):
                data["media_group_id"] = message["album"]
        else:
            data["text"] = text
            if text.startswith("/"):
                length = len(text.split()[0])
                data["entities"] = [
                    {"type": "bot_command", "offset": 0, "length": length}
                ]
        updates.append({"update_id": number, "message": data})
    else:
        attachments = []
        if message.get("photo"):
            attachments.append(
                {
                    "id": str(number),
                    "filename": "my photo.png",
                    "size": len(PHOTO),
                    "url": f"{base}/photo.png",
                    "proxy_url": f"{base}/photo.png",
                }
            )
        events.put_nowait(
            {
                "id": str(number),
                "channel_id": str(user),
                "author": {
                    "id": str(user),
                    "username": "u",
                    "discriminator": "0",
                    "avatar": None,
                },
                "content": message.get("text", ""),
                "attachments": attachments,
                "type": 0,
                "timestamp": "2026-01-01T00:00:00+00:00",
                "edited_timestamp": None,
                "embeds": [],
                "mentions": [],
                "mention_roles": [],
                "mention_everyone": False,
                "pinned": False,
                "tts": False,
                "flags": 0,
            }
        )
    return web.json_response({})


async def telegram(request: web.Request) -> web.Response:
    method = request.match_info["method"]
    params = dict(await request.post())
    result: object = True
    if method == "getMe":
        result = {"id": 999, "is_bot": True, "first_name": "B", "username": "b_bot"}
    elif method == "getUpdates":
        offset = int(str(params.get("offset", 0)))
        updates[:] = [u for u in updates if u["update_id"] >= offset]
        if not updates:
            await asyncio.sleep(0.2)
        result = list(updates)
    elif method == "sendMessage":
        await receive(str(params["text"]))
        result = {
            "message_id": next(ids),
            "date": int(time.time()),
            "chat": {"id": int(str(params["chat_id"])), "type": "private"},
        }
    elif method == "getFile":
        result = {"file_id": "f", "file_unique_id": "u", "file_path": "p/photo.png"}
    return web.json_response({"ok": True, "result": result})


async def discord_rest(request: web.Request) -> web.Response:
    path = request.match_info["path"]
    if path == "users/@me":
        body: object = BOT
    elif path.endswith("applications/@me"):
        body = {
            "id": "999",
            "name": "standin",
            "icon": None,
            "description": "",
            "summary": "",
            "verify_key": "0",
            "flags": 0,
            "bot_public": True,
            "bot_require_code_grant": False,
            "owner": BOT,
        }
    elif request.method == "POST" and path.endswith("/messages"):
        content = (await request.json())["content"]
        await receive(content)
        body = {
            "id": str(next(ids)),
            "channel_id": path.split("/")[1],
            "author": BOT,
            "content": content,
            "type": 0,
            "timestamp": "2026-01-01T00:00:00+00:00",
            "edited_timestamp": None,
            "attachments": [],
            "embeds": [],
            "mentions": [],
            "mention_roles": [],
            "mention_everyone": False,
            "pinned": False,
            "tts": False,
        }
    else:
        body = None
        if path.endswith("/typing"):
            await asyncio.sleep(next(typing))
    # discord.py only sends requests side by side once it knows the limit
    headers = {
        "X-RateLimit-Bucket": path.split("/")[-1],
        "X-RateLimit-Limit": "5",
        "X-RateLimit-Remaining": "4",
        "X-RateLimit-Reset-After": "1",
    }
    if body is None:
        return web.Response(status=204, headers=headers)
    # It only parses a body whose content type is exactly this
    headers["Content-Type"] = "application/json"
    return web.Response(body=json.dumps(body).encode(), headers=headers)


async def gateway(request: web.Request) -> web.WebSocketResponse:
    socket = web.WebSocketResponse()
    await socket.prepare(request)
    await socket.send_json({"op": 10, "d": {"heartbeat_interval": 30000}})
    pump: asyncio.Task | None = None

    async def deliver() -> None:
        for sequence in itertools.count(2):
            data = await events.get()
            await socket.send_json(
                {"op": 0, "t": "MESSAGE_CREATE", "s": sequence, "d": data}
            )

    async for frame in socket:
        op = json.loads(frame.data)["op"]
        if op == 1:
            await socket.send_json({"op": 11})
        elif op == 2:
            ready = {
                "v": 10,
                "user": BOT,
                "guilds": [],
                "session_id": "s",
                "resume_gateway_url": f"ws://{request.host}/gateway",
                "application": {"id": "999", "flags": 0},
            }
            await socket.send_json({"op": 0, "t": "READY", "s": 1, "d": ready})
            pump = asyncio.create_task(deliver())
    if pump:
        pump.cancel()
    return socket


async def main() -> None:
    app = web.Application()
    app.router.add_post("/inject", inject)
    app.router.add_get("/sent", lambda request: _ok(web.json_response(sent)))
    app.router.add_get("/photo.png", lambda request: _ok(web.Response(body=PHOTO)))
    app.router.add_get("/file/{tail:.*}", lambda request: _ok(web.Response(body=PHOTO)))
    app.router.add_post("/bot{token}/{method}", telegram)
    app.router.add_get("/gateway", gateway)
    app.router.add_route("*", "/api/v10/{path:.*}", discord_rest)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    print(runner.addresses[0][1], flush=True)
    await asyncio.Event().wait()


async def _ok(response: web.Response) -> web.Response:
    return response


if __name__ == "__main__":
    asyncio.run(main())
