import asyncio

import pytest
from gptme_voice.realtime.openai_client import OpenAIRealtimeClient
from gptme_voice.realtime.probe import _compare, _summarize_session, run_probe
from gptme_voice.realtime.server import VoiceServer


def test_summarize_session_reads_ga_shape() -> None:
    summary = _summarize_session(
        {
            "type": "realtime",
            "output_modalities": ["audio"],
            "instructions": "be bob",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "turn_detection": {"type": "server_vad"},
                    "transcription": {"model": "whisper-1"},
                },
                "output": {"voice": "cedar", "speed": 1.0},
            },
            "tools": [{"type": "function", "name": "hangup"}],
        }
    )
    assert summary["type"] == "realtime"
    assert summary["voice"] == "cedar"
    assert summary["speed"] == 1.0
    assert summary["turn_detection"] == "server_vad"
    assert summary["transcription"] == {"model": "whisper-1"}
    assert summary["instructions_chars"] == 6
    assert summary["tools"] == ["hangup"]


def test_summarize_session_reads_legacy_shape() -> None:
    summary = _summarize_session(
        {
            "modalities": ["text", "audio"],
            "voice": "rex",
            "input_audio_format": "pcm16",
            "output": {"speed": 1.2},
            "turn_detection": {"type": "server_vad"},
            "tools": [{"type": "function", "function": {"name": "hangup"}}],
        }
    )
    assert summary["output_modalities"] == ["text", "audio"]
    assert summary["voice"] == "rex"
    assert summary["input_format"] == "pcm16"
    assert summary["speed"] == 1.2
    assert summary["tools"] == ["hangup"]


def test_summarize_session_tolerates_null_audio() -> None:
    assert _summarize_session({"audio": None, "voice": "rex"}) == {"voice": "rex"}


def test_compare_flags_unapplied_voice_and_dropped_instructions() -> None:
    requested = {"voice": "cedar", "instructions_chars": 4000, "tools": ["hangup"]}
    applied = {"voice": "marin", "instructions_chars": 0, "tools": ["hangup"]}
    mismatches = _compare(requested, applied)
    assert any(m.startswith("voice:") for m in mismatches)
    assert any(m.startswith("instructions:") for m in mismatches)
    assert not any(m.startswith("tools:") for m in mismatches)


def test_compare_ignores_fields_the_provider_does_not_echo() -> None:
    assert _compare({"voice": "rex", "instructions_chars": 10}, {}) == []


class _OfflineClient(OpenAIRealtimeClient):
    async def connect(self) -> None:
        await self._handle_event({"type": "session.updated", "session": {}})

    async def disconnect(self) -> None:
        return None


@pytest.mark.parametrize("gateway", [True, False])
def test_probe_sends_the_gateway_token_caps_only_for_a_gateway_deployment(
    monkeypatch: pytest.MonkeyPatch, tmp_path, gateway: bool
) -> None:
    server = VoiceServer(workspace=str(tmp_path))
    # Set both branches: VoiceServer reads the redeem URL from the env and gptme
    # config, so a host with a gateway configured would otherwise flip False.
    server.gateway_redeem_url = (
        "http://fleet-operator/internal/voice/redeem" if gateway else ""
    )
    params: list[dict] = []

    def _make(cfg, **_k):
        client = _OfflineClient(api_key="test-key", session_config=cfg)
        params.append(client._build_session_params("You are Bob.", []))
        return client

    monkeypatch.setattr(server, "_make_client", _make)
    asyncio.run(run_probe(server, timeout_seconds=1, settle_seconds=0))
    assert ("max_output_tokens" in params[0]) is gateway
    assert ("truncation" in params[0]) is gateway
    if gateway:
        assert params[0]["max_output_tokens"] == server.gateway_max_output_tokens
