"""Browser (webui) voice calls on ``/voice``.

A browser call streams PCM audio both ways over one websocket. When
gptme-server runs gptme-voice as its sidecar, the call is bound to a
conversation: its history and workspace shape the session, transcript turns
are posted to it live, typed messages join the call, and probe calls
(``?probe=1``) report what happened without leaving a trace.

Split out of ``server.py``; :class:`~gptme_voice.realtime.server.VoiceServer`
delegates to :func:`handle_browser_websocket`. Server-module names are reached
through ``_srv`` at call time (the import is circular), which also keeps them
patchable in tests via ``gptme_voice.realtime.server``.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import websockets
from starlette.websockets import WebSocketDisconnect

from . import gateway as _gw
from . import server as _srv
from . import session_operator as _operator
from .call_scoped_lookup import (
    CallScopedLookup,
    call_scoped_enabled,
    maybe_wrap_lookup_runner,
    receipt_dir_for,
)
from .conversation_link import ConversationLookup
from .resumable import ResumableSocket, _close_quietly

if TYPE_CHECKING:
    from .conversation_link import LiveTranscriptSink
    from .openai_client import OpenAIRealtimeClient
    from .server import TranscriptTurn, VoiceServer


def _same_dir(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return a == b
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return False


def _lookups_in_conversation() -> bool:
    """Whether webui calls run lookups as steps of their conversation.

    ``GPTME_VOICE_LOOKUP_MODE=subagent`` keeps the separate gptme subprocess.
    """
    mode = os.environ.get("GPTME_VOICE_LOOKUP_MODE", "conversation")
    return mode.strip().lower() != "subagent"


def _is_probe_call(websocket) -> bool:
    """``?probe=1``: a test call that leaves no trace.

    Probe calls get transcript and tool-result events on the websocket (so a
    probe client can check what happened) and skip all post-call bookkeeping:
    no call record, call history, post-call unit or transcript promotion.
    """
    query_params = getattr(websocket, "query_params", {}) or {}
    return str(query_params.get("probe", "")).lower() in ("1", "true", "yes")


def _probe_caller_id() -> str:
    """A fresh caller id for a probe call, never shared with a real caller."""
    return f"probe-{uuid.uuid4().hex[:12]}"


def _probe_reporting(websocket, on_ai_transcript, on_user_transcript):
    """Wrap transcript callbacks to also report each turn to a probe client."""

    async def _send(event: dict) -> None:
        try:
            await websocket.send_text(json.dumps(event))
        except Exception:  # client gone: reporting must never break the call
            pass

    async def _ai(text: str) -> None:
        await on_ai_transcript(text)
        await _send({"type": "transcript", "role": "assistant", "text": text})

    pending: set[asyncio.Task[None]] = set()

    def _user(text: str, item_id: str | None = None) -> None:
        on_user_transcript(text, item_id)
        # Keep a reference until sent (a bare task can be garbage-collected).
        task = asyncio.ensure_future(
            _send(
                {"type": "transcript", "role": "user", "text": text}
                # Grok repeats a turn as it grows; the id lets the page update it.
                | ({"id": item_id} if item_id else {})
            )
        )
        pending.add(task)
        task.add_done_callback(pending.discard)

    def _wrap_result(inject):
        async def _on_result(text: str) -> None:
            await _send({"type": "tool_result", "text": text[:2000]})
            await inject(text)

        return _on_result

    return _ai, _user, _wrap_result


def _notify_after(sink, on_ai_transcript, on_user_transcript):
    """Wrap transcript callbacks so *sink* hears about every change."""

    async def _ai(text: str) -> None:
        await on_ai_transcript(text)
        sink.notify()

    def _user(text: str, item_id: str | None = None) -> None:
        on_user_transcript(text, item_id)
        sink.notify()

    return _ai, _user


async def handle_browser_websocket(server: VoiceServer, websocket):
    """
    Handle WebSocket connection for browser voice transport.

    Accepts raw binary PCM16 audio frames at 16kHz from the browser side.
    Control messages remain JSON text frames.

    When run as gptme-server's sidecar (``GPTME_VOICE_BROWSER_SECRET``
    set), the server's tunnel must present the secret, and the call is
    bound to the ``conversation_id`` it passes: the realtime model gets
    the conversation's recent history, tools run in its workspace, and
    transcript turns are appended to it live.

    With neither a secret nor a gateway, only loopback peers are accepted, and
    of web pages only those served from this machine.

    In gateway mode (``GPTME_VOICE_GATEWAY_REDEEM_URL``) the call is bound by
    a single-use ``?ticket=`` instead, redeemed for the instance's URL, token
    and conversation; see :mod:`gptme_voice.realtime.gateway`. A browser that
    lost its connection rejoins with ``?resume=`` instead; see
    :mod:`gptme_voice.realtime.resumable`.
    """
    if not server.gateway_redeem_url:
        await _handle_browser_call(server, websocket, None)
        return
    query_params = getattr(websocket, "query_params", {}) or {}
    if resume_token := str(query_params.get("resume") or ""):
        await _rejoin(server, websocket, resume_token)
        return
    gateway = await _redeem_or_close(server, websocket)
    if gateway is None:
        return
    try:
        await _handle_browser_call(server, websocket, gateway)
    finally:
        # After the call's own teardown (usage flushed): release its hold,
        # however it ended. Not awaited: the release may retry for a while.
        _schedule_call_end(server, gateway.call_id)


def _schedule_call_end(server: VoiceServer, call_id: str | None) -> None:
    if not call_id:
        return
    if not server.gateway_end_url:
        if server.gateway_usage_url:  # billed, so the call holds credits
            _srv.logger.warning(
                "Gateway call %s: GPTME_VOICE_GATEWAY_END_URL unset, its hold is "
                "not released",
                call_id,
            )
        return
    _gw.schedule_call_end(server.gateway_end_url, server.gateway_token, call_id)


async def _handle_browser_call(
    server: VoiceServer, websocket, gateway: _gw.GatewayCall | None
) -> None:
    headers = getattr(websocket, "headers", None) or {}
    # Bytes: compare_digest raises TypeError on non-ASCII str arguments.
    if (
        gateway is None
        and server.browser_secret
        and not hmac.compare_digest(
            str(headers.get(_srv._BROWSER_SECRET_HEADER, "")).encode(),
            server.browser_secret.encode(),
        )
    ):
        _srv.logger.warning(
            "Rejecting /voice client %s: missing or wrong sidecar secret",
            _srv._websocket_peer_host(websocket) or "unknown",
        )
        await websocket.close(code=1008)
        return
    # Nothing else authenticates this caller, so only this machine may call, as
    # on /local: the call runs tools and reads call history as the operator.
    if (
        gateway is None
        and not server.browser_secret
        and not _srv._is_local_client(websocket)
    ):
        _srv.logger.warning(
            "Rejecting unauthenticated /voice client %s: set "
            "GPTME_VOICE_BROWSER_SECRET to accept clients and web pages from "
            "other machines",
            _srv._websocket_peer_host(websocket) or "unknown",
        )
        await websocket.close(code=1008)
        return

    query_params = getattr(websocket, "query_params", {}) or {}
    call_scoped_browser = (
        gateway is None
        and bool(server.browser_secret)
        # Same parsing as the adapter (strip + lower), so a call that gets a
        # CallScopedLookup also gets the resumable transport that keeps it.
        and call_scoped_enabled()
    )
    if call_scoped_browser and (resume_token := str(query_params.get("resume") or "")):
        await _rejoin(server, websocket, resume_token)
        return

    await websocket.accept()
    started_at = time.time()
    resumable: ResumableSocket | None = None

    server_url, server_key = server.gptme_server_url, server.gptme_server_key
    if gateway is not None:
        # Everything a gateway call is bound to comes from the redeemed ticket;
        # nothing in the browser's query string can change that. The caller id only
        # labels logs: no local state is keyed by it (see below).
        server_url, server_key = gateway.server_url, gateway.token
        conversation_id: str | None = gateway.conversation_id
        probe = False
        caller_id = f"gateway:{conversation_id}"
        handoff_id = None
    else:
        conversation_id = (
            str(websocket.query_params.get("conversation_id") or "") or None
            if server.browser_secret
            else None
        )
        probe = _is_probe_call(websocket)
        caller_id = (
            _probe_caller_id()
            if probe
            else f"webui:{conversation_id}"
            if conversation_id
            else server._get_local_caller_id(websocket)
        )
        # A probe must not consume a real caller's pending handoff bootstrap.
        handoff_id = None if probe else server._get_local_handoff_id(websocket)
    # The resumable wrapper exposes no peer address: read it first.
    web_search_allowed = gateway is None and _srv._is_loopback_host(
        _srv._websocket_peer_host(websocket)
    )
    if (gateway is not None or call_scoped_browser) and query_params.get(
        "resumable"
    ) == "1":
        # Resolve browser metadata before wrapping: the resumable transport
        # intentionally exposes no request headers or query parameters.
        websocket = resumable = ResumableSocket(websocket, server.gateway_resumes)
    realtime_client: OpenAIRealtimeClient | None = None
    tool_bridge: _srv.GptmeToolBridge | None = None
    transcript: list[TranscriptTurn] = []
    audio_converter = _srv.AudioConverter()
    live_sink: LiveTranscriptSink | None = None
    typed_lock = asyncio.Lock()
    typed_tasks: set[asyncio.Task[None]] = set()
    typed_text_tasks: set[asyncio.Task[None]] = set()  # waiting/delivering typed text
    decision_tasks: set[asyncio.Task[None]] = set()  # pending session_decision frames
    unknown_workspace: str | None = None  # private dir when the workspace is unknown
    same_workspace = True
    lookup_runner: ConversationLookup | CallScopedLookup | None = None
    tool_workspace = server.workspace
    heartbeat_task: asyncio.Task[None] | None = None
    usage_reporter: _gw.UsageReporter | None = None

    try:
        operator = None
        if gateway is None and (raw := os.environ.get("GPTME_VOICE_OPERATOR")):
            if (
                not server.browser_secret
                or not server_key
                or server_key == "auth-disabled"
                or not conversation_id
                or probe
                or resumable is not None
            ):
                await websocket.close(code=1008)
                return
            try:
                operator = _operator.SessionOperator(raw, websocket.send_text)
            except (TypeError, ValueError, KeyError, AttributeError):
                _srv.logger.error("Invalid GPTME_VOICE_OPERATOR configuration")
                await websocket.close(code=1011)
                return
            if conversation_id != operator.conversation:
                await websocket.close(code=1008)
                return
        context = None
        if (
            conversation_id
            and server_url
            and server_key
            and not probe  # a probe must not write into a real conversation
        ):
            context = await _srv.fetch_conversation_context(
                server_url, server_key, conversation_id
            )
            if context.workspace:
                tool_workspace = context.workspace
        if (gateway is not None or operator) and (
            context is None or not context.loaded
        ):
            # Without the conversation there is nowhere to post turns or run
            # lookups, and a gateway has no local fallback: end the call.
            _srv.logger.warning(
                "Gateway call: conversation %s could not be loaded", conversation_id
            )
            await websocket.close(code=1011)
            return
        # An unknown workspace (config unreadable) is not assumed to be the
        # server's: fail closed for the server workspace's context. A gateway
        # call's workspace is a path on the instance, never one here.
        workspace_known = (
            context is None or context.workspace_known
        ) and gateway is None
        same_workspace = workspace_known and _same_dir(tool_workspace, server.workspace)
        if not workspace_known:
            # Lookups must not run in (or read) the server's workspace on a
            # guess: give them an empty private directory instead.
            unknown_workspace = tempfile.mkdtemp(prefix="gptme-voice-unknown-ws-")
            tool_workspace = unknown_workspace
        # A call about another workspace gets that workspace's project prompt
        # (or the default if unknown), and none of the server workspace's
        # digest or call history. Passed only when needed, so the common case
        # calls the builder exactly as other transports do.
        other_workspace: dict[str, Any] = (
            {}
            if same_workspace
            else {
                "workspace_context": False,
                "base_instructions": server._base_instructions(
                    tool_workspace if workspace_known else None
                ),
            }
        )
        # A loaded conversation already holds earlier calls' live-posted
        # turns: resuming the last call as well would give the model each
        # of them twice.
        resume_caller = None if context is not None and context.loaded else caller_id
        instructions = await server._build_session_instructions(
            caller_id=resume_caller, handoff_id=handoff_id, **other_workspace
        )
        if context is not None and context.loaded and conversation_id:
            if context.instructions:
                instructions = f"{instructions}\n\n{context.instructions}"
            live_sink = _srv.LiveTranscriptSink(
                server_url=server_url,
                api_key=server_key,
                conversation_id=conversation_id,
                call_sid=f"webui-{uuid.uuid4().hex[:12]}",
                transcript=transcript,
                call_metadata={"source": "webui", "provider": server.provider},
            )
            # A gateway cannot run lookups itself: always in the conversation.
            # Call-scoped receipts stay off the gateway host: they store query
            # and result text, and the directory is keyed only by conversation.
            conversation_lookup = ConversationLookup(
                server_url=server_url,
                api_key=server_key,
                conversation_id=conversation_id,
                before_lookup=live_sink.flush,
            )
            if gateway is not None:
                lookup_runner = conversation_lookup
            elif _lookups_in_conversation():
                lookup_runner = maybe_wrap_lookup_runner(
                    conversation_lookup,
                    # Unknown workspace is a fresh temp dir per call; keeping it
                    # would give each call a different receipt identity and hide
                    # (or never interrupt) earlier receipts for this conversation.
                    workspace=(tool_workspace or "") if workspace_known else "",
                    conversation_id=conversation_id,
                    call_group_id=f"webui:{conversation_id}",
                    receipt_dir=receipt_dir_for(
                        server.state_dir, f"webui:{conversation_id}"
                    ),
                    transcript_boundary=lambda: len(transcript),
                )
        body_adapter = (
            None
            if gateway is not None
            else server._body_adapter_for_websocket(websocket, transport="browser")
        )
        rag_for_ws = (
            None
            if gateway is not None
            else server._rag_for_websocket(websocket, transport="browser")
        )
        if rag_for_ws is not None and not same_workspace:
            # The index covers the server's workspace, not the conversation's:
            # searching it would answer (and leak) from an unrelated workspace.
            _srv.logger.info(
                "workspace_search disabled: call workspace %s is not the indexed %s",
                tool_workspace,
                server.workspace,
            )
            rag_for_ws = None
        session_cfg = server._build_session_config(
            instructions=instructions,
            include_body_tools=body_adapter is not None,
            include_rag_tools=rag_for_ws is not None,
            include_web_search=web_search_allowed,
            context_sources=["bound_conversation"] if live_sink else [],
        )
        if operator:
            session_cfg.exclusive_tools = _operator.TOOLS
            session_cfg.instructions = _operator.INSTRUCTIONS
            session_cfg.context_sources = ["session_operator"]
        on_ai_transcript, on_user_transcript, _browser_hangup = (
            server._make_transcript_callbacks(
                transcript=transcript,
                websocket=websocket,
                source="browser",
                call_sid=None,
            )
        )
        if live_sink is not None:
            on_ai_transcript, on_user_transcript = _notify_after(
                live_sink, on_ai_transcript, on_user_transcript
            )
        # Every browser call shows its turns (the /browser page has a box for
        # them, and the webui ignores types it does not know); only a probe
        # also gets its tool results.
        on_ai_transcript, on_user_transcript, probe_wrap = _probe_reporting(
            websocket, on_ai_transcript, on_user_transcript
        )
        wrap_result = probe_wrap if probe else None
        if gateway is not None:
            # Bound what one reply can bill so the cloud credit hold can be
            # sized against it. Only the OpenAI GA session shape sends these.
            _gw.apply_token_caps(session_cfg, server)
        realtime_client = server._make_client(
            session_cfg,
            on_audio=lambda audio: server._send_browser_audio(websocket, audio),
            on_audio_end=lambda: server._send_browser_audio_end(websocket),
            on_ai_transcript=on_ai_transcript,
            on_user_transcript=on_user_transcript,
            # Barge-in: the caller started talking, so drop queued playback.
            # (audio_end only means the provider finished *streaming* the
            # reply, which is long before the browser finished playing it.)
            on_speech_started=lambda: send_browser_clear(websocket),
        )

        tool_bridge = _srv.GptmeToolBridge(
            workspace=tool_workspace,
            on_result=(
                wrap_result(realtime_client.inject_message)
                if wrap_result
                else realtime_client.inject_message
            ),
            on_cue=server._make_sound_cue_callback(websocket),
            on_hangup=_browser_hangup,
            caller_speech_generation=lambda: realtime_client.caller_speech_generation,
            # A handoff writes this process's handoff state: not for tenants.
            on_handoff=(
                None
                if gateway is not None
                else server._make_handoff_callback([caller_id], transcript)
            ),
            transcript_provider=lambda: transcript,
            body_adapter=body_adapter,
            rag=rag_for_ws,
            web_search_allowed=web_search_allowed,
            lookup_runner=lookup_runner,
            call_group_id=(
                f"ephemeral-{uuid.uuid4().hex}"
                if gateway is not None or probe or not same_workspace
                else await server._start_browser_bridge_call_group(caller_id)
            ),
            on_tool_calls_changed=live_sink.notify if live_sink is not None else None,
        )
        if gateway is None:
            server._seed_bridge_from_prior_leg(tool_bridge, caller_id)
        if live_sink is not None:
            live_sink.tool_calls = tool_bridge.get_tool_calls
        if operator:
            tool_bridge.operator = operator
        realtime_client.on_function_call = tool_bridge.handle_function_call
        # A rejected session.update must end the call instead of leaving
        # the caller with an unconfigured (or silent) provider session.
        hangup_after_failure = _srv._hangup_on_session_failure(_browser_hangup)

        async def _on_session_failed(reason: str) -> None:
            if gateway is None:
                await _send_error(websocket, reason)
            await hangup_after_failure(reason)

        realtime_client.on_session_failed = _on_session_failed

        if gateway is not None:
            realtime_client.max_reply_audio_bytes = _gw.reply_audio_byte_budget(
                server.gateway_max_reply_ms,
                session_cfg.output_format,
                session_cfg.output_sample_rate,
            )
        if gateway is not None and server.gateway_usage_url:
            usage_reporter = _gw.UsageReporter(
                server.gateway_usage_url,
                server.gateway_token,
                gateway,
                provider=server.provider,
                model=getattr(
                    getattr(realtime_client, "session_config", None),
                    "model",
                    session_cfg.model,
                ),
                on_end=lambda reason: _close_billing(websocket, reason),
            )
            realtime_client.on_response_usage = usage_reporter.report
        elif gateway is not None:
            _srv.logger.warning(
                "Gateway call %s: GPTME_VOICE_GATEWAY_USAGE_URL unset, usage "
                "is not reported",
                conversation_id,
            )

        await realtime_client.connect()
        if gateway is not None:
            heartbeat_task = asyncio.create_task(
                _gw.heartbeat(gateway, lambda: _close_revoked(websocket))
            )
        await websocket.send_text(json.dumps(_ready_message(resumable)))

        while True:
            message = await websocket.receive()
            message_type = message.get("type")
            if message_type == "websocket.disconnect":
                break

            audio_data = message.get("bytes")
            if isinstance(audio_data, bytes):
                await realtime_client.send_audio(
                    audio_converter.browser_to_openai(audio_data)
                )
                continue

            text = message.get("text")
            if not isinstance(text, str):
                continue

            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                _srv.logger.warning(
                    "Browser websocket: ignoring malformed JSON text frame"
                )
                continue
            if not isinstance(data, dict):
                continue  # valid JSON but not an object: ignore, like bad JSON
            if data.get("type") == "commit":
                await realtime_client.commit_audio()
            elif operator and data.get("type") == "session_decision":
                if len(decision_tasks) >= _srv._MAX_PENDING_TYPED_MESSAGES:
                    _srv.logger.warning(
                        "Browser websocket: dropping session_decision, %d already pending",
                        len(decision_tasks),
                    )
                    continue
                decision_id = data.get("id")
                decision: dict[str, object] = {
                    "id": (
                        decision_id
                        if isinstance(decision_id, str) and len(decision_id) <= 128
                        else None
                    ),
                    "approve": data.get("approve") is True,
                }
                task = asyncio.create_task(operator.decide(decision))
                typed_tasks.add(task)
                task.add_done_callback(typed_tasks.discard)
                decision_tasks.add(task)
                task.add_done_callback(decision_tasks.discard)
            elif data.get("type") == "text":
                # Queue only the capped text, not the frame: a waiting task
                # must not keep a whole oversized payload alive.
                typed_text = str(data.get("text") or "").strip()[
                    : _srv._MAX_TYPED_MESSAGE_CHARS
                ]
                if not typed_text:
                    continue
                if len(typed_text_tasks) >= _srv._MAX_PENDING_TYPED_MESSAGES:
                    _srv.logger.warning(
                        "Browser websocket: dropping typed message, %d already pending",
                        len(typed_text_tasks),
                    )
                    continue
                data = {"text": typed_text}
                # Off the receive loop: delivering a typed message can wait
                # for an interrupted reply to end, and microphone audio must
                # keep flowing meanwhile. The lock keeps typed turns in order.
                task = asyncio.create_task(
                    _typed_in_order(
                        server,
                        typed_lock,
                        websocket,
                        realtime_client,
                        transcript,
                        live_sink,
                        data,
                        probe,
                    )
                )
                typed_tasks.add(task)
                task.add_done_callback(typed_tasks.discard)
                typed_text_tasks.add(task)
                task.add_done_callback(typed_text_tasks.discard)

    except WebSocketDisconnect:
        pass
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "websocket is not connected" in msg:
            _srv.logger.debug(
                "Browser websocket already closed before receive: %s", exc
            )
        elif "not connected" in msg:
            # The page tells the user to read the server log, so say why here.
            _srv.logger.warning("Realtime provider disconnected: %s", exc)
            if gateway is None:
                await _send_error(websocket, str(exc))
        else:
            if gateway is None:
                await _send_error(websocket, str(exc))
            raise
    except Exception as e:
        _srv.logger.exception("Error handling browser connection: %s", e)
        if gateway is None:
            await _send_error(websocket, str(e))
    finally:
        if resumable is not None:
            resumable.end()  # before teardown: no rejoining a call being closed
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
        if typed_tasks:
            # A message typed just before hanging up is still delivered
            # and recorded; bounded, so a stuck provider can't hold teardown.
            _done, pending = await asyncio.wait(
                set(typed_tasks), timeout=_srv._TYPED_DRAIN_TIMEOUT_SECONDS
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        if realtime_client:
            try:
                await server._disconnect_realtime_client(realtime_client)
            except Exception:
                # Still flush the transcript and record the call.
                _srv.logger.exception("Error disconnecting the realtime client")
        if usage_reporter is not None:
            # After the provider session is closed: no more replies to bill.
            await usage_reporter.aclose()
        hangup_task: asyncio.Task[None] | None = None
        if isinstance(lookup_runner, CallScopedLookup):
            # Start the hangup (bounded by the 30s grace) but do not await it
            # here: the transcript flush and call record below must not wait
            # behind a running lookup after the realtime session is gone.
            hangup_task = asyncio.create_task(lookup_runner.hangup())
        try:
            if live_sink is not None:
                await live_sink.close()
            if unknown_workspace is not None:
                if tool_bridge is not None and getattr(
                    tool_bridge, "_pending_tasks", None
                ):
                    # A lookup may still run in it (mkdtemp has no finalizer, so it
                    # really stays); the OS temp cleanup removes it later.
                    _srv.logger.info(
                        "Leaving %s for a lookup still running", unknown_workspace
                    )
                else:
                    shutil.rmtree(unknown_workspace, ignore_errors=True)
            if probe or not same_workspace:
                # Probes leave no trace; a call about another workspace must not
                # land in this server workspace's call history or post-call runs.
                # No `return` here: inside `finally` it would discard an error or
                # cancellation already in flight.
                _srv.logger.info(
                    "%s call ended (%d turns); no call record",
                    "Probe" if probe else "Other-workspace",
                    len(transcript),
                )
            else:
                await server._on_call_end(
                    caller_id,
                    "browser",
                    transcript,
                    {
                        "caller_id": caller_id,
                        "provider": server.provider,
                        **({"handoff_id": handoff_id} if handoff_id else {}),
                        # Already posted turn by turn to the real conversation; the
                        # end-of-call promotion (keyed by caller id) must not repost.
                        **({"transcript_posted_live": "1"} if live_sink else {}),
                    },
                    tool_bridge=tool_bridge,
                    started_at=started_at,
                    session_config=getattr(realtime_client, "session_config", None),
                )
        finally:
            if hangup_task is not None:
                try:
                    await hangup_task
                except Exception:
                    _srv.logger.exception("call-scoped lookup hangup failed")
                finally:
                    if isinstance(lookup_runner, CallScopedLookup):
                        lookup_runner.close()


def _ready_message(resumable: ResumableSocket | None) -> dict[str, Any]:
    message: dict[str, Any] = {
        "type": "ready",
        "input_sample_rate": _srv.AudioConverter.BROWSER_RATE,
        "output_sample_rate": _srv.AudioConverter.OPENAI_RATE,
    }
    if resumable is not None:
        message["resume_token"] = resumable.issue_token()
        message["resume_grace_seconds"] = resumable.grace_seconds
    return message


async def _rejoin(server: VoiceServer, websocket, token: str) -> None:
    """Put *websocket* under the call *token* was issued for, until it ends."""
    # Consume both aliases before yielding: fallback and current tokens must
    # not start competing handshakes for the same call.
    call = server.gateway_resumes.pop(token, None)
    previous_token, generation = (
        call.reserve_rejoin() if call is not None else (None, 0)
    )
    # Accept even to refuse: a browser cannot tell a refused handshake from a
    # network failure, and would keep retrying.
    try:
        await websocket.accept()
        if call is None or call.ended:
            await _close_quietly(websocket, 1008)
            return
        # Before attaching, so the browser hears this ahead of any call audio.
        await websocket.send_text(json.dumps({**_ready_message(call), "resumed": True}))
    except (RuntimeError, WebSocketDisconnect):
        # Lost again before it could take over; the browser never got the
        # next token, so the one it holds must still bring it back.
        if call is not None:
            call.restore_rejoin(previous_token, token, generation)
        return
    link = call.attach(websocket, rejoined_with=token, generation=generation)
    if link is None:  # the call ended or a newer handshake superseded this one
        await _close_quietly(websocket, 1008)
        return
    _srv.logger.info("Gateway call: browser rejoined")
    await link.released
    await _close_quietly(websocket, 1000)


async def _redeem_or_close(server: VoiceServer, websocket) -> _gw.GatewayCall | None:
    """Redeem the call's ticket, or close the websocket and return None."""
    if not server.gateway_token:
        _srv.logger.error("Gateway mode needs GPTME_VOICE_GATEWAY_TOKEN; refusing call")
        await websocket.close(code=1011)
        return None
    query_params = getattr(websocket, "query_params", {}) or {}
    ticket = str(query_params.get("ticket") or "")
    try:
        return await _gw.redeem_ticket(
            server.gateway_redeem_url,
            server.gateway_token,
            ticket,
            require_call_id=bool(server.gateway_usage_url),
        )
    except asyncio.CancelledError:
        # Admission may have committed before cancellation lost the response.
        # Keep cancellation intact, but release the id known before redeem.
        if ticket:
            _schedule_call_end(server, _gw.call_id_for_ticket(ticket))
        raise
    except _gw.TicketRejected as exc:
        _srv.logger.warning(
            "Rejecting /voice client %s: %s",
            _srv._websocket_peer_host(websocket) or "unknown",
            exc,
        )
        # Redeem may have admitted the call before failing: release it.
        _schedule_call_end(server, exc.call_id)
        await websocket.close(code=1008)
        return None


