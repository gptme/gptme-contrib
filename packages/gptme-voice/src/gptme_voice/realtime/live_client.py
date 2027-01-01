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
  output sent earlier is silently ignored; one sent 12 s later is accepted.
  Parallel calls of one run are all answered before it is continued once.
  Every run must be continued: while one is open, nothing else is delegated.
- The server owns barge-in, so ``response.cancel`` is dropped.
- There are no speech-started, reply-done or transcript-done events. Output
  audio frames stream at real time for the whole session, silence included, so
  they serve as the clock: a reply starts with its first transcript delta (or
  delegate run) and ends after ``_REPLY_QUIET_SECONDS`` of quiet frames. Quiet
  frames between replies are not forwarded.
- The caller's transcript trails the audio: its last words can arrive after the
  reply has started, and are not a barge-in.
- It replies after about 1.3 s of silence, also in the middle of a sentence, so a
  reply often starts just as the caller goes on. ``speech_eagerness: low`` and
  instructions did not stop that. Its transcript shows the caller 1-2 s late, so
  the caller's audio is measured here, and a reply's opening is held back while
  the caller talks (see ``_hold_speech``).

Wire protocol was measured against the live API; see the PR that added this
module for the probe results.
"""

import asyncio
import audioop
import base64
import contextvars
import dataclasses
import json
import logging
from typing import Any

from . import call_record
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
# Context appends are capped at 500 tokens. Budget in weighted characters: ASCII
# counts 1 (>= ~2 chars/token even for hashes and identifiers), anything else
# counts 3 (CJK runs near one token per character), so 1000 stays under the cap.
_MAX_APPEND_CHARS = 1000
# Room kept for "(Part 99 of 99. Wait for the last part.) " so the part as sent,
# prefix included, stays inside the budget.
_PART_PREFIX_RESERVE = 48
_NON_ASCII_WEIGHT = 3
# Quiet output audio that ends a reply. Pauses inside speech measured < 0.3 s.
_REPLY_QUIET_SECONDS = 0.8
# Caller transcript this soon after a reply starts is the tail of the turn
# being answered (measured up to 0.3 s late), not a barge-in.
_LATE_USER_TEXT_SECONDS = 1.0
# 16-bit RMS. Between replies the stream measured 0-31, speech 600+.
_QUIET_RMS = 60
# A reply's opening waits this long for a caller who is just going on. Most of it is
# free: the transcript that starts the hold runs ahead of the audio.
_HOLD_SECONDS = 0.5
# The caller has stopped after this much quiet; gaps between words are shorter.
_CALLER_QUIET_SECONDS = 0.5
# Caller sound that outlasts a held reply by less than this is a cough or an "uh",
# which the model does not answer: play the reply late instead of dropping it.
_CALLER_TURN_SECONDS = 0.7
# A caller heard during the hold may only be pausing, so the reply then waits this
# long: more than the 1.3 s after which the model answers afresh, and long enough
# for his words to arrive and open their turn before the reply is played.
_CALLER_PAUSE_SECONDS = 1.6
# Sound without words (a TV, a street) holds a reply no longer than this. Words
# arrive up to 2 s late.
_HOLD_WITHOUT_WORDS_SECONDS = 2.5
# Caller audio is voice when it is this loud, this far above the line's noise, for
# this long. Phone speech measures 1000+.
_VOICE_RMS = 240
_VOICE_OVER_NOISE = 4
_VOICE_MIN_SECONDS = 0.06
_NOISE_RISE_PER_SECOND = 0.2
# Client-side lifecycle events. Not response.created/done: those drive the base
# class's one-reply-at-a-time gate, which GPT-Live does not have.
_REPLY_STARTED = "live.reply_started"
_REPLY_DONE = "live.reply_done"
_REPLY_UNHEARD = "live.reply_unheard"
# The delegate run whose call the current tool task is answering.
_TOOL_RUN: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "gptme_voice_live_tool_run", default=None
)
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


_DELEGATE_LOG_CHARS = 300


def _delegate_end_detail(inner: dict) -> str:
    """Status and error of a delegate run that did not complete."""
    response = inner.get("response") or {}
    detail = {
        key: response[key]
        for key in ("status", "error", "incomplete_details")
        if response.get(key)
    }
    return json.dumps(detail)[:_DELEGATE_LOG_CHARS] if detail else "<no detail>"


def _delegate_message_text(item: dict) -> str:
    """A delegate message's text, including a refusal (which has no ``text``)."""
    parts = item.get("content") or []
    return " ".join(
        str(p.get("text") or p.get("refusal") or "")
        for p in parts
        if isinstance(p, dict)
    ).strip()


