"""Job drivers wiring isolated generation -> artifact -> publisher.

Two entry points, one per workflow job (see ``resolve-workflow.template.yml``):

``generate``
    Runs with no GitHub token. Refuses to start unless ``bwrap --unshare-all``
    works on this runner, because there is no uncontained fallback. Exports the
    base commit as a plain tree (no ``.git``), starts ``llm_proxy`` on a per-run
    Unix socket that holds the inference key, and runs the agent through
    ``isolated_generate`` with the loopback forwarder. Writes exactly two files
    to the artifact directory: ``patch.diff`` and ``status.json``.

``publish``
    Runs with the write token and ``persist-credentials: false``. It treats the
    artifact as data: a bounded ``status.json`` with an exact key set, and a
    patch that ``publish`` still passes through ``patch_gate``. Repository,
    issue, actor and base commit come from the runner (``GITHUB_EVENT_PATH``,
    ``GITHUB_REPOSITORY``, ``GITHUB_SHA``). The artifact's ``base_sha`` must
    match the runner's, never the other way around.

Only machine status crosses between jobs. Agent output, the key and the token
never do.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from isolated_generate import GenerationError, GenerationResult, run_generation
from llm_proxy import ProxyPolicy, serve
from patch_gate import safe_git_env
from publish import PublishRefused, PublishResult, Trigger, publish

STATUSES = frozenset({"changed", "no-change", "agent-failed", "timeout"})
STATUS_KEYS = frozenset({"status", "exit_code", "base_sha", "requests_used"})
MAX_STATUS_BYTES = 4096
MAX_PATCH_BYTES = 4_000_000
MAX_PROMPT_CHARS = 64_000
# One argv entry may not exceed 128 KiB (MAX_ARG_STRLEN); 4-byte chars would.
MAX_PROMPT_BYTES = 100_000
SOCKET_INSIDE = "/run/llm.sock"
FORWARD_PORT = 18080


class JobError(RuntimeError):
    """A job refused to proceed."""


def bwrap_preflight(disable_userns: bool = True) -> None:
    """Prove the full sandbox works here, or refuse. Never run the agent uncontained."""
    with tempfile.TemporaryDirectory(prefix="isolated-resolver-preflight-") as tmp:
        pristine = Path(tmp) / "p"
        pristine.mkdir()
        try:
            res = run_generation(
                pristine, ["/bin/true"], timeout=60, disable_userns=disable_userns
            )
        except (GenerationError, OSError) as err:
            raise JobError(f"sandbox unavailable: {err}") from None
    if res.status != "no-change":
        raise JobError(f"sandbox unavailable: preflight {res.status}")


def export_tree(
    checkout: Path,
    base_sha: str,
    dest: Path,
    home: Path,
    *,
    paths: list[str] | None = None,
) -> None:
    """Write ``base_sha``'s tree to ``dest`` as plain files, without ``.git``.

    Fails closed on links that escape the tree (``filter="data"``): such a repo
    is refused rather than exported with links pointing at the runner.
    ``paths`` selects files or directories for the agent's input; omitted files
    are also absent from its baseline, so they do not become patch deletions.

    The publisher applies the patch to a plain checkout, so ``export-subst`` and
    ``export-ignore`` must not apply here. Only ``info/attributes`` overrides the
    tree's own ``.gitattributes``, so the archive is made from an empty repository
    that borrows the checkout's objects. The checkout itself is not changed.
    """
    env = safe_git_env(home)

    def git(cwd: Path, *args: str, **extra_env: str) -> bytes:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=cwd,
            env={**env, **extra_env},
            capture_output=True,
            check=True,
        ).stdout

    try:
        objects = os.fsdecode(git(checkout, "rev-parse", "--git-path", "objects"))
        with tempfile.TemporaryDirectory(prefix="isolated-resolver-export-") as tmp:
            bare = Path(tmp)
            git(bare, "init", "-q", "--bare", "--template=", ".")
            (bare / "info").mkdir(exist_ok=True)
            (bare / "info" / "attributes").write_text(
                "* -export-subst -export-ignore\n", encoding="utf-8"
            )
            archive = git(
                bare,
                "archive",
                "--format=tar",
                base_sha,
                "--",
                *(paths or []),
                GIT_OBJECT_DIRECTORY=str((checkout / objects.rstrip("\n")).resolve()),
                GIT_LITERAL_PATHSPECS="1",
            )
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tf:
            tf.extractall(dest, filter="data")
    except subprocess.CalledProcessError as err:
        raise JobError(f"git archive failed with exit {err.returncode}") from None
    except tarfile.TarError as err:
        raise JobError(f"export refused: {type(err).__name__}") from None


def generate(
    checkout: Path,
    base_sha: str,
    agent_argv: list[str],
    out_dir: Path,
    policy: ProxyPolicy,
    *,
    timeout: float = 1800,
    agent_env: dict[str, str] | None = None,
    disable_userns: bool = True,
    paths: list[str] | None = None,
) -> GenerationResult:
    """``agent_env`` adds sandbox variables; it cannot override the proxy route.

    ``disable_userns=False`` exists for hosts whose container forbids it (some
    LXC test hosts); the CLI never turns it off.
    """
    bwrap_preflight(disable_userns)
    budget = policy.budget
    with tempfile.TemporaryDirectory(prefix="isolated-resolver-gen-job-") as tmp_name:
        tmp = Path(tmp_name)
        os.chmod(tmp, 0o700)
        home, pristine = tmp / "home", tmp / "pristine"
        home.mkdir()
        pristine.mkdir()
        export_tree(checkout, base_sha, pristine, home, paths=paths)
        sock = str(tmp / "llm.sock")
        server = serve(sock, policy)
        try:
            res = run_generation(
                pristine,
                agent_argv,
                env={
                    **(agent_env or {}),
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{FORWARD_PORT}",
                    "ANTHROPIC_API_KEY": "sandbox-placeholder",
                },
                sockets={sock: SOCKET_INSIDE},
                forward=(FORWARD_PORT, SOCKET_INSIDE),
                timeout=timeout,
                disable_userns=disable_userns,
            )
        finally:
            # Snapshot before teardown, including unfinished handler requests.
            # Trusted metadata only: no agent/provider text, artifact change, or
            # need to wait for a slow upstream before producing diagnostics.
            print(json.dumps({"proxy_outcomes": policy.outcomes()}), file=sys.stderr)
            server.shutdown()
            server.server_close()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "patch.diff").write_text(res.patch, encoding="utf-8")
    status = {
        "status": res.status,
        "exit_code": res.exit_code,
        "base_sha": base_sha,
        "requests_used": budget - policy.budget,
    }
    (out_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
    return res


def _read_bounded(path: Path, limit: int) -> str:
    with open(path, "rb") as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise JobError(f"artifact file too large: {path.name}")
    return data.decode("utf-8")


def read_artifact(art_dir: Path, base_sha: str) -> str:
    """Return the patch to publish ('' for no change); refuse anything else."""
    try:
        status = json.loads(_read_bounded(art_dir / "status.json", MAX_STATUS_BYTES))
    except (OSError, ValueError) as err:
        raise JobError(f"unreadable status.json: {err}") from None
    if not isinstance(status, dict) or set(status) != STATUS_KEYS:
        raise JobError("status.json has unexpected shape")
    if status["status"] not in STATUSES:
        raise JobError("status.json has unknown status")
    if status["base_sha"] != base_sha:
        raise JobError("artifact was generated from a different base commit")
    if status["status"] in ("agent-failed", "timeout"):
        raise JobError(f"generation ended {status['status']}: nothing to publish")
    try:
        patch = _read_bounded(art_dir / "patch.diff", MAX_PATCH_BYTES)
    except (OSError, ValueError) as err:
        raise JobError(f"unreadable patch.diff: {err}") from None
    if (status["status"] == "changed") != bool(patch):
        raise JobError("status and patch disagree")
    return patch


def token_auth_header(token: str) -> str:
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return f"AUTHORIZATION: basic {basic}"


def publish_job(
    checkout: Path,
    art_dir: Path,
    event: dict,
    *,
    repository: str,
    base_sha: str,
    home: Path,
    auth_header: str | None,
    remote: str | None = None,
) -> tuple[PublishResult, Trigger]:
    trigger = Trigger.from_event(event, repository=repository, base_sha=base_sha)
    patch = read_artifact(art_dir, base_sha)
    result = publish(
        checkout, patch, trigger, home=home, auth_header=auth_header, remote=remote
    )
    return result, trigger


def issue_prompt(event: dict) -> str:
    """Task text for the agent. Untrusted, and it goes only into the sandbox."""
    try:
        issue = event["issue"]
        number, title, body = issue["number"], issue["title"], issue.get("body") or ""
    except (KeyError, TypeError):
        raise JobError("event payload lacks the issue") from None
    if not isinstance(number, int) or not isinstance(title, str):
        raise JobError("event payload has a malformed issue")
    text = f"Resolve issue #{number}: {title}\n\n{body}"
    text = text[:MAX_PROMPT_CHARS]
    return text.encode()[:MAX_PROMPT_BYTES].decode(errors="ignore")


def _cli_generate(args: argparse.Namespace) -> int:
    key = os.environ.pop("ISOLATED_RESOLVER_UPSTREAM_KEY", "")
    host = os.environ.get("ISOLATED_RESOLVER_UPSTREAM_HOST", "api.anthropic.com")
    prefix = os.environ.get("ISOLATED_RESOLVER_UPSTREAM_PATH_PREFIX", "")
    if prefix and not re.fullmatch(r"(/(?!\.+(?:/|$))[A-Za-z0-9._-]+)+", prefix):
        raise JobError(
            "ISOLATED_RESOLVER_UPSTREAM_PATH_PREFIX must be a plain path prefix"
        )
    models = frozenset(
        filter(None, os.environ.get("ISOLATED_RESOLVER_MODELS", "").split(","))
    )
    if not key or not models:
        raise JobError(
            "ISOLATED_RESOLVER_UPSTREAM_KEY and ISOLATED_RESOLVER_MODELS are required"
        )
    policy = ProxyPolicy(
        connect=lambda: http.client.HTTPSConnection(host, timeout=300),
        auth_header=("x-api-key", key),
        models=models,
        budget=args.budget,
        upstream_prefix=prefix,
    )
    agent = list(args.agent)
    if args.issue_prompt:
        event = json.loads(
            Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")
        )
        agent.append(issue_prompt(event))
    res = generate(
        Path(args.checkout),
        args.base_sha,
        agent,
        Path(args.out),
        policy,
        agent_env={"GPTME_DISABLE_PATH_INCLUDE": "1"},
        paths=args.path,
    )
    print(json.dumps({"status": res.status, "exit_code": res.exit_code}))
    return 0


def _cli_publish(args: argparse.Namespace) -> int:
    token = os.environ.pop("GITHUB_TOKEN", "")
    if not token:
        raise JobError("GITHUB_TOKEN is required")
    event = json.loads(
        Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")
    )
    with tempfile.TemporaryDirectory(prefix="isolated-resolver-pub-home-") as home:
        result, trigger = publish_job(
            Path(args.checkout),
            Path(args.artifact),
            event,
            repository=os.environ["GITHUB_REPOSITORY"],
            base_sha=os.environ["GITHUB_SHA"],
            home=Path(home),
            auth_header=token_auth_header(token),
        )
    title, body = trigger.pr_metadata()
    print(
        json.dumps(
            {
                "status": result.status,
                "branch": result.branch,
                "commit": result.commit,
                "pr_title": title,
                "pr_body": body,
            }
        )
    )
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="jobs.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--checkout", required=True)
    g.add_argument("--base-sha", required=True)
    g.add_argument("--out", required=True)
    g.add_argument("--budget", type=int, default=50)
    g.add_argument(
        "--path",
        action="append",
        help="export this literal tracked file or directory; repeat for more paths (default: full tree)",
    )
    g.add_argument(
        "--issue-prompt",
        action="store_true",
        help="append the triggering issue's text as the agent's last argument",
    )
    g.add_argument("agent", nargs="+")
    p = sub.add_parser("publish")
    p.add_argument("--checkout", required=True)
    p.add_argument("--artifact", required=True)
    args = parser.parse_args(argv)
    try:
        return _cli_generate(args) if args.cmd == "generate" else _cli_publish(args)
    except (JobError, GenerationError, PublishRefused) as err:
        # The agent picks file names, and the runner reads a line that starts with
        # ``::`` as a workflow command: keep the message on one line.
        text = "".join(c if c.isprintable() else ascii(c)[1:-1] for c in str(err))
        print(f"refused: {text}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
