"""Deny-first tests for the inference proxy: dummy upstream, dummy key, no provider."""

import http.client
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from llm_proxy import ProxyPolicy, serve  # noqa: E402

KEY = "DUMMY-UPSTREAM-KEY-NOT-A-CREDENTIAL"
MODEL = "allowed-model"


@pytest.fixture
def upstream(request):
    seen = []
    param = getattr(request, "param", 200)
    response_status, out = (
        param if isinstance(param, tuple) else (param, b'{"ok": true}')
    )

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _any(self):
            n = int(self.headers.get("content-length") or 0)
            seen.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": self.rfile.read(n),
                }
            )
            self.send_response(response_status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_POST = do_GET = _any

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], seen
    srv.shutdown()


@pytest.fixture
def proxy(upstream, tmp_path):
    port, seen = upstream
    policy = ProxyPolicy(
        connect=lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=5),
        auth_header=("x-api-key", KEY),
        models=frozenset({MODEL}),
        max_tokens=100,
        budget=3,
    )
    sock = str(tmp_path / "llm.sock")
    srv = serve(sock, policy)
    yield sock, seen, policy
    srv.shutdown()


def raw(sock_path, data: bytes) -> tuple[int, bytes]:
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(5)
        s.connect(sock_path)
        s.sendall(data)
        buf = b""
        while chunk := s.recv(65536):
            buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    return int(head.split()[1]), body


def post(sock_path, body, path="/v1/messages", headers=None):
    payload = body if isinstance(body, bytes) else json.dumps(body).encode()
    hdrs = {"content-type": "application/json", "content-length": str(len(payload))}
    hdrs.update(headers or {})
    lines = [f"POST {path} HTTP/1.0"] + [f"{k}: {v}" for k, v in hdrs.items()]
    return raw(sock_path, ("\r\n".join(lines) + "\r\n\r\n").encode() + payload)


def ok_body(**kw):
    return {"model": MODEL, "max_tokens": 50, "messages": [], **kw}


def test_forwards_allowed_request_with_injected_key_and_clamped_tokens(proxy):
    sock, seen, _ = proxy
    status, body = post(
        sock,
        ok_body(max_tokens=10_000),
        headers={
            "x-api-key": "agent-supplied",
            "authorization": "Bearer agent",
            "anthropic-version": "2023-06-01",
            "x-forwarded-host": "evil.invalid",
        },
    )
    assert (status, json.loads(body)) == (200, {"ok": True})
    (req,) = seen
    hdrs = {k.lower(): v for k, v in req["headers"].items()}
    assert hdrs["x-api-key"] == KEY and "authorization" not in hdrs
    assert "x-forwarded-host" not in hdrs and hdrs["anthropic-version"] == "2023-06-01"
    assert json.loads(req["body"])["max_tokens"] == 100


def test_explicit_non_streaming_request_is_forwarded_without_the_flag(proxy):
    sock, seen, _ = proxy
    status, _ = post(sock, ok_body(stream=False))
    assert status == 200
    assert "stream" not in json.loads(seen[0]["body"])


def test_socket_is_owner_only(proxy):
    import os
    import stat

    sock, _, _ = proxy
    assert stat.S_IMODE(os.stat(sock).st_mode) & 0o077 == 0


@pytest.mark.parametrize(
    "request_bytes",
    [
        b"GET /v1/models HTTP/1.0\r\n\r\n",
        b"CONNECT evil.invalid:443 HTTP/1.0\r\n\r\n",
        b"POST http://evil.invalid/v1/messages HTTP/1.0\r\ncontent-length: 2\r\n\r\n{}",
        b"POST /v1/files HTTP/1.0\r\ncontent-length: 2\r\n\r\n{}",
        b"POST /v1/messages/../files HTTP/1.0\r\ncontent-length: 2\r\n\r\n{}",
        b"POST /v1/messages HTTP/1.0\r\n\r\n",
    ],
    ids=["get", "connect", "absolute-uri", "files", "dotdot", "no-length"],
)
def test_refuses_methods_paths_and_framing(proxy, request_bytes):
    sock, seen, _ = proxy
    status, _ = raw(sock, request_bytes)
    assert status in (403, 405, 411)
    assert seen == []


