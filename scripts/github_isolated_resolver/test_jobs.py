"""Job wiring tests for the isolated resolver: generation -> artifact -> publisher, dummy values only.

Dummy upstream on host loopback, dummy key and token, temp Git repos and a local
bare remote. No provider, no GitHub.
"""

import http.client
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import isolated_generate  # noqa: E402
import jobs  # noqa: E402
import test_resolver_publish as tp  # noqa: E402
from llm_proxy import ProxyPolicy  # noqa: E402
from publish import PublishRefused  # noqa: E402

git, remote_branch = tp.git, tp.remote_branch
world = tp.world  # reuse the publisher fixture: temp repos + local bare remote

KEY = "DUMMY-UPSTREAM-KEY-NOT-A-CREDENTIAL"
MODEL = "allowed-model"
NEEDS_BWRAP = pytest.mark.skipif(
    not Path("/usr/bin/bwrap").exists(), reason="needs bubblewrap"
)


from sandbox_host import USERNS_FLAG  # noqa: E402

# The fake agent: one model call through the TCP base URL, then an edit from the reply.
AGENT = f"""
import http.client, json, os
from urllib.parse import urlsplit
base = urlsplit(os.environ["ANTHROPIC_BASE_URL"])
c = http.client.HTTPConnection(base.hostname, base.port, timeout=5)
c.request("POST", "/v1/messages",
          json.dumps({{"model": {MODEL!r}, "max_tokens": 5, "messages": []}}),
          {{"content-type": "application/json", "x-api-key": os.environ["ANTHROPIC_API_KEY"]}})
reply = json.loads(c.getresponse().read())
open("src/a.py", "w").write("x = " + str(reply["value"]) + "\\n")
"""


@pytest.fixture
def upstream(request):
    seen = []
    response_status = getattr(request, "param", 200)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            seen.append({"headers": dict(self.headers), "body": self.rfile.read(n)})
            out = (
                b'{"value": 2}'
                if response_status == 200
                else b"UNTRUSTED-PROVIDER-TEXT\n::error::do-not-log-this"
            )
            self.send_response(response_status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], seen
    srv.shutdown()


def policy_for(port, budget=5):
    return ProxyPolicy(
        connect=lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=5),
        auth_header=("x-api-key", KEY),
        models=frozenset({MODEL}),
        budget=budget,
    )


def issue_event(number=42, actor="alice", pr=False):
    issue = {"number": number, **({"pull_request": {"url": "x"}} if pr else {})}
    return {"issue": issue, "sender": {"login": actor}, "comment": {"body": "ignored"}}


def run_publish(world, art, **kw):
    return jobs.publish_job(
        world["checkout"],
        art,
        kw.pop("event", issue_event()),
        repository="octo-org/demo",
        base_sha=kw.pop("base_sha", world["trigger"].base_sha),
        home=world["home"],
        auth_header="AUTHORIZATION: basic DUMMY-NOT-A-CREDENTIAL",
        remote=str(world["remote"]),
    )


@NEEDS_BWRAP
def test_generation_artifact_publish_end_to_end(world, upstream, tmp_path, capsys):
    port, seen = upstream
    base = world["trigger"].base_sha
    art = tmp_path / "artifact"
    res = jobs.generate(
        world["checkout"],
        base,
        ["/usr/bin/python3", "-c", AGENT],
        art,
        policy_for(port),
        timeout=60,
        disable_userns=USERNS_FLAG,
    )
    assert res.status == "changed"
    assert json.loads(capsys.readouterr().err) == {
        "proxy_outcomes": {"upstream_success": 1}
    }
    assert sorted(p.name for p in art.iterdir()) == ["patch.diff", "status.json"]
    status = json.loads((art / "status.json").read_text())
    assert status == {
        "status": "changed",
        "exit_code": 0,
        "base_sha": base,
        "requests_used": 1,
    }
    assert len(seen) == 1 and seen[0]["headers"]["x-api-key"] == KEY
    assert KEY not in (art / "patch.diff").read_text()

    result, trigger = run_publish(world, art)
    assert result.status == "published"
    head = remote_branch(world, "gptme-bot/issue-42")
    assert head == result.commit
    shown = git(world["remote"], "show", f"{head}:src/a.py", home=world["home"])
    assert shown == "x = 2\n"
    assert remote_branch(world, "master") == base
    assert trigger.pr_metadata()[0] == "fix: address issue #42"


