import asyncio
import tempfile
from pathlib import Path

import pytest
from gptme_voice.realtime.server import RecentCallRecord, TranscriptTurn, VoiceServer


@pytest.mark.parametrize("assistant_text", [None, "Hi Erik. Here is today's brief."])
def test_build_session_bootstrap_greets_when_recent_call_had_no_caller_speech(
    assistant_text: str | None,
) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        server = VoiceServer()
        server.state_dir = Path(tmpdir)
        server.resume_window_seconds = 300
        server._instructions = "You are Bob."
        record = RecentCallRecord(
            caller_id="+46700000013",
            source="twilio",
            ended_at=1_000.0,
            transcript=(
                [TranscriptTurn("assistant", assistant_text)] if assistant_text else []
            )
            + [TranscriptTurn("user", " ")],
            metadata={"from_number": "+46700000013"},
        )
        server._save_recent_call(record)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("gptme_voice.realtime.server.time.time", lambda: 1_033.0)
            bootstrap = asyncio.run(
                server._build_session_bootstrap(caller_id=record.caller_id)
            )

        assert bootstrap.should_greet_first is True
        assert bootstrap.initial_response_instructions
        assert "reconnected after a brief disconnect" in bootstrap.instructions
        if assistant_text:
            assert f"Assistant: {assistant_text}" in bootstrap.instructions
        assert server._load_recent_call(record.caller_id) is None
