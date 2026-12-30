"""
Twilio helpers for gptme-voice.
"""

import hashlib
import hmac
import json
import logging
import time
import urllib.request
from dataclasses import dataclass, field
from html import escape as _html_escape
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from gptme.config import get_config

logger = logging.getLogger(__name__)

_DEFAULT_STREAM_PATH = "/twilio"
PREPARE_PATH = "/outbound/prepare"
STATUS_PATH = "/outbound/status"
_PUBLIC_BASE_URL_ENV_NAMES = (
    "GPTME_VOICE_PUBLIC_BASE_URL",
    "TWILIO_PUBLIC_BASE_URL",
)


class ConfigurationError(ValueError):
    """Raised when required Twilio settings are missing."""


@dataclass(frozen=True)
class OutboundCallSettings:
    """Resolved settings for placing an outbound Twilio call."""

    account_sid: str
    auth_token: str
    from_number: str
    stream_url: str
    custom_params: dict[str, str] | None = field(default=None, hash=False)


def _get_config_env(name: str) -> str | None:
    """Resolve a setting from env or gptme config."""
    return get_config().get_env(name)


def _require_config_value(name: str) -> str:
    value = _get_config_env(name)
    if value:
        return value
    raise ConfigurationError(
        f"{name} not configured. Set it in the environment or gptme config."
    )


def _resolve_public_base_url(explicit_public_base_url: str | None) -> str:
    if explicit_public_base_url:
        return explicit_public_base_url

    for name in _PUBLIC_BASE_URL_ENV_NAMES:
        value = _get_config_env(name)
        if value:
            return value

    names = ", ".join(_PUBLIC_BASE_URL_ENV_NAMES)
    raise ConfigurationError(f"Public voice URL not configured. Set one of: {names}.")


def build_stream_url(
    public_base_url: str, stream_path: str = _DEFAULT_STREAM_PATH
) -> str:
    """Convert a public base URL into the Twilio Media Streams WebSocket URL."""
    candidate = public_base_url.strip()
    if not candidate:
        raise ValueError("Public base URL cannot be empty.")

    if "://" not in candidate:
        candidate = f"https://{candidate}"

    parsed = urlsplit(candidate)
    if not parsed.netloc:
        raise ValueError(f"Invalid public base URL: {public_base_url}")

    scheme_map = {
        "http": "ws",
        "https": "wss",
        "ws": "ws",
        "wss": "wss",
    }
    scheme = scheme_map.get(parsed.scheme.lower())
    if not scheme:
        raise ValueError("Public base URL must use http, https, ws, or wss.")

    prefix = parsed.path.rstrip("/")
    suffix = "/" + stream_path.lstrip("/")
    path = f"{prefix}{suffix}" if prefix else suffix
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def outbound_identity_params(
    to_number: str, extra: dict[str, str] | None = None
) -> dict[str, str]:
    """TwiML params that preserve the remote party on outbound Twilio legs.

    Outbound Media Streams otherwise arrive with no From number, so the server
    would archive the Call SID as ``caller_id`` and lose the dialed party.
    ``from_number`` stays the key the WebSocket handler already uses for resume
    and identity lookup; ``remote_party`` is the explicit durable identity.

    ``direction`` marks the leg as ``outbound`` so the call-end handler can tell
    an answered outbound call apart from an inbound one — both arrive on the same
    Twilio Media Stream path with ``source="twilio"``. It is a *label* only, never
    authorization: like every custom parameter it is replayable by anyone who can
    reach ``/twilio``.
    """
    params = dict(extra or {})
    params["from_number"] = to_number
    params["remote_party"] = to_number
    params["direction"] = "outbound"
    return params


STREAM_TOKEN_PARAM = "stream_token"
STREAM_TOKEN_TTL_SECONDS = 600
_STREAM_TOKEN_VERSION = "v1"
# What a signature is good for. Parameters signed for one can't be used as the other.
STREAM_PURPOSE = "gptme-voice-stream-token"
PREPARE_PURPOSE = "gptme-voice-prepare-token"


