"""
xAI (Grok) Realtime API WebSocket client.

Drop-in replacement for OpenAIRealtimeClient using xAI's voice agent API.
The protocol is largely OpenAI-compatible; the differences are the endpoint
URL, authentication header, and xAI-specific defaults.

See: https://docs.x.ai/developers/model-capabilities/audio/voice-agent
"""

import dataclasses
import logging
from typing import Any

from gptme.config import get_config

from .openai_client import OpenAIRealtimeClient, SessionConfig

logger = logging.getLogger(__name__)

_OPENAI_DEFAULT_VOICE = "echo"
# Derived from SessionConfig field default — stays in sync without duplication
_OPENAI_DEFAULT_MODEL: str = next(
    f.default  # type: ignore[assignment]
    for f in dataclasses.fields(SessionConfig)
    if f.name == "model"
)
# "rex" = male, confident, clear — matches the Bob persona better than "eve" (female)
_DEFAULT_XAI_VOICE = "rex"
_DEFAULT_XAI_MODEL = "grok-voice-think-fast-1.0"


def _get_xai_api_key() -> str | None:
    """Get xAI API key from gptme config (env var, project, or user config)."""
    return get_config().get_env("XAI_API_KEY")


class XAIRealtimeClient(OpenAIRealtimeClient):
    """
    WebSocket client for xAI Grok Realtime API.

    Identical to OpenAIRealtimeClient except:
    - Connects to api.x.ai instead of api.openai.com
    - Uses XAI_API_KEY for authentication
    - No OpenAI-Beta header
    - Defaults to an xAI-supported voice
    """

    WS_URL = "wss://api.x.ai/v1/realtime"

    def __init__(
        self,
        api_key: str | None = None,
        session_config: SessionConfig | None = None,
        **kwargs,
    ):
        resolved_key = api_key or _get_xai_api_key()
        if not resolved_key:
            raise ValueError(
                "XAI_API_KEY not found. Set it in gptme config or as an env var."
            )

        cfg = session_config or SessionConfig()
        if cfg.voice == _OPENAI_DEFAULT_VOICE:
            cfg = dataclasses.replace(cfg, voice=_DEFAULT_XAI_VOICE)
        if cfg.model == _OPENAI_DEFAULT_MODEL:
            cfg = dataclasses.replace(cfg, model=_DEFAULT_XAI_MODEL)

        # Grok VAD tuning (task #651): substitute legacy 0.55/500/150 only where
        # a field still equals its SessionConfig default (default sentinel), so
        # explicit non-default values survive. Field-wise: an explicit low
        # threshold with an untouched prefix still picks up the Grok prefix 150.
        cfg_defaults = SessionConfig()
        vad_overrides: dict[str, Any] = {
            name: grok_value
            for name, grok_value in {
                "vad_threshold": 0.55,
                "vad_silence_duration_ms": 500,
                "vad_prefix_padding_ms": 150,
            }.items()
            if getattr(cfg, name) == getattr(cfg_defaults, name)
        }
        if vad_overrides:
            cfg = dataclasses.replace(cfg, **vad_overrides)

        super().__init__(api_key=resolved_key, session_config=cfg, **kwargs)

    def _get_ws_url(self) -> str:
        """xAI supports ?model= in the WebSocket URL."""
        return f"{self.WS_URL}?model={self.session_config.model}"

    def _get_ws_headers(self) -> dict[str, str]:
        """xAI auth — bearer token only, no OpenAI-Beta header."""
        return {"Authorization": f"Bearer {self.api_key}"}

    def _get_transcription_config(self) -> dict | None:
        """xAI does not support whisper-1; omit transcription config."""
        return None

    def _get_reasoning_config(self) -> dict[str, str] | None:
        """xAI's voice agent API does not expose OpenAI-style reasoning controls."""
        return None

    # Keep accepting both session.created and session.updated as the ready
    # signal so xAI's handshake is unchanged (the OpenAI base class gates
    # readiness on session.updated only). Note: as of 2026-10 xAI does emit
    # session.created (with its default voice) before session.updated.
    _SESSION_READY_EVENTS = frozenset({"session.created", "session.updated"})
    # xAI error semantics for session.update are not documented to the same
    # degree as OpenAI's; keep the historical behaviour (log, don't tear down)
    # until verified against the live API.
    _FAIL_CLOSED_ON_SESSION_ERROR = False
    # xAI speaks a gate response and adds it to the conversation even when asked
    # for text out-of-band (verified live 2026-12-17); see the base class.
    _SPEECH_GATE_ITEMS_IN_CONVERSATION = True

    def _speech_gate_response_params(self, tag: str) -> dict[str, Any]:
        """Beta-shape gate response (``modalities``).

        xAI ignores both the modality and ``conversation: "none"``; the base
        class drops the gate's audio and deletes its item.
        """
        params = super()._speech_gate_response_params(tag)
        params["modalities"] = params.pop("output_modalities")
        return params

    def _build_session_params(self, instructions: str, tools: list[dict]) -> dict:
        """xAI still speaks the flat, beta-style session shape.

        The OpenAI base class sends the GA shape (``type: "realtime"`` with
        nested ``audio.input`` / ``audio.output``). xAI's voice agent API is
        documented and proven in production with the flat shape below, so keep
        its wire format byte-for-byte unchanged.
        """
        cfg = self.session_config
        session_params: dict[str, Any] = {
            "modalities": ["text", "audio"],
            "instructions": instructions,
            "voice": cfg.voice,
            "input_audio_format": cfg.input_format,
            "output_audio_format": cfg.output_format,
            "turn_detection": self._turn_detection_params(),
            "tools": tools,
        }
        if cfg.output_speed is not None:
            session_params["output"] = {"speed": cfg.output_speed}
        reasoning = self._get_reasoning_config()
        if reasoning is not None:
            session_params["reasoning"] = reasoning
        transcription = self._get_transcription_config()
        if transcription is not None:
            session_params["input_audio_transcription"] = transcription
        return session_params
