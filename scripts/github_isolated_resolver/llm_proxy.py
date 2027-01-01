"""Scoped inference proxy for isolated generation.

Listens on a Unix socket that the launcher binds into the sandbox. It forwards
an allowlisted subset of one provider API to one fixed upstream, and injects the
real credential, which never enters the sandbox. See the README's provider proxy
design. Not yet supported: streaming responses, the in-sandbox loopback
forwarder, and token-based budgets (this counts requests).
"""

from __future__ import annotations

import http.client
import json
import os
import socketserver
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler

FORWARD_HEADERS = ("content-type", "anthropic-version", "anthropic-beta")
# Anthropic answers an empty balance with the same 400 as a malformed request.
NO_CREDIT = b"credit balance is too low"
ALLOWED_TOP_KEYS = frozenset(
    {
        "model",
        "max_tokens",
        "messages",
        "system",
        "tools",
        "tool_choice",
        "temperature",
        "top_p",
        "top_k",
        "stop_sequences",
        "metadata",
        "thinking",
    }
)  # no mcp_servers, container or other provider-side fetchers
# Content that is sent inline. A block of any other type could name something the
# provider fetches, so an unknown type is refused.
INLINE_BLOCK_TYPES = frozenset(
    {
        "text",
        "image",
        "document",
        "thinking",
        "redacted_thinking",
        "tool_use",
        "tool_result",
    }
)


@dataclass
class ProxyPolicy:
    connect: Callable[[], http.client.HTTPConnection]  # fixed upstream, set by launcher
    auth_header: tuple[str, str]  # e.g. ("x-api-key", KEY); never from the client
    paths: frozenset[str] = frozenset({"/v1/messages"})
    # Fixed by the launcher, never from the client: prepended to the allowed path
    # for upstreams that serve the Messages API under a prefix (OpenRouter: "/api").
    upstream_prefix: str = ""
    models: frozenset[str] = frozenset()
    max_body: int = 2_000_000
    max_tokens: int = 8192
    budget: int = 50
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _outcomes: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _requests_started: int = field(default=0, init=False, repr=False)

    def _record(self, outcome: str) -> None:
        # Only code-defined categories enter this map, never request/response text.
        with self._lock:
            self._outcomes[outcome] = self._outcomes.get(outcome, 0) + 1

    def outcomes(self) -> dict[str, int]:
        with self._lock:
            result = dict(self._outcomes)
            # Only take() starts an upstream attempt. Every post-take terminal
            # path records upstream_*; pre-take policy/budget refusals do not.
            completed = sum(n for k, n in result.items() if k.startswith("upstream_"))
            if unfinished := self._requests_started - completed:
                result["upstream_unfinished"] = unfinished
            return result

    def take(self) -> bool:
        with self._lock:
            if self.budget <= 0:
                return False
            self.budget -= 1
            self._requests_started += 1
            return True


INLINE_SOURCE_TYPES = frozenset({"base64", "text", "content"})


def _refuse_url_sources(node: object) -> None:
    """Content ``source`` blocks other than inline data make the provider fetch something.

    Only ``source`` objects are checked. The ``input`` of a ``tool_use`` block is
    skipped: it is free-form data the provider does not fetch.
    """
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            src = cur.get("source")
            if "source" in cur and (
                not isinstance(src, dict) or src.get("type") not in INLINE_SOURCE_TYPES
            ):
                raise ValueError("provider-fetched source not allowed")
            is_tool_use = cur.get("type") == "tool_use"
            stack.extend(
                v for k, v in cur.items() if not (is_tool_use and k == "input")
            )
        elif isinstance(cur, list):
            stack.extend(cur)


def _check_blocks(content: object) -> None:
    if content is None or isinstance(content, str):
        return
    if not isinstance(content, list):
        raise ValueError("content must be text or a list of blocks")
    for block in content:
        if not isinstance(block, dict) or block.get("type") not in INLINE_BLOCK_TYPES:
            raise ValueError("content block not allowed")
        if block["type"] == "tool_result":
            _check_blocks(block.get("content"))
        source = block.get("source")
        if isinstance(source, dict):
            _check_blocks(source.get("content"))


def check_body(policy: ProxyPolicy, raw: bytes) -> bytes:
    """Return the body to forward, or raise ValueError with a client-safe reason."""
    try:
        return _check_body(policy, raw)
    except (TypeError, AttributeError, RecursionError):
        raise ValueError("malformed body") from None