def _message_text(item: dict) -> str:
    parts = item.get("content") or []
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()


# GPT-Live decides itself when to speak, so a request for quiet can only be
# honoured by the model. Without this it answers "let me think" turns.
_QUIET_INSTRUCTIONS = (
    "\n\nQUIET ON REQUEST: when the caller asks you not to reply, to be quiet, "
    "or to let them think, say nothing at all, not even an acknowledgement. "
    "Stay completely silent while they think aloud, including when they pause. "
    "Speak again when they ask you a question, give you a new instruction or "
    "correction, or invite you to speak."
)


def _delegation_instructions(tools: list[dict]) -> str:
    """Tell the voice model what it can delegate; only the delegate sees tools."""
    names = [tool["name"] for tool in tools if tool.get("name")]
    if not names:
        return ""
    text = (
        "\n\nTOOLS: you have no tools yourself. Delegation runs them for you: "
        f"{', '.join(names)}. Wherever these instructions say to call a tool, "
        "delegate that action."
    )
    if "hangup" in names:
        text += (
            " Saying goodbye does not end the call. When the caller asks to hang "
            "up or says goodbye, say goodbye and delegate the hangup in that "
            "same turn."
        )
    return text


def _split_text(text: str, limit: int) -> list[str]:
    """Split at whitespace into pieces of at most ``limit`` weighted characters."""
    pieces = []
    while True:
        used = fit = 0
        for fit, ch in enumerate(text):
            used += 1 if ch.isascii() else _NON_ASCII_WEIGHT
            if used > limit:
                break
        else:
            fit = len(text)
        if fit >= len(text):
            break
        cut = max(text.rfind(" ", 1, fit + 1), text.rfind("\n", 1, fit + 1))
        if cut <= 0:
            cut = max(fit, 1)
        pieces.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        pieces.append(text)
    return pieces