async def _close_revoked(websocket) -> None:
    try:
        await websocket.close(code=1008)
    except RuntimeError:
        pass  # already closed


async def _send_error(websocket, reason: str) -> None:
    """Tell the page why its call failed; otherwise only the log knows."""
    # Our own words only: *reason* may hold part of the key, or a path or URL, and
    # whoever reaches the port can open the page.
    if "api key" in reason.lower().replace("_", " ") or "HTTP 401" in reason:
        message = (
            "The voice provider refused the API key. Check it and restart the server."
        )
    else:
        message = "The call failed. The server log says why."
    try:
        await websocket.send_text(json.dumps({"type": "error", "message": message}))
    except Exception:
        pass  # the browser may already be gone


async def _close_billing(websocket, reason: str) -> None:
    """Billing ended the call: tell the browser why, then close."""
    try:
        await websocket.send_text(json.dumps({"type": "ended", "reason": reason}))
    except Exception:
        pass  # the browser may already be gone; still close
    await _close_revoked(websocket)


async def _typed_in_order(server, lock: asyncio.Lock, *args) -> None:
    async with lock:
        try:
            await handle_typed_message(server, *args)
        except Exception:
            # A browser that went away mid-delivery must not leak an
            # unretrieved task exception; the call itself carries on.
            _srv.logger.exception("Typed message handling failed")