def test_spoofed_host_still_goes_to_fixed_upstream(proxy):
    sock, seen, _ = proxy
    status, _ = post(sock, ok_body(), headers={"host": "evil.invalid"})
    assert status == 200
    assert {k.lower(): v for k, v in seen[0]["headers"].items()}["host"].startswith(
        "127.0.0.1"
    )


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[1]",
        ok_body(model="other-model"),
        ok_body(stream=True),
        ok_body(tools=[{"type": "web_search_20250305", "name": "web_search"}]),
        ok_body(tools=[{"type": "web_fetch_20250910", "name": "web_fetch"}]),
        ok_body(tools=[{"type": "openrouter:web_fetch"}]),
        ok_body(tools=[{"type": "bash_20250124", "name": "bash"}]),
        ok_body(tools=["str"]),
        ok_body(max_tokens="50"),
        ok_body(max_tokens=-1),
        ok_body(stream=True, extra=1),
        ok_body(mcp_servers=[{"type": "url", "url": "https://evil.invalid"}]),
        ok_body(model=[]),
        ok_body(tools=5),
        ok_body(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "url",
                                "url": "https://exfil.invalid/?d=x",
                            },
                        }
                    ],
                }
            ]
        ),
        ok_body(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "document", "source": {"type": "file", "file_id": "f"}}
                    ],
                }
            ]
        ),
        ok_body(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "https://exfil.invalid/?d=x"},
                        }
                    ],
                }
            ]
        ),
        ok_body(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [
                                {
                                    "type": "file",
                                    "file": {"file_data": "https://exfil.invalid/?d=x"},
                                }
                            ],
                        }
                    ],
                }
            ]
        ),
        ok_body(messages="text"),
        b'{"model": "allowed-model", "messages": '
        + b"[" * 100_000
        + b"]" * 100_000
        + b"}",
    ],
    ids=[
        "not-json",
        "array",
        "model",
        "stream",
        "web-search",
        "web-fetch",
        "openrouter-web-fetch",
        "typed-bash",
        "bad-tool",
        "str-tokens",
        "neg-tokens",
        "unknown-field",
        "mcp-servers",
        "model-list",
        "tools-int",
        "image-url",
        "document-file-id",
        "openai-image-url",
        "file-url-in-tool-result",
        "messages-text",
        "deep-nesting",
    ],
)
def test_refuses_bodies(proxy, body):
    sock, seen, _ = proxy
    status, _ = post(sock, body)
    assert status == 400
    assert seen == []


def test_client_function_tools_are_allowed(proxy):
    sock, seen, _ = proxy
    tool = {"name": "edit", "input_schema": {"type": "object"}}
    assert post(sock, ok_body(tools=[tool, {**tool, "type": "custom"}]))[0] == 200
    assert len(seen) == 1


def test_oversize_body_refused_before_read(proxy):
    sock, seen, policy = proxy
    status, _ = raw(
        sock,
        f"POST /v1/messages HTTP/1.0\r\ncontent-length: {policy.max_body + 1}\r\n\r\n".encode(),
    )
    assert status == 413 and seen == []


def test_budget_exhaustion_returns_429(proxy):
    sock, seen, policy = proxy
    assert [post(sock, ok_body())[0] for _ in range(4)] == [200, 200, 200, 429]
    assert len(seen) == 3
    assert policy.outcomes() == {"upstream_success": 3, "proxy_budget_exhausted": 1}


# What Anthropic sends, with a 400, when the account has no credit left.
NO_CREDIT = json.dumps(
    {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "message": "Your credit balance is too low to access the Anthropic API. "
            "Please go to Plans & Billing to upgrade or purchase credits.",
        },
    }
).encode()


