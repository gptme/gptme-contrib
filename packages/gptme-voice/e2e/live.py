"""Paid, opt-in call from a trusted client. Keep credentials outside Docker."""

import argparse
import asyncio
import base64
import contextlib
import json
import os
import sys
import time
from pathlib import Path

import httpx
from websockets.asyncio.client import connect

VOICE = "gpt-realtime-2.1"
TEXT = "gpt-6.2-sol"


async def stop_driver(proc, grace=2):
    """Bound even a hung SSH/Docker client, draining its stdout during teardown."""
    proc.stdin.close()
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.communicate(), timeout=grace)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await asyncio.wait_for(proc.communicate(), timeout=grace)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--direct",
        action="store_true",
        help="use session tools rather than the bound lookup",
    )
    parser.add_argument(
        "--ssh", help="trusted host with the test image, otherwise run Docker here"
    )
    args = parser.parse_args()
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        parser.error("set OPENAI_API_KEY in the client environment")
    headers = {"Authorization": "Bearer " + key}
    script = Path(__file__).with_name("run.sh")
    flags = ["--live"] + (["--direct"] if args.direct else [])
    if args.ssh:
        # Only send the checked-in run command, not the environment or an API key.
        import shlex

        cmd = [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "--",
            args.ssh,
            shlex.join(
                ["bash", "-c", script.read_text(encoding="utf-8"), "run.sh", *flags]
            ),
        ]
    else:
        cmd = [str(script), *flags]
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("HOME", "PATH", "SSH_AUTH_SOCK", "USER", "LANG")
    }
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env=env,
        limit=4000000,
    )
    started = time.monotonic()

    def note(*args):
        print(f"{time.monotonic() - started:.1f}s", *args, flush=True)

    async def write(kind, data):
        proc.stdin.write(json.dumps([kind, data]).encode() + b"\n")
        await proc.stdin.drain()

    async def receive(ws):
        async for raw in ws:
            event = json.loads(raw)
            kind = event["type"]
            if kind in (
                "session.updated",
                "input_audio_buffer.speech_started",
                "input_audio_buffer.speech_stopped",
                "response.done",
                "response.function_call_arguments.done",
                "error",
                "response.output_audio_transcript.done",
                "conversation.item.input_audio_transcription.completed",
            ):
                note(
                    kind,
                    event.get("name", ""),
                    event.get("error", {}).get("code", ""),
                    event.get("response", {}).get("status", ""),
                )
            if kind == "conversation.item.input_audio_transcription.completed":
                text = event.get("transcript", "").lower()
                note(
                    "recognized test words",
                    [
                        w
                        for w in ("amber", "read", "draft", "green", "light")
                        if w in text
                    ],
                )
            await write("ws", raw)

    async def lookup(body):
        note(
            "model request",
            body["model"] if body["model"].startswith("gpt-") else "other",
            len(json.dumps(body)),
            len(body.get("tools", [])),
        )
        if body["model"] != TEXT or len(json.dumps(body)) > 160000:
            raise ValueError("unexpected lookup")
        if any(t.get("type") != "function" for t in body.get("tools", [])):
            raise ValueError("unexpected tool")
        body.update(store=False, max_output_tokens=1400)
        async with httpx.AsyncClient(timeout=28, trust_env=False) as client:
            async with client.stream(
                "POST",
                "https://api.openai.com/v1/responses",
                headers=headers,
                json=body,
            ) as r:
                data = await r.aread()
                note(
                    "lookup",
                    r.status_code,
                    r.headers.get("content-type"),
                    len(data),
                    "stream" if b"response.created" in data else "not stream",
                    "complete" if b"response.completed" in data else "not complete",
                )
                header = f"HTTP/1.1 {r.status_code} {r.reason_phrase}\r\nContent-Type: {r.headers['content-type']}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n"
                await write("http", base64.b64encode(header.encode() + data).decode())

    ws = None
    n = responses = 0
    tasks = []
    seen = set()
    try:
        async with asyncio.timeout(155):
            while line := await proc.stdout.readline():
                for task in tasks:
                    if task.done():
                        task.result()
                kind, data = json.loads(line)
                if kind == "ws":
                    if ws is None:
                        ws = await connect(
                            "wss://api.openai.com/v1/realtime?model=" + VOICE,
                            additional_headers=headers,
                            proxy=None,
                        )
                        tasks.append(asyncio.create_task(receive(ws)))
                    event = json.loads(data)
                    if event["type"] == "session.update":
                        event["session"]["max_output_tokens"] = 512
                        data = json.dumps(event)
                    if event["type"] == "response.create":
                        responses += 1
                        if responses > 8:
                            raise ValueError("response budget")
                    await ws.send(data)
                elif kind == "lookup":
                    if args.direct:
                        raise ValueError("unexpected secondary lookup")
                    n += 1
                    if json.dumps(data, sort_keys=True) in seen:
                        note("repeated request, stop")
                        raise ValueError("repeated request")
                    seen.add(json.dumps(data, sort_keys=True))
                    if n > 7:
                        raise ValueError("lookup budget")
                    tasks.append(asyncio.create_task(lookup(data)))
            return await proc.wait()
    finally:
        note("lookup requests", n)
        for task in tasks:
            task.cancel()
        try:
            if ws:
                await asyncio.wait_for(ws.close(), timeout=2)
        finally:
            await stop_driver(proc)


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception as exc:
        import traceback

        print(
            "Live driver failed:",
            type(exc).__name__,
            [
                (Path(t.filename).name, t.lineno)
                for t in traceback.extract_tb(exc.__traceback__)
            ],
            file=sys.stderr,
        )
        sys.exit(1)
