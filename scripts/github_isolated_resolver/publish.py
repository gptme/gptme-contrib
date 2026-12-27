"""Trusted publisher for the isolated resolver.

Takes a patch from ``isolated_generate`` and publishes it. The patch is data.
Every name that reaches Git or GitHub comes from the trusted trigger: the
repository, issue, base commit and requesting actor. None of it comes from
agent-authored text or the artifact.

- ``Trigger`` validates trigger fields. ``Trigger.from_event`` reads them from the
  runner's event payload and ``GITHUB_REPOSITORY``, which are written before any
  agent runs.
- ``publish`` refuses to run if its own code, or the gate's, lives inside the
  checkout it publishes from. That makes replacing the publisher through the
  patch impossible by construction, rather than merely untested.
- The checkout must be clean and at ``trigger.base_sha``. The patch goes through
  ``patch_gate.apply_patch``. The commit is built with ``write-tree`` and
  ``commit-tree`` (no hooks, no commit-msg filters), under a fixed bot identity
  and a deterministic message.
- Push goes only to ``refs/heads/gptme-bot/issue-<N>``. Hooks are disabled. The
  authorization header travels in ``GIT_CONFIG_*`` environment entries, never in
  argv, a URL or a log. A failed push reports only its exit code.

Not here: PR creation (``pr_metadata`` returns trigger-derived title and body for
the caller), and the provider proxy for the generation step.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import patch_gate
from patch_gate import FileChange, PatchRefused, apply_patch, safe_git_env

REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
ACTOR_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BRANCH_PREFIX = "gptme-bot/issue-"
BOT_NAME = "gptme-bot"
BOT_EMAIL = "gptme-bot@users.noreply.github.com"


class PublishRefused(RuntimeError):
    """Publication was refused before or during push; no token was logged."""


@dataclass(frozen=True)
class Trigger:
    repo: str
    issue: int
    base_sha: str
    actor: str

    def __post_init__(self) -> None:
        if not isinstance(self.repo, str) or not REPO_RE.match(self.repo):
            raise PublishRefused("invalid repository in trigger")
        if self.repo.split("/")[1] in (".", ".."):
            raise PublishRefused("invalid repository in trigger")
        if (
            type(self.issue) is not int
            or not 0 < self.issue < 10**9  # bool is excluded by the type check
        ):
            raise PublishRefused("invalid issue number in trigger")
        if not isinstance(self.base_sha, str) or not SHA_RE.match(self.base_sha):
            raise PublishRefused("invalid base sha in trigger")
        if not isinstance(self.actor, str) or not ACTOR_RE.match(self.actor):
            raise PublishRefused("invalid actor in trigger")

    @classmethod
    def from_event(cls, event: dict, *, repository: str, base_sha: str) -> Trigger:
        """``event`` is the runner's issue/issue_comment payload, not agent output."""
        try:
            issue = event["issue"]["number"]
            actor = event["sender"][
                "login"
            ]  # triggering actor for issues and issue_comment
        except (KeyError, TypeError):
            raise PublishRefused("event payload lacks issue or actor") from None
        if event["issue"].get("pull_request") is not None:
            raise PublishRefused("trigger is a pull request, not an issue")
        return cls(repository, issue, base_sha, actor)

    @property
    def branch(self) -> str:
        return f"{BRANCH_PREFIX}{self.issue}"

    @property
    def remote_url(self) -> str:
        return f"https://github.com/{self.repo}.git"

    def commit_message(self) -> str:
        return (
            f"fix: address issue #{self.issue}\n\n"
            f"Automated change requested by {self.actor} on {self.repo}#{self.issue}.\n"
        )

    def pr_metadata(self) -> tuple[str, str]:
        title = f"fix: address issue #{self.issue}"
        body = (
            f"Automated change for #{self.issue}, requested by {self.actor}.\n\n"
            f"Closes #{self.issue}\n"
        )
        return title, body


@dataclass(frozen=True)
class PublishResult:
    status: str  # "published" | "no-change"
    branch: str
    commit: str | None
    files: tuple[FileChange, ...]


def _assert_trusted_code_outside(checkout: Path) -> None:
    root = checkout.resolve()
    for module_file in (__file__, patch_gate.__file__):
        path = Path(module_file).resolve()
        if path == root or root in path.parents:
            raise PublishRefused("publisher code lives inside the publish checkout")


def _git(root: Path, home: Path, *args: str, env: dict[str, str] | None = None) -> str:
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args]
    proc = subprocess.run(
        cmd,
        cwd=root,
        env={**safe_git_env(home), **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise PublishRefused(f"git {args[0]} failed with exit {proc.returncode}")
    return proc.stdout


PERSISTED_AUTH_RE = re.compile(
    r"^(http\..*extraheader|credential\..*|url\..*insteadof|url\..*pushinsteadof"
    r"|core\.sshcommand|core\.askpass|include\..*|includeif\..*)$"
)


def _assert_no_persisted_auth(checkout: Path, home: Path) -> None:
    """actions/checkout persists a token header by default; only ``auth_header`` may carry auth."""
    # --includes: a file scope defaults to --no-includes, but push follows them.
    keys = _git(
        checkout, home, "config", "--local", "--includes", "--name-only", "--list"
    )
    if any(PERSISTED_AUTH_RE.match(k.lower()) for k in keys.splitlines()):
        raise PublishRefused("publish checkout has persisted auth or URL rewriting")


def _auth_env(auth_header: str | None) -> dict[str, str]:
    if auth_header is None:
        return {}
    if "\n" in auth_header or "\r" in auth_header:
        raise PublishRefused("invalid authorization header")
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": auth_header,
    }


def publish(
    checkout: Path,
    patch: str,
    trigger: Trigger,
    *,
    home: Path,
    auth_header: str | None = None,
    remote: str | None = None,
) -> PublishResult:
    """Publish ``patch`` to the trigger's bot branch. ``remote`` overrides only for tests."""
    checkout = Path(checkout)
    _assert_trusted_code_outside(checkout)
    if not patch:
        return PublishResult("no-change", trigger.branch, None, ())
    head = _git(checkout, home, "rev-parse", "--verify", "HEAD^{commit}").strip()
    if head != trigger.base_sha:
        raise PublishRefused("checkout is not at the trigger's base commit")
    if _git(checkout, home, "status", "--porcelain", "--untracked-files=all"):
        raise PublishRefused("publish checkout is not clean")
    _assert_no_persisted_auth(checkout, home)
    try:
        files = apply_patch(checkout, patch, home=home)
    except PatchRefused as err:
        raise PublishRefused(f"patch refused: {err}") from None
    identity = {
        "GIT_AUTHOR_NAME": BOT_NAME,
        "GIT_AUTHOR_EMAIL": BOT_EMAIL,
        "GIT_COMMITTER_NAME": BOT_NAME,
        "GIT_COMMITTER_EMAIL": BOT_EMAIL,
    }
    tree = _git(checkout, home, "write-tree").strip()
    commit = _git(
        checkout,
        home,
        "commit-tree",
        tree,
        "-p",
        trigger.base_sha,
        "-m",
        trigger.commit_message(),
        env=identity,
    ).strip()
    _git(
        checkout,
        home,
        "push",
        "--force",
        "--no-verify",
        remote or trigger.remote_url,
        f"{commit}:refs/heads/{trigger.branch}",
        env=_auth_env(auth_header),
    )
    return PublishResult("published", trigger.branch, commit, tuple(files))
