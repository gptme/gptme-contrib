"""
GPT-Live client: OpenAI's GPT-Live voice API behind the Realtime client interface.

GPT-Live (``wss://api.openai.com/v1/live/sessions``) is not a Realtime model.
It has its own events, so this subclass translates in both directions and the
call, tool-bridge and server plumbing stay unchanged:

- Startup is ``session.start`` (sent in place of ``session.update``), and
  ``session.started`` is the ready signal.
- Tools run through ``responses`` delegation: a backend Responses model gets
  the function tools, and its stream arrives wrapped in ``response.event``.
  A function call is answered with ``response.item.create`` and continued with
  ``response.create``, both after the delegate's ``response.completed``. An
  output sent earlier is silently ignored (measured 2026-12-19).
- The server owns barge-in. Output audio is paced at real time and there is no
  cancel, speech-started or audio-done event, so ``response.cancel`` is dropped.
- Transcripts arrive as deltas only. A turn ends when the other side starts
  talking, or at disconnect.

Protocol notes: knowledge/research/2026-12-18-push-frame-latency-bench.md in
Bob's workspace (§"GPT-Live protocol"), ErikBjare/bob#2290.
"""

import asyncio
import dataclasses
import json
import logging
from typing import Any

from .openai_client import (
    _TOOL_TASK_SOCKET,
    OpenAIRealtimeClient,
    SessionConfig,
    _get_openai_api_key,
    _StaleToolOutput,
)
from .xai_client import _OPENAI_DEFAULT_MODEL

logger = logging.getLogger(__name__)

DEFAULT_LIVE_MODEL = "gpt-live-1.2"
DEFAULT_DELEGATE_MODEL = "gpt-5.4-mini"
# Context appends are capped at 500 tokens; stay well under it in characters.
_MAX_APPEND_CHARS = 1500
_DELEGATE_DONE_TYPES = frozenset(
    {
        "response.completed",
        "response.failed",
        "response.incomplete",
        "response.cancelled",
    }
)
# Realtime client events GPT-Live has no equivalent for.
_DROPPED_OUTBOUND = frozenset(
    {"input_audio_buffer.commit", "input_audio_buffer.clear", "response.cancel"}
)


def _live_audio_format(audio_format: str, sample_rate: int) -> dict[str, Any]:
    """GPT-Live takes one format for both directions, always with a rate."""
    if audio_format == "pcm16":
        return {"type": "audio/pcm", "rate": sample_rate}
    if audio_format == "g711_ulaw":
        return {"type": "audio/pcmu", "rate": 8000}
    if audio_format == "g711_alaw":
        return {"type": "audio/pcma", "rate": 8000}
    raise ValueError(f"GPT-Live does not support audio format {audio_format!r}")


def _message_text(item: dict) -> str:
    parts = item.get("content") or []
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()


