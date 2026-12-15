"""Call records carry a session block and a deduped instructions snapshot (gptme-contrib#3221)."""

import asyncio
import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from gptme_voice.realtime.openai_client import OpenAIRealtimeClient, SessionConfig
from gptme_voice.realtime.receipt_directory import (
    open_receipt_directory,
    write_snapshot,
)
from gptme_voice.realtime.server import (
    RecentCallRecord,
    TranscriptTurn,
    VoiceServer,
)
from gptme_voice.realtime.session_brief import record_session_brief
from gptme_voice.realtime.xai_client import XAIRealtimeClient

from .voice_fakes import _FakeWebSocket


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_snapshot_holds_exact_instructions_and_is_deduped_by_hash(tmp_path) -> None:
    instructions = "You are Bob.\n\nStandup: ünïcode brief"
    cfg = SessionConfig(
        model="gpt-realtime-2",
        voice="cedar",
        instructions=instructions,
        initial_response_instructions="Greet Erik.",
        extra_tools=[{"name": "workspace_search"}],
        context_sources=["standup_brief", "rag", "rag"],
    )

    block = record_session_brief(tmp_path, cfg, provider="openai")

    assert block["provider"] == "openai"
    assert block["model"] == "gpt-realtime-2"
    assert block["voice"] == "cedar"
    assert block["instructions_sha256"] == _sha(instructions)
    assert block["instructions_chars"] == len(instructions)
    assert block["context_sources"] == ["standup_brief", "rag"]
    assert block["extra_tools"] == ["workspace_search"]
    snapshot = tmp_path / str(block["brief"])
    assert snapshot.read_text(encoding="utf-8") == instructions
    # The file name is the content hash, so the record is verifiable.
    assert snapshot.name == f"{_sha(instructions)}.md"
    assert (tmp_path / str(block["initial_response_brief"])).read_text() == (
        "Greet Erik."
    )
    assert (tmp_path / "briefs").stat().st_mode & 0o777 == 0o700
    assert snapshot.stat().st_mode & 0o777 == 0o600

    # A second leg with the same instructions reuses the snapshot.
    mtime = snapshot.stat().st_mtime_ns
    fd = open_receipt_directory(tmp_path / "briefs")
    try:
        assert write_snapshot(fd, _sha(instructions), instructions) is False
    finally:
        os.close(fd)
    assert record_session_brief(tmp_path, cfg, provider="openai") == block
    assert snapshot.stat().st_mtime_ns == mtime
    assert len(list((tmp_path / "briefs").iterdir())) == 2


@pytest.mark.parametrize("client_class", [OpenAIRealtimeClient, XAIRealtimeClient])
@pytest.mark.parametrize("instructions", ["", "  Exact session instructions.  "])
@pytest.mark.parametrize("initial", ["  Greet Erik.  ", "   "])
def test_snapshots_match_provider_payloads(
    tmp_path, monkeypatch, client_class, instructions, initial
) -> None:
    ws = _FakeWebSocket()

    async def connect(*args, **kwargs):
        return ws

    monkeypatch.setattr(
        "gptme_voice.realtime.openai_client.websockets.connect", connect
    )
    cfg = SessionConfig(
        instructions=instructions, initial_response_instructions=initial
    )
    client = client_class(api_key="test-key", session_config=cfg)

    async def exercise():
        await client.connect()
        await client._handle_event({"type": "session.updated"})
        await client.disconnect()

    asyncio.run(exercise())
    block = record_session_brief(tmp_path, client.session_config, provider="test")
    sent_instructions = ws.sent[0]["session"]["instructions"]
    assert block["instructions_sha256"] == _sha(sent_instructions)
    assert block["instructions_chars"] == len(sent_instructions)
    assert (tmp_path / block["brief"]).read_text() == sent_instructions
    responses = [event for event in ws.sent if event["type"] == "response.create"]
    if responses:
        sent_initial = responses[0]["response"]["instructions"]
        assert block["initial_response_sha256"] == _sha(sent_initial)
        assert (tmp_path / block["initial_response_brief"]).read_text() == sent_initial
    else:
        assert "initial_response_sha256" not in block
        assert "initial_response_brief" not in block


def test_snapshot_rejects_a_non_hash_name(tmp_path) -> None:
    fd = open_receipt_directory(tmp_path / "briefs")
    try:
        with pytest.raises(ValueError):
            write_snapshot(fd, "../escape", "x")
    finally:
        os.close(fd)


def test_symlinked_state_dir_ancestor_still_gets_a_snapshot(tmp_path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)

    block = record_session_brief(
        tmp_path / "link", SessionConfig(instructions="brief"), provider="openai"
    )

    assert (real / str(block["brief"])).read_text() == "brief"