def _check_body(policy: ProxyPolicy, raw: bytes) -> bytes:
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ValueError("body is not JSON") from None
    if not isinstance(body, dict):
        raise ValueError("body is not a JSON object")
    if body.get("stream") is False:
        del body["stream"]  # an explicit non-streaming request is the proxy's only mode
    if not set(body) <= ALLOWED_TOP_KEYS:
        raise ValueError("request field not allowed")
    model = body.get("model")
    if not isinstance(model, str) or model not in policy.models:
        raise ValueError("model not allowed")
    tools = body.get("tools") or []
    if not isinstance(tools, list):
        raise ValueError("tools must be a list")
    for tool in tools:
        # A tool the agent runs itself has no type, or "custom". Every other type is a
        # tool of the provider, and each provider has its own: "web_fetch_20250910" at
        # Anthropic, "openrouter:web_fetch" at OpenRouter.
        if not isinstance(tool, dict) or tool.get("type", "custom") != "custom":
            raise ValueError("provider-side tool not allowed")
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise ValueError("messages must be a list")
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("message is not a JSON object")
        _check_blocks(message.get("content"))
    _check_blocks(body.get("system"))
    _refuse_url_sources([messages, body.get("system")])
    mt = body.get("max_tokens", policy.max_tokens)
    if type(mt) is not int or mt <= 0:
        raise ValueError("invalid max_tokens")
    body["max_tokens"] = min(mt, policy.max_tokens)
    return json.dumps(body).encode()


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass  # metadata logging belongs to the launcher; never bodies or keys

    def _deny(
        self, code: int, reason: str, outcome: str = "proxy_request_rejected"
    ) -> None:
        self.server.policy._record(outcome)
        payload = json.dumps({"error": reason}).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        policy = self.server.policy
        if self.path not in policy.paths:  # also rejects absolute-URI requests
            return self._deny(403, "path not allowed")
        try:
            length = int(self.headers.get("content-length", ""))
        except ValueError:
            return self._deny(411, "content-length required")
        if not 0 < length <= policy.max_body:
            return self._deny(413, "body size not allowed")
        try:
            body = check_body(policy, self.rfile.read(length))
        except ValueError as err:
            return self._deny(400, str(err))
        if not policy.take():
            return self._deny(429, "budget exhausted", "proxy_budget_exhausted")
        headers = {
            k: v for k, v in self.headers.items() if k.lower() in FORWARD_HEADERS
        }
        headers[policy.auth_header[0]] = policy.auth_header[1]
        conn = None
        try:
            conn = policy.connect()
            conn.request(
                "POST", policy.upstream_prefix + self.path, body=body, headers=headers
            )
            resp = conn.getresponse()
            data = resp.read(policy.max_body + 1)
        except (OSError, http.client.HTTPException):
            return self._deny(502, "upstream unavailable", "upstream_transport_error")
        finally:
            if conn is not None:
                conn.close()
        if len(data) > policy.max_body:
            return self._deny(
                502, "upstream response too large", "upstream_response_too_large"
            )
        # Do not parse or log provider errors: they can echo credentials or prompts.
        # Looking for one fixed phrase is fine, because only its category is kept.
        if 200 <= resp.status < 300:
            outcome = "upstream_success"
        elif 300 <= resp.status < 400:
            outcome = "upstream_redirect"
        elif 500 <= resp.status < 600:
            outcome = "upstream_server_error"
        elif resp.status == 400 and NO_CREDIT in data:
            outcome = "upstream_payment_required"
        else:
            outcome = {
                400: "upstream_bad_request",
                401: "upstream_auth_error",
                402: "upstream_payment_required",
                403: "upstream_auth_error",
                404: "upstream_not_found",
                429: "upstream_rate_limited",
            }.get(resp.status, "upstream_http_error")
        policy._record(outcome)
        self.send_response(resp.status)
        self.send_header(
            "content-type", resp.getheader("content-type", "application/json")
        )
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _refuse_method(self) -> None:
        self._deny(405, "method not allowed")

    do_GET = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_CONNECT = (
        _refuse_method
    )


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    policy: ProxyPolicy

    def get_request(self):
        request, _ = super().get_request()
        return request, ("llm-socket", 0)  # BaseHTTPRequestHandler wants a tuple


def serve(socket_path: str, policy: ProxyPolicy) -> _Server:
    """Start the proxy on ``socket_path`` (0600) in a daemon thread; caller shuts it down."""
    old = os.umask(0o177)
    try:
        server = _Server(socket_path, _Handler)
    finally:
        os.umask(old)
    server.policy = policy
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
