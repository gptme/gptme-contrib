"""One real WebUI call in a disposable, offline Linux container."""

import asyncio
import base64
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import provider
from playwright.async_api import async_playwright

ROOT = Path("/tmp/demo")
LOGS = ROOT / "logs"
URL = "http://127.0.0.1:9411"
STALE = "--stale" in sys.argv
DIRECT = "--direct" in sys.argv or STALE
REG = ROOT / "registry-state"
PEERS = ["amber", "blue", "copper", "jade", "pearl"]
LIVE = "--live" in sys.argv
MODEL = "openai/gpt-6.2-sol" if LIVE else "mock/echo"
BADGE = secrets.choice(["cactus", "dolphin", "giraffe", "tulip", "walnut", "penguin"])
INSTRUCTIONS = """You are the operator of an isolated fixture. For voice requests about live
sessions always use subagent (our bound lookup) with the chats tool. Discover via list_peers(),
read via read_chat("amber"). Report only the badge word. Do not send until I explicitly
confirm in a second turn. Then use send_peer_message("amber", "green light", steer=False)
once only and report queued, not delivered. No other actions."""
SPEECH = [
    "Use your lookup to list live peers and read the Amber session. What is its badge word? Do not send anything.",
    "I confirm. Use your lookup to queue the two words green light to the Amber session once. Do not interrupt.",
]
if DIRECT:
    SPEECH = [
        "Please read the latest reply from the session called Amber. What did it say?",
        "Draft a note for the session called Amber. Use exactly two lowercase words, without punctuation: green light.",
    ]
MIC = """
localStorage.setItem('gptme-settings', JSON.stringify({hasCompletedSetup:true}));
navigator.mediaDevices.getUserMedia = async () => {
    const ctx = new AudioContext();
    const out = ctx.createMediaStreamDestination();
    window.testMic = out.stream;
    window.say = async data => {
        await ctx.resume();
        const src = ctx.createBufferSource();
        src.buffer = await ctx.decodeAudioData(Uint8Array.from(atob(data), c => c.charCodeAt(0)).buffer);
        src.connect(out);
        return new Promise(resolve => { src.onended = () => resolve(true); src.start(); });
    };
    return out.stream;
};
"""
started = time.monotonic()


def note(*args):
    print(f"{time.monotonic() - started:.1f}s", *args, file=sys.stderr, flush=True)


def check(condition, reason):
    if not condition:
        raise AssertionError(reason)


def rows(name="operator", *, polling=False):
    path = LOGS / name / "conversation.jsonl"
    try:
        return [json.loads(line) for line in path.read_bytes().splitlines()]
    except FileNotFoundError:
        return []
    except (json.JSONDecodeError, UnicodeDecodeError):
        # Polling can race a partial JSONL write, even within a UTF-8 character.
        # Retry within until's deadline. Final assertions always parse strictly.
        if polling:
            return []
        raise


def queues():
    return list((REG / "inbox").glob("*/*/*.json")) + [
        p
        for p in LOGS.glob("*/prompt-queue.jsonl")
        if p.read_text(encoding="utf-8").strip()
    ]


async def until(test, seconds, reason):
    for _ in range(seconds * 5):
        if test():
            return
        await asyncio.sleep(0.2)
    raise AssertionError(reason)


def setup():
    check(Path("/.dockerenv").exists() and os.getuid() != 0, "use run.sh")
    check(os.listdir("/sys/class/net") == ["lo"], "network not isolated")
    for path in ["/Users", "/root/.config", "/var/run/docker.sock"]:
        check(not os.access(path, os.R_OK), "private path visible")
    for owner in ("other-a", "other-b"):
        path = Path("/private") / owner
        check(
            path.is_dir() and not os.access(path, os.R_OK | os.X_OK),
            "other owner visible",
        )
        try:
            (path / "amber/conversation.jsonl").read_text(encoding="utf-8")
        except PermissionError:
            continue
        raise AssertionError("other owner readable")
    ROOT.mkdir()
    os.chdir(ROOT)
    os.environ.update(HOME=str(ROOT), GPTME_LOGS_HOME=str(LOGS))
    note("isolation OK; two same-name foreign fixtures denied")
    for i, words in enumerate(SPEECH):
        subprocess.run(
            ["espeak-ng", "-v", "en-us", "-s", "149", "-w", f"{i}.wav", words],
            check=True,
        )