def test_symlinked_briefs_dir_is_refused_without_blocking_the_block(
    tmp_path,
) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "briefs").symlink_to(target)

    block = record_session_brief(
        state_dir, SessionConfig(instructions="secret brief"), provider="grok"
    )

    assert "brief" not in block
    assert block["instructions_sha256"] == _sha("secret brief")
    assert list(target.iterdir()) == []


def test_on_call_end_archives_session_and_round_trips_through_recent(
    tmp_path,
) -> None:
    server = VoiceServer(workspace=str(tmp_path))
    server.state_dir = tmp_path
    server.post_call_command = None
    caller = "+46700000091"
    cfg = SessionConfig(instructions="Leg one.", context_sources=["prior_leg"])

    async def _end(text: str, config: SessionConfig | None) -> None:
        await server._on_call_end(
            caller_id=caller,
            source="local",
            transcript=[TranscriptTurn(role="user", text=text)],
            metadata={},
            session_config=config,
        )

    asyncio.run(_end("first", cfg))
    loaded = server._load_recent_call(caller)
    assert loaded is not None and loaded.session is not None
    assert loaded.session["instructions_sha256"] == _sha("Leg one.")
    assert loaded.session["context_sources"] == ["prior_leg"]

    # A resumed leg records its own session; the first leg's archive keeps its own.
    asyncio.run(_end("second", SessionConfig(instructions="Leg two.")))
    archives = sorted((tmp_path / "archive").glob("*.json"))
    sessions = [json.loads(p.read_text()).get("session") for p in archives]
    assert sorted(s["instructions_sha256"] for s in sessions) == sorted(
        [_sha("Leg one."), _sha("Leg two.")]
    )
    for session in sessions:
        assert (tmp_path / session["brief"]).is_file()


@pytest.mark.parametrize("umask", [0o002, 0o000, 0o022])
@pytest.mark.parametrize("preexisting", [False, True])
def test_server_created_state_dir_snapshots_call_under_permissive_umask(
    tmp_path, monkeypatch, umask, preexisting
) -> None:
    state_dir = tmp_path / "call-state"
    if preexisting:
        state_dir.mkdir()
        state_dir.chmod(0o777 & ~umask)
    monkeypatch.setenv("GPTME_VOICE_STATE_DIR", str(state_dir))
    previous_umask = os.umask(umask)
    try:
        server = VoiceServer(workspace=str(tmp_path))
    finally:
        os.umask(previous_umask)
    assert server.state_dir == state_dir
    server.post_call_command = None
    cfg = SessionConfig(
        instructions="The session instructions.",
        initial_response_instructions="The first response instructions.",
    )
    asyncio.run(
        server._on_call_end(
            caller_id="+46700000093",
            source="local",
            transcript=[TranscriptTurn(role="user", text="Hello")],
            metadata={},
            session_config=cfg,
        )
    )
    loaded = server._load_recent_call("+46700000093")
    assert loaded is not None and loaded.session is not None
    for key, text in (
        ("brief", cfg.instructions),
        ("initial_response_brief", cfg.initial_response_instructions),
    ):
        assert (state_dir / loaded.session[key]).read_text() == text
    assert state_dir.stat().st_mode & 0o777 == 0o700


def test_record_without_session_keeps_the_old_payload_shape(tmp_path) -> None:
    server = VoiceServer(workspace=str(tmp_path))
    server.state_dir = tmp_path
    record = RecentCallRecord(
        caller_id="+46700000092",
        source="twilio",
        ended_at=1_000.0,
        transcript=[TranscriptTurn(role="user", text="hi")],
        metadata={},
    )
    payload = json.loads(server._save_recent_call(record).read_text())
    assert "session" not in payload
    loaded = server._load_recent_call("+46700000092")
    assert loaded is not None and loaded.session is None


def test_rag_and_bootstrap_sources_reach_the_session_config(tmp_path) -> None:
    server = VoiceServer(workspace=str(tmp_path))
    server.state_dir = Path(tmp_path)
    server._rag.enabled = True

    cfg = server._build_session_config("base", context_sources=["standup_brief"])
    assert cfg.context_sources == ["standup_brief", "rag"]

    bootstrap = asyncio.run(
        server._build_session_bootstrap(
            caller_id="+46700000093", standup_brief="Shipped X."
        )
    )
    assert "standup_brief" in bootstrap.context_sources

    record = RecentCallRecord(
        caller_id="+46700000094",
        source="twilio",
        ended_at=time.time(),
        transcript=[TranscriptTurn(role="user", text="Earlier question")],
        metadata={},
    )
    server._save_recent_call(record)
    resumed = asyncio.run(server._build_session_bootstrap(caller_id="+46700000094"))
    assert "prior_leg" in resumed.context_sources