class GPTLiveClient(OpenAIRealtimeClient):
    """OpenAI GPT-Live through the Realtime client interface (see module doc)."""

    WS_URL = "wss://api.openai.com/v1/live/sessions"
    # session.started is translated to session.updated.
    _SESSION_READY_EVENTS = frozenset({"session.updated"})

    def __init__(
        self,
        api_key: str | None = None,
        session_config: SessionConfig | None = None,
        delegate_model: str | None = None,
        **kwargs,
    ):
        resolved_key = api_key or _get_openai_api_key()
        if not resolved_key:
            raise ValueError(
                "OPENAI_API_KEY not found. Set it in gptme config or as an env var."
            )
        cfg = session_config or SessionConfig()
        if cfg.model == _OPENAI_DEFAULT_MODEL:
            cfg = dataclasses.replace(cfg, model=DEFAULT_LIVE_MODEL)
        super().__init__(api_key=resolved_key, session_config=cfg, **kwargs)
        self.delegate_model = delegate_model or DEFAULT_DELEGATE_MODEL
        self._reset_live_state()

    def _reset_live_state(self) -> None:
        self._user_text: list[str] = []
        self._ai_text: list[str] = []
        self._user_turns = 0
        self._delegate_idle = asyncio.Event()
        self._delegate_idle.set()
        self._continuation_pending = False

    def _get_ws_url(self) -> str:
        return self.WS_URL

    def _get_ws_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _build_session_params(self, instructions: str, tools: list[dict]) -> dict:
        """Build the ``session`` object of ``session.start``.

        GPT-Live rejects unknown fields, so only documented ones are sent.
        """
        cfg = self.session_config
        audio_format = _live_audio_format(cfg.input_format, cfg.input_sample_rate)
        if audio_format != _live_audio_format(
            cfg.output_format, cfg.output_sample_rate
        ):
            raise ValueError("GPT-Live uses one audio format for input and output")
        responses: dict[str, Any] = {"model": self.delegate_model}
        if tools:
            responses["tools"] = tools
        return {
            "model": cfg.model,
            "instructions": instructions,
            "audio": {"format": audio_format, "output": {"voice": cfg.voice}},
            "delegation": {"type": "responses", "responses": responses},
        }

    async def connect(self) -> None:
        self._reset_live_state()
        await super().connect()

    # -- outbound ---------------------------------------------------------

    async def _send_event(self, event_type: str, data: dict) -> None:
        """Translate a Realtime client event and send it.

        Replaces the base bookkeeping: GPT-Live sends no ``response.done`` for
        the voice reply, so a cleared reply-idle flag would never be set again.
        """
        if not self._ws:
            raise RuntimeError("Not connected to GPT-Live")
        bound = _TOOL_TASK_SOCKET.get(None)
        if bound is not None and bound is not self._ws:
            raise _StaleToolOutput(event_type)
        for event in await self._translate_outbound(event_type, data):
            await self._ws.send(json.dumps(event))

    async def _translate_outbound(self, event_type: str, data: dict) -> list[dict]:
        if event_type == "session.update":
            return [{"type": "session.start", "session": data["session"]}]
        if event_type == "input_audio_buffer.append":
            return [{"type": "session.input_audio.append", "audio": data["audio"]}]
        if event_type in _DROPPED_OUTBOUND:
            return []
        if event_type == "conversation.item.create":
            item = data.get("item") or {}
            if item.get("type") == "function_call_output":
                # The delegate ignores outputs sent before its run completes.
                await self._delegate_idle.wait()
                self._continuation_pending = True
                return [{"type": "response.item.create", "item": item}]
            text = _message_text(item)
            if not text:
                return []
            return [self._append_event("session.commentary.append", text)]
        if event_type == "response.create":
            instructions = (data.get("response") or {}).get("instructions")
            if instructions:
                return [self._append_event("session.instructions.append", instructions)]
            if self._continuation_pending:
                self._continuation_pending = False
                return [{"type": "response.create"}]
            # The voice model answers commentary on its own.
            return []
        logger.debug("GPT-Live: no equivalent for client event %s", event_type)
        return []

    @staticmethod
    def _append_event(event_type: str, content: str) -> dict:
        return {
            "type": event_type,
            "content": content[:_MAX_APPEND_CHARS],
            "delegation_id": None,
        }

    # -- inbound ----------------------------------------------------------

    def _translate_inbound(self, event: dict) -> list[dict]:
        kind = event.get("type", "")
        if kind == "session.started":
            return [{"type": "session.updated", "session": event.get("session")}]
        if kind == "session.output_audio.delta":
            return [{"type": "response.output_audio.delta", "delta": event["delta"]}]
        if kind == "session.output_transcript.delta":
            out = self._flush_user()
            self._ai_text.append(event.get("delta", ""))
            out.append(
                {
                    "type": "response.output_audio_transcript.delta",
                    "delta": event.get("delta", ""),
                }
            )
            return out
        if kind == "session.input_transcript.delta":
            out = self._flush_ai()
            if not self._user_text:
                self._user_turns += 1
                out.append(
                    {
                        "type": "input_audio_buffer.speech_started",
                        "item_id": self._user_item_id(),
                    }
                )
            self._user_text.append(event.get("delta", ""))
            return out
        if kind == "session.delegation.created":
            logger.info("GPT-Live delegation %s", event.get("delegation"))
            return []
        if kind == "response.event":
            return self._translate_delegate(event.get("event") or {})
        if kind == "error":
            return [event]
        if kind == "session.closed":
            logger.info("GPT-Live session closed: %s", event.get("reason"))
        return []

    def _translate_delegate(self, inner: dict) -> list[dict]:
        kind = inner.get("type", "")
        if kind == "response.created":
            self._delegate_idle.clear()
        elif kind in _DELEGATE_DONE_TYPES:
            self._delegate_idle.set()
        elif kind == "response.output_item.done":
            item = inner.get("item") or {}
            if item.get("type") == "function_call":
                return [
                    {
                        "type": "response.function_call_arguments.done",
                        "call_id": item.get("call_id", ""),
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments") or "{}",
                    }
                ]
        return []

    def _user_item_id(self) -> str:
        return f"live_user_{self._user_turns}"

    def _flush_user(self) -> list[dict]:
        text = "".join(self._user_text).strip()
        self._user_text = []
        if not text:
            return []
        return [
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": self._user_item_id(),
                "transcript": text,
            }
        ]

    def _flush_ai(self) -> list[dict]:
        text = "".join(self._ai_text).strip()
        self._ai_text = []
        if not text:
            return []
        return [{"type": "response.output_audio_transcript.done", "transcript": text}]

    async def disconnect(self, **kwargs) -> None:
        # No done events: deliver the turns still open when the call ends.
        for event in self._flush_user() + self._flush_ai():
            await self._handle_event(event)
        await super().disconnect(**kwargs)