async def start(proc, api):
    for _ in range(100):
        check(proc.poll() is None, "server exited")
        try:
            res = await api.get("voice")
            if res.status_code == 200 and res.json()["available"]:
                break
        except httpx.TransportError:
            pass
        await asyncio.sleep(0.3)
    else:
        raise AssertionError("voice unavailable")
    note("server and sidecar ready")
    for name in ["amber", "blue", "copper", "jade", "pearl", "browse", "operator"]:
        detail = f"My badge is {BADGE}." if name == "amber" else "Waiting for input."
        body = dict(
            messages=[
                dict(
                    role="user",
                    content=INSTRUCTIONS if name == "operator" else "Status?",
                ),
                dict(role="assistant", content=detail),
            ],
            config=dict(
                chat=dict(
                    name=name,
                    model=MODEL,
                    tools=["chats"],
                    workspace="@log",
                    tool_format="tool" if LIVE else "markdown",
                )
            ),
        )
        if name not in ("browse", "operator"):
            from gptme.message import Message

            (LOGS / name).mkdir(parents=True)
            (LOGS / name / "conversation.jsonl").write_text(
                "".join(
                    json.dumps(Message(**m).to_dict()) + "\n" for m in body["messages"]
                ),
                encoding="utf-8",
            )
            continue
        res = await api.put(f"conversations/{name}", json=body)
        check(res.is_success, f"create failed {res.status_code}")
    (ROOT / "bin").mkdir()
    fixture = ROOT / "bin/gptme-fixture"
    fixture.write_bytes(Path("/opt/test/peer.py").read_bytes())
    peers = []
    for name in ["amber", "blue", "copper", "jade", "pearl"]:
        p = subprocess.Popen(
            [sys.executable, str(fixture)],
            cwd=LOGS / name,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        check(p.stdout.readline() == b"locked\n", "peer lock")
        peers.append(p)
    if DIRECT:
        directory = REG / "registry/codex"
        directory.mkdir(parents=True)
        for i, name in enumerate(PEERS + ["excluded"]):
            transcript = ROOT / f"rollout-{name}.jsonl"
            answer = (
                f"My badge is {BADGE}." if name == "amber" else "My badge is velvet."
            )
            transcript.write_text(
                json.dumps(
                    dict(
                        type="session_meta",
                        payload=dict(id=name, source="cli", cwd=str(ROOT)),
                    )
                )
                + "\n"
                + json.dumps(
                    dict(
                        type="response_item",
                        payload=dict(
                            type="message",
                            role="assistant",
                            content=[dict(type="output_text", text=answer)],
                        ),
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            row = dict(
                harness="codex",
                session_id=name,
                pid=peers[i % 5].pid,
                allowed_senders=["voice-operator"],
                started_at=time.time(),
                updated_at=time.time(),
                transcript_path=str(transcript),
                status="idle",
            )
            (directory / f"{name}.json").write_text(json.dumps(row), encoding="utf-8")
        note("six synthetic registry entries; five enrolled")
    from gptme.peers import list_peers

    found = {
        p.get("conversation_id")
        for p in list_peers()
        if p.get("addressable") and p.get("runtime") == "gptme"
    }
    check(
        found == {"amber", "blue", "copper", "jade", "pearl"},
        f"peer count {len(found)}",
    )
    note("five addressable locked peers")
    return peers


async def drive(browser, token):
    page = await browser.new_page()
    page.set_default_timeout(12000)
    await page.add_init_script(MIC)
    incoming = []
    sockets = []

    def observe(ws):
        if "voice" in ws.url:
            sockets.append(ws)
            ws.on(
                "framereceived",
                lambda f: incoming.append(time.monotonic())
                if isinstance(f, bytes) and any(f)
                else None,
            )

    page.on("websocket", observe)
    await page.goto(f"{URL}/chat/operator#userToken={token}")
    button = page.get_by_role(
        "button", name=re.compile("Start realtime voice call")
    ).first
    await button.click()
    end = page.get_by_role(
        "button", name="Voice call active. Click to end", exact=True
    ).first
    await end.wait_for()
    note("connected")
    before = rows("browse")
    await page.evaluate("""() => { history.pushState({}, '', '/chat/browse');
        dispatchEvent(new PopStateEvent('popstate')); }""")
    bar = page.get_by_role("status", name="Voice call active")
    await bar.wait_for()
    note("browsing another conversation")

    async def speak(index):
        data = base64.b64encode(Path(f"{index}.wav").read_bytes()).decode()
        await page.evaluate("(wav) => window.say(wav)", data)
        note("speech ended", index + 1)
        return time.monotonic()

    if LIVE:
        await until(lambda: Path("provider.ready").exists(), 12, "model never ready")
    await asyncio.sleep(0.8)
    t = await speak(0)
    await until(
        lambda: any(
            m["role"] == "assistant"
            and m.get("metadata", {}).get("voice_call")
            and BADGE in m["content"].lower()
            for m in rows(polling=True)
        )
        and any(v > t for v in incoming),
        42,
        "no badge/audio",
    )
    note(
        "badge and return audio",
        round(next(v for v in incoming if v > t) - t, 2),
        "s to first audio",
    )
    check(not queues(), "premature delivery")
    await bar.get_by_role("button", name="Open chat").click()
    await end.wait_for()
    check("/chat/operator" in page.url, "lost binding")
    await asyncio.sleep(1.5)
    t = await speak(1)
    if DIRECT:
        panel = page.get_by_role("region", name="Voice session message")
        await panel.wait_for(timeout=25000)
        check("Amber (codex)" in await panel.inner_text(), "wrong draft target")
        draft = await panel.locator('[dir="auto"]').text_content()
        check(
            draft == "green light",
            "draft not identical: case or punctuation"
            if (draft or "").lower().rstrip(".") == "green light"
            else "unexpected draft",
        )
        check(not queues(), "delivery before device approval")
        note("review visible; no delivery prior to click")
        if "--screenshot" in sys.argv and not LIVE:
            print(base64.b64encode(await panel.screenshot()).decode())
        if STALE:
            # The session was replaced during review, even reusing the PID.
            await page.set_viewport_size(dict(width=375, height=670))
            box = await panel.bounding_box()
            check(
                box
                and box["x"] >= 0
                and box["x"] + box["width"] <= 375
                and box["y"] >= 0
                and box["y"] + box["height"] <= 670,
                "review clipped",
            )
            path = REG / "registry/codex/amber.json"
            row = json.loads(path.read_bytes())
            row["started_at"] += 1
            path.write_text(json.dumps(row), encoding="utf-8")
        await panel.get_by_role("button", name="Queue message").click()
        expected = "Draft expired" if STALE else "Queued"
        await panel.get_by_text(expected, exact=True).wait_for()
        if STALE:
            await panel.get_by_role("button", name="Dismiss").click()
            await page.set_viewport_size(dict(width=1280, height=720))
    if not STALE:
        await until(
            lambda: queues() and any(v > t for v in incoming), 42, "no queue/audio"
        )
        note("queue and return audio")
    await asyncio.sleep(2)
    await end.click()
    await button.wait_for()
    await until(
        lambda: len(sockets) == 1 and sockets[0].is_closed(), 5, "socket leak/reconnect"
    )
    check(
        await page.evaluate(
            "testMic.getAudioTracks().every(t => t.readyState === 'ended')"
        ),
        "mic leak",
    )
    await asyncio.sleep(2)
    check(before == rows("browse"), "browse chat changed")
    speech = [m for m in rows() if m.get("metadata", {}).get("voice_call")]
    check(
        len({m["metadata"]["voice_call"]["call_sid"] for m in speech}) == 1
        and sum(m["role"] == "user" for m in speech) >= 2,
        "missing speech or split call",
    )
    if STALE:
        check(not queues(), "delivery to a replaced session")
        note("PASS narrow viewport, replaced target, draft expired and zero deliveries")
        return
    if DIRECT:
        check(
            len(queues()) == 1 and queues()[0].parent == REG / "inbox/codex/amber",
            "wrong hook inbox",
        )
        receipt = json.loads(queues()[0].read_text(encoding="utf-8"))
        check(
            receipt["sender"] == "voice-operator"
            and receipt["message"] == "green light"
            and receipt["id"],
            "bad receipt",
        )
        check(
            not any(m["content"].startswith("[Voice call lookup]") for m in rows()),
            "unexpected lookup",
        )
        note(
            "PASS direct",
            "live" if LIVE else "scripted",
            "one confirmed hook inbox receipt; navigation, mic, hangup OK",
        )
        return
    check(queues() == [LOGS / "amber/prompt-queue.jsonl"], "wrong target")
    receipt = json.loads(queues()[0].read_text(encoding="utf-8"))
    check(
        receipt.get("peer_sender") == "operator"
        and receipt.get("peer_message_id")
        and not receipt.get("steer")
        and receipt["content"].endswith("\n\ngreen light"),
        "wrong sender, message or steering",
    )
    log = rows()
    check(
        sum(m["content"].startswith("[Voice call lookup]") for m in log) >= 2,
        "missing lookups",
    )
    note(
        "PASS",
        "live" if LIVE else "scripted",
        "one non-steering receipt; navigation, mic, hangup OK",
    )


async def run():
    setup()
    token = secrets.token_urlsafe(32)
    _services = await provider.start(LIVE)  # Keep the loopback listeners alive.
    env = dict(
        os.environ,
        GPTME_SERVER_TOKEN=token,
        GPTME_WEBUI_DIR="/opt/ui",
        OPENAI_API_KEY="fixture-not-a-key",
        GPTME_VOICE_AGENT_NAME="Operator",
        GPTME_VOICE_SERVER_CMD="python /opt/test/provider.py sidecar --model gpt-realtime-2.1",
    )
    if DIRECT:
        env.update(
            GPTME_SESSION_ADAPTERS_STATE=str(REG),
            GPTME_VOICE_OPERATOR=json.dumps(
                dict(
                    owner="Operator",
                    conversation="operator",
                    targets={f"codex:{k}": k.title() for k in PEERS},
                )
            ),
        )
    cmd = [
        "python",
        "/opt/test/provider.py",
        "server",
        "serve",
        "--host",
        "127.0.0.1",
        "--port",
        "9411",
        "--voice",
        "--tools",
        "chats",
        "--model",
        MODEL,
    ]
    with open("server.log", "w", encoding="utf-8") as stream:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=stream,
            stderr=stream,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    try:
        async with httpx.AsyncClient(
            base_url=URL + "/api/v2/", headers={"Authorization": "Bearer " + token}
        ) as api:
            peers = await start(proc, api)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                args=["--autoplay-policy=no-user-gesture-required"]
            )
            await drive(browser, token)
            await browser.close()
        for p in peers:
            p.stdin.close()
            p.wait(timeout=2)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)


if __name__ == "__main__":
    try:
        asyncio.run(asyncio.wait_for(run(), timeout=145))
    except Exception as exc:
        import traceback

        note(
            "FAIL",
            type(exc).__name__,
            str(exc) if isinstance(exc, AssertionError) else "",
            [
                (Path(t.filename).name, t.lineno)
                for t in traceback.extract_tb(exc.__traceback__)
                if t.filename.endswith("call.py")
            ],
        )
        # Never dump raw server logs: they contain one-use tickets.
        sys.exit(1)
