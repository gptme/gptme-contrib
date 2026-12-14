"""Experimental platform contract, exercised over a real local HTTP server.

Only this test adapter maps the fixed HTTPS origin to loopback HTTP. Production
has no insecure mode and retains requests' TLS verification defaults.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from requests.adapters import HTTPAdapter
from requests.exceptions import ConnectionError, Timeout

from gptmail.transport import PlatformMailTransport, Transport
from gptmail.transport.platform import PlatformMailError

ORIGIN = "https://platform.example"
MESSAGE = {
    "id": "m1",
    "conversation_id": "c1",
    "subject": "Hello",
    "content": "Plain <script>not executed</script>",
    "state": "received",
    "received_at": "2026-12-08T09:00:00Z",
}
ACCEPTED = {"id": "out1", "conversation_id": "c1", "state": "queued"}


@pytest.fixture
def api(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("first-token\n")
    calls = []
    replies = []
    adapter_calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def respond(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append((self.command, self.path, dict(self.headers), body))
            status, data, headers = replies.pop(0)
            if callable(data):
                data = data()
            raw = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class LoopbackAdapter(HTTPAdapter):
        def send(self, request, **kwargs):
            adapter_calls.append((request.url, kwargs.copy()))
            assert request.url.startswith(ORIGIN + "/api/v1/mail/")
            original = request.url
            request.url = f"http://127.0.0.1:{server.server_port}" + original[len(ORIGIN) :]
            try:
                return super().send(request, **kwargs)
            finally:
                request.url = original

    transport = PlatformMailTransport(ORIGIN, token)
    transport._session.mount(ORIGIN + "/", LoopbackAdapter())
    monkeypatch.setattr("gptmail.transport.platform.time.sleep", lambda _: None)
    yield transport, token, calls, replies, adapter_calls
    transport.close()
    server.shutdown()
    server.server_close()
    thread.join()


def reply(replies, data, status=200, **headers):
    replies.append((status, data, headers))


def test_send_protocol_and_tls(api, monkeypatch):
    t, token, calls, replies, adapter_calls = api
    monkeypatch.setenv("HTTPS_PROXY", "http://unreachable.invalid:9999")
    netrc = token.parent / "netrc"
    netrc.write_text("machine platform.example login netrc-user password netrc-secret\n")
    monkeypatch.setenv("NETRC", str(netrc))
    assert isinstance(t, Transport)
    assert t.channel == "platform-mail"
    assert t._session.trust_env is False
    reply(replies, ACCEPTED, 202)
    assert t.send("recipient@example.invalid", "Hi", "héllo", reply_to="p1") == "out1"
    method, path, headers, raw = calls[0]
    assert method == "POST" and path == "/api/v1/mail/messages"
    assert json.loads(raw) == {
        "to": "recipient@example.invalid",
        "subject": "Hi",
        "content": "héllo",
        "reply_to": "p1",
        "references": ["p1"],
    }
    assert headers["Authorization"] == "Bearer first-token"
    assert headers["Idempotency-Key"]
    assert not adapter_calls[0][1]["proxies"]
    assert adapter_calls[0][1]["verify"] is True
    assert adapter_calls[0][1]["stream"] is True
    assert adapter_calls[0][1]["timeout"] == (5, 30)


def test_retry_rotation_and_idempotency(api):
    t, token, calls, replies, _ = api

    def rotate():
        token.write_text("rotated-token")
        return {"error": "do not expose this"}

    reply(replies, rotate, 503, **{"Retry-After": "999999999"})
    reply(replies, ACCEPTED, 202)
    assert t.send("a@example.invalid", "hi", "body") == "out1"
    assert calls[0][2]["Authorization"] == "Bearer first-token"
    assert calls[1][2]["Authorization"] == "Bearer rotated-token"
    assert calls[0][3] == calls[1][3]
    assert calls[0][2]["Idempotency-Key"] == calls[1][2]["Idempotency-Key"]
    reply(replies, ACCEPTED, 202)
    t.send("a@example.invalid", "hi", "body")
    assert calls[2][2]["Idempotency-Key"] != calls[0][2]["Idempotency-Key"]
    reply(replies, ACCEPTED, 202)
    t.send("a@example.invalid", "hi", "body", idempotency_key="persisted-1")
    assert calls[-1][2]["Idempotency-Key"] == "persisted-1"


def test_401_only_once(api):
    t, token, calls, replies, _ = api

    def rotate():
        token.write_text("new-token")
        return {"error": "private"}

    reply(replies, rotate, 401)
    reply(replies, {"error": "secret server body"}, 401)
    with pytest.raises(PlatformMailError) as error:
        t.read("m1")
    assert len(calls) == 2
    assert calls[1][2]["Authorization"] == "Bearer new-token"
    assert error.value.status == 401
    assert error.value.code == "http_error"
    assert "secret" not in str(error.value)


def test_pagination_read_and_conversation(api):
    t, _, calls, replies, _ = api
    item = {"id": "m1", "subject": "Hello", "received_at": MESSAGE["received_at"]}
    reply(replies, {"items": [item], "next_cursor": "opaque?&/cursor"})
    reply(replies, {"items": [], "next_cursor": None})
    rows = t.list_inbox()
    assert rows[0][0:2] == ("m1", "Hello") and rows[0][2].utcoffset().total_seconds() == 0
    assert parse_qs(urlsplit(calls[1][1]).query)["cursor"] == ["opaque?&/cursor"]
    reply(replies, MESSAGE)
    assert MESSAGE["content"] in t.read("m1")
    assert "include_thread=false" in calls[-1][1]
    reply(replies, MESSAGE)
    assert t.conversation_id_for("m1") == "c1"
    reply(replies, {**MESSAGE, "thread": [MESSAGE]})
    assert "Hello" in t.read("m1", include_thread=True)
    reply(replies, {"id": "mb1", "address": "agent@example.invalid", "outbound_enabled": False})
    assert t.mailbox()["id"] == "mb1"
    reply(replies, MESSAGE)
    assert t.status("m1") == "received"


def test_cursor_loop_and_bounds(api, monkeypatch):
    t, _, calls, replies, _ = api
    for _ in range(2):
        reply(replies, {"items": [], "next_cursor": "repeat"})
    with pytest.raises(PlatformMailError, match="pagination_loop"):
        t.list_inbox()
    assert len(calls) == 2
    monkeypatch.setattr(t, "MAX_PAGES", 1)
    reply(replies, {"items": [], "next_cursor": "more"})
    with pytest.raises(PlatformMailError, match="pagination_limit"):
        t.list_inbox()


@pytest.mark.parametrize(
    "data",
    [
        [],
        {},
        {"items": "bad", "next_cursor": None},
        {"items": [{"id": "m", "subject": "s", "received_at": "not-time"}], "next_cursor": None},
        {"items": [], "next_cursor": 4},
        {"error": "private"},
    ],
)
def test_malformed_pages(api, data):
    t, _, _, replies, _ = api
    reply(replies, data)
    with pytest.raises(PlatformMailError, match="invalid_response"):
        t.list_inbox()


@pytest.mark.parametrize("status", [302, 403, 404, 409, 500])
def test_no_redirect_or_unsafe_errors(api, status):
    t, _, calls, replies, _ = api
    reply(replies, b"token-and-private-body", status, Location="https://evil.invalid/")
    with pytest.raises(PlatformMailError) as error:
        t.read("m1")
    assert len(calls) == 1
    assert str(error.value) == f"platform_mail:http_error (status={status})"


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_large_redirect_body_not_read_or_forwarded(api, monkeypatch, status):
    t, _, calls, replies, adapter_calls = api
    # The fixture serves real HTTP bytes through a test-only loopback adapter.
    # Capture the raw response before Session runs hooks/redirect preparation.
    adapter = t._session.get_adapter(ORIGIN + "/")
    original_send = adapter.send
    responses = []

    def capture_response(request, **kwargs):
        response = original_send(request, **kwargs)
        responses.append(response)
        return response

    monkeypatch.setattr(adapter, "send", capture_response)

    class ForbiddenDestination(HTTPAdapter):
        def send(self, request, **kwargs):
            pytest.fail("redirect destination contacted")

    t._session.mount("https://other.example/", ForbiddenDestination())
    monkeypatch.setattr(t, "MAX_RESPONSE_BYTES", 128)
    reply(
        replies,
        b"x" * (64 * 1024),
        status,
        Location="https://other.example/private?secret=do-not-log",
    )
    with pytest.raises(PlatformMailError) as error:
        t.read("m1")
    assert str(error.value) == f"platform_mail:http_error (status={status})"
    assert len(calls) == len(adapter_calls) == len(responses) == 1
    assert calls[0][2]["Authorization"] == "Bearer first-token"
    assert responses[0].raw.tell() == 0
    assert responses[0].raw.closed
    # Any follow-up request, including cross-origin requests that would select
    # a different adapter, must fail locally rather than transmit a credential.
    assert responses[0].next is None


def test_oversize_and_invalid_json(api, monkeypatch):
    t, _, _, replies, _ = api
    monkeypatch.setattr(t, "MAX_RESPONSE_BYTES", 128)
    reply(replies, b"x" * 129)
    with pytest.raises(PlatformMailError, match="response_too_large"):
        t.read("m1")
    reply(replies, b"not json")
    with pytest.raises(PlatformMailError, match="invalid_response"):
        t.read("m1")


@pytest.mark.parametrize(
    "origin",
    [
        "http://platform.example",
        "https://x/",
        "https://x/path",
        "https://user:pass@x",
        "https://x?x",
        "https://x#f",
        "https://x\\evil",
        "https://x\n",
    ],
)
def test_unsafe_origins(origin, tmp_path):
    with pytest.raises(ValueError):
        PlatformMailTransport(origin, tmp_path / "token")


@pytest.mark.parametrize("mid", ["", ".", "..", "a/b", "a\x00b", "a\nb", "a\\b"])
def test_unsafe_ids(api, mid):
    t, _, calls, _, _ = api
    with pytest.raises(ValueError):
        t.read(mid)
    assert not calls


def test_opaque_id_quoted_as_one_segment(api):
    t, _, calls, replies, _ = api
    mid = "opaque?#% value"
    reply(replies, {**MESSAGE, "id": mid})
    t.read(mid)
    assert calls[0][1].startswith("/api/v1/mail/messages/opaque%3F%23%25%20value?")


@pytest.mark.parametrize(
    "changes",
    [
        {"to": "a@b\r\nX: y"},
        {"subject": "x\ny"},
        {"reply_to": "x\ny"},
        {"references": ["x\ny"]},
        {"content": "é" * 524289},
        {"idempotency_key": "x\ny"},
        {"to": "not-an-address"},
    ],
)
def test_send_validation(api, changes):
    t, _, calls, _, _ = api
    args = {"to": "a@example.invalid", "subject": "hi", "content": "body", **changes}
    with pytest.raises(ValueError):
        t.send(**args)
    assert not calls


def test_token_bound_and_missing(api):
    t, token, calls, _, _ = api
    for content in ["", "x\ny", "x" * 8193]:
        token.write_text(content)
        with pytest.raises(PlatformMailError, match="token_unavailable"):
            t.read("m1")
    token.unlink()
    with pytest.raises(PlatformMailError, match="token_unavailable"):
        t.read("m1")
    assert not calls


@pytest.mark.parametrize("failure", [ConnectionError, Timeout])
def test_network_retries_finite_same_send(api, monkeypatch, failure):
    t, token, _, _, _ = api
    attempts = []

    def fail(request, **kwargs):
        attempts.append((request.headers.copy(), request.body))
        token.write_text("new-token")
        raise failure("private-token-and-url")

    monkeypatch.setattr(t._session.get_adapter(ORIGIN + "/"), "send", fail)
    with pytest.raises(PlatformMailError, match="network_error") as error:
        t.send("a@example.invalid", "hi", "body")
    assert len(attempts) == 4
    assert attempts[0][0]["Authorization"] != attempts[1][0]["Authorization"]
    assert len({a[0]["Idempotency-Key"] for a in attempts}) == 1
    assert len({a[1] for a in attempts}) == 1
    assert "private" not in str(error.value)


def test_send_replay_may_have_advanced_state(api):
    t, _, _, replies, _ = api
    reply(replies, {**ACCEPTED, "state": "delivered"}, 202)
    assert t.send("a@example.invalid", "hi", "body", idempotency_key="persisted") == "out1"


def test_thread_conversation_mismatch(api):
    t, _, _, replies, _ = api
    reply(replies, {**MESSAGE, "thread": [{**MESSAGE, "conversation_id": "other"}]})
    with pytest.raises(PlatformMailError, match="invalid_response"):
        t.read("m1", include_thread=True)


@pytest.mark.parametrize("item", [None, "not-an-object", [], 4, {"id": "../bad"}])
def test_malformed_list_item(api, item):
    t, _, _, replies, _ = api
    reply(replies, {"items": [item], "next_cursor": None})
    with pytest.raises(PlatformMailError, match="invalid_response"):
        t.list_inbox()


@pytest.mark.parametrize("field", ["to", "subject", "content"])
def test_send_character_preflight(api, monkeypatch, field):
    t, _, calls, _, _ = api

    def no_serialize(*args, **kwargs):
        pytest.fail("oversized input serialized before preflight")

    monkeypatch.setattr("gptmail.transport.platform.json.dumps", no_serialize)
    args = {"to": "a@example.invalid", "subject": "hi", "content": "body"}
    args[field] = "x" * (t.MAX_SEND_BYTES + 1)
    with pytest.raises(ValueError):
        t.send(**args)
    assert not calls


def test_cookies_not_carried_and_token_reopened_between_calls(api):
    t, token, calls, replies, _ = api
    reply(replies, MESSAGE, **{"Set-Cookie": "unneeded=secret; Path=/"})
    t.read("m1")
    token.write_text("second-token")
    reply(replies, MESSAGE)
    t.read("m1")
    assert "Cookie" not in calls[1][2]
    assert calls[1][2]["Authorization"] == "Bearer second-token"


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_http_retry_limit(api, status):
    t, _, calls, replies, _ = api
    for _ in range(4):
        reply(replies, {"error": "private"}, status)
    with pytest.raises(PlatformMailError) as error:
        t.read("m1")
    assert error.value.status == status
    assert len(calls) == 4


def test_item_limit_and_page_size(api, monkeypatch):
    t, _, _, replies, _ = api
    item = {"id": "m1", "subject": "hi", "received_at": MESSAGE["received_at"]}
    monkeypatch.setattr(t, "MAX_ITEMS", 1)
    reply(replies, {"items": [item, item], "next_cursor": None})
    with pytest.raises(PlatformMailError, match="pagination_limit"):
        t.list_inbox()
    reply(replies, {"items": [item] * 101, "next_cursor": None})
    with pytest.raises(PlatformMailError, match="invalid_response"):
        t.list_inbox()


def test_retry_after_is_bounded(api, monkeypatch):
    t, _, _, replies, _ = api
    delays = []
    monkeypatch.setattr("gptmail.transport.platform.time.sleep", delays.append)
    reply(replies, {"error": "private"}, 429, **{"Retry-After": "99999999999"})
    reply(replies, MESSAGE)
    t.read("m1")
    assert delays == [t.MAX_RETRY_DELAY]


@pytest.mark.parametrize(
    "data",
    [
        [],
        {},
        {**MESSAGE, "content": []},
        {**MESSAGE, "id": "other"},
        {**MESSAGE, "received_at": "not-time"},
        {**MESSAGE, "conversation_id": ".."},
        {**MESSAGE, "state": ""},
    ],
)
def test_malformed_message(api, data):
    t, _, _, replies, _ = api
    reply(replies, data)
    with pytest.raises(PlatformMailError, match="invalid_response"):
        t.read("m1")


@pytest.mark.parametrize("subject", ["foo\tbar", "bad\x01subject\r\nline"])
def test_inbound_subject_controls_do_not_poison_inbox(api, subject):
    t, _, _, replies, _ = api
    reply(replies, {"items": [{**MESSAGE, "subject": subject}], "next_cursor": None})
    inbox = t.list_inbox()
    assert len(inbox) == 1
    assert not any(ord(ch) < 32 or ord(ch) == 127 for ch in inbox[0][1])
    reply(replies, {**MESSAGE, "subject": subject})
    rendered = t.read("m1")
    assert "\t" not in rendered and "\x01" not in rendered and "\r" not in rendered


@pytest.mark.parametrize("fraction", ["1", "12", "123", "1234", "123456", "123456789"])
def test_fractional_timestamp_precision_is_portable(fraction):
    from gptmail.transport.platform import _timestamp

    stamp = _timestamp("2026-12-08T09:00:00." + fraction + "Z")
    assert stamp.microsecond == int((fraction + "000000")[:6])


@pytest.mark.parametrize("thread", [[], [{**MESSAGE, "id": "ancestor"}]])
def test_thread_must_include_requested_message(api, thread):
    t, _, _, replies, _ = api
    reply(replies, {**MESSAGE, "thread": thread})
    with pytest.raises(PlatformMailError, match="invalid_response"):
        t.read("m1", include_thread=True)


@pytest.mark.parametrize(
    "timestamps, expected",
    [
        ({"sent_at": "2026-12-08T10:00:00Z"}, "2026-12-08T10:00:00+00:00"),
        ({"created_at": "2026-12-08T08:00:00Z"}, "2026-12-08T08:00:00+00:00"),
        ({"received_at": MESSAGE["received_at"]}, "2026-12-08T09:00:00+00:00"),
        (
            {"sent_at": None, "created_at": "2026-12-08T08:00:00Z"},
            "2026-12-08T08:00:00+00:00",
        ),
        (
            {
                "sent_at": "2026-12-08T10:00:00Z",
                "created_at": "2026-12-08T08:00:00Z",
                "received_at": MESSAGE["received_at"],
            },
            "2026-12-08T10:00:00+00:00",
        ),
    ],
)
def test_sent_listing_uses_outbound_timestamps(api, timestamps, expected):
    t, _, calls, replies, _ = api
    item = {"id": "out1", "subject": "Sent", **timestamps}
    reply(replies, {"items": [item], "next_cursor": None})
    rows = t.list_inbox("sent")
    assert rows[0][:2] == ("out1", "Sent")
    assert rows[0][2].isoformat() == expected
    assert parse_qs(urlsplit(calls[0][1]).query)["folder"] == ["sent"]


@pytest.mark.parametrize(
    "timestamps",
    [
        {},
        {"sent_at": None, "created_at": None, "received_at": None},
        {"sent_at": "invalid", "created_at": "2026-12-08T08:00:00Z"},
    ],
)
def test_sent_listing_rejects_missing_or_malformed_timestamp(api, timestamps):
    t, _, _, replies, _ = api
    reply(
        replies, {"items": [{"id": "out1", "subject": "Sent", **timestamps}], "next_cursor": None}
    )
    with pytest.raises(PlatformMailError, match="invalid_response"):
        t.list_inbox("sent")


@pytest.mark.parametrize("offset", ["+00:60", "-00:60", "+01:99", "+24:00"])
def test_malformed_timezone_offset_rejected(api, offset):
    t, _, _, replies, _ = api
    reply(replies, {**MESSAGE, "received_at": "2026-12-08T09:00:00" + offset})
    with pytest.raises(PlatformMailError, match="invalid_response"):
        t.read("m1")


@pytest.mark.parametrize("offset, seconds", [("+05:30", 19800), ("-03:30", -12600)])
def test_valid_timezone_offset_preserved(api, offset, seconds):
    t, _, _, replies, _ = api
    item = {**MESSAGE, "received_at": "2026-12-08T09:00:00" + offset}
    reply(replies, {"items": [item], "next_cursor": None})
    assert t.list_inbox()[0][2].utcoffset().total_seconds() == seconds
