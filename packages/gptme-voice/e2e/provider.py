"""Deterministic provider double, or bridge to the bounded live driver."""

import base64
import json
import re
from array import array

from websockets.asyncio.server import serve

TASKS = [
    "List live peers with list_peers, read the amber session with read_chat and report its badge. Do not send.",
    "Confirmed: use send_peer_message to queue exactly green light to amber only with steer=False.",
]


def scripted(messages, model):
    start = max(
        (
            i
            for i, m in enumerate(messages)
            if m.role == "user" and "[Voice call lookup]" in m.content
        ),
        default=-1,
    )
    if start < 0:
        return "Ready."
    tail = "\n".join(m.content for m in messages[start + 1 :])
    if "Confirmed" in messages[start].content:
        if "send_peer_message(" in tail:
            return "Check the queue."
        code = 'send_peer_message("amber", "green light", steer=False)'
    elif "list_peers(" not in tail:
        code = "list_peers()"
    elif "read_chat(" not in tail:
        if "conversation_id" not in tail or "amber" not in tail:
            return "Peer discovery failed."
        code = 'read_chat("amber")'
    else:
        match = re.search(r"badge is (\w+)", tail)
        return "Badge " + match[1] if match else "Badge missing."
    return f"```chats\n{code}\n```"


async def offline(ws):
    """Trigger on two distinct non-silent microphone turns, not on a timer."""

    async def send(kind, **fields):
        await ws.send(json.dumps(dict(type=kind, **fields)))

    async def invoke(name, id_, args):
        await send("response.created", response={})
        await send(
            "response.function_call_arguments.done",
            name=name,
            call_id=id_,
            arguments=json.dumps(args),
        )
        await send("response.done", response=dict(status="completed"))

    direct = False
    title = None
    turn = 0
    speaking = pending = False
    silence = 0
    async for raw in ws:
        event = json.loads(raw)
        kind = event["type"]
        if kind == "session.update":
            direct = "session_list" in [t["name"] for t in event["session"]["tools"]]
            await send("session.updated", session=event["session"])
        elif kind == "input_audio_buffer.append" and not pending and turn < len(TASKS):
            pcm = base64.b64decode(event["audio"])
            if max(array("h", pcm), default=0) > 400:
                speaking = True
                silence = 0
            elif speaking:
                silence += len(pcm)
                if silence > 24000:
                    pending, speaking = True, False
                    task = TASKS[turn]
                    await send(
                        "conversation.item.input_audio_transcription.completed",
                        transcript=task,
                        item_id=f"u{turn}",
                    )
                    if not direct:
                        await invoke("subagent", f"t{turn}", dict(task=task))
                    elif turn == 0:
                        await invoke("session_list", "list", {})
                    else:
                        await invoke(
                            "session_draft",
                            "draft",
                            dict(title=title, message="green light"),
                        )
        elif event.get("item", {}).get("type") == (
            "function_call_output" if direct else "message"
        ):
            # Bound lookups are asynchronous. The tool output itself is just a
            # task receipt; speak only once the bridge injects a result.
            if direct:
                output = event["item"]["output"]
            else:
                output = event["item"]["content"][0]["text"]
                if not output.startswith("[Subagent result]:"):
                    continue
            if direct and event["item"]["call_id"] == "list":
                sessions = json.loads(output)["sessions"]
                if len(sessions) != 5:
                    raise RuntimeError("wrong scope")
                title = next(s["title"] for s in sessions if s["title"] == "Amber")
                await invoke("session_read", "read", dict(title=title))
                continue
            match = re.search(r"(?:Badge |badge is )(\w+)", output)
            reply = "Badge " + match[1] if match else "Check the queue."
            await send("response.created", response={})
            await send(
                "response.output_audio.delta",
                delta=base64.b64encode(b"\x00\x10\x00\xf0" * 2400).decode(),
            )
            await send("response.output_audio_transcript.done", transcript=reply)
            await send("response.output_audio.done")
            await send("response.done", response=dict(status="completed"))
            turn += 1
            pending = False


async def start(live):
    if live:
        from transport import start_live

        return await start_live()
    return await serve(offline, "127.0.0.1", 9310)


if __name__ == "__main__":
    import sys

    if sys.argv.pop(1) == "sidecar":
        from gptme_voice.realtime.openai_client import OpenAIRealtimeClient
        from gptme_voice.realtime.server import main

        OpenAIRealtimeClient.WS_URL = "ws://127.0.0.1:9310"
    else:
        from gptme.llm import llm_mock, llm_openai

        llm_openai.OPENAI_DEFAULT_BASE_URL = "http://127.0.0.1:9311/v1"
        from gptme.server.cli import main

        llm_mock._generate = scripted
    main()
