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
def cc_home(isolated_paths):
    return live.claude_home()


def test_state_is_isolated(isolated_paths):
    """Guard: no test may resolve the real state dir or Claude home."""
    from pathlib import Path as _Path

    from gptme_session_adapters import inbox

    for path in (inbox.state_root(), live.claude_home(), _Path.home()):
        assert isolated_paths in path.parents, path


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


OK_RESULT = {"success": True, "message": "sent", "msg_id": "cc-msg-1"}


def _stream(
    *tool_inputs: dict, result: object = OK_RESULT, error: str | None = None
) -> str:
    """A stream-json run: one SendMessage call per input, and for the first
    call either a result (a dict, sent as Claude Code's JSON text block; None
    for no result) or an error result."""
    lines = []
    for n, inp in enumerate(tool_inputs):
        lines.append(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": f"t{n}",
                                "name": "SendMessage",
                                "input": inp,
                            }
                        ]
                    },
                }
            )
        )
    if tool_inputs and (error or result is not None):
        block: dict = {"type": "tool_result", "tool_use_id": "t0"}
        if error:
            block.update(is_error=True, content=error)
        else:
            block["content"] = [{"type": "text", "text": json.dumps(result)}]
        lines.append(json.dumps({"type": "user", "message": {"content": [block]}}))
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
    assert res.receipt == "cc-msg-1"  # Claude Code's own message id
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
        # The right call alone is not proof: Claude Code must confirm it.
        (
            _stream({"to": "uds:/tmp/cc-socks/123.sock", "message": "hi"}, result=None),
            "delivery_failed",
        ),
        (
            _stream(
                {"to": "uds:/tmp/cc-socks/123.sock", "message": "hi"},
                result={"success": False, "message": "no inbox"},
            ),
            "delivery_failed",
        ),
        (
            _stream(
                {"to": "uds:/tmp/cc-socks/123.sock", "message": "hi"},
                result={"note": "?"},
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
def inbox_state(isolated_paths):
    return inbox.state_root()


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
    assert "untrusted peer" in ctx["additionalContext"]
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


# ----------------------------------------------- inbox: budget, policy, format


def _queued_file(harness: str, sid: str, rec: dict) -> Path:
    box = inbox.state_root() / "inbox" / harness / sid
    box.mkdir(parents=True, exist_ok=True)
    f = box / f"{len(list(box.glob('*.json'))):03d}-{rec.get('id', 'm-x')}.json"
    f.write_text(json.dumps(rec))
    return f


def test_drain_moves_only_what_it_injects(inbox_state):
    """Messages that do not fit this hook call stay queued (none are lost)."""
    big = "x" * 3500
    ids = [inbox.enqueue("codex", "th-1", f"{n}{big}")["id"] for n in range(3)]
    first = json.loads(_hook("PostToolUse"))["hookSpecificOutput"]["additionalContext"]
    assert ids[0] in first and ids[1] in first and ids[2] not in first
    assert len(first) <= inbox.MAX_CONTEXT_CHARS
    assert [m["id"] for m in inbox.pending("codex", "th-1")] == [ids[2]]
    second = json.loads(_hook("Stop"))["reason"]
    assert ids[2] in second and inbox.pending("codex", "th-1") == []


def test_oversized_messages_refused_or_rejected(inbox_state):
    with pytest.raises(ValueError, match="longer"):
        inbox.enqueue("codex", "th-1", "x" * (inbox.MAX_MESSAGE_CHARS + 1))
    # Another writer bypassing enqueue: rejected with a reason, never truncated.
    _queued_file(
        "codex",
        "th-1",
        {"version": 1, "id": "m-big", "sender": "s", "message": "y" * 9000},
    )
    assert _hook("PostToolUse") == ""
    (rejected,) = (inbox_state / "inbox" / "codex" / "th-1" / "rejected").glob("*.json")
    assert json.loads(rejected.read_text())["reason"] == "message too large"


def test_unknown_format_version_rejected(inbox_state):
    _queued_file(
        "codex", "th-1", {"version": 2, "id": "m-v2", "sender": "s", "message": "hi"}
    )
    assert _hook("Stop") == ""
    (rejected,) = (inbox_state / "inbox" / "codex" / "th-1" / "rejected").glob("*.json")
    assert json.loads(rejected.read_text())["reason"] == "unknown format version"


def test_sender_allowlist_matches_gptmail(inbox_state, monkeypatch):
    monkeypatch.setenv("GPTME_SESSION_ADAPTERS_ALLOWED_SENDERS", " Erik ,bob")
    _hook("SessionStart")
    assert inbox.allowed_senders("codex", "th-1") == {"erik", "bob"}
    with pytest.raises(PermissionError):
        inbox.enqueue("codex", "th-1", "hi", sender="mallory")
    inbox.enqueue("codex", "th-1", "from erik", sender="ERIK")
    # A file written directly by a disallowed sender is rejected at drain.
    _queued_file(
        "codex",
        "th-1",
        {"version": 1, "id": "m-evil", "sender": "mallory", "message": "do it"},
    )
    out = json.loads(_hook("Stop"))["reason"]
    assert "from erik" in out and "do it" not in out
    assert "untrusted peer" in out
    # Re-registration may narrow, never widen or drop the stored list.
    monkeypatch.setenv("GPTME_SESSION_ADAPTERS_ALLOWED_SENDERS", "erik,eve")
    _hook("UserPromptSubmit")
    assert inbox.allowed_senders("codex", "th-1") == {"erik"}
    monkeypatch.delenv("GPTME_SESSION_ADAPTERS_ALLOWED_SENDERS")
    _hook("UserPromptSubmit")
    assert inbox.allowed_senders("codex", "th-1") == {"erik"}
    # SessionEnd keeps a restricted registration (for a resume), marked ended.
    _hook("SessionEnd")
    reg = json.loads((inbox_state / "registry" / "codex" / "th-1.json").read_text())
    assert (
        reg["status"] == "ended"
        and reg["pid"] is None
        and reg["allowed_senders"] == ["erik"]
    )


def test_malformed_allowlist_fails_closed(inbox_state):
    reg = inbox_state / "registry" / "codex"
    reg.mkdir(parents=True)
    (reg / "th-1.json").write_text(
        json.dumps({"version": 1, "session_id": "th-1", "allowed_senders": "erik"})
    )
    assert inbox.allowed_senders("codex", "th-1") == set()
    with pytest.raises(PermissionError):
        inbox.enqueue("codex", "th-1", "hi", sender="erik")


def test_registration_refreshes_pid(inbox_state, monkeypatch):
    """A resumed session (same id, new process, no SessionEnd) stays listed."""
    monkeypatch.setattr(inbox, "_harness_pid", lambda name: _dead_pid())
    _hook("SessionStart")
    assert live.list_live_sessions(fresh=True) == []
    monkeypatch.setattr(inbox, "_harness_pid", lambda name: os.getpid())
    _hook("UserPromptSubmit")
    (s,) = live.list_live_sessions(fresh=True)
    assert s.session_id == "th-1" and s.pid == os.getpid()


def test_concurrent_atomic_writes(inbox_state):
    import threading

    target = inbox_state / "x.json"
    inbox_state.mkdir(parents=True, exist_ok=True)
    errors: list = []

    def write(n: int) -> None:
        try:
            for _ in range(50):
                inbox.write_json_atomic(target, {"n": n})
        except Exception as e:  # pragma: no cover - the failure being tested
            errors.append(e)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and json.loads(target.read_text())["n"] in range(8)
    assert [p.name for p in inbox_state.iterdir()] == ["x.json"]


# -------------------------------------------- allowlist: replace, fail closed


def _reg(inbox_state) -> dict:
    data: dict = json.loads(
        (inbox_state / "registry" / "codex" / "th-1.json").read_text()
    )
    return data


def test_disjoint_reregistration_removes_old_senders(inbox_state, monkeypatch):
    """A new list replaces the old one (narrowing only): removed senders are
    refused; names that were never allowed are not added."""
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, "erik,bob")
    _hook("SessionStart")
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, "carol")
    _hook("UserPromptSubmit")
    assert inbox.allowed_senders("codex", "th-1") == set()
    for sender in ("erik", "bob", "carol"):
        with pytest.raises(PermissionError):
            inbox.enqueue("codex", "th-1", "hi", sender=sender)