class GPTLiveClient(OpenAIRealtimeClient):
    """OpenAI GPT-Live through the Realtime client interface (see module doc)."""

    WS_URL = "wss://api.openai.com/v1/live/sessions"
    # session.started is translated to session.updated.
    _SESSION_READY_EVENTS = frozenset({"session.updated"})
    # It produces no output, not even a requested greeting, while no audio comes in.
    NEEDS_INPUT_TO_SPEAK = True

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
        self._user_open = False  # caller turn not answered yet
        self._user_turns = 0
        self._answering_reply = 0  # the reply that answered the last caller turn
        self._ai_text: list[str] = []
        self._replies = 0
        self._reply_active = False
        self._reply_seconds = 0.0  # output audio since the reply started
        self._quiet_seconds = 0.0  # ... since it last had speech or text
        self._speaking = False  # the caller hears the current reply
        # A reply's opening, not yet played: (transcript delta, audio delta).
        self._held: list[tuple[str, str]] = []
        self._held_seconds = 0.0
        self._held_quiet_seconds = 0.0
        self._held_voice_seconds = 0.0  # caller voice while it was held
        self._noise_rms = _VOICE_RMS / _VOICE_OVER_NOISE
        self._voice_run = 0.0  # unbroken loud caller audio
        # Caller audio since the last voice in it. Not output audio: that can arrive
        # in bursts, which would look like silence.
        self._caller_quiet = float("inf")
        self._words_quiet = float("inf")  # output audio since the caller's last words
        self._delegate_idle = asyncio.Event()
        self._delegate_idle.set()
        self._run = 0
        self._call_runs: dict[str, int] = {}  # unanswered call_id -> run
        self._runs_to_continue: set[int] = set()
        self._continued_runs: set[int] = set()
        self._continue_unacked = False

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
            "instructions": instructions
            + _QUIET_INSTRUCTIONS
            + _delegation_instructions(tools),
            "audio": {"format": audio_format, "output": {"voice": cfg.voice}},
            "delegation": {"type": "responses", "responses": responses},
        }

    async def connect(self) -> None:
        self._reset_live_state()
        await super().connect()

    # -- outbound ---------------------------------------------------------

    def _live_ws(self, event_type: str) -> Any:
        if not self._ws:
            raise RuntimeError("Not connected to GPT-Live")
        bound = _TOOL_TASK_SOCKET.get(None)
        if bound is not None and bound is not self._ws:
            raise _StaleToolOutput(event_type)
        return self._ws

    async def _send_event(self, event_type: str, data: dict) -> None:
        """Translate a Realtime client event and send it.

        Replaces the base bookkeeping: GPT-Live sends no ``response.done`` for
        the voice reply, so a cleared reply-idle flag would never be set again.
        """
        ws = self._live_ws(event_type)
        if event_type == "input_audio_buffer.append":
            self._on_caller_audio(data["audio"])
        item = data.get("item") or {}
        if item.get("type") == "function_call_output":
            await self._send_tool_output(item)
            return
        if event_type == "response.create" and _TOOL_TASK_SOCKET.get(None) is not None:
            run = _TOOL_RUN.get()
            # A sibling's auto-respond, or this call's own _send_tool_output,
            # may already have continued the run. Do not queue it again.
            if run is not None and run not in self._continued_runs:
                self._runs_to_continue.add(run)
                await self._continue_run_if_answered(run)
            return
        for event in self._translate_outbound(event_type, data):
            await ws.send(json.dumps(event))
        if event_type == "response.create" and self._reply_active:
            # A typed message sent mid-reply is answered by the reply already
            # running: no new reply start will come, so don't make it wait one.
            self._response_started.set()

    async def _cancel_until_idle(self, deadline: float) -> bool:
        """Nothing to cancel: GPT-Live has no cancel, the server owns barge-in.

        The base gate keys off ``response.created``/``done``, which never
        arrive here, so it would neither cancel nor see a reply as active. A
        typed message goes in as commentary and the voice model folds it into
        its answer; the reply already speaking is not interrupted.
        """
        return False

    @staticmethod
    def _should_auto_respond_after_function_output(name: str, result: Any) -> bool:
        """Always: the voice model delegates nothing more while a run is open.

        The base class skips this for a subagent dispatch and for a hangup. Here
        that disables every later tool, and a hangup the caller talked over
        could never be repeated.
        """
        return True

    async def _wait_delegate_idle(self) -> None:
        while not self._delegate_idle.is_set():
            await self._delegate_idle.wait()

    async def _send_tool_output(self, item: dict) -> None:
        call_id = item.get("call_id", "")
        run = self._call_runs.get(call_id)
        _TOOL_RUN.set(run)
        # The delegate ignores outputs sent before its run completes.
        await self._wait_delegate_idle()
        await self._live_ws("function_call_output").send(
            json.dumps({"type": "response.item.create", "item": item})
        )
        self._call_runs.pop(call_id, None)
        if run is not None:
            # A sibling may have asked for the continuation while this call
            # was still open.
            await self._continue_run_if_answered(run)

    async def _continue_run_if_answered(self, run: int) -> None:
        """Continue a delegate run once, after its last call is answered."""
        if (
            self._closing
            or run not in self._runs_to_continue
            or run in self._call_runs.values()
            or run in self._continued_runs
        ):
            return
        self._runs_to_continue.discard(run)
        self._continued_runs.add(run)
        await self._wait_delegate_idle()
        if self._closing:
            # The call ended while this waited: a new run would have no listener.
            return
        ws = self._live_ws("response.create")
        self._delegate_idle.clear()
        self._continue_unacked = True
        await ws.send(json.dumps({"type": "response.create"}))

    def _translate_outbound(self, event_type: str, data: dict) -> list[dict]:
        if event_type == "session.update":
            return [{"type": "session.start", "session": data["session"]}]
        if event_type == "input_audio_buffer.append":
            return [{"type": "session.input_audio.append", "audio": data["audio"]}]
        if event_type in _DROPPED_OUTBOUND:
            return []
        if event_type == "conversation.item.create":
            text = _message_text(data.get("item") or {})
            return self._append_events("session.commentary.append", text)
        if event_type == "response.create":
            # The voice model answers commentary on its own, so only a greeting
            # (a reply with instructions) has anything to send.
            instructions = (data.get("response") or {}).get("instructions") or ""
            return self._append_events("session.instructions.append", instructions)
        logger.debug("GPT-Live: no equivalent for client event %s", event_type)
        return []

    @staticmethod
    def _append_events(event_type: str, content: str) -> list[dict]:
        parts = _split_text(content, _MAX_APPEND_CHARS)
        if len(parts) > 1:
            parts = _split_text(content, _MAX_APPEND_CHARS - _PART_PREFIX_RESERVE)
            parts = [
                f"(Part {n} of {len(parts)}. Wait for the last part.) {part}"
                for n, part in enumerate(parts, 1)
            ]
        return [
            {"type": event_type, "content": part, "delegation_id": None}
            for part in parts
        ]

    # -- inbound ----------------------------------------------------------

    def _translate_inbound(self, event: dict) -> list[dict]:
        kind = event.get("type", "")
        if kind == "session.started":
            return [{"type": "session.updated", "session": event.get("session")}]
        if kind == "session.output_audio.delta":
            return self._on_output_audio(event.get("delta", ""))
        if kind == "session.output_transcript.delta":
            delta = event.get("delta", "")
            if not self._speaking:
                self._held.append((delta, ""))
                self._held_quiet_seconds = 0.0
                return []
            return self._speak(delta)
        if kind == "session.input_transcript.delta":
            return self._on_user_text(event.get("delta", ""))
        if kind == "session.delegation.created":
            logger.info("GPT-Live delegation %s", event.get("delegation"))
            return []
        if kind == "response.event":
            return self._translate_delegate(
                event.get("event") or {}, event.get("delegation_id")
            )
        if kind == "error":
            if self._continue_unacked:
                # The continuation was rejected: no run will report completion.
                self._continue_unacked = False
                self._delegate_idle.set()
            return [event]
        if kind == "session.closed":
            logger.info("GPT-Live session closed: %s", event.get("reason"))
        return []

    def _translate_delegate(
        self, inner: dict, delegation_id: str | None = None
    ) -> list[dict]:
        # The delegate's runs are logged so a wrong or missing tool call can be
        # traced to what the delegate actually did: its input is not visible,
        # and a transcript-only replay of it does not reproduce its choices.
        kind = inner.get("type", "")
        if kind == "response.created":
            self._run += 1
            self._continue_unacked = False
            self._delegate_idle.clear()
            logger.info(
                "GPT-Live delegate run %d started (delegation %s)",
                self._run,
                delegation_id,
            )
            # Part of the reply: a hangup call can precede any speech.
            return self._start_reply()
        if kind in _DELEGATE_DONE_TYPES:
            self._delegate_idle.set()
            self._quiet_seconds = 0.0
            if kind != "response.completed":
                logger.warning(
                    "GPT-Live delegate run %d ended %s: %s",
                    self._run,
                    kind,
                    _delegate_end_detail(inner),
                )
        elif kind == "response.output_item.done":
            item = inner.get("item") or {}
            if item.get("type") == "message":
                logger.info(
                    "GPT-Live delegate run %d replied: %s",
                    self._run,
                    _delegate_message_text(item)[:_DELEGATE_LOG_CHARS],
                )
            elif item.get("type") == "function_call":
                logger.info(
                    "GPT-Live delegate run %d called %s %s",
                    self._run,
                    item.get("name", ""),
                    (item.get("arguments") or "{}")[:_DELEGATE_LOG_CHARS],
                )
                call_id = item.get("call_id", "")
                if self.on_function_call:
                    self._call_runs[call_id] = self._run
                return [
                    {
                        "type": "response.function_call_arguments.done",
                        "call_id": call_id,
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments") or "{}",
                    }
                ]
        return []

    def _speak(self, text: str) -> list[dict]:
        self._quiet_seconds = 0.0
        self._ai_text.append(text)
        return [{"type": "response.output_audio_transcript.delta", "delta": text}]

    @staticmethod
    def _measure(delta: str, audio_format: str, sample_rate: int) -> tuple[int, float]:
        """RMS and seconds of one audio chunk."""
        audio = base64.b64decode(delta)
        if audio_format == "pcm16":
            pcm = audio[: len(audio) // 2 * 2]
            return audioop.rms(pcm, 2), len(pcm) / 2 / sample_rate
        decode = audioop.ulaw2lin if audio_format == "g711_ulaw" else audioop.alaw2lin
        return audioop.rms(decode(audio, 2), 2), len(audio) / 8000

    def _on_caller_audio(self, delta: str) -> None:
        cfg = self.session_config
        rms, seconds = self._measure(delta, cfg.input_format, cfg.input_sample_rate)
        loud = rms > max(_VOICE_RMS, self._noise_rms * _VOICE_OVER_NOISE)
        self._noise_rms = min(
            self._noise_rms * (1 + _NOISE_RISE_PER_SECOND * seconds),
            max(rms, _VOICE_RMS / _VOICE_OVER_NOISE),
        )
        self._voice_run = self._voice_run + seconds if loud else 0.0
        if self._voice_run >= _VOICE_MIN_SECONDS:
            self._caller_quiet = 0.0
            if self._held:
                self._held_voice_seconds += seconds
        else:
            self._caller_quiet += seconds

    def _on_output_audio(self, delta: str) -> list[dict]:
        cfg = self.session_config
        rms, seconds = self._measure(delta, cfg.output_format, cfg.output_sample_rate)
        quiet = rms < _QUIET_RMS
        self._words_quiet += seconds
        if not self._speaking and (self._held or not quiet):
            return self._hold_speech(delta, seconds, quiet)
        if not self._reply_active:
            return []
        self._reply_seconds += seconds
        self._quiet_seconds = self._quiet_seconds + seconds if quiet else 0.0
        if self._quiet_seconds >= _REPLY_QUIET_SECONDS and self._delegate_idle.is_set():
            return self._end_reply()
        return [{"type": "response.output_audio.delta", "delta": delta}]

    def _caller_talking(self) -> bool:
        return self._caller_quiet < (
            _CALLER_PAUSE_SECONDS if self._held_voice_seconds else _CALLER_QUIET_SECONDS
        )

    def _hold_speech(self, delta: str, seconds: float, quiet: bool) -> list[dict]:
        """Hold a reply's opening until the caller has stopped talking.

        It is then played from its start. When the model stopped meanwhile, it
        either gave way or had finished a short answer. Both are dropped and the
        model is told, so that it answers the whole turn and repeats the answer.
        """
        self._held.append(("", delta))
        self._held_seconds += seconds
        if self._reply_active:
            # A delegate run started the reply: words that come well into the
            # hold are a new turn, and must still cancel its hangup.
            self._reply_seconds += seconds
        self._held_quiet_seconds = self._held_quiet_seconds + seconds if quiet else 0.0
        if self._held_seconds < _HOLD_SECONDS:
            return []
        if (
            self._held_quiet_seconds >= _REPLY_QUIET_SECONDS
            and self._held_voice_seconds >= _CALLER_TURN_SECONDS
            and self._words_quiet < self._held_seconds  # words, not a television
        ):
            text = "".join(text for text, _ in self._held).strip()
            self._clear_held()
            logger.info("GPT-Live reply not played, the caller was talking: %s", text)
            out = self._end_reply()
            if out:
                # A delegate run started it, perhaps with a hangup: the caller took
                # the floor, even if his words counted as the tail of his last turn.
                out.append({"type": "input_audio_buffer.speech_started"})
            if text:
                out.append({"type": _REPLY_UNHEARD, "text": text})
            return out
        if (
            self._caller_talking()
            and min(self._held_seconds, self._words_quiet) < _HOLD_WITHOUT_WORDS_SECONDS
        ):
            return []
        held = self._held
        # After a wait the last words of the caller's turn can still be on their way.
        elapsed = 0.0 if self._held_voice_seconds else self._held_seconds
        self._clear_held()
        if not self._reply_active and not any(text for text, _ in held):
            # A click between replies: play it, but it answers nothing.
            return [
                {"type": "response.output_audio.delta", "delta": audio}
                for _, audio in held
            ]
        out = self._start_reply()
        if out:
            self._reply_seconds += elapsed
        self._speaking = True
        for text, audio in held:
            if text:
                out += self._speak(text)
            else:
                out.append({"type": "response.output_audio.delta", "delta": audio})
        return out

    def _clear_held(self) -> None:
        self._held = []
        self._held_seconds = self._held_quiet_seconds = self._held_voice_seconds = 0.0

    def _on_user_text(self, delta: str) -> list[dict]:
        if self._event_notice is not None:
            self._event_notice.set()  # keep the teardown drain open
        if delta.strip():
            self._words_quiet = 0.0
        if self._user_open or not delta.strip():
            self._user_text.append(delta)
            return []
        if (
            self._reply_active
            and self._answering_reply == self._replies
            and self._reply_seconds < _LATE_USER_TEXT_SECONDS
        ):
            # Same item_id: the fuller text replaces the one already delivered.
            self._user_text.append(delta)
            return self._user_transcript()
        out = self._end_reply()
        self._user_text = [delta]
        self._user_open = True
        self._user_turns += 1
        out.append(
            {
                "type": "input_audio_buffer.speech_started",
                "item_id": self._user_item_id(),
            }
        )
        return out

    def _start_reply(self) -> list[dict]:
        if self._reply_active:
            return []
        self._reply_active = True
        self._reply_seconds = self._quiet_seconds = 0.0
        self._replies += 1
        if self._user_open:
            self._answering_reply = self._replies
        self._turn_starts[("assistant", self._reply_id())] = call_record.utc_now_iso()
        return [*self._flush_user(), {"type": _REPLY_STARTED}]

    def _end_reply(self) -> list[dict]:
        if not self._reply_active:
            return []
        self._reply_active = self._speaking = False
        return [*self._flush_ai(), {"type": _REPLY_DONE}]

    async def _dispatch_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == _REPLY_UNHEARD:
            if self._closing:
                return
            note = (
                f'The caller was talking and did not hear you say: "{event["text"]}" '
                "If that answered a question, say it again once they have finished."
            )
            for part in self._append_events("session.thinking.append", note):
                await self._live_ws(part["type"]).send(json.dumps(part))
            return
        if kind not in (_REPLY_STARTED, _REPLY_DONE):
            await super()._dispatch_event(event)
            return
        started = kind == _REPLY_STARTED
        if self.latency_trace is not None:
            self.latency_trace.observe_event(
                "response.created" if started else "response.done"
            )
        if started:
            self._response_started.set()  # a typed message waits for its reply
            # The base class waits for ``_response_idle`` after a reply starts;
            # that is not kept here. A message handed over during a reply would
            # be counted as not covered by it, so the turn ends with the reply.
            self._turn_settled.clear()
        else:
            self._turn_settled.set()
        callback = self.on_response_start if started else self.on_response_end
        if callback:
            await self._call_callback(callback)
        if not started and self.on_audio_end:
            # Other providers send audio.done; /local clients key off its audio_end.
            await self._call_callback(self.on_audio_end)

    def _user_item_id(self) -> str:
        return f"live_user_{self._user_turns}"

    def _reply_id(self) -> str:
        return f"live_reply_{self._replies}"

    def _user_transcript(self) -> list[dict]:
        text = "".join(self._user_text).strip()
        if not text:
            return []
        return [
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": self._user_item_id(),
                "transcript": text,
            }
        ]

    def _flush_user(self) -> list[dict]:
        if not self._user_open:
            return []
        self._user_open = False  # text is kept: late words extend this turn
        return self._user_transcript()

    def _flush_ai(self) -> list[dict]:
        text = "".join(self._ai_text).strip()
        self._ai_text = []
        if not text:
            return []
        return [
            {
                "type": "response.output_audio_transcript.done",
                "response_id": self._reply_id(),
                "transcript": text,
            }
        ]

    async def disconnect(self, **kwargs) -> None:
        try:
            await super().disconnect(**kwargs)
        finally:
            # No done events: deliver the turns still open, including text that
            # arrived while the base class drained the socket.
            for event in self._flush_user() + self._flush_ai():
                await self._handle_event(event)
