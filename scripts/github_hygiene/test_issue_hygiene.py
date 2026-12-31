"""Tests for the issue hygiene steps.

``generate`` runs as in the workflow: a separate process with the real gptme
library, against a local server that answers like the Anthropic API.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import issue_hygiene  # type: ignore[import-not-found]  # noqa: E402,I001

SCRIPT = Path(issue_hygiene.__file__)
REPO = "gptme/gptme-contrib"
WARNING = "**Missing info?**\n\n- No gptme version"


def text(value: str) -> dict:
    return {"type": "text", "text": value}


@pytest.fixture
def run_generate(tmp_path):
    pytest.importorskip("gptme")
    seen: list[dict] = []
    servers = []

    def run(
        content=(),
        *,
        status=200,
        delay=0.0,
        timeout=60,
        key="sk-ant-test",
        recent_title=None,
    ):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): ...

            def do_POST(self):
                size = int(self.headers["Content-Length"])
                seen.append(json.loads(self.rfile.read(size)))
                time.sleep(delay)
                answer: dict = {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": list(content),
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                }
                if status != 200:
                    answer = {
                        "type": "error",
                        "error": {"type": "invalid_request_error", "message": "no"},
                    }
                body = json.dumps(answer).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        request, out = tmp_path / "request.json", tmp_path / "result.txt"
        payload: dict[str, object] = {"issue": {"title": "It crashes"}}
        if recent_title is not None:
            payload["recent_open_issues"] = [{"number": 12, "title": recent_title}]
        request.write_text(json.dumps(payload))
        process = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "generate",
                *("--request", str(request), "--out", str(out)),
                *("--timeout", str(timeout)),
            ],
            env={
                "PATH": os.environ["PATH"],
                "HYGIENE_MODEL_KEY": key,
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
            },
            capture_output=True,
            text=True,
        )
        return process, out, seen

    yield run
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("answer", [WARNING, "NO_ISSUES"])
def test_generate_asks_once_without_tools(run_generate, answer):
    process, out, seen = run_generate([text(answer)])

    assert process.returncode == 0, process.stderr
    assert out.read_text() == answer
    (request,) = seen
    assert not request.get("tools")
    assert "It crashes" in json.dumps(request["messages"])
    assert "It crashes" not in json.dumps(request["system"])


@pytest.mark.parametrize(
    "title",
    [
        "Support <think> tags in output",
        "Crash on </tool>",
        "Docs link to www.gptme.org broken",
    ],
)
def test_generate_duplicate_uses_number_and_reason_not_copied_title(
    run_generate, github, title
):
    answer = "**Likely duplicate?**\n\n- #12: same reported behavior"
    process, out, seen = run_generate([text(answer)], recent_title=title)

    assert process.returncode == 0, process.stderr
    assert out.read_text() == answer
    (request,) = seen
    assert title in request["messages"][0]["content"][0]["text"]
    instructions = json.dumps(request["system"])
    assert "do not copy the title" in instructions
    assert "<title>" not in instructions
    assert post(out) == 0
    assert len(github) == 1
    assert answer in github[0]


@pytest.mark.parametrize("answer", ["x" * 4000, "é" * 2000], ids=["ascii", "utf8"])
def test_generate_maximum_size_result_can_be_posted(run_generate, github, answer):
    process, out, _ = run_generate([text(answer)])

    assert process.returncode == 0, process.stderr
    assert post(out) == 0
    assert len(out.read_bytes()) == issue_hygiene.MAX_RESULT_BYTES
    assert len(github) == 1
    assert answer in github[0]


def test_generate_refuses_a_tool_call(run_generate):
    call = {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "shell",
        "input": {"command": "id"},
    }
    process, out, seen = run_generate([text("Let me look."), call])

    assert process.returncode == 1
    assert "tool call" in process.stderr
    assert not out.exists()
    assert len(seen) == 1, "nothing may be sent back to the model"


@pytest.mark.parametrize(
    "answer",
    [
        {"content": [text("  ")]},
        {"status": 400},
        {"content": [text("x" * 4001)]},
        {"content": [text(WARNING)], "delay": 30, "timeout": 4},
        {"content": [text(WARNING)], "key": "sk-unknown"},
    ],
    ids=["empty", "failure", "oversize", "timeout", "unknown-key"],
)
def test_generate_leaves_no_result_when_it_fails(run_generate, answer):
    process, out, _ = run_generate(**answer)

    assert process.returncode != 0
    assert not out.exists()


@pytest.fixture
def github(monkeypatch):
    """Comments on the issue; posting adds to them."""
    comments: list[str] = []

    def has_marker(repo, issue, marker):
        assert (repo, issue) == (REPO, 42)
        return any(marker in c for c in comments)

    def add(repo, issue, body):
        assert (repo, issue) == (REPO, 42)
        comments.append(body)

    monkeypatch.setattr(issue_hygiene, "has_marker_comment", has_marker)
    monkeypatch.setattr(issue_hygiene, "post_issue_comment", add)
    return comments


def post(path: Path, *extra: str):
    return issue_hygiene.main(
        ["post", "--repo", REPO, "--issue", "42", "--result", str(path), *extra]
    )


def test_post_comments_once(github, tmp_path):
    result = tmp_path / "result.txt"
    result.write_text(WARNING)

    assert post(result, "--dry-run") == 0
    assert github == []
    assert post(result) == 0
    assert post(result) == 0
    (comment,) = github
    assert comment.startswith(issue_hygiene.MARKER)
    assert "warning-only" in comment
    assert WARNING in comment


@pytest.mark.parametrize(
    "raw", [b"NO_ISSUES", b"`NO_ISSUES`\n", b"**NO_ISSUES**", b"NO_ISSUES."]
)
def test_skip_token_may_carry_the_prompts_formatting(raw):
    assert issue_hygiene.check_result(raw) == "NO_ISSUES"


def test_post_says_nothing_for_no_issues(github, tmp_path):
    result = tmp_path / "result.txt"
    result.write_text("NO_ISSUES\n")

    assert post(result) == 0
    assert github == []


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b" \n",
        b"\xff\xfe",
        b"x" * 4001,
        b"a\x1b[2Jb",
        b"NO_ISSUES, but also this",
        b'Sure.\n@shell(call_1): {"command": "id"}',
    ],
    ids=["empty", "blank", "not-utf8", "oversize", "control", "mixed", "tool-call"],
)
def test_post_refuses_a_malformed_result(github, tmp_path, raw):
    result = tmp_path / "result.txt"
    result.write_bytes(raw)

    assert post(result) == 1
    assert github == []


@pytest.mark.parametrize(
    "raw",
    [
        b"A fixed version is here: http://example.com/fix",
        b"A fixed version is here: HTTPS://example.com/fix",
        b"- #12: [the duplicate](example.com/x)",
        b"- #12: [the duplicate] (example.com/x) see ](x",
        b"See www.example.com for details",
        b"See WWW.Example.com for details",
        b"- No version <a href=x>fix</a>",
        b"- No version <IMG src=x>",
        b"- No version </b>",
        b"- #12: see [details][1]\n[1]: //example.com/details",
        b"- #12: see [details][1]\n  [1]: http:example.com/details",
        b"- #12: see [details]\n[details]: relative/path",
        b"- #12: see //example.com/details",
    ],
    ids=[
        "scheme",
        "scheme-caps",
        "md-link",
        "md-link-tail",
        "www",
        "www-caps",
        "tag",
        "tag-caps",
        "close-tag",
        "reference-protocol-relative",
        "reference-scheme-without-slashes",
        "reference-relative",
        "bare-protocol-relative",
    ],
)
def test_post_refuses_a_link_or_html(github, tmp_path, raw):
    result = tmp_path / "result.txt"
    result.write_bytes(raw)

    assert post(result) == 1
    assert github == []


def test_post_keeps_a_plain_issue_reference(github, tmp_path):
    result = tmp_path / "result.txt"
    result.write_text(
        "**Likely duplicate?**\n\n- #12: same crash on start (v0.3 < v0.4)\n"
    )

    assert post(result) == 0
    assert len(github) == 1


def test_post_does_not_follow_a_link(github, tmp_path):
    (tmp_path / "other").write_text("secret")
    result = tmp_path / "result.txt"
    result.symlink_to(tmp_path / "other")

    with pytest.raises(OSError):
        post(result)
    assert github == []


def test_comment_notifies_nobody_and_has_one_marker():
    body = issue_hygiene.build_comment(f"cc @alice {issue_hygiene.MARKER}")

    assert "@alice" not in body
    assert "alice" in body
    assert body.count("<!--") == 1


def test_prepare_writes_the_issue_as_data(github, tmp_path, monkeypatch):
    issue = issue_hygiene.fetch_issue.__globals__["Issue"](
        number=42, title="Crash", body='```\n{"a": "{b}"}', author="alice"
    )
    recent = [issue_hygiene.RecentIssue(number=10, title="Other")]
    monkeypatch.setattr(issue_hygiene, "fetch_issue", lambda repo, n: issue)
    monkeypatch.setattr(
        issue_hygiene, "fetch_recent_issues", lambda repo, exclude: recent
    )
    out = tmp_path / "request.json"
    args = ["prepare", "--repo", REPO, "--issue", "42", "--out", str(out)]

    assert issue_hygiene.main(args) == 0
    request = json.loads(out.read_text())
    assert request["issue"]["body"] == issue.body
    assert request["recent_open_issues"] == [{"number": 10, "title": "Other"}]

    # An issue that has our comment isn't sent to the model again.
    out.unlink()
    github.append(issue_hygiene.MARKER)
    assert issue_hygiene.main(args) == 0
    assert not out.exists()


def test_prompt_names_the_skip_token_and_has_no_placeholder():
    prompt = issue_hygiene.PROMPT_FILE.read_text()

    assert issue_hygiene.SKIP_TOKEN in prompt
    assert "{" not in prompt


def test_workflow_keeps_the_model_away_from_the_write_token():
    yaml = pytest.importorskip("yaml")
    path = SCRIPT.parents[2] / ".github/workflows/issue-hygiene.yml"
    workflow = yaml.safe_load(path.read_text())
    generate, post_job = workflow["jobs"]["generate"], workflow["jobs"]["post"]

    assert workflow["permissions"] == {}
    assert "write" not in generate["permissions"].values()
    (ask,) = (s for s in generate["steps"] if "HYGIENE_MODEL_KEY" in s.get("env", {}))
    assert "GH_TOKEN" not in ask["env"]
    assert "secrets." not in json.dumps(post_job)
    for job in (generate, post_job):
        assert all("${{" not in s.get("run", "") for s in job["steps"])
