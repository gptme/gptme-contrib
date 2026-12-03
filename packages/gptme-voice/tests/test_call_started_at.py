"""Call archives record when each call started, so they carry a real duration."""

import asyncio
import json
import tempfile
import time
from pathlib import Path

from gptme_voice.realtime.server import RecentCallRecord, TranscriptTurn, VoiceServer


def test_call_record_payload_includes_started_at_when_set() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        server = VoiceServer()
        server.state_dir = Path(tmpdir)
        record = RecentCallRecord(
            caller_id="+46700000031",
            source="local",
            ended_at=1_090.5,
            transcript=[TranscriptTurn(role="user", text="hello")],
            metadata={},
            started_at=1_000.25,
        )

        payload = json.loads(server._save_call_record(record).read_text())
        assert payload["started_at"] == 1_000.25
        assert payload["ended_at"] - payload["started_at"] == 90.25

        server._save_recent_call(record)
        loaded = server._load_recent_call(record.caller_id)
        assert loaded is not None
        assert loaded.started_at == 1_000.25


def test_call_record_payload_omits_started_at_when_unknown() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        server = VoiceServer()
        server.state_dir = Path(tmpdir)
        record = RecentCallRecord(
            caller_id="+46700000032",
            source="twilio",
            ended_at=1_000.0,
            transcript=[],
            metadata={},
        )

        payload = json.loads(server._save_call_record(record).read_text())
        assert "started_at" not in payload


def test_load_recent_call_without_started_at_keeps_loading() -> None:
    """Payloads written before started_at was tracked must still load."""
    with tempfile.TemporaryDirectory() as tmpdir:
        server = VoiceServer()
        server.state_dir = Path(tmpdir)
        caller_id = "+46700000033"
        path = server._recent_call_path(caller_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "caller_id": caller_id,
                    "source": "twilio",
                    "ended_at": 1_000.0,
                    "transcript": [{"role": "user", "text": "old call"}],
                    "metadata": {},
                }
            )
        )

        loaded = server._load_recent_call(caller_id)

        assert loaded is not None
        assert loaded.ended_at == 1_000.0
        assert loaded.started_at is None
        assert loaded.transcript[0].text == "old call"


def test_on_call_end_archives_started_at() -> None:
    async def _exercise() -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            server = VoiceServer()
            server.state_dir = Path(tmpdir)
            server.post_call_command = None

            started_at = time.time() - 42
            await server._on_call_end(
                caller_id="+46700000034",
                source="local",
                transcript=[TranscriptTurn(role="user", text="timed call")],
                metadata={},
                started_at=started_at,
            )

            archive_paths = list((Path(tmpdir) / "archive").glob("*.json"))
            assert len(archive_paths) == 1
            archive = json.loads(archive_paths[0].read_text())
            assert archive["started_at"] == started_at
            assert archive["ended_at"] - archive["started_at"] >= 42

    asyncio.run(_exercise())