def _stream_token_digest(
    auth_token: str, issued_at: int, params: dict[str, str], purpose: str
) -> str:
    # Derive a purpose-bound key so the token is never a raw Twilio-auth HMAC.
    key = hmac.new(auth_token.encode(), purpose.encode(), hashlib.sha256).digest()
    body = {k: v for k, v in params.items() if k != STREAM_TOKEN_PARAM}
    message = (
        f"{_STREAM_TOKEN_VERSION}.{issued_at}.".encode()
        + json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    )
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def sign_stream_params(
    params: dict[str, str],
    auth_token: str,
    *,
    now: float | None = None,
    purpose: str = STREAM_PURPOSE,
) -> dict[str, str]:
    """Return ``params`` plus a ``stream_token`` authenticating all of them.

    The Media Stream WebSocket is public, and ``start.customParameters`` is the
    only identity it receives. Signing the whole parameter set with a key
    derived from ``TWILIO_AUTH_TOKEN`` lets the stream handler reject start
    events that did not come from TwiML we issued. TwiML goes from us to
    Twilio, never to the caller, so the token is not visible to callers.
    """
    issued_at = int(time.time() if now is None else now)
    signed = {k: v for k, v in params.items() if k != STREAM_TOKEN_PARAM}
    digest = _stream_token_digest(auth_token, issued_at, signed, purpose)
    signed[STREAM_TOKEN_PARAM] = f"{_STREAM_TOKEN_VERSION}.{issued_at}.{digest}"
    return signed


def verify_stream_params(
    params: dict[str, str],
    auth_token: str,
    *,
    now: float | None = None,
    ttl_seconds: int | None = STREAM_TOKEN_TTL_SECONDS,
    purpose: str = STREAM_PURPOSE,
) -> bool:
    """Check that ``params`` carry a valid ``stream_token``.

    ``ttl_seconds=None`` skips the freshness check, for Media Stream
    reconnects of a call whose first start event was already verified.
    """
    token = params.get(STREAM_TOKEN_PARAM)
    if not isinstance(token, str):
        return False
    version, _, rest = token.partition(".")
    issued_raw, _, digest = rest.partition(".")
    if version != _STREAM_TOKEN_VERSION or not issued_raw.isdigit() or not digest:
        return False
    issued_at = int(issued_raw)
    current = time.time() if now is None else now
    # Allow small clock skew between the process that minted and this one.
    if current < issued_at - 60:
        return False
    if ttl_seconds is not None and current > issued_at + ttl_seconds:
        return False
    expected = _stream_token_digest(auth_token, issued_at, params, purpose)
    return hmac.compare_digest(expected, digest)


def build_connect_stream_twiml(
    stream_url: str, custom_params: dict[str, str] | None = None
) -> str:
    """Build the TwiML needed to attach a call to a Media Stream.

    custom_params are forwarded to the WebSocket handler via Twilio's
    <Parameter> elements, arriving in the "start.customParameters" payload.
    """
    safe_url = _html_escape(stream_url, quote=True)
    param_lines = ""
    if custom_params:
        for key, value in custom_params.items():
            safe_key = _html_escape(key, quote=True)
            safe_value = _html_escape(value, quote=True)
            param_lines += (
                f'\n            <Parameter name="{safe_key}" value="{safe_value}" />'
            )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Connect>
        <Stream url="{safe_url}">{param_lines}
        </Stream>
    </Connect>
