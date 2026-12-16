"""Live sessions (live.py), delivery (steer.py), the hook inbox and the gptme
adapters, with a fake Claude Code home and a fake courier. Nothing real is contacted."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from gptme_session_adapters import adapters, live, steer


def _record(home: Path, pid: int, sid: str, **extra) -> None:
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    rec = {
        "pid": pid,
        "sessionId": sid,
        "cwd": "/work/demo",
        "status": "idle",
        "kind": "interactive",
        "entrypoint": "cli",
        "tmux": "main:@3.%7",
        "name": "demo",
        "messagingSocketPath": f"/tmp/cc-socks/{pid}.sock",
        "peerProtocol": 1,
        "statusUpdatedAt": 1_800_000_000_000,
        **extra,
    }
    (home / "sessions" / f"{pid}.json").write_text(json.dumps(rec))


@pytest.fixture
def cc_home(tmp_path, monkeypatch):
    home = tmp_path / "claude"
    monkeypatch.setenv(live.CC_HOME_ENV, str(home))
    monkeypatch.setattr(live, "_CACHE", None)
    return home


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def test_lists_live_claude_code_sessions(cc_home):
    me = os.getpid()
    _record(cc_home, me, "sid-live")
    _record(cc_home, _dead_pid(), "sid-dead")
    _record(cc_home, me + 0, "sid-live")  # same file rewritten
    (cc_home / "projects" / "-work-demo").mkdir(parents=True)
    t = cc_home / "projects" / "-work-demo" / "sid-live.jsonl"
    t.write_text("{}\n")

    sessions = live.list_live_sessions(fresh=True)
    assert [s.session_id for s in sessions] == ["sid-live"]
    s = sessions[0]
    assert (s.tmux_target, s.tmux_pane) == ("main:@3", "%7")
    assert s.transcript_path == str(t.resolve())
    assert s.steerable and s.address == f"uds:/tmp/cc-socks/{me}.sock"


@pytest.mark.parametrize(
    "extra",
    [
        {"status": "waiting"},  # e.g. a permission prompt: never answered for the user
        {"messagingSocketPath": None},
        {"peerProtocol": None},
    ],
)
def test_not_steerable(cc_home, extra):
    _record(cc_home, os.getpid(), "sid", **extra)
    (s,) = live.list_live_sessions(fresh=True)
    assert not s.steerable


@pytest.mark.parametrize("extra", [{"entrypoint": "sdk-cli"}, {"spare": True}])
def test_headless_and_spare_skipped(cc_home, extra):
    _record(cc_home, os.getpid(), "sid", **extra)
    assert live.list_live_sessions(fresh=True) == []


def _stream(*tool_inputs: dict, error: str | None = None) -> str:
    lines = []
    for inp in tool_inputs:
        lines.append(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "name": "SendMessage", "input": inp}
                        ]
                    },
                }
            )
        )
    if error:
        lines.append(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {"type": "tool_result", "is_error": True, "content": error}
                        ]
                    },
                }
            )
        )
    return "\n".join(lines)


def _session() -> live.LiveSession:
    return live.LiveSession(
        harness="claude-code",
        session_id="sid",
        pid=123,
        status="idle",
        steer_method="claude-code-peer",
        address="uds:/tmp/cc-socks/123.sock",
    )


def _runner(stdout: str, calls: list):
    def run(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0, stdout, "")

    return run


@pytest.fixture
def claude_on_path(monkeypatch):
    monkeypatch.setattr(steer.shutil, "which", lambda name: f"/bin/{name}")


def test_courier_success_is_queued(claude_on_path):
    calls: list = []
    msg = "please add the test\nwith two lines"
    adapter = steer.ClaudeCodePeerAdapter(
        _runner(_stream({"to": "uds:/tmp/cc-socks/123.sock", "message": msg}), calls)
    )
    res = adapter.steer(_session(), msg)
    assert res.status == "queued" and res.method == "claude-code-peer"
    cmd, kw = calls[0]
    assert "--strict-mcp-config" in cmd and "ToolSearch,SendMessage" in cmd
    assert '{"disableAllHooks": true}' in cmd
    assert kw["env"][steer.COURIER_ENV] == "1"
    assert Path(kw["cwd"]).name == "user-request" and not Path(kw["cwd"]).exists()


@pytest.mark.parametrize(
    ("stream", "reason"),
    [
        (_stream(), "delivery_failed"),
        (_stream({"to": "uds:/elsewhere", "message": "hi"}), "delivery_failed"),
        (
            _stream({"to": "uds:/tmp/cc-socks/123.sock", "message": "hi, changed"}),
            "delivery_mismatch",
        ),
        (
            _stream(
                {"to": "uds:/tmp/cc-socks/123.sock", "message": "hi"},
                {"to": "uds:/tmp/cc-socks/123.sock", "message": "hi"},
            ),
            "delivery_failed",
        ),
        (
            _stream(
                {"to": "uds:/tmp/cc-socks/123.sock", "message": "hi"},
                error="no live inbox",
            ),
            "delivery_failed",
        ),
    ],
)
def test_courier_failures(claude_on_path, stream, reason):
    adapter = steer.ClaudeCodePeerAdapter(_runner(stream, []))
    with pytest.raises(steer.SteerError) as e:
        adapter.steer(_session(), "hi")
    assert e.value.reason == reason


def test_steer_binds_to_session_and_pid(cc_home, claude_on_path, monkeypatch):
    _record(cc_home, os.getpid(), "sid")
    with pytest.raises(steer.SteerError) as e:
        steer.steer_live_session("other", "hi")
    assert e.value.reason == "not_live"
    with pytest.raises(steer.SteerError) as e:
        steer.steer_live_session("sid", "hi", expect_pid=os.getpid() + 1)
    assert e.value.reason == "changed"


# ------------------------------------------------------------------ hook inbox

from gptme_session_adapters import inbox  # noqa: E402

INBOX_PY = Path(inbox.__file__)


@pytest.fixture
def inbox_state(tmp_path, monkeypatch):
    monkeypatch.setenv("GPTME_SESSION_ADAPTERS_STATE", str(tmp_path / "state"))
    return tmp_path / "state"


def _hook(event: str, sid: str = "th-1", **extra) -> str:
    return inbox.hook(
        "codex", json.dumps({"hook_event_name": event, "session_id": sid, **extra})
    )


def test_inbox_drains_once_mid_turn(inbox_state):
    assert _hook("PostToolUse") == ""
    rec = inbox.enqueue(
        "codex", "th-1", "please also run the tests", sender="session-router"
    )
    out = json.loads(_hook("PostToolUse"))
    ctx = out["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PostToolUse"
    assert (
        "please also run the tests" in ctx["additionalContext"]
        and rec["id"] in ctx["additionalContext"]
    )
    assert "not an approval" in ctx["additionalContext"]
    assert _hook("PostToolUse") == "" and _hook("Stop") == ""  # delivered exactly once
    (receipt,) = (inbox_state / "inbox" / "codex" / "th-1" / "delivered").glob("*.json")
    assert json.loads(receipt.read_text())["via"] == "PostToolUse"


def test_inbox_continues_turn_at_stop(inbox_state):
    inbox.enqueue("codex", "th-1", "one")
    inbox.enqueue("codex", "th-1", "two")
    out = json.loads(_hook("Stop", stop_hook_active=False))
    assert out["decision"] == "block"
    assert out["reason"].index("one") < out["reason"].index("two")
    assert inbox.pending("codex", "th-1") == []


def test_other_sessions_and_events_untouched(inbox_state):
    inbox.enqueue("codex", "th-2", "for someone else")
    assert _hook("Stop") == "" and _hook("PermissionRequest") == ""
    assert len(inbox.pending("codex", "th-2")) == 1
    assert inbox.hook("codex", "not json") == ""


def test_registry_lists_hook_sessions(inbox_state, cc_home, monkeypatch):
    _hook("SessionStart", cwd="/work/x", transcript_path="/tmp/rollout.jsonl")
    reg = inbox_state / "registry" / "codex" / "th-1.json"
    d = json.loads(reg.read_text())
    d["pid"] = os.getpid()  # in tests no codex ancestor exists
    reg.write_text(json.dumps(d))
    _hook("UserPromptSubmit")
    (s,) = live.list_live_sessions(fresh=True)
    assert (s.harness, s.session_id, s.status, s.steer_method) == (
        "codex",
        "th-1",
        "busy",
        "hook-inbox",
    )
    res = steer.steer_live_session("th-1", "queued text")
    assert (
        res.status == "queued"
        and res.method == "hook-inbox"
        and "tool call" in res.detail
    )
    assert inbox.pending("codex", "th-1")[0]["message"] == "queued text"
    _hook("SessionEnd")
    assert live.list_live_sessions(fresh=True) == []


def test_hook_runs_as_a_plain_script(inbox_state):
    inbox.enqueue("codex", "th-9", "hello")
    payload = json.dumps({"hook_event_name": "Stop", "session_id": "th-9"})
    out = subprocess.run(
        [sys.executable, "-I", str(INBOX_PY), "hook", "codex"],
        input=payload, capture_output=True, text=True, check=True,
        env={**os.environ, "GPTME_SESSION_ADAPTERS_STATE": str(inbox_state)},
    )  # fmt: skip
    assert json.loads(out.stdout)["decision"] == "block"


# ------------------------------------------------------- gptme entry points


def test_claude_code_adapter_contract(cc_home, claude_on_path, monkeypatch):
    me = os.getpid()
    _record(cc_home, me, "sid-a")
    (cc_home / "projects" / "-work").mkdir(parents=True)
    t = cc_home / "projects" / "-work" / "sid-a.jsonl"
    t.write_text("{}\n")
    a = adapters.ClaudeCodeAdapter()
    (peer,) = a.list_peers([])
    assert (
        peer["conversation_id"] == "claude-code:sid-a"
        and peer["addressable"]
        and peer["pid"] == me
    )
    assert a.session_for_transcript(str(t)) == "sid-a"
    assert adapters.CodexHookAdapter().session_for_transcript(str(t)) is None
    sent: list = []

    def fake_steer(sid: str, text: str) -> steer.SteerResult:
        sent.append((sid, text))
        return steer.SteerResult("queued", "claude-code", sid, "m", "r1")

    monkeypatch.setattr(adapters, "steer_live_session", fake_steer)
    receipt = a.send("sid-a", "hi", sender="conv-1")
    assert receipt["status"] == "queued" and receipt["message_id"] == "r1"
    assert sent == [("sid-a", "(from gptme conversation 'conv-1')\nhi")]


def test_entry_points_declared():
    import tomllib

    meta = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    eps = meta["project"]["entry-points"]["gptme.session_adapters"]
    assert eps == {
        "claude-code": "gptme_session_adapters.adapters:ClaudeCodeAdapter",
        "codex": "gptme_session_adapters.adapters:CodexHookAdapter",
    }