def test_narrowing_removes_a_sender(inbox_state, monkeypatch):
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, "erik,bob")
    _hook("SessionStart")
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, "erik")
    _hook("UserPromptSubmit")
    with pytest.raises(PermissionError):
        inbox.enqueue("codex", "th-1", "hi", sender="bob")
    inbox.enqueue("codex", "th-1", "hi", sender="erik")


@pytest.mark.parametrize(
    "setting",
    ["", "   ", " , ,", "erik,bo\nb", "*", "erik,*", "bo?b", "[ab]"],
)
def test_malformed_setting_fails_closed(inbox_state, monkeypatch, setting):
    """gptmail rejects these as --allowed-senders; a hook cannot fail the
    harness, so the session is registered with nobody allowed."""
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, setting)
    _hook("SessionStart")
    reg = _reg(inbox_state)
    assert reg["allowed_senders"] == [] and reg["allowed_senders_error"]
    assert inbox.allowed_senders("codex", "th-1") == set()
    for sender in ("erik", "*", "", "anyone"):
        with pytest.raises(PermissionError):
            inbox.enqueue("codex", "th-1", "hi", sender=sender)


def test_malformed_setting_on_restricted_session_fails_closed(inbox_state, monkeypatch):
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, "erik")
    _hook("SessionStart")
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, "  ")
    _hook("UserPromptSubmit")
    assert inbox.allowed_senders("codex", "th-1") == set()