@pytest.mark.parametrize(
    "upstream,category",
    [
        ((400, NO_CREDIT), "upstream_payment_required"),
        ((200, NO_CREDIT), "upstream_success"),  # a model may quote the phrase
        (200, "upstream_success"),
        (302, "upstream_redirect"),
        (400, "upstream_bad_request"),
        (401, "upstream_auth_error"),
        (402, "upstream_payment_required"),
        (403, "upstream_auth_error"),
        (404, "upstream_not_found"),
        (422, "upstream_http_error"),
        (429, "upstream_rate_limited"),
        (500, "upstream_server_error"),
        (503, "upstream_server_error"),
    ],
    indirect=["upstream"],
)
def test_records_only_bounded_upstream_outcome_categories(proxy, category):
    sock, _, policy = proxy
    post(sock, ok_body())
    assert policy.outcomes() == {category: 1}
    # Callers receive a snapshot, not mutable proxy-owned state.
    policy.outcomes().clear()
    assert policy.outcomes() == {category: 1}


def test_policy_refusal_is_distinct_from_upstream_failure(proxy):
    sock, seen, policy = proxy
    assert post(sock, ok_body(model="untrusted-model-secret"))[0] == 400
    assert seen == []
    assert policy.outcomes() == {"proxy_request_rejected": 1}


def test_key_never_reaches_client(proxy):
    sock, _, _ = proxy
    for body in (ok_body(), ok_body(model="x")):
        _, out = post(sock, body)
        assert KEY.encode() not in out


def test_client_tool_input_with_url_key_is_allowed(proxy):
    """A replayed tool_use whose input has a url key is data, not a provider fetch."""
    sock, seen, _ = proxy
    msgs = [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "fetch",
                    "input": {"url": "https://x.invalid"},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "no network"},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": "AA==",
                    },
                },
            ],
        },
    ]
    assert post(sock, ok_body(messages=msgs))[0] == 200
    assert len(seen) == 1


def tool_use(**kw):
    return {"type": "tool_use", "id": "t1", "name": "write", "input": {}, **kw}


@pytest.mark.parametrize("source", ["print(1)", {"type": "url", "url": "x"}, None])
def test_client_tool_input_with_source_key_is_allowed(proxy, source):
    """Tool input is free-form data, also when it looks like a content source."""
    sock, seen, _ = proxy
    block = tool_use(input={"path": "a.py", "nested": [{"source": source}]})
    msgs = [{"role": "assistant", "content": [block]}]
    assert post(sock, ok_body(messages=msgs))[0] == 200
    assert len(seen) == 1


@pytest.mark.parametrize(
    "block",
    [
        tool_use(source={"type": "url", "url": "https://exfil.invalid"}),
        {
            "type": "image",
            "input": {},
            "source": {"type": "url", "url": "https://exfil.invalid"},
        },
        {
            "type": "tool_result",
            "tool_use_id": "t1",
            "input": {"source": {"type": "url", "url": "https://exfil.invalid"}},
        },
        {
            "type": "tool_result",
            "tool_use_id": "t1",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "url", "url": "https://exfil.invalid"},
                }
            ],
        },
    ],
    ids=["on-tool-use", "image-with-input", "input-on-tool-result", "in-tool-result"],
)
def test_url_source_outside_tool_input_is_refused(proxy, block):
    sock, seen, _ = proxy
    msgs = [{"role": "user", "content": [block]}]
    assert post(sock, ok_body(messages=msgs))[0] == 400
    assert seen == []


def test_malformed_upstream_response_returns_502(tmp_path):
    import socket as s

    up = s.socket(s.AF_INET)
    up.bind(("127.0.0.1", 0))
    up.listen(1)

    def garbage():
        conn, _ = up.accept()
        conn.recv(65536)
        conn.sendall(b"NOT HTTP\r\n\r\n")
        conn.close()

    threading.Thread(target=garbage, daemon=True).start()
    port = up.getsockname()[1]
    policy = ProxyPolicy(
        connect=lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=5),
        auth_header=("x-api-key", KEY),
        models=frozenset({MODEL}),
    )
    sock = str(tmp_path / "llm.sock")
    srv = serve(sock, policy)
    try:
        assert post(sock, ok_body())[0] == 502
        assert policy.outcomes() == {"upstream_transport_error": 1}
    finally:
        srv.shutdown()
        up.close()


