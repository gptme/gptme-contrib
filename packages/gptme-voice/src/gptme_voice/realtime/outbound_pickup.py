"""Prepare the greeting of a call we place while the callee's phone rings.

``create_outbound_call`` asks for it right after placing the call, and Twilio
reports the end of the call, which closes the session if nobody answered. The
media stream claims the session by its CallSid, as for an incoming call.
"""

import logging
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from .twilio_integration import (
    PREPARE_PATH,
    STATUS_PATH,
    _get_config_env,
    build_stream_url,
    server_url,
    verify_stream_params,
)

if TYPE_CHECKING:
    from .server import VoiceServer

logger = logging.getLogger(__name__)


async def _prepare(server: "VoiceServer", request: Request) -> PlainTextResponse:
    """Prepare the session for a call we just placed, while it rings.

    ``create_outbound_call`` sends the parameters it put in the call's
    TwiML plus the CallSid, signed the same way.
    """
    auth_token = _get_config_env("TWILIO_AUTH_TOKEN")
    try:
        params = await request.json()
    except ValueError:
        params = None
    if (
        not auth_token
        or not isinstance(params, dict)
        or not verify_stream_params(params, auth_token)
        or params.get("direction") != "outbound"
        # TwiML parameters carry the same kind of token but no CallSid.
        or not (call_sid := params.get("call_sid"))
        or not (number := params.get("remote_party"))
    ):
        logger.warning("Rejected request to prepare an outbound call")
        return PlainTextResponse("Forbidden", status_code=403)
    # A handoff's context is consumed when it is read, so it can't be read
    # ahead of a call that may not be answered. That call starts cold.
    if (
        params.get("handoff_id")
        or call_sid in server._outbound_call_sids
        or call_sid in server._connections
    ):
        return PlainTextResponse("Not prepared")
    server._outbound_call_sids.add(call_sid)
    server._register_prewarm_task(
        number,
        include_web_search=server._web_search_for_caller(number),
        load_context=not params.get("standup_brief"),
        call_sid=call_sid,
        outbound=params,
    )
    return PlainTextResponse("Preparing", status_code=202)


async def _call_ended(server: "VoiceServer", request: Request) -> PlainTextResponse:
    """Close the prepared session of a call that ended without a stream."""
    form = dict(await request.form())
    auth_token = _get_config_env("TWILIO_AUTH_TOKEN")
    if not auth_token:
        return PlainTextResponse("Forbidden", status_code=403)
    from twilio.request_validator import RequestValidator

    # Twilio signs the URL it was given: the public one, which can have a path
    # prefix that a proxy removes. The caller may have used another base URL.
    bases = [
        request.headers.get("host"),
        _get_config_env("GPTME_VOICE_PUBLIC_BASE_URL"),
        _get_config_env("TWILIO_PUBLIC_BASE_URL"),
    ]
    validator = RequestValidator(auth_token)
    signature = request.headers.get("X-Twilio-Signature", "")
    if not any(
        validator.validate(
            server_url(build_stream_url(base), STATUS_PATH), form, signature
        )
        for base in bases
        if base
    ):
        logger.warning("Rejected call status with invalid Twilio signature")
        return PlainTextResponse("Forbidden", status_code=403)
    call_sid = str(form.get("CallSid", ""))
    for number, prepared_for in list(server._prewarm_call_sids.items()):
        if call_sid and prepared_for == call_sid:
            logger.info(
                "Call %s ended (%s); closing its prepared session",
                call_sid,
                form.get("CallStatus"),
            )
            if (task := server._prewarm_tasks.get(number)) is not None:
                task.cancel()
            server._reap_prewarm_entry(number)
    return PlainTextResponse("OK")


def outbound_routes(server: "VoiceServer") -> list[Route]:
    async def prepare(request: Request) -> PlainTextResponse:
        return await _prepare(server, request)

    async def call_ended(request: Request) -> PlainTextResponse:
        return await _call_ended(server, request)

    return [
        Route(PREPARE_PATH, prepare, methods=["POST"]),
        Route(STATUS_PATH, call_ended, methods=["POST"]),
    ]