async def handle_typed_message(
    server: VoiceServer,
    websocket,
    realtime_client: OpenAIRealtimeClient,
    transcript: list[TranscriptTurn],
    live_sink: LiveTranscriptSink | None,
    data: dict,
    probe: bool = False,
) -> None:
    """A message the user typed into the chat during the call.

    It goes to the realtime model as the user's turn (answered by voice),
    and into the transcript, so it is added to the conversation like a
    spoken turn rather than starting a text-agent step.
    """
    text = str(data.get("text") or "").strip()[: _srv._MAX_TYPED_MESSAGE_CHARS]
    if not text:
        return
    # Deliver first: a message the model never got must not be recorded in
    # the conversation as if it had been part of the call, and a provider
    # hiccup must not end the call (like the /local text path).
    delivered = False

    def _record() -> None:
        nonlocal delivered
        delivered = True
        # A distinct item id keeps it from being merged with a speech partial.
        _srv._append_transcript_turn(
            transcript,
            "user",
            text,
            item_id=f"typed-{uuid.uuid4().hex[:8]}",
            allow_continuation=False,
        )
        if live_sink is not None:
            live_sink.notify(immediate=True)

    try:
        # Recorded the moment the provider has it (before any wait), and
        # playback is cleared right before the new reply is requested, so
        # it never clips the start of the answer this message triggers.
        # Always clear: the provider may have finished streaming a long
        # reply the browser is still playing, and the message supersedes it.
        await realtime_client.send_typed_message(
            text,
            before_reply=lambda: send_browser_clear(websocket),
            on_delivered=_record,
        )
    except (
        RuntimeError,
        asyncio.TimeoutError,  # session never became ready
        websockets.ConnectionClosed,
    ) as exc:
        # Not delivered: a message the model never got must not be
        # recorded, and a provider hiccup must not end the call.
        if not delivered:
            _srv.logger.warning("Typed message not delivered to the provider: %r", exc)
            return
        _srv.logger.warning("Typed message delivered, reply not requested: %r", exc)
    if probe:
        await send_probe_event(
            websocket, {"type": "transcript", "role": "user", "text": text}
        )


async def send_probe_event(websocket, event: dict) -> None:
    try:
        await websocket.send_text(json.dumps(event))
    except Exception:  # client gone: reporting must never break the call
        pass


async def send_browser_clear(websocket) -> None:
    """Tell the browser to drop queued assistant audio (caller barge-in).

    Best effort: a barge-in during the teardown drain arrives after the
    browser socket closed, and must not abort the rest of teardown.
    """
    try:
        await websocket.send_text(json.dumps({"type": "clear"}))
    except Exception as exc:
        _srv.logger.debug("Could not send clear to the browser: %r", exc)