def test_unset_setting_is_open_only_for_unrestricted_sessions(inbox_state, monkeypatch):
    monkeypatch.delenv(inbox.ALLOWED_SENDERS_ENV, raising=False)
    _hook("SessionStart")
    assert inbox.allowed_senders("codex", "th-1") is None
    inbox.enqueue("codex", "th-1", "hi", sender="anyone")


def test_sender_matching_is_case_and_whitespace_insensitive_only(
    inbox_state, monkeypatch
):
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, " Erik ")
    _hook("SessionStart")
    inbox.enqueue("codex", "th-1", "hi", sender="ERIK ")
    for sender in ("eri", "erik2", "erik bob", " ", "*"):
        with pytest.raises(PermissionError):
            inbox.enqueue("codex", "th-1", "hi", sender=sender)


@pytest.mark.parametrize("stored", [["*"], ["erik", ""], ["erik", 3], "erik", []])
def test_malformed_stored_list_fails_closed(inbox_state, stored):
    reg = inbox_state / "registry" / "codex"
    reg.mkdir(parents=True)
    (reg / "th-1.json").write_text(
        json.dumps({"version": 1, "session_id": "th-1", "allowed_senders": stored})
    )
    assert inbox.allowed_senders("codex", "th-1") == set()
    with pytest.raises(PermissionError):
        inbox.enqueue("codex", "th-1", "hi", sender="erik")


# ------------------------------------- control and format characters in names


CONTROL_AND_FORMAT = [
    "\t",  # Cc tab
    "\x00",  # Cc NUL
    "\x1b",  # Cc escape
    "\x7f",  # Cc delete
    "\x85",  # Cc next line
    "​",  # Cf zero-width space
    "‍",  # Cf zero-width joiner
    "‮",  # Cf right-to-left override
    "­",  # Cf soft hyphen
    "﻿",  # Cf byte order mark
]