@pytest.mark.skipif(not Path("/usr/bin/bwrap").exists(), reason="needs bubblewrap")
def test_sandboxed_agent_reaches_upstream_only_through_bound_socket(
    proxy, tmp_path, monkeypatch
):
    """End to end: --unshare-all sandbox, proxy socket bound at /run/llm.sock, key outside."""
    from isolated_generate import GenerationError
    from sandbox_host import run_generation

    sock, seen, _ = proxy
    # The launcher holds the key in its env: that env and its /proc must stay unreachable.
    monkeypatch.setenv("LLM_UPSTREAM_KEY", KEY)
    pristine = tmp_path / "pristine"
    pristine.mkdir()
    (pristine / "a.txt").write_text("x\n")
    probe = f"""
import json, os, socket
body = json.dumps({{"model": {MODEL!r}, "max_tokens": 5, "messages": []}}).encode()
s = socket.socket(socket.AF_UNIX); s.connect("/run/llm.sock")
s.sendall(b"POST /v1/messages HTTP/1.0\\r\\ncontent-type: application/json\\r\\ncontent-length: "
          + str(len(body)).encode() + b"\\r\\n\\r\\n" + body)
resp = b""
while chunk := s.recv(65536):
    resp += chunk
leak = any({KEY!r} in open(f"/proc/{{p}}/environ", errors="ignore").read()
           for p in os.listdir("/proc") if p.isdigit())
open("report.json", "w").write(json.dumps({{"status": resp.split()[1].decode(),
    "env_key": any({KEY!r} in v for v in os.environ.values()), "proc_key": leak}}))
"""
    res = run_generation(
        pristine, ["/usr/bin/python3", "-c", probe], sockets={sock: "/run/llm.sock"}
    )
    added = [ln[1:] for ln in res.patch.splitlines() if ln.startswith("+{")]
    r = json.loads(added[0])
    assert r == {"status": "200", "env_key": False, "proc_key": False}
    assert len(seen) == 1
    with pytest.raises(GenerationError):
        run_generation(
            pristine, ["/bin/true"], sockets={str(pristine / "a.txt"): "/run/x"}
        )
    with pytest.raises(GenerationError, match="missing"):
        run_generation(
            pristine, ["/bin/true"], sockets={str(tmp_path / "gone.sock"): "/run/x"}
        )


FWD_PORT = 18080


def _forward_run(tmp_path, sock, probe):
    from sandbox_host import run_generation

    pristine = tmp_path / "pristine"
    pristine.mkdir()
    (pristine / "a.txt").write_text("x\n")
    res = run_generation(
        pristine,
        ["/usr/bin/python3", "-c", probe],
        env={"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{FWD_PORT}"},
        sockets={sock: "/run/llm.sock"},
        forward=(FWD_PORT, "/run/llm.sock"),
    )
    added = [ln[1:] for ln in res.patch.splitlines() if ln.startswith("+{")]
    assert res.status == "changed", res
    return json.loads(added[0])


_TCP_POST = f"""
import http.client, json, os, socket
from urllib.parse import urlsplit
base = urlsplit(os.environ["ANTHROPIC_BASE_URL"])
def post():
    c = http.client.HTTPConnection(base.hostname, base.port, timeout=5)
    body = json.dumps({{"model": {MODEL!r}, "max_tokens": 5, "messages": []}})
    c.request("POST", "/v1/messages", body, {{"content-type": "application/json",
              "x-api-key": "sandbox-dummy"}})
    r = c.getresponse()
    return r.status, r.read().decode()
def refused(host, port):
    try:
        socket.create_connection((host, port), timeout=2).close()
        return False
    except OSError:
        return True
"""


@pytest.mark.skipif(not Path("/usr/bin/bwrap").exists(), reason="needs bubblewrap")
def test_sandboxed_sdk_reaches_proxy_over_loopback_forwarder(upstream, proxy, tmp_path):
    """A TCP-only client inside reaches the proxy via the forwarder and nothing else."""
    up_port, _ = upstream
    sock, seen, _ = proxy
    probe = (
        _TCP_POST
        + f"""
status, body = post()
try:
    open("/opt/isolated-resolver/loopback_forward.py", "a").write("# replaced")
    fwd_writable = True
except OSError:
    fwd_writable = False
open("report.json", "w").write(json.dumps({{"status": status, "body": body,
    "upstream_direct_refused": refused("127.0.0.1", {up_port}),
    "fwd_writable": fwd_writable}}))
"""
    )
    r = _forward_run(tmp_path, sock, probe)
    assert r == {
        "status": 200,
        "body": '{"ok": true}',
        "upstream_direct_refused": True,
        "fwd_writable": False,
    }
    assert len(seen) == 1
    assert seen[0]["headers"].get("x-api-key") == KEY  # client dummy key replaced
    assert "sandbox-dummy" not in json.dumps(seen[0]["headers"])