def test_generate_refuses_without_sandbox(world, upstream, tmp_path, monkeypatch):
    """No bwrap: refuse before exporting, serving or running anything."""
    port, seen = upstream
    monkeypatch.setattr(isolated_generate.shutil, "which", lambda *_: None)
    art = tmp_path / "artifact"
    with pytest.raises(jobs.JobError, match="sandbox unavailable"):
        jobs.generate(
            world["checkout"],
            world["trigger"].base_sha,
            ["/usr/bin/python3", "-c", AGENT],
            art,
            policy_for(port),
        )
    assert not art.exists() and seen == []


def write_art(tmp_path, status, patch=""):
    art = tmp_path / "art"
    art.mkdir(exist_ok=True)
    (art / "status.json").write_text(
        status if isinstance(status, str) else json.dumps(status)
    )
    (art / "patch.diff").write_text(patch)
    return art


def ok_status(world, **kw):
    return {
        "status": "no-change",
        "exit_code": 0,
        "base_sha": world["trigger"].base_sha,
        "requests_used": 0,
        **kw,
    }


def test_no_change_artifact_publishes_nothing(world, tmp_path):
    result, _ = run_publish(world, write_art(tmp_path, ok_status(world)))
    assert result.status == "no-change"
    assert remote_branch(world, "gptme-bot/issue-42") is None


@pytest.mark.parametrize(
    "mutate, match",
    [
        (lambda s: {**s, "base_sha": "0" * 40}, "different base"),
        (lambda s: {**s, "extra": 1}, "unexpected shape"),
        (lambda s: {k: v for k, v in s.items() if k != "requests_used"}, "shape"),
        (lambda s: {**s, "status": "published"}, "unknown status"),
        (lambda s: {**s, "status": "agent-failed", "exit_code": 1}, "agent-failed"),
        (lambda s: {**s, "status": "timeout", "exit_code": None}, "timeout"),
        (lambda s: {**s, "status": "changed"}, "disagree"),  # changed, empty patch
        (lambda s: [s], "unexpected shape"),
        (lambda s: "{not json", "unreadable"),
        (lambda s: " " * (jobs.MAX_STATUS_BYTES + 1), "too large"),
    ],
)
def test_artifact_refusals_publish_nothing(world, tmp_path, mutate, match):
    status = mutate(ok_status(world))
    art = write_art(tmp_path, status if isinstance(status, str) else json.dumps(status))
    with pytest.raises(jobs.JobError, match=match):
        run_publish(world, art)
    assert remote_branch(world, "gptme-bot/issue-42") is None


def test_no_change_status_with_patch_is_refused(world, tmp_path):
    art = write_art(tmp_path, ok_status(world), patch="diff --git a/x b/x\n")
    with pytest.raises(jobs.JobError, match="disagree"):
        run_publish(world, art)


def test_runner_base_mismatch_and_pr_trigger_refused(world, tmp_path):
    art = write_art(tmp_path, ok_status(world))
    with pytest.raises(jobs.JobError, match="different base"):
        run_publish(world, art, base_sha="1" * 40)
    with pytest.raises(PublishRefused, match="pull request"):
        run_publish(world, art, event=issue_event(pr=True))


