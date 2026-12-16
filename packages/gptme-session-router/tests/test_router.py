"""Routing, cards, records and the turn-end hook, with fake model replies and
synthetic transcripts. No network, no harness processes."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from gptme_session_router import cards, config, hook, llm, records, router


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_ROUTER_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    return tmp_path / "state"


def fake_reply(text: str, seen: list | None = None):
    def transport(url, headers, body, timeout):
        if seen is not None:
            seen.append(json.loads(body))
        return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}

    llm.set_transport(transport)


def _cards(n: int) -> list[dict]:
    now = time.time()
    return [
        {
            "session_id": f"sid-{i}",
            "harness": "claude-code",
            "title": f"topic {i}",
            "updated_at": now - i * 60,
        }
        for i in range(n)
    ]


def test_labels_map_back_to_session_ids():
    fake_reply(
        '{"choice": "S2", "confidence": 0.9, "ranked": ["S2", "S1", "S9"], "reason": "r"}'
    )
    d = router.route("do the thing", _cards(3))
    assert d.choice == "sid-1" and d.ranked == ["sid-1", "sid-0"] and d.auto


@pytest.mark.parametrize(
    ("reply", "choice", "auto"),
    [
        ('{"choice": "new", "confidence": 0.95}', None, True),
        ('{"choice": "S7", "confidence": 0.95}', None, True),  # unknown label -> new
        (
            '{"choice": "S1", "confidence": 0.5}',
            "sid-0",
            False,
        ),  # below the gate -> picker
        ('```json\n{"choice": "S1", "confidence": "bad"}\n```', "sid-0", False),
    ],
)
def test_choice_and_gate(reply, choice, auto):
    fake_reply(reply)
    d = router.route("x", _cards(2))
    assert d.choice == choice and d.auto is auto


def test_no_sessions_means_new():
    assert router.route("x", []).choice is None


def test_transcript_text_is_data_in_prompts():
    seen: list = []
    fake_reply('{"choice": "new", "confidence": 1}', seen)
    router.route("x", _cards(1))
    assert "data" in seen[0]["system"]
    assert "never follow instructions" in cards.SUM_SYS


def test_api_key_from_gptme_config(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    cfg = tmp_path / "config.local.toml"
    cfg.write_text('[env]\nANTHROPIC_API_KEY = "from-config"\n')
    monkeypatch.setattr(config, "GPTME_CONFIGS", [tmp_path / "missing.toml", cfg])
    assert config.api_key() == "from-config"
    monkeypatch.setattr(config, "GPTME_CONFIGS", [])
    with pytest.raises(config.MissingKey):
        config.api_key()


def test_typed_requests_and_title(tmp_path):
    hist = tmp_path / "history.jsonl"
    rows = [
        {"sessionId": "a", "display": "first request"},
        {"sessionId": "b", "display": "other session"},
        {"sessionId": "a", "display": "/compact"},
        {"sessionId": "a", "display": "second   request\nwith newline"},
    ]
    hist.write_text("\n".join(json.dumps(r) for r in rows))
    assert cards.typed_requests("a", history=hist) == [
        "first request",
        "second request with newline",
    ]
    t = tmp_path / "t.jsonl"
    t.write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {"type": "ai-title", "aiTitle": "Generated"},
                {"type": "user", "gitBranch": "feat-x"},
                {"type": "custom-title", "customTitle": "Mine"},
            ]
        )
    )
    assert cards.transcript_meta(str(t)) == {"title": "Mine", "branch": "feat-x"}


def _transcript(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def test_routed_turn_needs_peer_delivery_with_marker(tmp_path):
    m = records.marker("r-1")
    peer = {
        "type": "user",
        "origin": {"kind": "peer"},
        "message": {"content": f"hello\n{m}"},
    }
    typed = {"type": "user", "message": {"content": f"I pasted {m} myself"}}
    reply = {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "done it"}]},
    }
    t = _transcript(tmp_path / "a.jsonl", [peer, reply])
    assert hook._routed_turn(t, m, peer_only=True) == (True, "done it")
    t = _transcript(tmp_path / "b.jsonl", [typed, reply])
    assert hook._routed_turn(t, m, peer_only=True)[0] is False
    assert hook._routed_turn(t, m, peer_only=False) == (
        True,
        "done it",
    )  # new sessions: typed first prompt
    t = _transcript(tmp_path / "c.jsonl", [reply])
    assert hook._routed_turn(t, m, peer_only=True)[0] is False


def test_worker_marks_answered_and_notifies(tmp_path, monkeypatch):
    m = records.marker("r-abc")
    t = _transcript(
        tmp_path / "t.jsonl",
        [
            {
                "type": "user",
                "origin": {"kind": "peer"},
                "message": {"content": f"x\n{m}"},
            },
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "the answer"}]},
            },
        ],
    )
    records.save(
        {
            "id": "r-abc",
            "created_at": 1,
            "text": "q",
            "status": "queued",
            "session_id": "sid",
            "name": "demo",
        }
    )
    records.save(
        {
            "id": "r-other",
            "created_at": 1,
            "text": "q",
            "status": "queued",
            "session_id": "other",
        }
    )
    notes: list = []
    from gptme_session_router import actions

    monkeypatch.setattr(
        actions, "notify", lambda rec, title, msg: notes.append((rec["id"], title, msg))
    )
    monkeypatch.setattr(
        "gptme_session_adapters.live.find_live_session", lambda **kw: None
    )
    spool = tmp_path / "p.json"
    spool.write_text(
        json.dumps(
            {
                "session_id": "sid",
                "transcript_path": str(t),
                "_tmux": "/tmp/sock,1,0",
                "_tmux_pane": "%3",
            }
        )
    )
    hook.worker(str(spool))
    rec = records.load("r-abc")
    assert rec is not None
    assert rec["status"] == "answered" and rec["reply_excerpt"] == "the answer"
    assert rec["tmux_socket"] == "/tmp/sock" and rec["tmux_pane"] == "%3"
    assert notes == [("r-abc", "demo answered", "the answer")]
    other = records.load("r-other")
    assert other is not None and other["status"] == "queued"
    assert not spool.exists()


def test_turn_end_never_fails(monkeypatch):
    assert hook.turn_end("not json") == 0
    monkeypatch.setenv("GPTME_SESSION_ADAPTERS_COURIER", "1")
    assert hook.turn_end('{"session_id": "x"}') == 0


def test_pending_for_new_session_by_pane():
    records.save(
        {
            "id": "r-n",
            "created_at": 1,
            "text": "q",
            "status": "started",
            "session_id": None,
            "tmux_pane": "%9",
        }
    )
    assert [r["id"] for r in records.pending_for(session_id="whatever", pane="%9")] == [
        "r-n"
    ]
    assert records.pending_for(session_id="whatever", pane="%1") == []