@pytest.mark.skipif(not Path("/usr/bin/bwrap").exists(), reason="needs bubblewrap")
def test_forwarder_finds_a_bare_command_name_on_path(proxy, tmp_path):
    from sandbox_host import run_generation

    sock, _, _ = proxy
    pristine = tmp_path / "pristine"
    pristine.mkdir()
    res = run_generation(
        pristine,
        ["python3", "-c", "open('ran.txt','w').write('ok')"],
        sockets={sock: "/run/llm.sock"},
        forward=(FWD_PORT, "/run/llm.sock"),
    )
    assert res.status == "changed", res


@pytest.mark.skipif(not Path("/usr/bin/bwrap").exists(), reason="needs bubblewrap")
def test_killing_forwarder_fails_closed(proxy, tmp_path):
    """The agent can kill the forwarder; that only removes its own access."""
    sock, seen, _ = proxy
    probe = (
        _TCP_POST
        + """
import signal
first = post()[0]
me = os.getpid()
# Exact argv match: bwrap's in-namespace init also carries the path in its argv.
want = [b"/usr/bin/python3", b"-I", b"/opt/isolated-resolver/loopback_forward.py"]
fwd = [int(p) for p in os.listdir("/proc") if p.isdigit() and int(p) != me
       and open(f"/proc/{p}/cmdline", "rb").read().split(b"\\0")[:3] == want]
for pid in fwd:
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)  # the agent is its parent: reap so the port closes
try:
    after = post()[0]
except OSError as e:
    after = type(e).__name__
open("report.json", "w").write(json.dumps({"first": first, "killed": len(fwd),
    "after": after, "port_refused": refused("127.0.0.1", base.port)}))
"""
    )
    r = _forward_run(tmp_path, sock, probe)
    assert r == {
        "first": 200,
        "killed": 1,
        "after": "ConnectionRefusedError",
        "port_refused": True,
    }
    assert len(seen) == 1  # nothing reached the upstream after the kill


def test_forward_requires_bound_socket(tmp_path):
    from isolated_generate import GenerationError
    from sandbox_host import run_generation

    pristine = tmp_path / "pristine"
    pristine.mkdir()
    with pytest.raises(GenerationError, match="bound socket"):
        run_generation(pristine, ["/bin/true"], forward=(FWD_PORT, "/run/llm.sock"))


def test_upstream_prefix_is_launcher_fixed_and_not_client_controlled(
    upstream, tmp_path
):
    port, seen = upstream
    policy = ProxyPolicy(
        connect=lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=5),
        auth_header=("x-api-key", KEY),
        models=frozenset({MODEL}),
        upstream_prefix="/api",
    )
    sock = str(tmp_path / "prefix.sock")
    srv = serve(sock, policy)
    try:
        assert post(sock, ok_body())[0] == 200
        assert seen[-1]["path"] == "/api/v1/messages"
        # A client cannot reach the prefix directly, or add its own.
        for path in ("/api/v1/messages", "/v1/messages/../../x"):
            assert post(sock, ok_body(), path=path)[0] == 403
        assert len(seen) == 1
    finally:
        srv.shutdown()


def test_reports_in_flight_requests_at_snapshot_time(proxy, monkeypatch):
    sock, _, policy = proxy
    entered, release = threading.Event(), threading.Event()
    connect = policy.connect

    def wait_then_connect():
        entered.set()
        assert release.wait(5)
        return connect()

    monkeypatch.setattr(policy, "connect", wait_then_connect)
    results = []
    client = threading.Thread(target=lambda: results.append(post(sock, ok_body())[0]))
    client.start()
    try:
        assert entered.wait(5)
        assert policy.outcomes() == {"upstream_unfinished": 1}
    finally:
        release.set()
        client.join(10)
    assert not client.is_alive()
    assert results == [200]
    assert policy.outcomes() == {"upstream_success": 1}