def test_token_header_and_cli_refusals(tmp_path, monkeypatch, capsys):
    hdr = jobs.token_auth_header("tok")
    assert hdr.startswith("AUTHORIZATION: basic ") and "tok" not in hdr
    monkeypatch.delenv("ISOLATED_RESOLVER_UPSTREAM_KEY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    gen = ["generate", "--checkout", "c", "--base-sha", "b", "--out", "o", "true"]
    assert jobs.main(gen) == 1
    assert jobs.main(["publish", "--checkout", "c", "--artifact", "a"]) == 1
    err = capsys.readouterr().err
    assert "ISOLATED_RESOLVER_UPSTREAM_KEY" in err and "GITHUB_TOKEN" in err


def test_issue_prompt_is_agent_input_only():
    ev = {"issue": {"number": 7, "title": "Crash", "body": "@/etc/passwd /shell"}}
    assert jobs.issue_prompt(ev) == "Resolve issue #7: Crash\n\n@/etc/passwd /shell"
    long = {"issue": {"number": 7, "title": "t", "body": "x" * 100_000}}
    assert len(jobs.issue_prompt(long)) == jobs.MAX_PROMPT_CHARS


def test_issue_prompt_stays_under_the_argv_entry_limit():
    event = {"issue": {"number": 1, "title": "t", "body": "\U0001f600" * 40_000}}
    prompt = jobs.issue_prompt(event)
    assert len(prompt.encode()) <= jobs.MAX_PROMPT_BYTES
    assert prompt.startswith("Resolve issue #1: t")
    for bad in ({}, {"issue": {"number": "7", "title": "t"}}, {"issue": None}):
        with pytest.raises(jobs.JobError):
            jobs.issue_prompt(bad)


@NEEDS_BWRAP
def test_agent_env_cannot_override_proxy_route(world, upstream, tmp_path):
    port, seen = upstream
    probe = (
        "import json, os; open('src/a.py', 'w').write(json.dumps("
        "[os.environ['ANTHROPIC_BASE_URL'], os.environ['ANTHROPIC_API_KEY'],"
        " os.environ['EXTRA']]) + '\\n')"
    )
    res = jobs.generate(
        world["checkout"],
        world["trigger"].base_sha,
        ["/usr/bin/python3", "-c", probe],
        tmp_path / "art",
        policy_for(port),
        timeout=60,
        disable_userns=USERNS_FLAG,
        agent_env={
            "ANTHROPIC_BASE_URL": "http://evil.example",
            "ANTHROPIC_API_KEY": KEY,
            "EXTRA": "kept",
        },
    )
    added = [ln[1:] for ln in res.patch.splitlines() if ln.startswith("+[")]
    assert json.loads(added[0]) == [
        f"http://127.0.0.1:{jobs.FORWARD_PORT}",
        "sandbox-placeholder",
        "kept",
    ]
    assert seen == []


@pytest.mark.parametrize("target", ["/etc/hostname", "../../outside"])
def test_export_refuses_escaping_symlink_cleanly(tmp_path, target):
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("x\n")
    (repo / "link").symlink_to(target)
    git(repo, "init", "-q", home=home)
    git(repo, "add", "-A", home=home)
    git(repo, "commit", "-qm", "base", home=home)
    sha = git(repo, "rev-parse", "HEAD", home=home).strip()
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(jobs.JobError, match="export refused"):
        jobs.export_tree(repo, sha, dest, home)
    with pytest.raises(jobs.JobError, match="git archive failed"):
        jobs.export_tree(repo, "0" * 40, dest, home)


def test_export_ignores_archive_attributes(tmp_path):
    """The publisher patches a plain checkout, so the export must match one."""
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    files = {
        ".gitattributes": "ver.txt export-subst\ndocs export-ignore\n",
        "ver.txt": "node: $Format:%H$\n",
        "docs/a.txt": "kept\n",
    }
    for name, text in files.items():
        (repo / name).write_text(text)
    git(repo, "init", "-q", home=home)
    git(repo, "add", "-A", home=home)
    git(repo, "commit", "-qm", "base", home=home)
    sha = git(repo, "rev-parse", "HEAD", home=home).strip()
    dest = tmp_path / "dest"
    dest.mkdir()
    jobs.export_tree(repo, sha, dest, home)
    exported = {
        str(p.relative_to(dest)): p.read_text() for p in dest.rglob("*") if p.is_file()
    }
    assert exported == files


def test_export_selected_paths(world, tmp_path):
    repo, home = world["checkout"], world["home"]
    (repo / "external-service").symlink_to("/usr/lib/systemd/user/example.service")
    (repo / "README.md").write_text("readme\n", encoding="utf-8")
    git(repo, "add", "external-service", "README.md", home=home)
    git(repo, "commit", "-qm", "add files outside scope", home=home)
    sha = git(repo, "rev-parse", "HEAD", home=home).strip()
    dest = tmp_path / "export"
    dest.mkdir()
    jobs.export_tree(repo, sha, dest, home, paths=["src", "README.md"])
    assert sorted(p.name for p in dest.iterdir()) == ["README.md", "src"]
    assert (dest / "src/a.py").read_text() == (repo / "src/a.py").read_text()
    assert not (dest / "external-service").is_symlink()
    full = tmp_path / "full-export"
    full.mkdir()
    with pytest.raises(jobs.JobError, match="export refused"):
        jobs.export_tree(repo, sha, full, home)


def test_export_paths_are_literal(world, tmp_path):
    repo, home = world["checkout"], world["home"]
    (repo / "note[1].md").write_text("selected\n", encoding="utf-8")
    (repo / "note1.md").write_text("outside selection\n", encoding="utf-8")
    git(repo, "add", "--all", home=home)
    git(repo, "commit", "-qm", "add literal path and pattern match", home=home)
    sha = git(repo, "rev-parse", "HEAD", home=home).strip()
    dest = tmp_path / "export"
    dest.mkdir()
    jobs.export_tree(repo, sha, dest, home, paths=["note[1].md"])
    assert sorted(p.name for p in dest.iterdir()) == ["note[1].md"]


@NEEDS_BWRAP
def test_scoped_generation_preserves_other_published_files(world, upstream, tmp_path):
    repo, home = world["checkout"], world["home"]
    target = "/usr/lib/systemd/user/example.service"
    (repo / "external-service").symlink_to(target)
    git(repo, "add", "external-service", home=home)
    git(repo, "commit", "-qm", "add file outside scope", home=home)
    base = git(repo, "rev-parse", "HEAD", home=home).strip()
    port, seen = upstream
    art = tmp_path / "artifact"
    res = jobs.generate(
        repo,
        base,
        ["/usr/bin/python3", "-c", "open('src/a.py', 'w').write('x = 2\\n')"],
        art,
        policy_for(port),
        timeout=60,
        disable_userns=USERNS_FLAG,
        paths=["src/a.py"],
    )
    assert res.status == "changed"
    assert "external-service" not in res.patch
    assert seen == []
    result, _ = run_publish(world, art, base_sha=base)
    assert result.status == "published"
    assert (
        git(world["remote"], "show", f"{result.commit}:external-service", home=home)
        == target
    )


def test_cli_forwards_export_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("ISOLATED_RESOLVER_UPSTREAM_KEY", KEY)
    monkeypatch.setenv("ISOLATED_RESOLVER_MODELS", MODEL)
    seen = []

    def generate(*args, **kwargs):
        seen.append(kwargs["paths"])
        return isolated_generate.GenerationResult("no-change", 0, "")

    monkeypatch.setattr(jobs, "generate", generate)
    base = [
        "generate",
        "--checkout",
        str(tmp_path),
        "--base-sha",
        "a" * 40,
        "--out",
        str(tmp_path),
    ]
    assert (
        jobs.main([*base, "--path", "README.md", "--path", "src", "--", "/bin/true"])
        == 0
    )
    monkeypatch.setenv("ISOLATED_RESOLVER_UPSTREAM_KEY", KEY)
    assert jobs.main([*base, "--", "/bin/true"]) == 0
    assert seen == [["README.md", "src"], None]


@pytest.mark.skipif(not USERNS_FLAG, reason="host forbids bwrap --disable-userns")
def test_agent_cannot_create_nested_user_namespace(world, upstream, tmp_path):
    port, _ = upstream
    probe = (
        "import os\n"
        "try:\n"
        "    os.unshare(os.CLONE_NEWUSER); r = 'nested-ok'\n"
        "except OSError as e:\n"
        "    r = 'denied'\n"
        "open('src/a.py', 'w').write(repr(r) + '\\n')\n"
    )
    res = jobs.generate(
        world["checkout"],
        world["trigger"].base_sha,
        ["/usr/bin/python3", "-c", probe],
        tmp_path / "art",
        policy_for(port),
        timeout=60,
    )
    assert "+'denied'" in res.patch.splitlines()


@pytest.mark.parametrize(
    "prefix", ["api", "/a b", "/../x", "/./x", "/api/..", "/api/", "//api", "/api?x=1"]
)
def test_cli_generate_refuses_a_malformed_upstream_prefix(
    prefix, monkeypatch, tmp_path
):
    monkeypatch.setenv("ISOLATED_RESOLVER_UPSTREAM_KEY", KEY)
    monkeypatch.setenv("ISOLATED_RESOLVER_MODELS", MODEL)
    monkeypatch.setenv("ISOLATED_RESOLVER_UPSTREAM_PATH_PREFIX", prefix)
    with pytest.raises(jobs.JobError, match="plain path prefix"):
        jobs._cli_generate(
            jobs.argparse.Namespace(
                checkout=str(tmp_path),
                base_sha="x",
                out=str(tmp_path / "o"),
                budget=1,
                issue_prompt=False,
                agent=["true"],
            )
        )


def test_refusal_stays_on_one_log_line(monkeypatch, capsys):
    """The agent picks file names; ``::`` at a line start is a workflow command."""

    def refuse(args):
        raise jobs.GenerationError(
            "unreadable workspace entry: a\n::stop-commands::x\r\x1b[2K"
        )

    monkeypatch.setattr(jobs, "_cli_generate", refuse)
    argv = ["generate", "--checkout", "c", "--base-sha", "s", "--out", "o", "agent"]
    assert jobs.main(argv) == 1
    assert capsys.readouterr().err == (
        "refused: unreadable workspace entry: a\\n::stop-commands::x\\r\\x1b[2K\n"
    )


@NEEDS_BWRAP
@pytest.mark.parametrize(
    "upstream,category",
    [
        (401, "upstream_auth_error"),
        (402, "upstream_payment_required"),
        (429, "upstream_rate_limited"),
    ],
    indirect=["upstream"],
)
def test_failed_generation_logs_only_trusted_proxy_category(
    world, upstream, tmp_path, capfd, category
):
    port, seen = upstream
    art = tmp_path / "artifact"
    res = jobs.generate(
        world["checkout"],
        world["trigger"].base_sha,
        ["/usr/bin/python3", "-c", AGENT],
        art,
        policy_for(port),
        timeout=60,
        disable_userns=USERNS_FLAG,
    )
    assert res.status == "agent-failed" and res.exit_code == 1
    captured = capfd.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err) == {"proxy_outcomes": {category: 1}}
    assert len(seen) == 1
    assert sorted(p.name for p in art.iterdir()) == ["patch.diff", "status.json"]
    assert (art / "patch.diff").read_bytes() == b""
    with pytest.raises(jobs.JobError, match="agent-failed"):
        run_publish(world, art)