</Response>"""


def server_url(stream_url: str, path: str) -> str:
    """The HTTP URL of *path* on the voice server that serves *stream_url*."""
    parsed = urlsplit(stream_url)
    scheme = {"ws": "http", "wss": "https"}[parsed.scheme]
    prefix = parsed.path.removesuffix(_DEFAULT_STREAM_PATH)
    return urlunsplit((scheme, parsed.netloc, prefix + path, "", ""))


def _request_preparation(
    settings: OutboundCallSettings, to_number: str, call_sid: str
) -> None:
    """Have the voice server prepare the greeting while the callee's phone rings.

    Never raises: the call is already placed, and without a prepared session it
    starts the way it did before.
    """
    params = outbound_identity_params(
        to_number, {**(settings.custom_params or {}), "call_sid": call_sid}
    )
    signed = sign_stream_params(params, settings.auth_token, purpose=PREPARE_PURPOSE)
    try:
        url = server_url(settings.stream_url, PREPARE_PATH)
        if not url.startswith("https://"):
            raise ValueError("the parameters can be private and need https")
        request = urllib.request.Request(
            url,
            data=json.dumps(signed).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5):
            pass
    except Exception as exc:
        logger.warning("Voice server did not prepare call %s: %s", call_sid, exc)


def resolve_outbound_call_settings(
    *,
    from_number: str | None = None,
    public_base_url: str | None = None,
    custom_params: dict[str, str] | None = None,
) -> OutboundCallSettings:
    """Resolve Twilio credentials and stream target for outbound calls."""
    resolved_from_number = from_number or _require_config_value("TWILIO_PHONE_NUMBER")
    resolved_public_base_url = _resolve_public_base_url(public_base_url)

    return OutboundCallSettings(
        account_sid=_require_config_value("TWILIO_ACCOUNT_SID"),
        auth_token=_require_config_value("TWILIO_AUTH_TOKEN"),
        from_number=resolved_from_number,
        stream_url=build_stream_url(resolved_public_base_url),
        custom_params=custom_params,
    )


def create_outbound_call(
    to_number: str,
    settings: OutboundCallSettings,
    *,
    client_cls=None,
    workspace: str | None = None,
    missed_call_context: dict | None = None,
    call_type: str = "general",
    context_file: str | None = None,
) -> str:
    """Place an outbound call that streams audio into the voice server.

    When ``workspace`` is provided with ``context_file`` and/or
    ``missed_call_context``, persist a missed-call context note after the
    call is placed so an inbound callback can read the prepared context.
    The note stores a workspace-relative ``context_file`` link; the inbound
    loader reads that file (falling back to an inlined snapshot if given).
    Twilio still has to confirm the outbound leg ended unanswered.

    Raises ``ValueError`` before dialling if ``context_file`` is supplied
    without a non-empty ``workspace`` or is outside it: a rejected path must
    not leave a call placed with no note.
    """
    if context_file is not None:
        from .missed_call_context import _workspace_relative_path

        if not workspace:
            raise ValueError("workspace is required when context_file is supplied")
        if _workspace_relative_path(Path(workspace), context_file) is None:
            raise ValueError(f"context_file outside workspace: {context_file!r}")
    if client_cls is None:
        try:
            from twilio.rest import Client as _TwilioClient

            client_cls = _TwilioClient
        except ImportError as exc:
            raise RuntimeError(
                "twilio dependency not installed. Install gptme-voice with its dependencies."
            ) from exc

    client = client_cls(settings.account_sid, settings.auth_token)
    custom_params = sign_stream_params(
        outbound_identity_params(to_number, settings.custom_params),
        settings.auth_token,
    )
    call = client.calls.create(
        to=to_number,
        from_=settings.from_number,
        twiml=build_connect_stream_twiml(settings.stream_url, custom_params),
        # Sent once, when the call is over or was never answered.
        status_callback=server_url(settings.stream_url, STATUS_PATH),
    )
    _request_preparation(settings, to_number, str(call.sid))
    if workspace is not None and (
        missed_call_context is not None or context_file is not None
    ):
        try:
            from .missed_call_context import write_missed_call_context

            write_missed_call_context(
                workspace,
                type=call_type,
                sid=call.sid,
                caller=to_number,
                context=missed_call_context,
                context_file=context_file,
            )
        except Exception:
            logger.warning(
                "Failed to persist missed-call context for %s", call.sid, exc_info=True
            )
    return str(call.sid)