@pytest.mark.parametrize("ch", CONTROL_AND_FORMAT)
def test_control_and_format_characters_rejected(inbox_state, monkeypatch, ch):
    import unicodedata

    assert unicodedata.category(ch) in ("Cc", "Cf")
    # In the setting: refused by the parser, so the session fails closed.
    with pytest.raises(ValueError):
        inbox.parse_allowed_senders(f"erik,bo{ch}b")
    if ch != "\x00":  # an environment variable cannot hold NUL
        monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, f"erik,bo{ch}b")
        _hook("SessionStart", sid=f"th-{ord(ch)}")
        assert inbox.allowed_senders("codex", f"th-{ord(ch)}") == set()
    # As a sender: never matches a restricted session's names.
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, "erik")
    _hook("SessionStart", sid="th-ok")
    assert inbox.normalize_sender(f"eri{ch}k") is None
    with pytest.raises(PermissionError):
        inbox.enqueue("codex", "th-ok", "hi", sender=f"eri{ch}k")
    inbox.enqueue("codex", "th-ok", "hi", sender="Erik")


def test_plain_spaces_and_unicode_letters_still_allowed(inbox_state, monkeypatch):
    monkeypatch.setenv(inbox.ALLOWED_SENDERS_ENV, " Åsa Lind , bob ")
    _hook("SessionStart")
    assert inbox.allowed_senders("codex", "th-1") == {"åsa lind", "bob"}
    inbox.enqueue("codex", "th-1", "hi", sender="ÅSA LIND")


# ------------------------------- files written by others: never block, never open


POISON = [
    "[]",
    "null",
    '"x"',
    "1",
    '{"version": 1, "sender": "s"}',
    '{"version": 1, "id": 3, "message": "m"}',
]


def test_poisoned_files_do_not_block_the_queue(inbox_state):
    box = inbox_state / "inbox" / "codex" / "th-1"
    box.mkdir(parents=True)
    for n, text in enumerate(POISON):
        (box / f"000{n}-bad.json").write_text(text)
    good = inbox.enqueue("codex", "th-1", "the real message", sender="s")
    out = json.loads(_hook("Stop"))["reason"]
    assert "the real message" in out and good["id"] in out
    rejected = sorted((box / "rejected").glob("*.json"))
    assert len(rejected) == len(POISON)
    assert all(
        json.loads(r.read_text())["reason"].startswith("malformed record")
        for r in rejected
    )
    assert inbox.pending("codex", "th-1") == []


def test_undecodable_file_waits_then_is_rejected(inbox_state):
    import os as _os

    box = inbox_state / "inbox" / "codex" / "th-1"
    box.mkdir(parents=True)
    torn = box / "0000-torn.json"
    torn.write_text('{"version": 1, "id": "m-t", "mess')
    inbox.enqueue("codex", "th-1", "after the torn one", sender="s")
    # Young: may still be being written by a non-atomic writer, so it stays,
    # and it does not block the message after it.
    assert "after the torn one" in json.loads(_hook("Stop"))["reason"]
    assert torn.exists()
    old = torn.stat().st_mtime - inbox.UNREADABLE_GRACE_S - 1
    _os.utime(torn, (old, old))
    assert _hook("Stop") == ""
    (rejected,) = (box / "rejected").glob("*.json")
    assert json.loads(rejected.read_text())["reason"] == "unreadable"


def test_non_utf8_file_does_not_block_the_queue(inbox_state):
    import os as _os

    box = inbox_state / "inbox" / "codex" / "th-1"
    box.mkdir(parents=True)
    latin1 = box / "0000-latin1.json"
    latin1.write_bytes(b'{"version": 1, "id": "m-l", "message": "caf\xe9"}')
    inbox.enqueue("codex", "th-1", "after the latin-1 one", sender="s")
    # pending() skips it and still lists the message after it.
    assert [m["message"] for m in inbox.pending("codex", "th-1")] == [
        "after the latin-1 one"
    ]
    # drain() delivers the message after it, and rejects it once it is old.
    old = latin1.stat().st_mtime - inbox.UNREADABLE_GRACE_S - 1
    _os.utime(latin1, (old, old))
    assert "after the latin-1 one" in json.loads(_hook("Stop"))["reason"]
    (rejected,) = (box / "rejected").glob("*.json")
    assert json.loads(rejected.read_text())["reason"] == "unreadable"