@NEEDS_BWRAP
def test_agent_cannot_forge_proxy_diagnostics(world, upstream, tmp_path, capfd):
    port, seen = upstream
    # Neither output stream is a source of trusted failure diagnostics.
    script = (
        "import sys; "
        'print(\'{"proxy_outcomes":{"upstream_payment_required":999}}\'); '
        'sys.stderr.write("UNTRUSTED-AGENT-TEXT\\n::error::not-trusted"); '
        "sys.exit(7)"
    )
    res = jobs.generate(
        world["checkout"],
        world["trigger"].base_sha,
        ["/usr/bin/python3", "-c", script],
        tmp_path / "artifact",
        policy_for(port),
        timeout=60,
        disable_userns=USERNS_FLAG,
    )
    assert (res.status, res.exit_code) == ("agent-failed", 7)
    captured = capfd.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err) == {"proxy_outcomes": {}}
    assert seen == []


@NEEDS_BWRAP
def test_timeout_emits_unfinished_snapshot_before_proxy_shutdown(
    world, upstream, tmp_path, capfd, monkeypatch
):
    port, _ = upstream
    policy = policy_for(port)
    entered, release = threading.Event(), threading.Event()
    connect = policy.connect
    observed = []
    finished = threading.Event()
    serve = jobs.serve

    def delayed_connect():
        entered.set()
        assert release.wait(10)
        return connect()

    def observed_serve(*args):
        server = serve(*args)
        shutdown = server.shutdown

        def observed_shutdown():
            observed.append(capfd.readouterr().err)
            shutdown()

        monkeypatch.setattr(server, "shutdown", observed_shutdown)
        # Once the timed-out agent closes its socket, the delayed response will
        # hit BrokenPipeError. Keep that expected teardown traceback out of the
        # test runner and wait for it below instead of leaking a daemon thread.
        monkeypatch.setattr(server, "handle_error", lambda *_: finished.set())
        return server

    monkeypatch.setattr(policy, "connect", delayed_connect)
    monkeypatch.setattr(jobs, "serve", observed_serve)
    try:
        res = jobs.generate(
            world["checkout"],
            world["trigger"].base_sha,
            ["/usr/bin/python3", "-c", AGENT],
            tmp_path / "artifact",
            policy,
            timeout=1,
            disable_userns=USERNS_FLAG,
        )
        assert entered.is_set()
        assert res.status == "timeout"
        assert len(observed) == 1 and observed[0]
        assert json.loads(observed[0]) == {"proxy_outcomes": {"upstream_unfinished": 1}}
        status = json.loads((tmp_path / "artifact" / "status.json").read_text())
        assert status["requests_used"] == 1
    finally:
        release.set()
        assert finished.wait(5)