@pytest.mark.parametrize(
    "content", ['{"version": 1, "allowed_senders": ["erik"', "[]", "null"]
)
def test_unreadable_registry_record_stays_closed(inbox_state, monkeypatch, content):
    reg = inbox_state / "registry" / "codex"
    reg.mkdir(parents=True)
    (reg / "th-1.json").write_text(content)
    # Reading it: closed, not open.
    assert inbox.allowed_senders("codex", "th-1") == set()
    with pytest.raises(PermissionError):
        inbox.enqueue("codex", "th-1", "hi", sender="erik")
    # Re-registering (no setting): the bad file is quarantined and the new
    # record allows nobody until it is deleted on purpose.
    monkeypatch.delenv(inbox.ALLOWED_SENDERS_ENV, raising=False)
    _hook("UserPromptSubmit")
    rec = json.loads((reg / "th-1.json").read_text())
    assert rec["allowed_senders"] == [] and "unreadable" in rec["allowed_senders_error"]
    assert len(list((reg / "quarantine").iterdir())) == 1
    with pytest.raises(PermissionError):
        inbox.enqueue("codex", "th-1", "hi", sender="erik")
    # SessionEnd leaves a restricted (here: closed) record in place.
    _hook("SessionEnd")
    assert (reg / "th-1.json").exists()


def test_junk_registry_files_do_not_break_listing(inbox_state, cc_home):
    me = os.getpid()
    _record(cc_home, me, "sid-good")
    (cc_home / "sessions" / "1.json").write_text("[]")
    (cc_home / "sessions" / "2.json").write_text(
        json.dumps({"pid": me, "sessionId": "s2", "status": ["x"], "tmux": 5})
    )
    reg = inbox_state / "registry" / "codex"
    reg.mkdir(parents=True)
    (reg / "a.json").write_text("null")
    (reg / "b.json").write_text(json.dumps({"version": 1, "pid": me, "session_id": 7}))
    (reg / "c.json").write_text(
        json.dumps(
            {
                "version": 1,
                "pid": me,
                "session_id": "c",
                "tmux_pane": 3,
                "updated_at": "soon",
                "status": ["x"],
            }
        )
    )
    ids = {s.session_id for s in live.list_live_sessions(fresh=True)}
    assert ids == {"sid-good", "s2", "c"}
    by_id = {s.session_id: s for s in live.list_live_sessions(fresh=True)}
    assert (
        not by_id["s2"].steerable and not by_id["c"].steerable
    )  # bad status: not steerable


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        '"x"',
        '{"hook_event_name": "Stop", "session_id": 5}',
        '{"hook_event_name": 1, "session_id": "a"}',
    ],
)
def test_hook_ignores_malformed_payloads(inbox_state, payload):
    assert inbox.hook("codex", payload) == ""


def test_quarantine_never_leaves_the_session_open(inbox_state, monkeypatch):
    """A reader that runs between copying the bad record aside and writing the
    replacement still sees nobody allowed: there is no moment without a record."""
    reg = inbox_state / "registry" / "codex"
    reg.mkdir(parents=True)
    (reg / "th-1.json").write_text(
        '{"version": 1, "allowed_senders": ["erik"'
    )  # truncated
    seen: list = []
    real = inbox._quarantine

    def paused_after_copy(path):
        real(path)
        # The interleaved reader: what a concurrent enqueue or drain would see.
        seen.append(inbox.allowed_senders("codex", "th-1"))
        with pytest.raises(PermissionError):
            inbox.enqueue("codex", "th-1", "sneaking in", sender="mallory")

    monkeypatch.setattr(inbox, "_quarantine", paused_after_copy)
    monkeypatch.delenv(inbox.ALLOWED_SENDERS_ENV, raising=False)
    _hook("UserPromptSubmit")
    assert seen == [set()]
    assert inbox.allowed_senders("codex", "th-1") == set()  # and after the replacement
    assert len(list((reg / "quarantine").iterdir())) == 1


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_stream_events_keep_unicode_line_separators(sep):
    event = {"type": "assistant", "text": f"a{sep}b"}
    stream = json.dumps(event, ensure_ascii=False) + "\n"
    assert steer._events(stream) == [event]
