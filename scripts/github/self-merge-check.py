#!/usr/bin/env python3
"""Check whether a PR qualifies for self-merge under the agent's self-merge policy.

Evaluates a PR against a conservative set of rules that determine whether an
autonomous AI agent can safely merge its own PRs without human review.

Policy summary:
- CI must be green (or skipped)
- A machine review must be present and clean: own self-hosted AI reviewer with
  consensus pass and zero open P1 findings (see "Accepting our own review" below).
  A Greptile review covering the head (see "Review evidence and rebases") with
  no unresolved threads at the configured score floor is accepted as an
  *alternative* input when the own reviewer has no usable verdict (absent, stale,
  abstained, or degraded consensus). An open P0/P1 from our reviewer is never
  erased by a positive Greptile score.
  Greptile review uses a 3-branch staleness policy (Erik decision 2026-09-07):
    1. Fresh Greptile covering the head → 5/5 floor applies (original gate).
    2. Stale or dark Greptile AND fresh own-AI-review → AI reviewer verdict is the gate.
    3. Neither fresh → PR is not eligible (fail-closed, not fail-open).
  (Rationale: Greptile is a fine gate on public OSS repos when it responds and
  covers the current head; pricing dispute + credit outages make it an unreliable
  hard gate when stale. Reference: ErikBjare/bob#self-merge-gate-greptile-floor-while-credits-exhausted)
- PR must be authored by the authenticated user
- Changed files must fall into a low-risk category (tests, docs, lessons, skills,
  internal tooling, task metadata)
- Sensitive/security/infra paths immediately disqualify the PR

The workspace repo (the repo where the agent's brain lives) is detected automatically.
Cross-repo PRs (agent pushing to external repos) are disqualified by default.
To allow cross-repo merges, either:
- Set WORKSPACE_REPO to a comma- or whitespace-separated allowlist of owner/name
  entries (e.g. "ErikBjare/bob,gptme/gptme,gptme/gptme-contrib") — all other
  category/CI/Greptile checks still apply.
- Or clear WORKSPACE_REPO entirely (set it to empty string) to disable the
  cross-repo restriction (not recommended; widens the merge surface).

Review evidence and rebases
---------------------------
A machine review "covers" the head when it was made at the head SHA, or at a SHA
whose own diff against the base has the same ``git patch-id --verbatim`` as the
head's (a rebase or merge-from-base). Anything unreadable, binary, or involving
mode changes, renames, copies or header-only file sections needs a fresh review.
This applies to review evidence only: CI must pass at the exact head.

Accepting our own review
------------------------
Greptile does not run on every repo, and when it is absent this gate used to be
unsatisfiable — "Greptile review not found" blocked PRs that our own reviewer had
already reviewed in full (observed on gptme/gptme-contrib#1382). The reviewer's
verdict is now accepted as an *alternative* to Greptile. It is strictly an OR:
when Greptile has reviewed, nothing about this gate's behaviour changes, and the
marker is not even fetched.

The strictness here is set by which direction the errors run. The reviewer's
measured precision is 37%, but precision governs *false findings*, and a false
finding lowers the score, which makes this gate more conservative — it costs a
wasted round, not a bad merge. The dangerous direction is **recall**: a missed
bug produces a clean score and an unreviewed merge. So every condition below
exists to make "clean" mean "clean on real evidence", and anything short of that
falls back to requiring Greptile rather than approving:

- score is 5/5 — the rubric's only "nothing outstanding on this head" value.
  Deliberately not env-overridable, unlike the Greptile floor.
- the review covers the current head (see "Review evidence and rebases"; a
  review of a different change says nothing about the code about to merge)
- consensus is present and undegraded — no lost fan-out jobs, no clamped
  agreement threshold, and no lost pass unless the agreement threshold is 1 (a
  lost pass under agreement >= 2 turns the filter into 2-of-2 and drops findings
  that master's gate would have kept). A complete single pass (1/1) qualifies. A degraded
  run reached its score on less evidence than it asked for, which is exactly the
  recall failure. A **missing** consensus
  record means no consensus stage ran at all (the hourly sweep's single-pass
  reviews, or the agent engine); the reviewer documents that as "unknown, never
  read as full consensus", so it does not satisfy this gate either. Get a
  qualifying review with a consensus re-review: `ai-review.py OWNER/REPO N --force`.
- the reviewer did not abstain (a null score is "no verdict" — the submodule
  pointer-bump case — and must never read as a pass). Abstention is never an
  AI-review *pass*. A pointer-only gitlink bump may waive the AI-review
  *requirement* when Greptile is 5/5 at the current head, the gitlink path is
  already in SELF_MERGE_ALLOWED_PATHS, and the new SHA is backed by a merged
  upstream PR (PR existence, not merge-base — squash-merge leaves the original
  SHA unreachable). Branch-only pins stay blocked (gptme-cloud#850 / #898).
- the marker comment was posted by the authenticated user. Anyone can write the
  marker string into a comment on our PR; only our own account posts a real one.

Unresolved findings do not need a separate check: 5/5 is defined as zero findings
on the reviewed head, and the reviewer deletes its own superseded inline comments
on each re-review.

Usage:
    python3 scripts/github/self-merge-check.py <pr-url>
    python3 scripts/github/self-merge-check.py --repo gptme/gptme 123
    python3 scripts/github/self-merge-check.py --json <pr-url>

Environment:
    GH_RATE_LIMIT_HELPER
                    Optional explicit path to a GitHub API rate-limit gate
                    helper. When set, it must point to an executable helper or
                    the script exits with code 2 instead of silently bypassing
                    the gate.
                    Falls back to BOB_GH_RATE_LIMIT_HELPER for compatibility.
    FORCE_SELF_MERGE_CHECK
                    Set to bypass the optional GitHub API rate-limit gate.
                    Falls back to BOB_FORCE_SELF_MERGE_CHECK for compatibility.
    WORKSPACE_REPO  Allowlist of workspace repos (owner/name), comma- or
                    whitespace-separated. Auto-detected single repo used when
                    unset. Set to empty string to disable the cross-repo
                    restriction entirely.
    SELF_MERGE_ALLOWED_PATHS
                    Per-repo path-glob allowlist for files that don't match
                    the generic self-merge categories. Format:
                    "owner/repo:path-glob[,owner/repo:path-glob...]".
                    Uses repo-relative segment globs (* stays within one
                    directory segment; ** matches zero or more directories).
    SELF_MERGE_ACCEPT_AI_REVIEW
                    Set to 0/false/no/off to disable the self-hosted-AI-review
                    alternative entirely, restoring the Greptile-only gate.
                    Kill switch for the "Accepting our own review" path above.

Exit codes:
    0   Eligible for self-merge
    1   Not eligible for self-merge
    2   Error (invalid args, gh failure, or explicit gate-helper misconfig)
    76  Deferred by the GitHub API rate-limit gate
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Collection, Iterator, Sequence, cast

_REVIEW_PKG_SRC = (
    Path(__file__).resolve().parents[2] / "packages" / "gptme-review" / "src"
)


def _load_review_module(name: str) -> Any:
    """Load a gptme_review policy module by path (skips the heavy package __init__)."""
    module_name = f"_gptme_review_{name}"
    # Reuse a prior load so both scripts share one module object (distinct copies
    # would mean distinct FileChange/Verdict classes, breaking identity checks).
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        module_name, _REVIEW_PKG_SRC / "gptme_review" / f"{name}.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod  # dataclasses resolve via sys.modules
    spec.loader.exec_module(mod)
    return mod


if TYPE_CHECKING:
    # Types only: the runtime modules are loaded by path above to avoid the
    # heavy gptme_review/__init__. mypy resolves annotations from the package.
    from gptme_review import merge_policy  # noqa: F401
    from gptme_review import release_notes_exemption as _release_notes
    from gptme_review.check_runs import latest_checks  # noqa: F401
    from gptme_review.policy import (  # noqa: F401
        blocking_shortfall,
        non_blocking_finding_fps,
    )
    from gptme_review.release_notes_exemption import verbatim_release_notes
else:
    blocking_shortfall = _load_review_module("policy").blocking_shortfall
    non_blocking_finding_fps = _load_review_module("policy").non_blocking_finding_fps
    merge_policy = _load_review_module("merge_policy")
    latest_checks = _load_review_module("check_runs").latest_checks
    _release_notes = _load_review_module("release_notes_exemption")
    verbatim_release_notes = _release_notes.verbatim_release_notes

MAX_GRAPHQL_PAGE_SIZE = 100
DEFAULT_MIN_GREPTILE_SCORE = 5

# The one score on the reviewer's 0-5 rubric that means "nothing outstanding on
# the commit reviewed". Not env-overridable, deliberately: SELF_MERGE_MIN_GREPTILE_SCORE
# can be lowered, and letting the same knob lower *this* floor would turn the
# alternative path into the weakest link in the gate.
AI_REVIEW_CLEAN_SCORE = 5
# Lowest score the rubric can emit (`confidence_score`: 1 for any P0, up to 5
# for nothing outstanding; abstain is `None`, not 0). Bounding the score at
# BOTH ends matters: a `0` or a negative would sail past an upper-bound-only
# check and be read as "a very bad review we can still tolerate", when it is
# in fact a marker the rubric cannot have produced.
AI_REVIEW_MIN_SCORE = 1
# Severities that participate in the disposition recall guard. Operator decision
# 2026-12-07 (`clean-is-no-literal-5of5`, the P2 half): an undisposed finding of
# any severity at head blocks self-merge. Findings the reviewer marks
# `non_blocking` (round cap, round-2+ test-file demotion) and late-pass advisory
# findings stay exempt: they have no thread to dispose. The gate must never guess
# a severity into existence.
AI_REVIEW_BLOCKING_SEVERITIES = frozenset({"P0", "P1", "P2"})
# GitHub labels that record an operator hold. An exact case-insensitive match
# on any of these makes the PR permanently ineligible until the label is removed.
_HOLD_LABELS = frozenset({"do-not-merge", "hold", "on-hold"})
# Shortest marker SHA prefix accepted when matching against the PR head. The
# reviewer writes 12 hex chars; this only guards against a truncated/garbage
# marker whose 1-2 char "sha" would prefix-match almost any head.
MIN_SHA_PREFIX_LEN = 7

DOC_EXTENSIONS = {".md", ".rst", ".txt", ".adoc"}
# ``.txt``/``.in`` files that are build or dependency inputs, not prose: pip
# requirement/constraint files (``requirements3.txt``, ``dev-requirements.in``,
# ``constraints.txt``) and CMake's project file.
BUILD_INPUT_TXT_RE = re.compile(
    r"^(?:cmakelists\.txt|(?:.*[-_.])?(?:requirements|constraints).*\.(?:txt|in))$",
    re.IGNORECASE,
)
BUILD_INPUT_TXT_DIRS = frozenset({"requirements", "constraints"})
SPEC_LIKE_DOCS = {
    "README.md",
    "ABOUT.md",
    "ARCHITECTURE.md",
    "CLAUDE.md",
    "AGENTS.md",
    "SOCIAL.md",
    "GOALS.md",
    "GLOSSARY.md",
    "TASKS.md",
    "OVERVIEW.md",
}
# Test detection is deliberately anchored (path COMPONENT / FILENAME), never a
# raw substring: a false "test-only" classification lets non-test code merge
# without human review, so this gate must fail closed.
# Directory components that mark everything beneath them as tests.
TEST_DIR_SEGMENTS = frozenset({"tests"})
# ``e2e`` is trusted only as the repository-root suite. A nested ``src/e2e/`` or
# ``packages/e2e/`` can hold shipped code; files there still qualify via an
# explicit test filename such as ``*.spec.ts``.
TEST_ROOT_DIR_SEGMENTS = frozenset({"e2e"})
# Filename prefixes/markers (pytest, Go, Jest/Vitest `.test.` naming).
TEST_FILENAME_PREFIXES = ("test_",)
TEST_FILENAME_MARKERS = ("_test.", ".test.")
# Files that are never "test-only", wherever they live — including under a test
# directory. The gate's premise is that test changes are low-risk because they
# only affect the suite. These break that premise: they define or launch the
# environment CI executes, so a change here can run arbitrary commands while
# presenting as a test edit. ``e2e/Dockerfile`` and ``e2e/docker-compose.yml``
# are the concrete cases; ``tests/Dockerfile`` had the same hole beforehand.
NEVER_TEST_FILENAMES = frozenset(
    {
        "containerfile",
        "dockerfile",
        "makefile",
        "package.json",
        "pyproject.toml",
        "setup.py",
        "tsconfig.json",
    }
)
NEVER_TEST_FILENAME_PREFIXES = (
    "dockerfile.",
    "docker-compose.",
    "docker_compose.",
    "compose.",
    # Playwright/Vitest run these before any test, commonly to start servers or
    # seed databases — arbitrary process launch, not assertions.
    "global-setup.",
    "global_setup.",
    "global-teardown.",
    "global_teardown.",
    "globalsetup.",
    "globalteardown.",
)
# Shell/PowerShell scripts execute directly; test-runner configs (Playwright's
# ``webServer.command``, Vitest's ``globalSetup``) name processes to launch.
NEVER_TEST_SUFFIXES = (".sh", ".bash", ".zsh", ".ps1", ".dockerfile")
NEVER_TEST_RUNNER_CONFIG_RE = re.compile(
    r"^(?:(playwright|vitest|jest|mocha|cypress|karma)\.(config|workspace)"
    r"|(?:start|launch)-server)\.(ts|tsx|js|jsx|mjs|cjs|mts|cts)$",
    re.IGNORECASE,
)
NEVER_TEST_PREFIXES = (".env",)
NEVER_TEST_DEPENDENCY_FILENAMES = frozenset(
    {
        "requirements.txt",
        "requirements.in",
        "pipfile",
        "gemfile",
    }
)
# Playwright/Jest/Vitest spec files. Anchored to real JS/TS test extensions:
# a bare ``.spec.`` substring would also match API/infrastructure specification
# documents (``openapi.spec.yaml``, ``api.spec.json``, ``infra.spec.yaml``),
# which are NOT tests and must not be self-mergeable as "test-only".
# ``.mts``/``.cts`` are the TypeScript counterparts of ``.mjs``/``.cjs`` and are
# just as valid as test modules, so they belong here. API-contract names remain
# fail-closed because JavaScript/TypeScript can also serialize specifications.
SPEC_TEST_FILE_RE = re.compile(
    r"\.spec\.(ts|tsx|js|jsx|mjs|cjs|mts|cts)$", re.IGNORECASE
)
SPEC_DOCUMENT_PREFIX_RE = re.compile(
    r"^(api|openapi|asyncapi|swagger|infra|schema|contract)\.spec\.", re.IGNORECASE
)
SENSITIVE_PATH_PREFIXES = (
    ".github/workflows/",
    "scripts/deploy",
    # Use prefix without extension — catches hyphen/underscore variants and versioned copies
    # e.g. self-merge-check.py, self_merge_check.py, self-merge-check-v2.py all match
    "scripts/github/self-merge-check",
    # The whole review package produces merge evidence (review_main.py writes
    # the marker and summary the gate reads; writer.py renders it; policy.py
    # holds blocking_shortfall, which decides whether a review blocks a merge).
    # A change here can alter what the gate believes about a PR, so it must
    # never inherit packages/** self-merge rights. Prefix (trailing slash)
    # covers every module, including new ones.
    "packages/gptme-review/src/gptme_review/",
    "scripts/github/merge-policy",
    "scripts/github/pr-greptile-trigger",
    "scripts/github/greptile-helper",
    # Downstream agent workspaces commonly use these loop-control entrypoints.
    # Guard both hyphenated and underscored spellings so naming drift still
    # forces human review.
    "scripts/session-bandit",
    "scripts/session_bandit",
    "scripts/state-delta",
    "scripts/state_delta",
    # Loop-orchestration entrypoints: the control path that selects work and
    # drives autonomous/monitoring runs (and can itself trigger self-merges).
    # A change here can alter how the loop gates its own merges, so it must go
    # through human review. Prefixes (no extension) catch hyphen/underscore and
    # nested layouts: scripts/autonomous-run.sh, scripts/autonomous-run-cc.sh,
    # scripts/runs/autonomous/autonomous-loop.sh, scripts/runs/github/project-monitoring.sh.
    "scripts/autonomous-run",
    "scripts/autonomous_run",
    "scripts/autonomous-loop",
    "scripts/autonomous_loop",
    "scripts/runs/autonomous/",
    "scripts/runs/github/project-monitoring",
    "scripts/runs/github/project_monitoring",
    "infra/",
    "k8s/",
    "secrets/",
)
SENSITIVE_PATH_PARTS = (
    "secret",
    "credential",
    "token",
    "auth",
    "authentication",
    "authorization",
    "oauth",
    "oauth2",
    "ssh",
    "deploy",
    "deployment",
    "deployer",
    "systemd",
    "kube",
    "k8s",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "accesstoken",
    "access_token",
)
# Secret-bearing file formats do not necessarily have a sensitive keyword in
# their name (for example ``skills/foo/.env`` or ``certificate.pem``). Keep
# these extensions out of every wholesale self-merge category.
SENSITIVE_FILE_SUFFIXES = (".key", ".p12", ".pem", ".pfx")
SENSITIVE_PRIVATE_KEY_FILENAMES = (
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
)
INTERNAL_TOOLING_PREFIXES = (
    "scripts/",
    "packages/",
)
TASK_METADATA_PREFIXES = (
    "tasks/",
    "journal/",
)
LESSON_PREFIXES = ("lessons/",)
# Skills are, by this repo's own definition, "enhanced lessons that bundle
# workflows, scripts, and utilities" (skills/README.md). The prose half
# (SKILL.md) was already self-mergeable via is_doc_file, so restricting this
# category to markdown would change no verdict at all — the only files it can
# newly admit are a skill's bundled helpers. Those carry the same risk profile
# as packages/** (already allowed wholesale by is_internal_tooling) and are
# screened by exactly the same is_sensitive_path scan, which runs first.
SKILL_PREFIXES = ("skills/",)
# Dependency lockfiles: always auto-generated; low risk, mandatory companion to new packages.
LOCKFILES = {
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "go.sum",
    "composer.lock",
    "Gemfile.lock",
    "mix.lock",
}
# Exact full-path match — intentionally only root-level files.
# Nested Makefiles (e.g. scripts/Makefile, packages/Makefile) fall through to
# is_internal_tooling() instead. If that scope should change, extend this set.
BOT_CONFIG_FILES = {
    ".pre-commit-config.yaml",
    "Makefile",
}
# Any ``.github`` directory COMPONENT, at any depth — not just the repo root.
# Anchoring this to the root let CI/bot config shapes ride in unreviewed under
# any wholesale-allowed content directory (skills/, packages/, …) as
# ``skills/x/.github/workflows/ci.yml``. Bot config requires human review
# wherever it sits, so this fails closed.
BOT_CONFIG_DIR_SEGMENTS = frozenset({".github"})
SELF_MERGE_ALLOWED_PATHS_ENV = "SELF_MERGE_ALLOWED_PATHS"
SELF_MERGE_ACCEPT_AI_REVIEW_ENV = "SELF_MERGE_ACCEPT_AI_REVIEW"
GATE_HELPER_ENV = "GH_RATE_LIMIT_HELPER"
GATE_HELPER_ENV_LEGACY = "BOB_GH_RATE_LIMIT_HELPER"
FORCE_SELF_MERGE_CHECK_ENV = "FORCE_SELF_MERGE_CHECK"
FORCE_SELF_MERGE_CHECK_ENV_LEGACY = "BOB_FORCE_SELF_MERGE_CHECK"
GATE_DEFER_EXIT = 76


@dataclass
class CheckResult:
    eligible: bool
    repo: str
    number: int
    url: str
    title: str
    author: str
    category: str | None = None
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    # Source paths of renamed files. Path gates judge these as well as ``files``.
    previous_files: list[str] = field(default_factory=list)
    # HEAD commit OID at time of check — callers should re-verify before merging
    head_sha: str = ""
    # gptme_review/merge_policy.toml verdict; only computed for rollout repos.
    merge_tier: dict[str, Any] | None = None
    # Observation at evaluation time, not attribution of an eventual merge.
    greptile_evidence: dict[str, Any] | None = None


def run_gh(args: list[str], timeout: int = 30) -> str:
    """Run gh and return stdout, or empty string on failure."""
    try:
        result = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            if result.stderr:
                print(f"[gh error] {result.stderr.strip()}", file=sys.stderr)
            return ""
        return result.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        return ""


def run_gh_checked(args: list[str], timeout: int = 30) -> str | None:
    """`run_gh`, but `None` means *the call failed* rather than *the result was empty*.

    `run_gh` collapses both into `""`, which is fine wherever an empty result and
    a failed lookup lead to the same decision. It is not fine where absence is
    treated as evidence: reading "no Greptile summary comment" out of a timed-out
    request turns an unknown into a clean bill of health, and here that unknown
    is what opens the AI-review fallback path.
    """
    try:
        result = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            if result.stderr:
                print(f"[gh error] {result.stderr.strip()}", file=sys.stderr)
            return None
        return result.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        return None


def run_gh_bytes(args: list[str], timeout: int = 30) -> bytes | None:
    """`run_gh_checked` returning stdout untouched, for byte-exact comparisons.

    Text mode rewrites CR and CRLF to LF and raises on non-UTF-8 output, and
    stripping drops trailing whitespace on the last line. A diff that is hashed
    to decide whether two commits carry the same change must see none of that.
    """
    try:
        result = subprocess.run(["gh", *args], capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        if result.stderr:
            err = result.stderr.decode(errors="replace").strip()
            print(f"[gh error] {err}", file=sys.stderr)
        return None
    return result.stdout


def get_gh_user() -> str:
    return run_gh(["api", "user", "-q", ".login"]) or ""


@cache
def merge_permission(repo: str) -> bool | None:
    """Whether the authenticated user can merge PRs in ``repo``.

    Returns True if the user has push/maintain/admin on the repo, False if they
    explicitly lack it, or None if the permission could not be determined (gh
    error / unexpected payload). None is treated as "unknown" by the caller —
    a warning, not a disqualifier — so a transient API hiccup doesn't block a
    legitimate self-merge. A definitive False does disqualify: it means the
    merge attempt would fail with a permissions error (e.g. an agent that
    contributes to an upstream repo via a fork has pull-only access).
    """
    raw = run_gh(["api", f"repos/{repo}", "-q", ".permissions"])
    if not raw:
        return None
    try:
        perms = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(perms, dict):
        return None
    # If none of the expected keys are present the payload shape is unexpected —
    # treat as unknown so a future API schema change doesn't false-disqualify.
    if not any(k in perms for k in ("push", "maintain", "admin")):
        return None
    return bool(perms.get("push") or perms.get("maintain") or perms.get("admin"))


def _resolve_gate_helper(script_path: Path | None = None) -> str | None:
    """Resolve the optional GitHub API rate-limit gate helper."""

    explicit_helper = os.environ.get(GATE_HELPER_ENV) or os.environ.get(
        GATE_HELPER_ENV_LEGACY
    )
    if explicit_helper:
        helper = Path(explicit_helper).expanduser()
        # Determine which env var actually supplied the value for error messages
        source_env = (
            GATE_HELPER_ENV
            if GATE_HELPER_ENV in os.environ
            and os.environ[GATE_HELPER_ENV] == explicit_helper
            else GATE_HELPER_ENV_LEGACY
        )
        if not helper.is_file():
            raise RuntimeError(f"{source_env} points to a missing helper: {helper}")
        if not os.access(helper, os.X_OK):
            raise RuntimeError(f"{source_env} is not executable: {helper}")
        return str(helper)

    script = (script_path or Path(__file__)).resolve()
    if len(script.parents) < 3:
        return None

    # Auto-probe one explicit workspace-sibling location instead of walking
    # arbitrary ancestors and executing the first matching filename we find.
    repo_root = script.parents[2]
    candidate = repo_root.parent / "scripts" / "github-rate-limit-health.sh"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _maybe_defer_for_rate_limit(
    *, json_output: bool, script_path: Path | None = None
) -> int | None:
    if os.environ.get(FORCE_SELF_MERGE_CHECK_ENV) or os.environ.get(
        FORCE_SELF_MERGE_CHECK_ENV_LEGACY
    ):
        return None

    gate_helper = _resolve_gate_helper(script_path)
    if not gate_helper:
        return None

    try:
        gate = subprocess.run(
            [gate_helper, "--gate"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError):
        # Gate itself failed — don't block the real check on a broken helper.
        return None

    if gate.returncode != GATE_DEFER_EXIT:
        return None

    msg = (
        "self-merge-check deferred: GitHub API rate limit over threshold "
        f"(gate exit {GATE_DEFER_EXIT}). Set {FORCE_SELF_MERGE_CHECK_ENV}=1 "
        f"(or {FORCE_SELF_MERGE_CHECK_ENV_LEGACY}=1) to override."
    )
    if json_output:
        print(json.dumps({"deferred": True, "reason": msg}))
    else:
        print(msg, file=sys.stderr)
    return GATE_DEFER_EXIT


def detect_workspace_repo() -> str:
    """Infer workspace repo from the git remote of the current working directory.

    Tries CWD first, then the script's directory, walking up to find a .git
    directory and reads the origin remote URL to convert it to owner/repo format.

    Returns empty string if detection fails.
    """

    # Try to find git root from current working directory first, then script dir
    seen_roots: set[Path] = set()
    for start_dir in (Path.cwd(), Path(__file__).resolve().parent):
        candidate = start_dir
        for _ in range(10):  # max 10 levels up
            if (candidate / ".git").exists():
                if candidate in seen_roots:
                    break
                seen_roots.add(candidate)
                try:
                    result = subprocess.run(
                        ["git", "-C", str(candidate), "remote", "get-url", "origin"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    if result.returncode == 0:
                        url = result.stdout.strip()
                        parsed = _parse_remote_url(url)
                        if parsed:
                            return parsed
                except (subprocess.TimeoutExpired, OSError):
                    pass
                break
            parent = candidate.parent
            if parent == candidate:
                break
            candidate = parent
    return ""


def _parse_workspace_repos(value: str | None) -> list[str] | None:
    """Parse a WORKSPACE_REPO value into an allowlist.

    Returns:
        None       — caller passed None (detection failed / unset)
        []         — explicit empty-string opt-out of the cross-repo restriction
        list[str]  — one or more owner/repo entries, comma- or whitespace-separated

    Whitespace around entries is trimmed. Empty entries between separators
    (e.g. ``"a/b,, c/d"``) are silently dropped.
    """
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return []
    # Support both comma- and whitespace-separated input. Replace commas with
    # spaces then split on whitespace to normalize across ``"a/b,c/d"``,
    # ``"a/b c/d"``, and ``"a/b, c/d"``.
    return [r for r in stripped.replace(",", " ").split() if r]


def _parse_remote_url(url: str) -> str:
    """Convert a git remote URL to owner/repo format.

    Handles:
    - https://github.com/owner/repo.git
    - git@github.com:owner/repo.git
    - https://github.com/owner/repo
    """
    url = url.strip()
    if url.startswith("git@github.com:"):
        path = url[len("git@github.com:") :]
    elif "github.com/" in url:
        path = url.split("github.com/", 1)[1]
    else:
        return ""
    # Strip .git suffix
    if path.endswith(".git"):
        path = path[:-4]
    # Normalize to owner/repo (at most 2 components)
    parts = path.strip("/").split("/")
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return ""


def parse_pr_target(
    pr: str | None, repo: str | None, number: int | None
) -> tuple[str, int]:
    """Normalize CLI input into (repo, pr_number)."""
    if pr:
        pr = pr.strip()
        if pr.isdigit():
            if not repo:
                raise ValueError("--repo is required when PR is given as a number")
            return repo, int(pr)
        if pr.startswith(("http://", "https://")):
            # Strip query string and fragment before parsing (e.g. ?tab=files, #discussion)
            clean_pr = pr.split("?")[0].split("#")[0].rstrip("/")
            parts = clean_pr.split("/")
            # Valid GitHub PR URL: https://github.com/owner/repo/pull/123 = 7 parts
            if len(parts) < 7 or parts[-2] != "pull":
                raise ValueError(f"Not a PR URL: {pr}")
            return "/".join(parts[-4:-2]), int(parts[-1])
        if "#" in pr:
            repo_part, number_part = pr.split("#", 1)
            return repo_part, int(number_part)
        # Two-positional `owner/repo <number>` form: pr is the repo, the PR
        # number was supplied as the separate positional argument.
        if pr.count("/") == 1 and number is not None:
            return pr, number
        raise ValueError(
            f"Unrecognized PR specifier: {pr!r}. "
            f"Use a PR URL, 'owner/repo#number', or 'owner/repo <number>'."
        )
    if repo and number is not None:
        return repo, number
    raise ValueError("Provide a PR URL/specifier or --repo with PR number")


def _fetch_pr_files(repo: str, number: int) -> list[dict[str, Any]]:
    # Use subprocess.run directly so we can check the exit code.  A PR with 0
    # changed files produces empty stdout (jq emits nothing for an empty array),
    # which is indistinguishable from a failure when we only look at the output
    # string.  Checking returncode lets us correctly return [] for the 0-file
    # case instead of incorrectly raising RuntimeError.
    try:
        result = subprocess.run(
            [
                "gh",
                "api",
                f"repos/{repo}/pulls/{number}/files",
                "--paginate",
                "--jq",
                ".[] | {path: .filename, previous_path: .previous_filename, status: .status}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Timed out fetching PR files for {repo}#{number} (>60 s)")
    except OSError as exc:
        raise RuntimeError(f"Failed to run 'gh' for {repo}#{number}: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"Failed to fetch PR files for {repo}#{number}")
    raw = result.stdout.strip()

    files: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        files.append(cast(dict[str, Any], json.loads(line)))
    return files


def fetch_pr(repo: str, number: int) -> dict[str, Any]:
    raw = run_gh(
        [
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "number,title,body,url,author,statusCheckRollup,isDraft,state,reviewDecision,headRefOid,mergeStateStatus,isCrossRepository,baseRefName,labels",
        ]
    )
    if not raw:
        raise RuntimeError(f"Failed to fetch PR metadata for {repo}#{number}")

    pr = cast(dict[str, Any], json.loads(raw))

    # Defensive check: the returned PR number must match what was requested.
    # A cache key collision in the gh shim (e.g. graphql-attribution.sh with a
    # stride-2 hash) can return stale data for a different PR number, producing
    # wrong url/head_sha while the correct number comes from the function argument.
    # Incident: gptme-contrib#1257 returned #1256's url+SHA after stride-2 collision.
    returned_number = pr.get("number")
    if returned_number != number:
        raise RuntimeError(
            f"PR data mismatch for {repo}#{number}: gh returned data for #{returned_number!r}. "
            f"Possible cache key collision in gh wrapper or malformed payload. "
            f"Try GH_API_CACHE_TTL=0 to bypass the cache."
        )

    # Validate that the 'labels' field was returned by gh. We explicitly request
    # it in the --json fields list, so a missing field indicates a gh CLI version
    # that predates labels-in-JSON support, or a cache shim stripping the field.
    # Raise early here (consistent with the number-mismatch check above) so
    # callers see an explicit diagnostic rather than a silent eligibility block
    # deep in evaluate_pr.
    if "labels" not in pr:
        raise RuntimeError(
            f"fetch_pr for {repo}#{number}: 'labels' field absent from gh response. "
            "The field was explicitly requested via --json; this usually means an old "
            "gh CLI version (<2.27) or a cache shim is stripping the field. "
            "Upgrade gh or set GH_API_CACHE_TTL=0 to bypass the cache."
        )

    pr["files"] = _fetch_pr_files(repo, number)
    return pr


def _fetch_greptile_review_data(
    repo: str, pr_number: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Fetch Greptile reviews and all review threads for a PR.

    Review threads are paginated to avoid silently undercounting unresolved
    Greptile comments on large PRs.
    """
    owner, name = repo.split("/", 1)
    all_threads: list[dict[str, Any]] = []
    # None = not yet fetched; [] = fetched but no reviews found.
    # This distinction prevents re-including the reviews block on every pagination
    # page when the PR has no Greptile reviews (empty list is falsy, so `if not
    # reviews` would incorrectly re-request reviews on every subsequent page).
    reviews: list[dict[str, Any]] | None = None
    cursor: str | None = None

    while True:
        # Only fetch reviews on the first page; subsequent pages only need threads.
        reviews_block = (
            """reviews(last:50) {
                nodes {
                  author { login }
                  submittedAt
                  state
                }
              }"""
            if reviews is None
            else ""
        )
        # Use $after variable to avoid cursor string interpolation.
        after_arg = ", after: $after" if cursor else ""
        after_var_decl = ", $after: String" if cursor else ""
        query = f"""
        query($owner: String!, $name: String!, $pr: Int!{after_var_decl}) {{
          repository(owner: $owner, name: $name) {{
            pullRequest(number: $pr) {{
              {reviews_block}
              reviewThreads(first:{MAX_GRAPHQL_PAGE_SIZE}{after_arg}) {{
                pageInfo {{
                  hasNextPage
                  endCursor
                }}
                nodes {{
                  id
                  isResolved
                  isOutdated
                  comments(first:100) {{
                    totalCount
                    pageInfo {{ hasNextPage endCursor }}
                    nodes {{
                      author {{ login }}
                      createdAt
                      body
                    }}
                  }}
                }}
              }}
            }}
          }}
        }}
        """

        gh_args = [
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"pr={pr_number}",
        ]
        if cursor:
            gh_args += ["-f", f"after={cursor}"]
        raw = run_gh(gh_args, timeout=15)
        if not raw:
            # Partial threads cannot prove the absence of unresolved findings.
            # A later page can contain a human thread or an own-review P0/P1.
            return None

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None

        pr_data = data.get("data", {}).get("repository", {}).get("pullRequest", {})
        if not pr_data:
            return None

        if reviews is None:
            reviews = (pr_data.get("reviews") or {}).get("nodes", [])

        threads_data = pr_data.get("reviewThreads")
        if not isinstance(threads_data, dict):
            return None
        nodes = threads_data.get("nodes")
        page_info = threads_data.get("pageInfo")
        if (
            not isinstance(nodes, list)
            or not isinstance(page_info, dict)
            or type(page_info.get("hasNextPage")) is not bool
        ):
            return None
        for thread in nodes:
            if not _load_review_module(
                "thread_comments"
            ).fetch_remaining_thread_comments(thread, run_gh):
                return None
        all_threads.extend(nodes)
        if not page_info["hasNextPage"]:
            break
        cursor = page_info.get("endCursor")
        if not cursor:
            return None

    # reviews is always a list here: all break paths require at least one successful
    # page, and reviews is set from the first page's response (line 385).  The
    # `or []` guard would only fire if reviews were None, which is unreachable at
    # this point — use an explicit None-check to make the invariant clear.
    return (reviews if reviews is not None else []), all_threads


# Sentinel for "review_data was not provided by the caller".
# Distinguishes between:
#   - review_data=_UNSET  → helper should fetch on demand (standalone call)
#   - review_data=None    → caller already tried and the API failed; skip retry
# This prevents fetch_greptile_status and fetch_unresolved_human_threads from
# each making an independent GraphQL round-trip when evaluate_pr already tried
# and got None back (e.g. transient GitHub API failure).
_UNSET: object = object()


def fetch_greptile_status(
    repo: str,
    pr_number: int,
    review_data: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = _UNSET,  # type: ignore[assignment]
) -> dict[str, Any]:
    """Check if Greptile reviewed this PR and count unresolved threads.

    Only considers threads from the most recent Greptile review cycle so that
    re-reviews after fixes are not blocked by old unresolved thread noise.

    Pass *review_data* (the return value of ``_fetch_greptile_review_data``)
    to avoid a duplicate GitHub API round-trip when the caller has already
    fetched this data.  Pass ``None`` explicitly to indicate the upstream fetch
    already failed — the helper will skip its own retry in that case.
    """
    if review_data is _UNSET:
        review_data = _fetch_greptile_review_data(repo, pr_number)
    if review_data is None:
        return {"has_review": False, "unresolved": 0, "total": 0}

    reviews, threads = review_data

    greptile_reviews = [
        r
        for r in reviews
        if "greptile" in ((r.get("author") or {}).get("login", "") or "").lower()
    ]

    if not greptile_reviews:
        # Fall back to issue comments for summary-only reviews.
        # Use --paginate so Greptile's comment is found even on PRs with >30 comments.
        comments_raw = run_gh_checked(
            [
                "api",
                f"repos/{repo}/issues/{pr_number}/comments",
                "--paginate",
                "--jq",
                '.[] | select(.user.login // "" | test("greptile";"i")) | .id',
            ],
            timeout=30,
        )
        if comments_raw is None:
            # Could not check — unknown, never absence. Reporting "no Greptile
            # review" here would open the AI-review fallback on a transient
            # timeout and could merge a PR that Greptile had unresolved feedback
            # on, silently bypassing the review this gate exists to require.
            return {
                "has_review": False,
                "unresolved": 0,
                "total": 0,
                "unknown": True,
            }
        has_summary = bool(comments_raw.strip())
        return {"has_review": has_summary, "unresolved": 0, "total": 0}

    def _parse_ts(ts: str) -> datetime:
        """Parse ISO 8601 timestamp to timezone-aware datetime (handles Z and +00:00)."""
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))

    latest_review_time = max(
        (_parse_ts(r["submittedAt"]) for r in greptile_reviews if r.get("submittedAt")),
        default=datetime.min.replace(tzinfo=timezone.utc),
    )

    total = 0
    unresolved = 0
    for thread in threads:
        comments = thread.get("comments", {}).get("nodes", [])
        if not comments:
            continue
        author = (comments[0].get("author") or {}).get("login", "")
        if "greptile" not in author.lower():
            continue
        created_at = comments[0].get("createdAt", "")
        if created_at and _parse_ts(created_at) < latest_review_time:
            continue
        total += 1
        if not thread.get("isResolved", False):
            unresolved += 1

    return {"has_review": True, "unresolved": unresolved, "total": total}


# --- Our own AI reviewer's explicit abstention -------------------------------
#
# The self-hosted reviewer (ErikBjare/bob#1122) can decline to review at all.
# Today that happens on submodule-pointer bumps, where the diff is a SHA and no
# source, so there is nothing in it to assess. It says so verbatim:
#
#     ℹ️ **Submodule pointer change only — not reviewed.**
#     ...Treat this as *not reviewed*, not as approved.
#
# The gate could not see that. gptme/gptme-cloud#850 self-merged carrying exactly
# that comment, pinning prod's submodule to a commit 5 ahead of gptme master —
# a merge of two still-open PRs' heads, reviewed by nobody.
#
# This is deliberately a NEGATIVE signal only. An abstention blocks. The inverse
# ("our AI review found nothing, therefore mergeable") is a separate, explicitly
# gated mechanism -- see `fetch_ai_review_status`, added later -- with its own
# staleness, consensus and identity requirements. Reaching this function's
# `False` return means only "the reviewer did not decline"; it grants nothing.
#
# The reviewer encodes abstention as `score: null` in its structured marker.
# Reading that field avoids coupling this safety gate to human-facing prose.
AI_REVIEW_COMMENT_MARKER = "<!-- bob-ai-review {"
AI_REVIEW_MARKER_RE = re.compile(r"<!-- bob-ai-review (\{.*?\}) -->", re.DOTALL)


class _MarkerUnset:
    """Sentinel for "no shared marker supplied, fetch it yourself".

    Distinct from every meaningful marker value, including ``None`` ("fetched,
    found nothing") and ``MARKER_LOOKUP_FAILED``, so a caller can pass a shared
    result of any kind without it being mistaken for "not supplied".

    Deliberately not reusing the module's older ``_UNSET``: that one is typed as
    a bare ``object`` for the Greptile review-data parameter, and sharing it here
    would make the two unrelated "not supplied" states indistinguishable to a
    reader and to mypy.
    """

    __slots__ = ()


_MARKER_UNSET = _MarkerUnset()


def ai_review_abstained(
    repo: str,
    pr_number: int,
    *,
    expected_author: str,
    head_sha: str = "",
    marker_result: dict[str, Any]
    | None
    | _MarkerLookupFailed
    | _MarkerUnset = _MARKER_UNSET,
) -> bool | None:
    """Whether our AI reviewer's latest review explicitly declined to review.

    ``None`` means the review state could not be determined and callers must
    fail closed. Only the latest marker comment counts: a later real review
    supersedes an earlier abstention.

    The marker is read through `_fetch_ai_review_marker`, which accepts markers
    only from *expected_author*. That matters more here than it looks: the
    marker is plain text in a comment body and is invisible in GitHub's rendered
    view, so without an author check any account able to comment could paste a
    `score: null` marker and permanently block the PR from merging. Sharing the
    fetch with the positive path also means this gate is exercised by that
    path's tests rather than through a bespoke jq pipeline of its own.
    """
    result = (
        _fetch_ai_review_marker_checked(
            repo, pr_number, expected_author=expected_author
        )
        if isinstance(marker_result, _MarkerUnset)
        else marker_result
    )
    if isinstance(result, _MarkerLookupFailed):
        # The lookup failed, so we cannot tell whether the reviewer abstained.
        # Fail closed: inferring "not an abstention" from a failed call would
        # reopen the gptme-cloud#850 hole on any flaky API response.
        return None
    if result is None:
        # Looked, and there is no marker from our reviewer at all. That is not
        # an abstention -- it is a PR our reviewer never posted on, which is the
        # ordinary case in repos the reviewer does not run against. Blocking
        # here would turn this narrow safety check into a universal blocker.
        return False

    marker = result

    # An abstention only speaks for the commit it was written against. Without
    # this, a `score: null` posted for an older head blocks the PR forever: the
    # head moves, the new head gets reviewed cleanly, and the stale abstention
    # still fires because this block runs unconditionally. The positive path
    # already rejects stale markers via `_sha_matches_head`; matching that here
    # keeps the two directions consistent.
    #
    # Only applied when a head is supplied and the marker carries a sha, so a
    # marker without provenance keeps its previous fail-closed behaviour.
    if head_sha:
        marker_sha = str(marker.get("sha") or "")
        if marker_sha and not _sha_matches_head(marker_sha, head_sha):
            return False

    if "score" in marker:
        score = marker["score"]
        if score is None:
            # ``submodule_only: true`` (or omitted — fail-closed for
            # gptme-cloud#850) means the reviewer had no source to assess
            # and the PR is "not reviewed". Block.
            #
            # ``submodule_only: false`` means the reviewer assessed real
            # source but all findings were out-of-scope (policy-drop).
            # That is a review, not an abstention. Do not block — Greptile
            # and CI are the independent quality gates for this case.
            #
            # Strict identity: only an explicit boolean False bypasses.
            # A present-but-null value (or any non-boolean) must not fail
            # open — ``dict.get``'s default applies only to a missing key.
            if marker.get("submodule_only") is False:
                return False
            return True
        if isinstance(score, int) and not isinstance(score, bool) and 1 <= score <= 5:
            return False
        return None

    # Markers written before score provenance was added are not abstentions:
    # the old reviewer had no explicit structured abstention state.
    return False


# Known bot logins (exact match, case-insensitive) to exclude when counting
# human review threads.  GitHub Apps append "[bot]" to their login, so any
# login ending with that suffix is also excluded.
_BOT_EXACT_NAMES = frozenset(("greptile", "codecov", "greptile-apps", "greptileai"))


def _is_bot_author(author: str) -> bool:
    """Return True if the GitHub login belongs to a bot / GitHub App."""
    lower = author.lower()
    return lower.endswith("[bot]") or lower in _BOT_EXACT_NAMES


# Inline findings posted by Bob's self-hosted AI reviewer carry this marker.
# They are machine-authored but posted through Bob's *user* account rather than
# a GitHub App, so `_is_bot_author` cannot see them — the login is a perfectly
# ordinary human-looking one.
_AI_REVIEW_FINDING_MARKER = "<!-- bob-ai-review-finding -->"


def _is_ai_review_thread(
    comments: list[dict[str, Any]], expected_author: str | None
) -> bool:
    """Require both reviewer identity and the finding label on the root.

    The reviewer's user account also posts genuine human-directed feedback,
    so the account alone is insufficient. Comment text is not identity: if
    the authenticated reviewer is unknown, no thread is exempted here.
    """
    if not comments or not expected_author:
        return False
    root = comments[0]
    if (root.get("author") or {}).get("login") != expected_author:
        return False
    return _AI_REVIEW_FINDING_MARKER in (root.get("body") or "")


#: Severity rendered into an AI finding thread's root body as ``**P0**`` /
#: ``**P1**`` / ``**P2**`` by the reviewer's ``render``. The disposition gate
#: needs it to separate *blocking* findings (P0/P1) from *surviving P2s* that
#: demonstrably regenerate on unchanged code and must not block.
_AI_REVIEW_SEVERITY_RE = re.compile(r"\*\*(P[0-9])\*\*")

#: Fingerprint embedded in an AI finding thread's root body by the reviewer as
#: ``<!-- bob-ai-review-fp {...} -->``. The disposition gate uses it to tell
#: the reviewer's own auto-resolution (a finding a later pass omitted, retired
#: without a reply) apart from a *casual* resolution. Retirement counts as a
#: disposition only when the thread is also outdated (ErikBjare/bob#1810).
_AI_REVIEW_FP_RE = re.compile(
    r"<!-- bob-ai-review-fp \{.*?\"fp\":\s*\"([0-9a-f]+)\"", re.DOTALL
)


_AI_REVIEW_DISPOSITION_FP_RE = re.compile(
    r"<!-- bob-ai-review-disposition (.*?) -->", re.DOTALL
)


def _ai_review_thread_disposed_fp(thread: dict[str, Any], fp: str) -> bool:
    """Whether any reply on a thread carries a disposition stamp for ``fp``.

    ``ai-review-dispose.py`` stamps ``<!-- bob-ai-review-disposition {...} -->``
    into the reply that deliberately settles a finding. A bare second comment
    ("ack, looking") carries none, so it cannot stand in for a disposition on a
    P1 the reviewer retired by omission (ErikBjare/bob#1810).
    """
    nodes = (thread.get("comments") or {}).get("nodes") or []
    # The caller authenticates the root as our reviewer; only that identity
    # may dispose it. An unrelated account can paste the same hidden marker.
    reviewer = (nodes[0].get("author") or {}).get("login") if nodes else None
    if not reviewer:
        return False
    for node in nodes[1:]:
        if (node.get("author") or {}).get("login") != reviewer:
            continue
        for raw in _AI_REVIEW_DISPOSITION_FP_RE.findall(str(node.get("body") or "")):
            try:
                stamp = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(stamp, dict) and stamp.get("fp") == fp:
                return True
    return False


def _ai_review_fp_from_body(body: str) -> str | None:
    """The finding fingerprint named in a thread body, if readable.

    ``None`` means we cannot prove which finding the thread belongs to — so a
    resolved thread must not be auto-exempted on its word alone.
    """
    m = _AI_REVIEW_FP_RE.search(body or "")
    return m.group(1) if m else None


#: Pass depth is a confidence signal nothing in the gate used to read. Measured
#: on gptme/gptme findings posted since 2026-10-19 (n=650 distinct): the
#: retraction/rejection rate is **6.4%** for pass-1 findings (40/622), **16.7%**
#: for pass 2 (7/42) and **20.5%** for pass 3 (8/39). A finding that only a late
#: pass raised, with no second pass or model corroborating it, is therefore more
#: likely to be withdrawn than acted on — and blocking a merge on it alone spends
#: a whole review round on a false positive.
_AI_REVIEW_FIRST_PASS = 1


def _ai_review_pass_of(entry: Any) -> int | None:
    """The pass number in one ``finding_provenance`` entry, or None if unreadable."""
    if not isinstance(entry, dict):
        return None
    value = entry.get("pass")
    # `type(...) is int` not `isinstance`: bool is an int subclass, and `True`
    # is not a pass number. Passes are numbered from 1, never zero or negative.
    return value if type(value) is int and value >= _AI_REVIEW_FIRST_PASS else None


def _ai_review_advisory_fps(marker: dict[str, Any] | None) -> set[str]:
    """Fingerprints that must not block a merge on their own.

    The rule: hold on any pass-1 finding, and on a late-pass finding that a
    second pass or a second model independently raised. What is left — a finding
    only one late pass ever reported — is advisory.

    Fails closed at every unreadable input. An absent or malformed
    ``finding_provenance`` block keeps the previous behaviour (every P0/P1
    blocks), because the alternative is to silently stop requiring dispositions
    for a finding whose provenance we simply could not parse. That block is
    written by the reviewer from the ``bob-ai-review-fp`` provenance it already
    computes, so this reads existing detection rather than adding any.
    """
    provenance = (marker or {}).get("finding_provenance")
    if not isinstance(provenance, dict):
        return set()
    advisory: set[str] = set()
    for fp, entries in provenance.items():
        if not isinstance(fp, str) or not fp:
            continue
        if not isinstance(entries, list) or not entries:
            continue
        # Read every entry before deciding. Dropping an unreadable one instead
        # of failing closed turns `[{pass: "1"}, {pass: 2}]` into "pass 2 only"
        # and demotes a finding a pass-1 entry may well have anchored — a
        # fail-open in the exact direction this rule must not move.
        passes: list[int] = []
        unreadable = False
        for entry in entries:
            pass_number = _ai_review_pass_of(entry)
            if pass_number is None:
                unreadable = True
                break
            passes.append(pass_number)
        if unreadable or not passes:
            continue  # unreadable provenance => keep blocking
        if _AI_REVIEW_FIRST_PASS in passes:
            continue  # pass 1 found it: hold
        models = {
            str(e.get("model"))
            for e in entries
            if isinstance(e, dict) and e.get("model")
        }
        # Corroboration is another pass or another reviewer. One late pass alone
        # is the sampling event, not evidence.
        if len(set(passes)) >= 2 or len(models) >= 2:
            continue
        advisory.add(fp)
    return advisory


def _ai_review_disposition_shortfall(
    review_data: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None,
    *,
    marker: dict[str, Any] | None = None,
    score: int | None = None,
    expected_author: str | None = None,
    head_sha: str = "",
    marker_current: bool = False,
) -> str | None:
    """Why the AI-review path should not satisfy the gate, or None if it may.

    **Replaces the 5/5 score floor.** The score is a per-round *sample*, not a
    converged state: measured on gptme-contrib#1393 with the head frozen, six
    re-review passes with zero code changes scored 4,5,4,5,4 — a literal
    ``score == 5`` gate passes or fails the same commit depending on which
    sample it reads. What the gate *can* decide from real thread state is:

    - **no open P0 or P1** — an unresolved P0/P1 finding thread blocks;
    - **every finding addressed and disposed** — a resolved P0/P1 thread with
      no reply is not a disposition (observed on gptme-contrib#1389: threads
      resolved with no reply at all), UNLESS the reviewer itself retired it
      (fingerprint in the marker's ``auto_resolved`` ledger) AND GitHub reports
      the thread outdated, i.e. the flagged lines changed after it was posted.
      Retirement alone only means a later pass omitted the finding, which is
      not evidence of a fix (ErikBjare/bob#1810, gptme/gptme-cloud#1430);
    - **open P2s block too** — the self-merge gate requires a disposition,
      except for current-head reviewer demotions (round cap or test-file
      advisory); a demotion never exempts a P0/P1 thread;
    - **an unreadable severity is not a P2** — a thread carrying our finding
      marker whose ``**P0**``/``**P1**``/``**P2**`` text does not parse blocks
      and must be disposed like a P0/P1. Defaulting it to P2 would be a
      fail-open on the severity parse, in a wire protocol whose renderer lives
      in another repo.

    Each finding thread carries its severity in the root body (``**P0**`` etc.)
    and its resolution state on the thread itself; ``totalCount`` on the
    thread's comments tells us whether anybody replied. ``None`` (no review
    data) is treated as *unknown* and refuses, preserving the fail-closed
    property the Greptile fallback already has.

    A final recall guard closes the one gap thread state cannot see: findings
    the reviewer could not anchor to a diff line ("Comments outside the diff"
    in the summary body), and a reviewer that silently stopped posting. Both
    leave a score that reports a P0/P1 with no thread to verify it was
    addressed, and failing open there merges a genuine P0/P1 unreviewed.

    The guard is bound to what the score *claims*, not to "some P0/P1 thread
    exists". ``confidence_score`` is arithmetic over finding severities, so the
    score names its findings exactly — 1 = at least one P0, 2 = two or more P1,
    3 = exactly one P1 — and the guard demands a matching disposed thread per
    claimed finding. Threads the reviewer itself retired (``auto_resolved``) do
    not count toward it: they are its own bookkeeping for findings that stopped
    reproducing, so by construction they are not the P0/P1 the score reports.
    Only threads authored by *expected_author* are read as ours at all. The
    finding marker is a label anyone with write access can paste, so without
    that check a forged thread — marker, ``**P0**``, resolved, one reply — is a
    disposition the gate accepts for a P0 it never saw addressed.

    Neither does a thread whose severity did not parse — crediting it against a
    claimed P0 would be guessing in the merge direction.

    When the marker publishes ``findings`` for the current head, the recall
    guard upgrades from severity-count matching to per-fingerprint matching:
    every current P0/P1 fingerprint must have a disposed thread whose root body
    names that exact ``fp``. Only a *missing* ``findings`` key falls back to the
    older severity-count guard, so legacy markers keep working; a key that is
    present is authoritative even when empty or unreadable, because reading
    those as "absent" would downgrade to the weaker guard exactly when the
    marker is least trustworthy, and the marker must also publish enough
    findings to account for its own score.
    """
    if review_data is None:
        return "could not read review thread state"
    auto_resolved = {
        str(fp)
        for fp in ((marker or {}).get("auto_resolved") or [])
        if isinstance(fp, str) and fp
    }
    # Only current-head provenance can exempt a finding. A stale marker may
    # share a fingerprint with a new blocking thread; using its old pass depth
    # would turn a hard disposition refusal into a substitutable stale review.
    advisory_fps = (
        _ai_review_advisory_fps(marker)
        if head_sha
        and _sha_matches_head(str((marker or {}).get("sha") or ""), head_sha)
        else set()
    )
    # NOT `... or []`: that reads a present-but-empty list as an absent key and
    # silently drops to the weaker score-only guard. Presence is the signal.
    current_findings = (marker or {}).get("findings")
    non_blocking_fps = non_blocking_finding_fps(
        marker or {}, review_current=marker_current
    )
    _, threads = review_data
    disposed: dict[str, int] = {sev: 0 for sev in AI_REVIEW_BLOCKING_SEVERITIES}
    disposed_fps: set[tuple[str, str]] = set()
    policy_rows: list[dict[str, object]] = []
    for thread in threads:
        comments = thread.get("comments") or {}
        nodes = comments.get("nodes") or []
        if not nodes:
            continue
        body = str(nodes[0].get("body") or "")
        if _AI_REVIEW_FINDING_MARKER not in body:
            continue  # not one of our findings
        # The marker is a *label*, not a signature: anyone who can open a review
        # thread can paste `<!-- bob-ai-review-finding -->` and `**P0**` into a
        # root comment, resolve it, reply once, and hand the recall guard a
        # forged disposition for a P0 that was never addressed. The summary
        # marker has always been author-checked (`_fetch_ai_review_marker`);
        # these threads were not, and the author is already in the payload the
        # query fetches, so the check costs nothing. A thread that fails it is
        # not "ignored" — it stays whatever it is to the rest of the gate,
        # including an unresolved human thread, which blocks on its own.
        author = (nodes[0].get("author") or {}).get("login")
        if expected_author and author != expected_author:
            continue  # marker-shaped, but not written by our reviewer
        m = _AI_REVIEW_SEVERITY_RE.search(body)
        # A thread carrying our finding marker whose severity we cannot read is
        # NOT a P2. Defaulting it to P2 was a fail-OPEN on the severity parse:
        # the reviewer renders `{icon} **{sev}** —` from a normalised severity,
        # so a body without it means the wire protocol changed under us (the
        # renderer lives in a different repo — see the "Keep the exact string"
        # note on `INLINE_FINDING_MARKER`) or the body is malformed. Silently
        # downgrading a possible P0 to non-blocking is the exact recall failure
        # this path exists to prevent, so an unreadable severity blocks and is
        # cleared the same way a P0/P1 is: resolved, with a reply.
        severity = m.group(1) if m else None
        if severity is not None and severity not in AI_REVIEW_BLOCKING_SEVERITIES:
            continue  # below P2: never blocks
        fp = _ai_review_fp_from_body(body)
        if severity is not None and fp and fp in advisory_fps:
            # Advisory, not a merge blocker: only a late pass raised it and
            # nothing corroborated it. Skipping the row means neither this
            # thread nor its marker entry can demand a disposition, so the
            # finding is reported in the accept detail instead of blocking.
            continue
        total = comments.get("totalCount")
        replied = isinstance(total, int) and total >= 2
        # A later pass omitting a finding is not evidence it was fixed: five
        # passes on unchanged code scored 4,5,4,5,4. The reviewer's retirement
        # (`auto_resolved`) only supersedes a P0/P1 when GitHub also reports the
        # flagged lines changed after the finding was posted (`isOutdated`).
        # gptme/gptme-cloud#1430 merged over a real P1 that one pass simply
        # did not repeat, on a thread that was still not outdated
        # (ErikBjare/bob#1810). Anything else needs a reply that disposes it.
        # `is True`, not truthiness: an absent or malformed flag must not
        # retire a blocking finding.
        # The thread must also still be resolved: a human can reopen it after
        # the retirement, and the writer's own rule requires it too
        # (`writer.py`: `current_fps` omission AND `isResolved` AND outdated).
        superseded = bool(
            fp
            and fp in auto_resolved
            and thread.get("isOutdated") is True
            and thread.get("isResolved")
        )
        if replied and fp and fp in auto_resolved and not superseded:
            # Retired on unchanged lines: any second comment used to count as
            # the disposition, so a bare "ack" cleared a P1 nobody answered.
            # Only the stamped reply from `ai-review-dispose.py` does.
            replied = _ai_review_thread_disposed_fp(thread, fp)
        policy_rows.append(
            {
                "fp": fp or "",
                "severity": severity,
                "non_blocking": bool(
                    severity == "P2" and fp and fp in non_blocking_fps
                ),
                "isResolved": bool(thread.get("isResolved")),
                "replied": replied,
                "superseded": superseded,
                "retired_unchanged": bool(
                    fp and fp in auto_resolved and not superseded
                ),
                "disposition": None,
            }
        )
        if (
            fp
            and fp in auto_resolved
            and not (
                thread.get("isResolved") and _ai_review_thread_disposed_fp(thread, fp)
            )
        ):
            # Retirement alone is bookkeeping, not a disposition. A later
            # explicit stamped disposition can settle a republished hold.
            continue
        # Only explicit disposition can credit a retired thread (above).
        # An unreadable severity cannot satisfy a severity-specific recall.
        if severity in disposed:
            disposed[severity] += 1
            if fp:
                # Keyed by (fp, severity), not fp alone. A fingerprint outlives
                # a severity: the reviewer can re-raise the same finding at a
                # higher severity on a later head, and the old thread still
                # renders the OLD one. Matching on fp alone would let a
                # disposed P1 thread satisfy a `findings` entry that now calls
                # that same fingerprint a P0 — which is reachable exactly when
                # the re-raised P0 could not be anchored, i.e. when the recall
                # guard is the only thing left checking.
                disposed_fps.add((fp, severity))

    shortfalls = blocking_shortfall(policy_rows, block_p2=True)
    if shortfalls:
        return str(shortfalls[0]["reason"])

    def _blocking_findings(
        marker_findings: list[Any],
    ) -> tuple[list[tuple[str, str]], bool]:
        """``(blocking entries, any entry unreadable)``.

        Unreadable is reported rather than skipped. Dropping a malformed entry
        shrinks the set of dispositions we demand, which is the fail-open
        direction: an entry that should have required a disposed thread simply
        stops requiring one.
        """
        out: list[tuple[str, str]] = []
        malformed = False
        for item in marker_findings:
            if not isinstance(item, dict):
                malformed = True
                continue
            fp = item.get("fp")
            severity = item.get("severity")
            if not isinstance(fp, str) or not fp or not isinstance(severity, str):
                malformed = True
                continue
            if severity not in AI_REVIEW_BLOCKING_SEVERITIES:
                continue
            if severity == "P2" and item.get("non_blocking") and fp in non_blocking_fps:
                # Reviewer demotion: the finding may be unanchored, or its
                # earlier inline thread may survive. Neither needs disposal.
                continue
            out.append((fp, severity))
        return out, malformed

    # `findings` PRESENT is authoritative — including when it is empty. Reading
    # a present-but-empty (or malformed) list as "absent" and dropping to the
    # score-only guard below is a fail-open: that guard accepts any disposed
    # thread of the right severity, so a marker publishing `findings: []` with
    # `score: 1` would be cleared by a stale, already-disposed P0 thread while
    # this head's P0 went unaddressed. A marker that names its findings must be
    # taken at its word, and a marker that contradicts itself must not be
    # quietly downgraded to a weaker check.
    if isinstance(current_findings, list):
        blocking_findings, malformed = _blocking_findings(current_findings)
        if malformed:
            return "marker publishes a findings entry we cannot read"
        # The score-accounting check below still counts every published entry;
        # only the *demand for a disposition* skips advisory findings, so a
        # marker that scores 3/5 on a late-pass P1 is not read as
        # self-contradictory.
        missing = [
            (fp, severity)
            for fp, severity in blocking_findings
            if (fp, severity) not in disposed_fps and fp not in advisory_fps
        ]
        if missing:
            counts: dict[str, int] = {sev: 0 for sev in AI_REVIEW_BLOCKING_SEVERITIES}
            for _, severity in missing:
                counts[severity] += 1
            parts = [
                f"{counts[severity]} {severity}"
                for severity in ("P0", "P1", "P2")
                if counts[severity]
            ]
            return "current marker findings lack disposed threads for: " + ", ".join(
                parts
            )
        # The list must also account for the score. `confidence_score` is
        # arithmetic over the same findings, so a score claiming a P0 with no
        # P0 entry published is a self-contradictory marker, not a clean head.
        claimed = {1: ("P0", 1), 2: ("P1", 2), 3: ("P1", 1), 4: ("P2", 1)}.get(
            score or 0
        )
        if claimed:
            need_severity, need_count = claimed
            published = sum(1 for _, sev in blocking_findings if sev == need_severity)
            if need_severity == "P2":
                # Explicit reviewer demotions legitimately still score 4/5.
                published += len(non_blocking_fps)
            if published < need_count:
                return (
                    f"marker scores {score}/5 but publishes {published} "
                    f"{need_severity} finding(s), not {need_count}"
                )
        return None

    # Legacy fallback for markers that predate the `findings` key: bind the
    # recall guard to what the score claims by severity/count only.
    required = {1: ("P0", 1), 2: ("P1", 2), 3: ("P1", 1), 4: ("P2", 1)}.get(score or 0)
    if required:
        need_severity, need_count = required
        have = disposed[need_severity]
        if have < need_count:
            return (
                f"reports {need_count} {need_severity} finding(s) on this head "
                f"but only {have} disposed {need_severity} thread(s) verify it"
            )
    return None


# Summary marker upserted by the self-hosted reviewer onto one issue comment per
# PR: `<!-- bob-ai-review {json} -->`. The space before `{` is load-bearing — it
# is what stops this pattern from also matching `<!-- bob-ai-review-finding -->`
# and the per-finding `<!-- bob-ai-review-fp {...} -->`.
_AI_REVIEW_MARKER_PREFIX = "<!-- bob-ai-review "
_JSON_DECODER = json.JSONDecoder()


def _iter_ai_review_markers(body: str) -> Iterator[dict[str, Any]]:
    """Yield complete JSON objects from self-hosted-review summary markers.

    Regex cannot safely delimit JSON because real markers contain nested objects.
    ``raw_decode`` consumes exactly one complete JSON value, after which we verify
    the marker suffix so arbitrary prose containing the prefix is ignored.
    """
    offset = 0
    while (start := body.find(_AI_REVIEW_MARKER_PREFIX, offset)) != -1:
        json_start = start + len(_AI_REVIEW_MARKER_PREFIX)
        try:
            parsed, json_end = _JSON_DECODER.raw_decode(body, json_start)
        except json.JSONDecodeError:
            offset = json_start
            continue
        if body.startswith(" -->", json_end) and isinstance(parsed, dict):
            yield parsed
        offset = max(json_end, json_start + 1)


def _ai_review_enabled() -> bool:
    """Whether our own review may satisfy the machine-review requirement."""
    raw = os.environ.get(SELF_MERGE_ACCEPT_AI_REVIEW_ENV, "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _sha_matches_head(marker_sha: str, head_sha: str) -> bool:
    """Whether a marker's abbreviated SHA names the PR's current head."""
    marker_sha = (marker_sha or "").strip().lower()
    head_sha = (head_sha or "").strip().lower()
    if len(marker_sha) < MIN_SHA_PREFIX_LEN or len(head_sha) < MIN_SHA_PREFIX_LEN:
        return False
    # The marker may abbreviate the authoritative head, never the reverse.
    return head_sha.startswith(marker_sha)


_SHA_RE = re.compile(r"[0-9a-f]+")
_BASE_REF_RE = re.compile(r"[A-Za-z0-9._/-]+")


@cache
def _pr_diff_patch_id(repo: str, base_ref: str, sha: str) -> str | None:
    """``git patch-id --verbatim`` of ``merge-base(base_ref, sha)..sha``, or None.

    The diff comes from GitHub's three-dot compare, so no local clone is needed,
    and the base is the merge-base: a rebase onto a newer base leaves this diff
    unchanged when the PR's own changes are unchanged. ``--verbatim`` keeps
    whitespace significant (the default ignores it, which would equate an
    indentation change in Python). Line numbers are still ignored, which is what
    lets the same change survive a base that moved. The diff is hashed as bytes,
    so line-ending and trailing-whitespace changes stay visible. The mode of an
    added or deleted file (``new file mode``/``deleted file mode``) is part of
    what patch-id hashes, which the tests pin.

    None on any failure, an empty/binary diff, header-only file sections or
    mode/rename/copy changes. Those require a fresh review rather than relying
    on patch-id's handling of extended headers across Git versions.
    """
    raw = run_gh_bytes(
        [
            "api",
            "-H",
            "Accept: application/vnd.github.diff",
            f"repos/{repo}/compare/{base_ref}...{sha}",
        ],
        timeout=60,
    )
    if not raw or b"Binary files " in raw or b"GIT binary patch" in raw:
        return None
    sections = re.split(rb"(?m)^diff --git ", raw)
    if len(sections) < 2 or any(
        not re.search(rb"(?m)^@@ ", section)
        or re.search(
            rb"(?m)^(?:old mode |new mode |rename from |rename to |copy from |copy to )",
            section,
        )
        for section in sections[1:]
    ):
        return None
    try:
        proc = subprocess.run(
            ["git", "patch-id", "--verbatim"],
            input=raw,
            capture_output=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    fields = proc.stdout.split()
    if proc.returncode != 0 or len(fields) != 2:
        return None
    return fields[0].decode("ascii")


def _review_carries_to_head(
    repo: str, base_ref: str, marker_sha: str, head_sha: str
) -> bool:
    """Whether a review of *marker_sha* still covers *head_sha*.

    True on an exact (prefix) match, or when both commits carry the same diff
    against *base_ref*: a rebase or merge-from-base that left the PR's own
    changes untouched. Review evidence only; CI must still pass at the exact
    head. Fails closed (False) whenever the diff cannot be read for either
    commit.
    """
    if _sha_matches_head(marker_sha, head_sha):
        return True
    marker_sha = (marker_sha or "").strip().lower()
    head_sha = (head_sha or "").strip().lower()
    if (
        not repo
        or not _BASE_REF_RE.fullmatch(base_ref or "")
        or ".." in base_ref
        or len(marker_sha) < MIN_SHA_PREFIX_LEN
        or len(head_sha) < MIN_SHA_PREFIX_LEN
        or not _SHA_RE.fullmatch(marker_sha)
        or not _SHA_RE.fullmatch(head_sha)
    ):
        return False
    marker_id = _pr_diff_patch_id(repo, base_ref, marker_sha)
    if marker_id is None:
        return False
    return marker_id == _pr_diff_patch_id(repo, base_ref, head_sha)


def _consensus_shortfall(consensus: Any, sharded: Any = None) -> str | None:
    """Why a review's consensus is not trustworthy evidence, or None if it is.

    Rejects incomplete answered passes, a *clamped* agreement threshold and a
    run where nothing at all answered. A wholly lost pass is a refusal when the
    agreement threshold is >= 2 (the surviving passes become a stricter
    "2-of-N-1" filter than the one requested, so a finding seen by one surviving
    pass is dropped); at threshold 1 no finding is filtered by agreement, so the
    complete answered passes are evidence (Erik, 2026-11-24):

    - lost jobs: a pass counts as "answered" when any single one of its aspect
      jobs returns, so a wave can lose two thirds of its jobs and still report
      every pass answered. Shards must each establish complete answered passes;
      the merged min(pass counts)/sum(job counts) cannot establish that.
    - clamped agreement: the filter that ran is weaker than the filter asked for.
    - zero answered: every call failed, so there are no findings, so the score
      computes to a clean 5/5 off an empty result. That is the exact recall
      failure this whole function exists to catch.
    """
    if not isinstance(consensus, dict):
        # Absent or malformed. The reviewer's contract is explicit that a missing
        # record means "no consensus stage ran" (single-pass sweep review, or the
        # agent engine) and must be read as unknown -- never as full consensus.
        return "no consensus record (single-pass or agent review)"

    def _int(key: str) -> int | None:
        value = consensus.get(key)
        # bool is an int subclass in Python, but it is never a valid count.
        return value if type(value) is int else None

    requested, answered = _int("requested"), _int("answered")
    jobs_requested, jobs_answered = _int("jobs_requested"), _int("jobs_answered")
    if requested is None or answered is None:
        return "consensus record is missing pass counts"
    if jobs_requested is None or jobs_answered is None:
        return "consensus record is missing job counts"

    if (
        isinstance(sharded, dict)
        and type(sharded.get("shards")) is int
        and sharded["shards"] > 1
    ):
        shards = sharded.get("consensus")
        if isinstance(shards, list) and len(shards) == sharded["shards"]:
            for index, state in enumerate(shards, 1):
                if shortfall := _consensus_shortfall(state):
                    return f"shard {index}: {shortfall}"
            # The top-level counts are min(pass counts) / sum(job counts);
            # a record that disagrees with its own shards is incoherent.
            for key, agg in (
                ("answered", min),
                ("requested", min),
                ("jobs_answered", sum),
                ("jobs_requested", sum),
            ):
                values = [st.get(key) for st in shards]
                if any(type(v) is not int for v in values):
                    return f"shard consensus is missing {key}"
                if agg(values) != _int(key):
                    return f"consensus {key} disagrees with its shards"
            return None
        if answered < requested:
            return "lost pass in sharded review without per-shard consensus evidence"

    # A complete single pass (1/1 passes and jobs, agreement 1/1) is evidence:
    # Erik, 2026-11-24, a clean single Claude review counts wherever a DeepSeek
    # review does. A second pass run only to satisfy a count is not evidence.
    # What is still refused is a pass that did not fully answer, below.
    if answered < 1 or jobs_answered < 1:
        return "no consensus pass answered"
    if answered > requested:
        return f"consensus has invalid pass counts ({answered}/{requested} answered)"
    if answered < requested:
        # Narrow reading of the 2026-11-24 rule: a lost pass is accepted only
        # when agreement filters nothing (threshold 1); at >= 2 the survivors
        # filter 2-of-(N-1), which needs Erik's decision. Job counts aggregate
        # across passes: expect the answered passes' share, else refuse.
        thresholds = (_int("min_agreement"), _int("min_agreement_requested"))
        if None in thresholds or max(t for t in thresholds if t) > 1:
            return (
                f"consensus degraded ({answered}/{requested} passes answered, "
                f"agreement threshold above 1 filters findings)"
            )
        if jobs_requested % requested != 0:
            return (
                f"consensus degraded ({answered}/{requested} passes answered, "
                f"job share not derivable from {jobs_requested} jobs)"
            )
        jobs_needed = jobs_requested // requested * answered
    else:
        jobs_needed = jobs_requested
    if jobs_answered < jobs_needed:
        return f"consensus degraded ({jobs_answered}/{jobs_needed} jobs answered)"
    if jobs_answered > jobs_requested:
        return (
            f"consensus has invalid job counts "
            f"({jobs_answered}/{jobs_requested} answered)"
        )

    applied, asked = _int("min_agreement"), _int("min_agreement_requested")
    if applied is None or asked is None:
        return "consensus record is missing agreement thresholds"
    # A threshold below 1 is not a weaker consensus, it is *no* consensus: a
    # finding surviving on zero agreeing passes is exactly what a single pass
    # already produces. Checking only `applied < asked` misses it, because a
    # record with min_agreement 0 AND min_agreement_requested 0 is unclamped and
    # would read as full consensus — while `answered >= 1` above is satisfied by
    # one pass. That combination hands the gate a single-pass review dressed as
    # consensus, gutting the recall guard this whole path exists to enforce.
    # Negatives are rejected by the same test rather than a separate one; both
    # mean "no agreement was required".
    if applied < 1 or asked < 1:
        return (
            f"consensus agreement threshold below 1 "
            f"(applied {applied}, requested {asked})"
        )
    if applied < asked:
        return f"consensus agreement clamped to {applied} (requested {asked})"
    # A marker that claims a stronger agreement bar than was requested is
    # incoherent: if the reviewer was asked for min_agreement=2, a marker
    # carrying min_agreement=3 is inflating the bar without authorization.
    # A corrupted or foreign marker could carry this and would otherwise slip
    # through both the clamping guard (applied == asked would satisfy it) and
    # the pass-count guard below.  Both directions of drift must be rejected.
    if applied > asked:
        return (
            f"consensus agreement threshold {applied} exceeds requested agreement "
            f"{asked}"
        )
    # An agreement threshold higher than the requested pass count is internally
    # impossible: you cannot have 5 agreeing passes when only 3 were requested.
    # This is not emitted by our reviewer (it clamps threshold ≤ requested), but
    # a corrupted or foreign marker could carry it. Treating it as valid would let
    # a marker escape the clamping guard while still being semantically incoherent.
    if applied > requested:
        return (
            f"consensus agreement threshold {applied} exceeds requested pass count "
            f"{requested}"
        )
    return None


class _MarkerLookupFailed:
    """Sentinel: the marker lookup itself failed, so nothing can be concluded.

    Distinct from ``None`` ("looked, found no marker"). Collapsing the two is
    the failure mode this gate keeps re-learning: a timed-out or rate-limited
    call must never be read as evidence about what a reviewer did or did not do.
    """

    __slots__ = ()


MARKER_LOOKUP_FAILED = _MarkerLookupFailed()


def _fetch_ai_review_marker_checked(
    repo: str, pr_number: int, *, expected_author: str
) -> dict[str, Any] | None | _MarkerLookupFailed:
    """Latest review marker, distinguishing "no marker" from "lookup failed".

    Returns the parsed marker, ``None`` when the fetch succeeded but the PR
    carries no marker from *expected_author*, or ``MARKER_LOOKUP_FAILED`` when
    the lookup could not be completed.
    """
    if not expected_author:
        # Identity could not be established, so no marker can be attributed.
        # This is a failed lookup, not an absence of markers.
        return MARKER_LOOKUP_FAILED
    raw = run_gh_checked(
        [
            "api",
            f"repos/{repo}/issues/{pr_number}/comments",
            "--paginate",
            "--jq",
            ".[] | {author: .user.login, body: .body}",
        ],
        timeout=30,
    )
    if raw is None:
        return MARKER_LOOKUP_FAILED

    latest: dict[str, Any] | None = None
    latest_is_unreadable = False
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            comment = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(comment, dict) or comment.get("author") != expected_author:
            continue
        body = comment.get("body") or ""
        # Last match wins within a body, and the last qualifying comment wins
        # overall: the reviewer upserts a single comment, but a repo with legacy
        # append-style comments should still be read at its most recent verdict.
        parsed_any = False
        for parsed in _iter_ai_review_markers(body):
            latest = parsed
            parsed_any = True
        if parsed_any:
            latest_is_unreadable = False
        elif AI_REVIEW_COMMENT_MARKER in body:
            # Our reviewer wrote a marker we cannot read. That is corruption,
            # not absence -- reporting "no marker" here would let a mangled
            # abstention read as "did not abstain".
            #
            # Tracked as a property of the MOST RECENT marker-bearing comment,
            # not as "did we ever see one". Gating on `latest is None` instead
            # would silently fall back to an older, still-parseable marker when
            # the newest verdict is the corrupt one -- so a truncated abstention
            # posted after a clean 5/5 would be read as that stale 5/5.
            latest_is_unreadable = True

    if latest_is_unreadable:
        return MARKER_LOOKUP_FAILED
    return latest


def _fetch_ai_review_marker(
    repo: str, pr_number: int, *, expected_author: str
) -> dict[str, Any] | None:
    """Latest self-hosted-review summary marker on the PR, parsed.

    Only comments authored by *expected_author* are considered: the marker is
    plain text in a comment body, so any account that can comment on the PR could
    otherwise forge a clean verdict for a gate that then merges without a human.
    An empty *expected_author* means the identity could not be established, and
    the marker is not trusted at all.

    A failed lookup is reported as ``None`` here, which the positive path treats
    exactly as "no marker" -- correct for that direction, because both leave the
    PR on the Greptile-only path and neither can make it *more* mergeable.
    """
    result = _fetch_ai_review_marker_checked(
        repo, pr_number, expected_author=expected_author
    )
    if isinstance(result, _MarkerLookupFailed):
        return None
    return result


def fetch_ai_review_status(
    repo: str,
    pr_number: int,
    *,
    head_sha: str,
    expected_author: str,
    marker_result: dict[str, Any]
    | None
    | _MarkerLookupFailed
    | _MarkerUnset = _MARKER_UNSET,
    review_data: tuple[list[dict[str, Any]], list[dict[str, Any]]]
    | None
    | object = _UNSET,
    base_ref: str = "",
) -> dict[str, Any]:
    """Whether our own reviewer's verdict is strong enough to stand in for Greptile.

    Returns ``{"accepted": bool, "detail": str | None}``. ``detail`` explains a
    refusal so the gate's "Greptile review not found" reason can say *why* the
    fallback did not apply, rather than leaving the operator to guess whether the
    reviewer ran at all.

    Every refusal path falls back to today's Greptile-only behaviour. Nothing
    here can make a PR *more* mergeable than the rest of the gate allows -- CI,
    category, human threads and author identity are all still evaluated.

    The AI-review acceptance is **disposition-based, not score-based**: instead
    of demanding a literal 5/5 (a per-round sample that passes or fails the
    same commit depending on which pass the gate reads), it requires that every
    P0/P1/P2 finding published for the head is disposed against real thread
    state (operator decision 2026-12-07). Only findings the reviewer marked
    ``non_blocking`` (round cap, round-2+ test files) and late-pass advisories
    are exempt from that disposition requirement. The reviewer's *verdict*
    (``Confidence N/5``: 4 means "P2s only") is distinct from this gate's
    disposition *policy*. See
    ``_ai_review_disposition_shortfall`` for the exact predicate and the
    measured evidence behind it. ``review_data`` (the ``(reviews, threads)``
    tuple) supplies the thread state; pass it to avoid a duplicate GraphQL
    round-trip, matching the other review-data helpers.
    """
    if not _ai_review_enabled():
        return {"accepted": False, "detail": None, "refusal": "disabled"}

    if isinstance(marker_result, _MarkerUnset):
        # Use the checked variant so a failed API call (timeout, rate limit,
        # 5xx) is reported as a distinct detail rather than silently collapsing
        # into the same "no marker" response that hides the actual root cause.
        raw = _fetch_ai_review_marker_checked(
            repo, pr_number, expected_author=expected_author
        )
    else:
        raw = marker_result
    if isinstance(raw, _MarkerLookupFailed):
        return {
            "accepted": False,
            "detail": "AI review marker lookup failed (API error, timeout, or identity resolution failure)",
            "refusal": "lookup_failed",
        }
    marker = raw
    # A marker on an older head still counts when the head only moved the base
    # (same diff against base_ref). Without base_ref this is the exact match.
    marker_current = marker is not None and _review_carries_to_head(
        repo, base_ref, str(marker.get("sha") or ""), head_sha
    )
    # These early refusals can be replaced by Greptile. Check disposition
    # first: a stale/absent/abstained summary does not retire finding threads,
    # and even an off-diff negative summary still needs a proved disposition.
    # Reuse the existing predicate, including its fail-closed API handling.
    if marker is None or not marker_current or marker.get("score") is None:
        if review_data is _UNSET:
            review_data = _fetch_greptile_review_data(repo, pr_number)
        raw_score = (marker or {}).get("score")
        disposition = _ai_review_disposition_shortfall(
            cast(
                "tuple[list[dict[str, Any]], list[dict[str, Any]]] | None",
                review_data,
            ),
            marker=marker,
            score=raw_score if type(raw_score) is int else None,
            expected_author=expected_author,
            head_sha=head_sha,
            marker_current=marker_current,
        )
        if disposition:
            return {
                "accepted": False,
                "detail": f"AI review {disposition}",
                "refusal": "disposition_shortfall",
            }
    if marker is None:
        return {"accepted": False, "detail": None, "refusal": "absent"}

    score = marker.get("score")
    if score is None:
        return {
            "accepted": False,
            "detail": "AI reviewer abstained (no score)",
            "refusal": "abstained",
        }
    # Type and threshold are separate refusals so the detail names the actual
    # defect. Folding them together reported a malformed marker (score "5" as a
    # string, or 5.0) as `AI review score 5/5 below 5/5` — a sentence that is
    # false on its face and sends whoever reads it hunting for a scoring bug
    # instead of the marker corruption that caused it. Both still fail closed.
    # `type(...) is not int` rather than `isinstance`, matching `_int` above:
    # bool is an int subclass, and `True` is not a review score.
    if type(score) is not int:
        return {
            "accepted": False,
            "detail": (
                f"AI review score is not an integer ({type(score).__name__}: {score!r})"
            ),
            "refusal": "invalid_score",
        }
    # A score outside the rubric is corruption, not a review — `confidence_score`
    # emits 1-5 and nothing else, and a bare `<` would wave it through while
    # every other check (author, SHA, consensus) still passed. The bound is
    # two-sided on purpose: dropping the old equality check for the upper bound
    # alone would newly admit `0` and negatives, which read as "a very bad score
    # the disposition check can still clear" rather than as the impossible
    # markers they are. Unlike the old score floor this does NOT reject a 4/5 —
    # that is the sampling event the disposition check below is designed to
    # tolerate.
    if not AI_REVIEW_MIN_SCORE <= score <= AI_REVIEW_CLEAN_SCORE:
        return {
            "accepted": False,
            "detail": (
                f"AI review score {score}/5 outside the rubric "
                f"({AI_REVIEW_MIN_SCORE}-{AI_REVIEW_CLEAN_SCORE})"
            ),
            "refusal": "invalid_score",
        }

    if not marker_current:
        return {
            "accepted": False,
            "detail": (
                f"AI review is stale (reviewed {marker.get('sha') or 'unknown'}, "
                f"head is {head_sha[:12]})"
            ),
            "refusal": "stale",
        }

    # Disposition, not score. A score of 4 (P2-only verdict) or even 3 (a P1
    # that was argued down and closed) is acceptable when the finding threads
    # prove it: every published P0/P1/P2 finding is addressed (replied) AND
    # disposed (resolved) against real thread state, except reviewer-demoted
    # ``non_blocking`` P2s. A score of 4 does not itself exempt anything. The only scores that still
    # categorically fail here are abstain (above), corruption (>5, above), and
    # a marker whose thread state we cannot read (fail-closed below).
    if review_data is _UNSET:
        review_data = _fetch_greptile_review_data(repo, pr_number)
    disposition = _ai_review_disposition_shortfall(
        cast(
            "tuple[list[dict[str, Any]], list[dict[str, Any]]] | None",
            review_data,
        ),
        marker=marker,
        score=score,
        expected_author=expected_author,
        head_sha=head_sha,
        marker_current=marker_current,
    )
    if disposition:
        return {
            "accepted": False,
            "detail": f"AI review {disposition}",
            "refusal": "disposition_shortfall",
        }

    shortfall = _consensus_shortfall(marker.get("consensus"), marker.get("sharded"))
    if shortfall:
        return {
            "accepted": False,
            "detail": f"AI review {shortfall}",
            "refusal": "consensus_shortfall",
        }

    reviewed_sha = str(marker.get("sha"))
    exact_head = _sha_matches_head(reviewed_sha, head_sha)
    # The late-pass demotion applies at the exact reviewed head only, so a
    # carried review must not report findings as advisory.
    advisory = len(_ai_review_advisory_fps(marker)) if exact_head else 0
    provenance = (
        f"at current head {head_sha[:12]}"
        if exact_head
        else f"carried from {reviewed_sha[:12]} to head {head_sha[:12]} via identical patch-id"
    )
    detail = f"AI review {score}/5 {provenance}, findings disposed"
    if advisory:
        # Surface the demotion where operators read the merge decision: an
        # advisory finding is still visible, it just is not a blocker.
        detail += f"; {advisory} late-pass-only finding(s) advisory"
    return {
        "accepted": True,
        "detail": detail,
        "refusal": None,
    }


def fetch_unresolved_human_threads(
    repo: str,
    pr_number: int,
    review_data: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = _UNSET,  # type: ignore[assignment]
    *,
    expected_author: str | None = None,
) -> dict[str, Any]:
    """Count unresolved review threads from human (non-bot) reviewers.

    Uses the same GraphQL data as ``fetch_greptile_status`` but filters for
    threads authored by humans.  Unresolved human threads indicate review
    feedback that has not been acknowledged — merging over them is the exact
    pattern Erik flagged on gptme-contrib#537.

    Pass *review_data* (the return value of ``_fetch_greptile_review_data``)
    to avoid a duplicate GitHub API round-trip when the caller has already
    fetched this data.  Pass ``None`` explicitly to indicate the upstream fetch
    already failed — the helper will skip its own retry in that case.

    *expected_author* is the AI reviewer's login (the authenticated user).
    Only marker-bearing threads it authored are excluded as automated
    findings; a marker-bearing thread by anyone else still counts and blocks.
    """
    if review_data is _UNSET:
        review_data = _fetch_greptile_review_data(repo, pr_number)
    if review_data is None:
        return {"unresolved": 0, "total": 0, "authors": []}

    _, threads = review_data

    total = 0
    unresolved = 0
    unresolved_authors: set[str] = set()

    for thread in threads:
        comments = thread.get("comments", {}).get("nodes", [])
        if not comments:
            continue
        author = (comments[0].get("author") or {}).get("login", "")
        if _is_bot_author(author):
            continue
        # Automated review findings are not human feedback, even though they
        # are posted through a user account rather than a GitHub App.
        if _is_ai_review_thread(comments, expected_author):
            continue
        total += 1
        if not thread.get("isResolved", False):
            unresolved += 1
            unresolved_authors.add(author)

    return {
        "unresolved": unresolved,
        "total": total,
        "authors": sorted(unresolved_authors),
    }


#: ``author_association`` values whose workflow runs GitHub can hold behind the
#: "Approve and run workflows" button. A repo's default setting ("require
#: approval for first-time contributors") gates exactly these; stricter
#: settings gate more, which is why the generic message still lists pending
#: approval as a possible cause.
#:
#: Observed: gptme-contrib#1232 (fork, FIRST_TIME_CONTRIBUTOR) sat at zero
#: check runs for 36 days because nobody pressed the button, while #1240 —
#: also from a fork, but by a MEMBER — ran automatically. Fork provenance
#: alone therefore does not discriminate; the association does.
UNAPPROVED_WORKFLOW_ASSOCIATIONS = frozenset(
    {"FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "NONE"}
)


def pr_author_association(repo: str, number: int) -> str:
    """The PR author's ``author_association``, uppercased, or "" if unreadable.

    ``gh pr view --json`` does not expose this field; only the REST pulls
    endpoint does. Called only on the already-disqualifying path, so it adds no
    request to the common case.
    """
    return (
        run_gh(
            ["api", f"repos/{repo}/pulls/{number}", "--jq", ".author_association"],
            timeout=10,
        )
        .strip()
        .upper()
    )


#: How many recently-merged PRs to sample when asking whether a repo gates
#: PRs with checks. Large enough that one fluke PR (all jobs skipped by a
#: paths filter) cannot flip the answer to "no CI"; small enough to stay a
#: single API call.
PR_CHECK_HISTORY_SAMPLE = 10


def repo_has_pull_request_workflow_runs(repo: str) -> bool | None:
    """Whether Actions has ever run a workflow on a ``pull_request`` event here.

    Tri-state: ``True``/``False`` on a parseable answer, ``None`` on any error.

    Used only to corroborate a *negative* history sample. "None of the last N
    merged PRs reported checks" has two causes that the sample cannot tell
    apart: the repo genuinely does not gate PRs, or the sample is
    unrepresentative (CI added after those merges, or every sampled merge came
    from a fork whose workflows were never approved). This endpoint separates
    them — it counts runs across the repo's whole history, not just the sample.

    Note the asymmetry with :func:`repo_gates_prs_with_checks`: counting
    ``pull_request``-event *runs* is safe here where counting *workflows* was
    not, because a push-only repo has workflows but zero PR runs. Verified:
    ``ErikBjare/erikbjare.github.io`` (2 active workflows, push-triggered) → 0,
    while ``gptme/gptme-contrib`` → 13664 and ``ErikBjare/bob`` → 1151.
    """
    raw = run_gh(
        [
            "api",
            f"repos/{repo}/actions/runs?event=pull_request&per_page=1",
            "--jq",
            ".total_count",
        ],
        timeout=10,
    )
    if not raw:
        return None
    try:
        return int(raw) > 0
    except (ValueError, TypeError):
        return None


def repo_gates_prs_with_checks(repo: str, base_branch: str = "") -> bool | None:
    """Whether pull requests in ``repo`` normally report check results.

    Tri-state, and deliberately so:

    * ``True``  — at least one of the last ``PR_CHECK_HISTORY_SAMPLE`` merged
      PRs reported checks. PRs here *are* gated, so an empty check set on the
      PR under evaluation is anomalous and must not waive the requirement.
    * ``False`` — every sampled merged PR reported zero checks. Nothing gates
      PRs in this repo, so there is no missing build to wait for.
    * ``None``  — indeterminate: the API errored, returned something
      unparseable, or the repo has no merged-PR history to judge from.

    ``None`` must never be collapsed into ``False``: an API outage is exactly
    when the caller needs to fail closed rather than waive missing checks.

    **Why PR-check history and not "does the repo have workflows".** The
    question this gate needs answered is *does this repo gate PRs with
    checks*, and workflow presence answers neither direction of it:

    * Counting active Actions workflows reports ``False`` for any repo gated
      by Jenkins, Azure Pipelines, Travis, or any GitHub App status context —
      waiving the requirement and reopening the very outage fail-open this
      check exists to close, just for non-Actions CI.
    * It reports ``True`` for a repo whose only workflows are ``push``- or
      ``schedule``-triggered (a deploy-on-master job). Such a repo produces no
      PR checks *by design*, so every PR would be permanently ineligible —
      replacing a fail-open with a permanent block. ``ErikBjare/erikbjare.github.io``
      is exactly this shape: two active workflows, zero checks on every
      merged PR.

    Sampling history sidesteps both. ``statusCheckRollup`` carries ``CheckRun``
    *and* ``StatusContext`` entries (see :func:`checks_green`), so the probe is
    provider-agnostic — it sees a Jenkins commit status the same as an Actions
    job. It is also unaffected by an ongoing outage, because it reads what
    already-merged PRs recorded rather than what is running now.

    The sample is scoped to ``base_branch`` when known, because CI is often
    branch-specific: a repo that gates ``master`` but not ``dev`` would
    otherwise read as ungated whenever recent merge activity happened to be
    concentrated on ``dev``.

    A negative sample is never trusted on its own. "None of the sampled PRs
    reported checks" is ambiguous, with three explanations that need telling
    apart:

    1. This *branch* is not gated, though the repo gates another one. Detected
       by widening the sample to the whole repo: checks elsewhere but none here
       means this branch is genuinely ungated → ``False``.
    2. The repo genuinely gates nothing. Confirmed when
       :func:`repo_has_pull_request_workflow_runs` also reports zero →
       ``False``.
    3. The sample is unrepresentative — CI added after those merges, or every
       sampled merge came from a fork whose workflows were never approved. This
       is what is left when neither of the above holds → ``None``, fail closed.

    The widening in (1) is not optional: without it the branch-scoped sample and
    the repo-wide corroboration would be asking about different populations, and
    a repo that gates ``master`` but not ``dev`` would report indeterminate for
    every ``dev`` PR forever — the permanent block this change already refused
    once.

    Known limits, both in the safe direction or self-healing:

    * A repo that *removed* CI reads ``True`` until the sample rolls over.
      That blocks self-merge — the conservative direction — and clears itself.
    * A repo with no merged PRs at all is ``None`` (fail closed) and
      self-heals after a single manual merge establishes history.
    * A repo gated exclusively by non-Actions CI *and* with a silent sample
      reads ``None`` rather than ``False``, since the corroborating endpoint
      only knows about Actions. Fail-closed, so this costs a manual merge
      rather than a waived requirement.
    """
    scoped = _sample_pr_check_history(repo, base_branch)
    if scoped is not False:
        # True (gated) or None (unusable sample) — both are final.
        return scoped

    # The sample is silent. Before believing it, work out *why*.
    if base_branch:
        # A branch-scoped silence has an extra innocent explanation the
        # repo-wide corroboration below cannot see: the repo gates another
        # branch but not this one. Widen the sample to tell the two apart —
        # otherwise a repo that gates `master` but not `dev` would report
        # indeterminate for every `dev` PR forever, which is the permanent
        # block this PR already refused once.
        repo_wide = _sample_pr_check_history(repo, "")
        if repo_wide is None:
            return None
        if repo_wide:
            # Checks elsewhere in the repo, none on this branch: this branch is
            # genuinely not gated.
            return False

    # Silent everywhere we can see. Only call that "ungated" if Actions has
    # never run on a pull_request here either; otherwise the sample is
    # unrepresentative and the honest answer is "don't know" — fail closed.
    if repo_has_pull_request_workflow_runs(repo) is False:
        return False
    return None


def _sample_pr_check_history(repo: str, base_branch: str) -> bool | None:
    """Did any of the last N merged PRs (optionally into ``base_branch``) report checks?

    ``None`` means the sample is unusable — the query failed, the payload was
    unparseable, or there is no merged-PR history to judge from.
    """
    raw = run_gh(
        [
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "merged",
            *(["--base", base_branch] if base_branch else []),
            "--limit",
            str(PR_CHECK_HISTORY_SAMPLE),
            "--json",
            "number,statusCheckRollup",
        ],
        timeout=30,
    )
    if not raw:
        return None
    try:
        merged_prs = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(merged_prs, list) or not merged_prs:
        return None
    for merged_pr in merged_prs:
        if not isinstance(merged_pr, dict):
            return None
        if merged_pr.get("statusCheckRollup") or []:
            return True
    return False


def checks_green(status_checks: list[dict[str, Any]]) -> bool:
    """Return True if all reported checks are success/skipped/neutral.

    Returns True when no checks are configured (no CI), treating the
    absence of CI as neutral rather than failing. Individual checks with no
    status and no conclusion are treated as indeterminate, not passing.

    Repeated check contexts are collapsed to the newest run first (see
    :func:`gptme_review.check_runs.latest_checks`), matching how branch
    protection evaluates them.

    Handles both check shapes in ``statusCheckRollup``:
    - ``CheckRun`` (GitHub Actions) — result in ``status``/``conclusion``
    - ``StatusContext`` (legacy commit statuses, e.g. ``codecov/patch``) —
      result in ``state`` alone, with no ``status``/``conclusion``. Reading
      only status/conclusion would treat a green StatusContext as
      indeterminate and falsely flag CI as not green.
    """
    if not status_checks:
        return True
    allowed = {"SUCCESS", "SKIPPED", "NEUTRAL"}
    for check in latest_checks(status_checks):
        conclusion = (check.get("conclusion") or "").upper()
        status = (check.get("status") or "").upper()
        state = (check.get("state") or "").upper()
        # StatusContext entries carry their result in `state` alone.
        if state and not status and not conclusion:
            if state not in allowed:
                return False
            continue
        if not status and not conclusion:
            return False
        if status and status != "COMPLETED":
            return False
        if status == "COMPLETED" and not conclusion:
            return False
        if conclusion and conclusion not in allowed:
            return False
    return True


def is_build_input_txt(path: str) -> bool:
    """A ``.txt``/``.in`` file that feeds a build or dependency install."""
    pure = Path(path)
    # Directory form covers pip's split layouts (``requirements/base.txt``).
    return bool(BUILD_INPUT_TXT_RE.match(pure.name)) or (
        pure.suffix.lower() in {".txt", ".in"}
        and any(part.lower() in BUILD_INPUT_TXT_DIRS for part in pure.parent.parts)
    )


def is_doc_file(path: str) -> bool:
    return Path(path).suffix.lower() in DOC_EXTENSIONS and not is_build_input_txt(path)


def is_spec_like_doc(path: str) -> bool:
    """Spec-like identity docs (README/ARCHITECTURE/CLAUDE/…) require human review.

    Only matches at the REPOSITORY ROOT. These filenames denote a project's
    top-level identity/spec docs; a *nested* package README (e.g.
    ``packages/foo/README.md``) is ordinary package documentation, not a spec,
    and shouldn't block self-merge of an otherwise low-risk tooling PR.
    """
    normalized = path.replace("\\", "/").removeprefix("./")
    return "/" not in normalized and Path(path).name in SPEC_LIKE_DOCS


def is_never_test_file(name: str) -> bool:
    """Whether a filename can never count as a test, whatever directory holds it.

    Fail-closed by construction: these define or launch what CI executes, so
    treating them as "just a test" would let an environment change self-merge
    unreviewed.
    """
    lowered = name.lower()
    if lowered in NEVER_TEST_FILENAMES or lowered in NEVER_TEST_DEPENDENCY_FILENAMES:
        return True
    if lowered.startswith(NEVER_TEST_PREFIXES):
        return True
    if lowered.startswith(NEVER_TEST_FILENAME_PREFIXES):
        return True
    if lowered.endswith(NEVER_TEST_SUFFIXES):
        return True
    return bool(NEVER_TEST_RUNNER_CONFIG_RE.fullmatch(lowered))


def is_test_file(path: str) -> bool:
    """Whether a changed path is a test file.

    Matching is anchored to path COMPONENTS and FILENAMES, never raw
    substrings. Substring matching produced false "test-only" classifications
    that would let unrelated code self-merge unreviewed, e.g.
    ``src/contests/foo.py`` (``tests/``), ``src/ee2e/bar.py`` (``e2e/``),
    ``src/protest_ui.py`` (``test_``) and ``openapi.spec.yaml`` (``.spec.``).

    Living under a test directory is not sufficient: environment-defining files
    such as ``e2e/Dockerfile`` are excluded first, so no directory rule can
    admit them.
    """
    normalized = path.replace("\\", "/").removeprefix("./")
    parts = normalized.split("/")
    name = parts[-1]
    if is_never_test_file(name) or is_build_input_txt(normalized):
        return False
    if any(part in TEST_DIR_SEGMENTS for part in parts[:-1]):
        return True
    if len(parts) > 1 and parts[0] in TEST_ROOT_DIR_SEGMENTS:
        return True
    if name.startswith(TEST_FILENAME_PREFIXES):
        return True
    if any(marker in name for marker in TEST_FILENAME_MARKERS):
        return True
    if SPEC_DOCUMENT_PREFIX_RE.match(name):
        return False
    return bool(SPEC_TEST_FILE_RE.search(name))


def is_internal_tooling(path: str) -> bool:
    return path.startswith(INTERNAL_TOOLING_PREFIXES)


def is_task_metadata(path: str) -> bool:
    return path.startswith(TASK_METADATA_PREFIXES)


def is_lesson_file(path: str) -> bool:
    return path.startswith(LESSON_PREFIXES)


def is_skill_file(path: str) -> bool:
    """Whether a changed path belongs to a bundled agent skill.

    Prefix-anchored at the repository root, mirroring is_lesson_file: a skill
    lives at ``skills/<name>/``. Substring matching would wrongly admit
    unrelated code such as ``src/skills_registry/loader.py``.

    Deliberately NOT extension-filtered — see SKILL_PREFIXES for why. Note that
    is_internal_tooling does not cover these: it is anchored to ``scripts/`` and
    ``packages/`` at the root, so even ``skills/foo/scripts/bar.py`` misses it.
    """
    return path.replace("\\", "/").removeprefix("./").startswith(SKILL_PREFIXES)


def is_lockfile(path: str) -> bool:
    """Return True for dependency lockfiles (auto-generated, low-risk).

    These are mandatory companions to new package additions in uv/poetry/npm
    workspaces and must not block self-merge purely because the tool regenerated
    them.  Only the exact filename is checked; the file must sit at the root of
    the repository or inside a workspace member directory.
    """
    return path in LOCKFILES or path.rsplit("/", 1)[-1] in LOCKFILES


def is_bot_config(path: str) -> bool:
    normalized = path.replace("\\", "/").removeprefix("./")
    if normalized in BOT_CONFIG_FILES:
        return True
    return any(
        part.lower() in BOT_CONFIG_DIR_SEGMENTS for part in normalized.split("/")[:-1]
    )


def _parse_repo_path_allowlist(value: str | None) -> dict[str, list[str]]:
    """Parse SELF_MERGE_ALLOWED_PATHS into a repo -> glob patterns mapping.

    Format:
        owner/repo:path-glob[,owner/repo:path-glob...]

    Both commas and whitespace may separate entries. Invalid entries are ignored.
    """
    if value is None:
        return {}
    stripped = value.strip()
    if not stripped:
        return {}

    mapping: dict[str, list[str]] = {}
    for entry in stripped.replace(",", " ").split():
        repo, sep, pattern = entry.partition(":")
        if not sep or not repo or not pattern:
            continue
        mapping.setdefault(repo, []).append(pattern.replace("\\", "/"))
    return mapping


def _get_repo_path_allowlist() -> dict[str, list[str]]:
    return _parse_repo_path_allowlist(os.environ.get(SELF_MERGE_ALLOWED_PATHS_ENV))


def _path_glob_match(path: str, pattern: str) -> bool:
    """Match repo-relative paths with shell-style globs.

    `*` stays within one path segment. A standalone `**` segment matches zero or
    more full directory segments, which keeps the allowlist semantics stable
    across Python versions and matches normal globstar expectations.
    """
    path_parts = tuple(part for part in path.replace("\\", "/").split("/") if part)
    pattern_parts = tuple(
        part for part in pattern.replace("\\", "/").split("/") if part
    )

    @cache
    def _match(path_index: int, pattern_index: int) -> bool:
        if pattern_index == len(pattern_parts):
            return path_index == len(path_parts)

        pattern_part = pattern_parts[pattern_index]
        if pattern_part == "**":
            return _match(path_index, pattern_index + 1) or (
                path_index < len(path_parts) and _match(path_index + 1, pattern_index)
            )

        if path_index >= len(path_parts):
            return False
        if not fnmatchcase(path_parts[path_index], pattern_part):
            return False
        return _match(path_index + 1, pattern_index + 1)

    return _match(0, 0)


def is_repo_allowlisted_path(
    path: str,
    repo: str | None,
    repo_path_allowlist: dict[str, list[str]] | None = None,
) -> bool:
    if not repo:
        return False
    allowlist = (
        repo_path_allowlist
        if repo_path_allowlist is not None
        else _get_repo_path_allowlist()
    )
    if not allowlist:
        return False
    normalized = path.replace("\\", "/")
    return any(
        _path_glob_match(normalized, pattern) for pattern in allowlist.get(repo, [])
    )


def is_sensitive_path(path: str) -> bool:
    normalized = path.lower().replace("\\", "/")
    if normalized.startswith(tuple(p.lower() for p in SENSITIVE_PATH_PREFIXES)):
        return True
    components = normalized.split("/")
    name = components[-1]
    if (
        ".ssh" in components[:-1]
        or name.startswith(SENSITIVE_PRIVATE_KEY_FILENAMES)
        or name == ".env"
        or name.startswith(".env.")
        or name.endswith(".env")
        or ".env." in name
        or name.endswith(SENSITIVE_FILE_SUFFIXES)
    ):
        return True
    # The keyword scan below matches a sensitive word as one TOKEN of a
    # compound filename (split on "_"/"-"/"."), by design — e.g. "authToken.py"
    # and "docker-deployment.yaml" must still match. But a *test* filename is
    # itself a compound of "<subject>_test"/"test_<subject>": "secrets_test.py"
    # (a test file about secrets handling, not a file that holds a secret) is
    # exactly the same shape and the scan cannot tell the two apart from the
    # filename alone.
    #
    # The early return only applies when the BASENAME itself is test-shaped
    # (test_foo.py, foo_test.go, foo.spec.js). A file like tests/secrets.json
    # or tests/fixtures/aws_keys.json is a test-directory member but carries a
    # sensitive basename — the keyword scan must still run for it. The hard
    # prefix/suffix/dotfile/private-key checks above still apply unconditionally
    # for all paths (a real secret at tests/fixtures/id_rsa is caught there).
    if is_test_file(path):
        _name = path.replace("\\", "/").split("/")[-1]
        _basename_is_test = (
            _name.startswith(TEST_FILENAME_PREFIXES)
            or any(marker in _name for marker in TEST_FILENAME_MARKERS)
            or (
                not SPEC_DOCUMENT_PREFIX_RE.match(_name)
                and bool(SPEC_TEST_FILE_RE.search(_name))
            )
        )
        if _basename_is_test:
            return False
    # Use the original (pre-lowercase) path to preserve camelCase boundaries for
    # detection; e.g. "authToken.py" → "auth_token" catches the "auth" rule.
    original_components = path.replace("\\", "/").split("/")
    for component in original_components:
        # Dotfiles (e.g. ".secret") have a leading dot that is NOT an extension
        # separator. Only split on the last dot when one appears after the first
        # character; otherwise use the whole component as the stem so keyword
        # matching sees ".secret" instead of an empty string.
        stem = component.rsplit(".", 1)[0] if "." in component[1:] else component
        # Normalise camelCase → snake_case so camelCase filenames are matched.
        # e.g. "authToken" → "auth_token", "deployScript" → "deploy_script".
        stem_normalised = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", stem).lower()
        for part in SENSITIVE_PATH_PARTS:
            # Match whole words (word boundaries: start/end or separator chars).
            # Allow trailing "s" for common plurals (token→tokens, secret→secrets).
            if re.search(
                r"(?:^|[_\-\.])" + re.escape(part) + r"s?(?:[_\-\.]|$)", stem_normalised
            ):
                return True
    return False


def is_allowed_file(
    path: str,
    repo: str | None = None,
    repo_path_allowlist: dict[str, list[str]] | None = None,
) -> bool:
    """Check if a file falls into any allowed self-merge category."""
    # Hard-reject bot config and spec-like docs regardless of allowlist — these
    # categories require human review regardless of what the operator has allowlisted.
    if is_bot_config(path):
        return False
    if is_doc_file(path) and is_spec_like_doc(path):
        return False
    # Explicit repo allowlist overrides only the sensitive-path keyword heuristic.
    # If an operator has deliberately allowlisted a path, that decision stands even
    # when the keyword scanner would flag it (e.g. LLM tokenizer files named tokens.py),
    # but bot-config and spec-like-doc guards above are not bypassable.
    if is_repo_allowlisted_path(path, repo, repo_path_allowlist):
        return True
    if is_sensitive_path(path):
        return False
    return (
        is_test_file(path)
        or is_lesson_file(path)
        or is_skill_file(path)
        or is_task_metadata(path)
        or is_internal_tooling(path)
        or is_lockfile(path)
        or is_doc_file(path)
    )


def classify_category(
    paths: list[str], repo: str | None = None
) -> tuple[str | None, list[str]]:
    """Return the allowed category, or None with disqualifying reasons.

    The policy says all changed files must fall into *one of* the allowed
    categories. A PR mixing scripts/ and tasks/ files is still low-risk and
    eligible as "mixed-allowed".
    """
    reasons: list[str] = []
    if not paths:
        return None, ["PR has no changed files"]

    # Build the allowlist before the sensitive-path check so that explicitly
    # allowlisted paths can override the keyword heuristic (e.g. an LLM tokenizer
    # file named tokens.py passes when the operator adds it to SELF_MERGE_ALLOWED_PATHS).
    repo_path_allowlist = _get_repo_path_allowlist()

    if any(
        is_sensitive_path(path)
        and not is_repo_allowlisted_path(path, repo, repo_path_allowlist)
        for path in paths
    ):
        reasons.append("Touches sensitive/security/infra paths")
        return None, reasons

    if any(is_bot_config(path) for path in paths):
        reasons.append(
            "Bot/CI config changes require human review under current policy"
        )
        return None, reasons

    if any(is_doc_file(path) and is_spec_like_doc(path) for path in paths):
        reasons.append("Touches spec-like documentation requiring human review")
        return None, reasons

    # Single-category fast paths
    if all(is_test_file(path) for path in paths):
        return "test-only", reasons
    if all(is_lesson_file(path) for path in paths):
        return "lesson-updates", reasons
    if all(is_skill_file(path) for path in paths):
        return "skill-updates", reasons
    if all(is_task_metadata(path) for path in paths):
        return "task-journal-metadata", reasons
    if all(is_internal_tooling(path) for path in paths):
        return "internal-tooling", reasons
    if all(is_lockfile(path) for path in paths):
        return "lockfiles-only", reasons
    if all(is_doc_file(path) for path in paths):
        return "docs-only", reasons
    if repo and all(
        is_repo_allowlisted_path(path, repo, repo_path_allowlist) for path in paths
    ):
        return f"repo-allowlisted({repo})", reasons

    # Mixed-category: eligible if ALL files are in some allowed category
    if all(is_allowed_file(path, repo, repo_path_allowlist) for path in paths):
        categories: list[str] = []
        if any(is_test_file(path) for path in paths):
            categories.append("tests")
        if any(is_lesson_file(path) for path in paths):
            categories.append("lessons")
        if any(is_skill_file(path) for path in paths):
            categories.append("skills")
        if any(is_task_metadata(path) for path in paths):
            categories.append("task-metadata")
        if any(is_internal_tooling(path) for path in paths):
            categories.append("internal-tooling")
        if any(is_lockfile(path) for path in paths):
            categories.append("lockfiles")
        if any(is_doc_file(path) for path in paths):
            categories.append("docs")
        if repo and any(
            is_repo_allowlisted_path(path, repo, repo_path_allowlist) for path in paths
        ):
            categories.append("repo-paths")
        return f"mixed-allowed({'+'.join(categories)})", reasons

    disqualifying = [
        p for p in paths if not is_allowed_file(p, repo, repo_path_allowlist)
    ]
    return None, [
        f"Files not in any allowed self-merge category: {', '.join(disqualifying)}"
    ]


# --- gptme/gptme core: diff-shape eligibility, not path category ---
#
# Erik (2026-09-07), on gptme#3620's gate message: "The PR is self-merge
# ineligible due to gptme/util/reduce.py being outside the bot's allowed
# category — manual merge needed. <-- path alone doesn't feel like a good
# eligibility gate, at least not for this PR". Erik's own merge history routes
# on the *shape* of a diff, not on which directory it lands in (workspace
# brain repo, knowledge/strategic/2026-09-07-auto-merge-analysis.md §3/§5).
#
# For gptme/gptme only, classify_category's "must fall into an allowed
# category" requirement stops applying (see evaluate_pr). The sensitive-path/
# bot-config/spec-like-doc hard stops that classify_category also enforces
# still apply — those are the one thing Erik has said belongs to a human
# every time (auto-merge-analysis §3 cluster 3). In their place, these
# detectors flag the diff *shapes* Erik has repeatedly asked to see himself:
# new public CLI surface, new config schema, a wholly new module, a new docs
# page, an unmotivated `feat` with no linked issue, and anything touching
# LLM/server/provider routing or auth. A PR triggering none of these — and
# otherwise clean on CI, AI review, Greptile, and human threads — is eligible
# regardless of which directory it touches. Every other repo's
# classify_category call is untouched by this block.
_GPTME_CORE_REPO = "gptme/gptme"
_SPEC_LIKE_DOC_REASON = "Touches spec-like documentation requiring human review"

# A newly *added* .py file at most one subdirectory below gptme/ — deep
# enough to catch a new subpackage module (gptme/hooks/guardrails.py,
# gptme#3695) as well as a bare top-level one (gptme/error_hintkit.py,
# gptme#3706), shallow enough that it doesn't also match a test file three
# levels down (gptme/hooks/tests/test_x.py — is_test_file already excludes
# those, but the depth bound keeps this detector's own intent legible).
_GPTME_CORE_NEW_MODULE_RE = re.compile(r"^gptme/(?:[^/]+/)?[^/]+\.py$")
# A dataclass-style attribute declaration added inside gptme/config/ — how
# gptme declares its config schema (gptme/config/models.py: `field_name: Type
# = field(...)` at class scope, indented). Matched against the added line's
# *own* indentation, so a top-level statement (import, function def) does not
# false-positive.
_GPTME_CORE_CONFIG_FIELD_RE = re.compile(r"^\s{4,}[A-Za-z_][A-Za-z0-9_]*\s*:\s*\S")
_GPTME_CORE_ISSUE_REF_RE = re.compile(r"#\d+")
# gptme/llm/ (model calls), gptme/server/ (HTTP surface + auth), gptme/oauth/
# and gptme/credentials.py (auth), gptme/providers/ and gptme/cli/auth.py
# (provider routing / auth). Generic auth/oauth keyword matching already
# exists in is_sensitive_path and still applies everywhere; this list adds
# the LLM/server/provider-routing surface that keyword isn't aimed at.
_GPTME_CORE_SENSITIVE_SURFACE_PREFIXES = (
    "gptme/llm/",
    "gptme/server/",
    "gptme/providers/",
    "gptme/oauth/",
    "gptme/credentials.py",
    "gptme/cli/auth.py",
)


def _iter_json_documents(text: str) -> Iterator[Any]:
    """Yield successive JSON values from paginated compact API/jq output.

    `gh api --paginate --jq` concatenates one JSON value per page/item without
    a guaranteed separator (usually newlines, but not contractually so), so
    this walks the text with a raw decoder instead of splitting on lines.
    """
    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    while idx < n:
        while idx < n and text[idx].isspace():
            idx += 1
        if idx >= n:
            break
        try:
            val, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            break
        yield val
        idx = end


def _fetch_pr_file_shapes(repo: str, number: int) -> list[dict[str, Any]]:
    """Per-file status + patch text, for the gptme/gptme diff-shape detectors only.

    Separate from `_fetch_pr_files` (which only needs `.filename`, used by
    every other repo's category classification via classify_category): patch
    text is the bulk of the file-list payload, so fetching it is gated to the
    one repo that needs it, and only reached once classify_category's
    replacement for gptme/gptme has ruled out the cheaper sensitive/bot-
    config/spec-doc hard stops.
    """
    try:
        result = subprocess.run(
            [
                "gh",
                "api",
                f"repos/{repo}/pulls/{number}/files",
                "--paginate",
                "--jq",
                ".[] | {path: .filename, previous_path: .previous_filename, "
                "status: .status, patch: .patch, additions: .additions}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if result.returncode != 0:
        return []
    return [doc for doc in _iter_json_documents(result.stdout) if isinstance(doc, dict)]


def _fetch_pr_file_totals(repo: str, number: int) -> dict[str, int] | None:
    """Independent PR totals for the diff-shape completeness check.

    The `pulls/{number}/files` listing is capped at 3000 entries, so comparing
    the shape read to `files` (same capped endpoint) cannot prove completeness.
    The PR object's own `changedFiles` and `additions` are computed from the
    full diff. Returns None when either total is unavailable; callers must
    treat that as an incomplete read.
    """
    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "changedFiles,additions",
                "--jq",
                "{changed_files: .changedFiles, additions: .additions}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    try:
        totals = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(totals, dict):
        return None
    # `type(...) is int`, not isinstance: JSON true/false decode to bool, which
    # is an int subclass and would slip through as 0/1.
    if not all(type(totals.get(key)) is int for key in ("changed_files", "additions")):
        return None
    return cast("dict[str, int]", totals)


def _gptme_core_shapes_cover_files(
    file_shapes: list[dict[str, Any]],
    files: list[str],
    totals: dict[str, int] | None,
) -> bool:
    """True when the shape read provably covers exactly the changed files.

    `_fetch_pr_file_shapes` returns [] on a timeout or a non-zero `gh api`
    exit, and a partially decoded paginated response truncates the list. The
    per-file diff-shape detectors can only see the shapes they were given, so
    an empty or short read would otherwise leave the sensitive-surface checks
    with nothing to inspect and the PR eligible on diff shape (fail open).

    `files` and `file_shapes` come from the same capped `pulls/files` listing,
    so matching them proves nothing on its own: a PR over GitHub's 3000-file
    cap truncates both at the same point. `totals` comes from the PR object
    (`changedFiles`, `additions`), which is computed from the full diff. The
    file count catches a capped listing; the added-line sum catches the case
    where GitHub caps that count too, because the truncated shapes cannot
    account for every added line. Unknown or mismatched totals refuse.

    Residual gap, accepted: a capped tail made only of zero-addition entries
    (pure deletions, content-free renames, empty files) contributes 0 to both
    sides, so it stays undetectable from these totals. No API field proves that
    class of completeness; the gate errs closed everywhere it can.
    """
    if not totals:
        return False
    shape_paths = {
        str(shape.get("path", "")).replace("\\", "/").removeprefix("./")
        for shape in file_shapes
    }
    changed = {path.replace("\\", "/").removeprefix("./") for path in files}
    additions_values = [shape.get("additions") for shape in file_shapes]
    if any(value is not None and type(value) is not int for value in additions_values):
        # A malformed field means the shape read is not provably complete:
        # fail closed instead of crashing evaluate_pr with a ValueError.
        # `type(...) is int`, not isinstance: a JSON bool would sum as 0/1.
        return False
    shape_additions = sum(value or 0 for value in additions_values)
    return (
        totals["changed_files"] == len(files) == len(file_shapes)
        and shape_paths == changed
        and shape_additions == totals["additions"]
    )


# Reason prefixes marking a diff-shape completeness refusal. Unlike
# path/category policy refusals, these must never be waived (tier-0 waiver
# or operator approval): they exist so the patch-reading detectors cannot be
# silently skipped on an incomplete read.
GPTME_CORE_COMPLETENESS_REASON_PREFIXES = (
    "Could not read the complete PR diff shape",
    "GitHub omitted the patch for",
)


def _split_completeness_reasons(
    reasons: list[str],
) -> tuple[list[str], list[str]]:
    """Split completeness refusals (never waivable) from policy refusals."""
    completeness = [
        reason
        for reason in reasons
        if reason.startswith(GPTME_CORE_COMPLETENESS_REASON_PREFIXES)
    ]
    policy = [reason for reason in reasons if reason not in completeness]
    return completeness, policy


def _gptme_core_unread_patches(file_shapes: list[dict[str, Any]]) -> list[str]:
    """Paths whose added lines the patch-reading detectors need but cannot see.

    GitHub omits `patch` for oversized diffs while still listing the file. Only
    the CLI-flag (Python) and config-key (gptme/config/) detectors read patch
    text, so an omitted lockfile or asset diff does not matter. `additions == 0`
    (deletion, pure rename, empty file, binary) leaves nothing to read; an
    unknown count does not.
    """
    unread = []
    for shape in file_shapes:
        path = str(shape.get("path", "")).replace("\\", "/").removeprefix("./")
        if (
            (path.endswith(".py") or path.startswith("gptme/config/"))
            and not isinstance(shape.get("patch"), str)
            and shape.get("additions") != 0
        ):
            unread.append(path)
    return sorted(unread)


def _pr_diff_proves_no_gitlinks(repo: str, number: int, file_count: int) -> bool:
    """Use Git mode headers, not quoted pointer text, to exclude gitlinks.

    Only needed for ambiguous patches containing full pointer lines. The files
    API omits modes; the raw diff supplies them. Unknown or incomplete mode
    evidence must not open the substitution path.
    """
    diff = run_gh_checked(
        [
            "api",
            f"repos/{repo}/pulls/{number}",
            "-H",
            "Accept: application/vnd.github.diff",
        ]
    )
    if not diff:
        return False
    sections = re.split(r"(?m)^diff --git ", diff)[1:]
    if len(sections) != file_count:
        return False
    for section in sections:
        headers = section.split("\n@@", 1)[0]
        modes = re.findall(
            r"(?m)^(?:index [0-9a-f]+\.\.[0-9a-f]+ |"
            r"(?:old|new|deleted file|new file) mode )([0-7]{6})$",
            headers,
        )
        if not modes or any(
            mode not in {"100644", "100755", "120000"} for mode in modes
        ):
            return False
    return True


def _gptme_core_added_lines(patch: str | None) -> list[str]:
    """Added (`+`-prefixed, non-hunk-header) lines of a unified diff patch."""
    if not patch:
        return []
    return [
        line[1:]
        for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]


def gptme_core_route_to_erik_reasons(
    title: str,
    body: str,
    file_shapes: list[dict[str, Any]],
    verbatim_pages: Collection[str] = (),
) -> list[str]:
    """Diff-shape checks that route a gptme/gptme PR to Erik.

    Each reason quotes, in one clause, the cluster of Erik's block reasons it
    encodes (workspace brain repo,
    knowledge/strategic/2026-09-07-auto-merge-analysis.md §3). Returns an
    empty list when none of the shapes are present — evaluate_pr then treats
    the PR as eligible on diff shape, regardless of which directory it
    touches (subject to CI/AI-review/Greptile/human-thread checks elsewhere).
    """
    reasons: list[str] = []

    new_click_surface: set[str] = set()
    new_cli_files: set[str] = set()
    new_config_keys: set[str] = set()
    new_modules: set[str] = set()
    new_docs_pages: set[str] = set()

    for entry in file_shapes:
        path = str(entry.get("path", "")).replace("\\", "/").removeprefix("./")
        status = entry.get("status", "")
        added_lines = _gptme_core_added_lines(cast("str | None", entry.get("patch")))

        if status == "added" and path.startswith("gptme/cli/"):
            new_cli_files.add(path)
        # A test that builds a throwaway Click command to exercise the real
        # ``--tools`` option type is not new CLI surface. Only product code
        # counts, same exclusion the new-module rule below applies.
        if not is_test_file(path) and any(
            "@click.option(" in line or "@click.command(" in line
            for line in added_lines
        ):
            new_click_surface.add(path)
        if path.startswith("gptme/config/") and any(
            _GPTME_CORE_CONFIG_FIELD_RE.match(line) for line in added_lines
        ):
            new_config_keys.add(path)
        if (
            status == "added"
            and not is_test_file(path)
            and _GPTME_CORE_NEW_MODULE_RE.match(path)
        ):
            new_modules.add(path)
        if (
            status == "added"
            and path.startswith("docs/")
            and path not in verbatim_pages
        ):
            new_docs_pages.add(path)

    if new_click_surface or new_cli_files:
        reasons.append(
            "New CLI surface ("
            + ", ".join(sorted(new_click_surface | new_cli_files))
            + "): Erik — \"I don't like adding a whole set of --arguments to "
            "the default gptme CLI\" / \"can't justify a whole 'nother CLI "
            'flag" (auto-merge-analysis §3 cluster 4, e.g. gptme#3209, #3296)'
        )
    if new_config_keys:
        reasons.append(
            "New config schema key ("
            + ", ".join(sorted(new_config_keys))
            + "): core config surface is Erik's call, same cluster as new CLI "
            "flags (auto-merge-analysis §3 cluster 4)"
        )
    if new_modules:
        reasons.append(
            "New module under gptme/ ("
            + ", ".join(sorted(new_modules))
            + "): Erik — public-surface proliferation and naming/placement is "
            "his taste to set (auto-merge-analysis §3 cluster 4, e.g. #3529 "
            "\"'harness' is kinda vague\")"
        )
    if new_docs_pages:
        reasons.append(
            "New docs page under docs/ ("
            + ", ".join(sorted(new_docs_pages))
            + "): Erik has flagged duplicate/misplaced doc pages before "
            "(auto-merge-analysis §3 cluster 4, e.g. #3178)"
        )

    normalized_title = title.strip()
    if re.match(r"(?i)^feat[:(]", normalized_title):
        if not _GPTME_CORE_ISSUE_REF_RE.search(title) and not (
            body and _GPTME_CORE_ISSUE_REF_RE.search(body)
        ):
            reasons.append(
                "feat: title with no #issue reference in title or body: Erik — "
                '"Idk if this is an actually useful feature" / "kinda low '
                'value" (auto-merge-analysis §3 cluster 5, e.g. gptme#2836, '
                "#2979)"
            )

    touched = {
        str(entry.get(key) or "").replace("\\", "/").removeprefix("./")
        for entry in file_shapes
        for key in ("path", "previous_path")
    }
    sensitive_surface = sorted(
        path
        for path in touched
        if path.startswith(_GPTME_CORE_SENSITIVE_SURFACE_PREFIXES)
    )
    if sensitive_surface:
        reasons.append(
            "Touches gptme/llm/, gptme/server/, auth, or provider routing ("
            + ", ".join(sensitive_surface)
            + '): Erik — "avoid making too much auth cloud-specific"; silent '
            "auth/provider misrouting is exactly this class (auto-merge-"
            "analysis §3 cluster 3, e.g. gptme#2820, #2901)"
        )

    return reasons


# --- gptme/gptme-contrib: placement rule + segment-matched sensitive paths +
# spec-doc waiver ---
#
# knowledge/strategic/2026-09-07-auto-merge-analysis.md §3 cluster 2 / §5
# policy table, T2. Composes with the gptme/gptme diff-shape detectors
# (gptme_core_route_to_erik_reasons, contrib#1626) — same idea (route on diff
# SHAPE, not just path category), different repo, disjoint helper names so
# both additions can land and be reverted independently.
#
# Erik's actual block reasons in contrib, verbatim: contrib#1088 "Bob
# shouldn't have his configuration in gptme-contrib"; #1250 "state belongs in
# brain, not contrib"; #1325/#1428 "better placed in docs (core)" / "the
# `knowledge` top-level directory shouldn't exist" — a brand-new top-level
# directory; #1219 "please don't re-implement prior art (gptme-rag)" —
# gptme-wisdom-mcp added indexer.py/mcp_server.py, basenames that already
# exist under packages/gptme-rag/src/. classify_category cannot see any of
# this from path category alone (packages/**, scripts/** are already-allowed
# categories) — it needs the diff SHAPE: is this an EXISTING package/dir, or
# a new one / one colliding with a package that already implements this?
_GPTME_CONTRIB_REPO = "gptme/gptme-contrib"

# Categories a category waiver can assign to a gptme-contrib PR. Each one clears
# a placement/category refusal, which is the precondition that otherwise routes
# the PR through the agent-literal detector — so the hold is re-checked for them.
_CONTRIB_WAIVED_CATEGORIES = frozenset(
    {"epic-slice", "operator-approved", "merge-policy-tier-0"}
)

# Bare word literals, not substrings — "erik" must not fire on a variable
# named "erikson_score" (custom, not \b: \w treats "_" as a word char, so a
# plain \b boundary would MISS "BOB_SPECIFIC_WEIGHT" — snake_case identifiers
# are exactly where an agent-name literal shows up in code). Case-insensitive:
# agent names show up both as bare identifiers (bob_config = ...) and
# capitalized prose/log strings.
_CONTRIB_AGENT_LITERAL_RE = re.compile(
    r"(?<![A-Za-z0-9])(bob|alice|gordon|sven|erik)(?![A-Za-z0-9])", re.IGNORECASE
)


# Positive allowlist for the doc exemption. Much of the prose in this repo is
# loaded into agent context (SKILL.md, lessons, AGENTS.md, prompt templates,
# packaged resources), so a doc extension alone does not make a file inert.
_CONTRIB_HUMAN_DOC_STEMS = frozenset({"readme", "changelog", "contributing"})
_CONTRIB_RUNTIME_PROSE_DIRS = frozenset({"src", "skills", "lessons"})
_CONTRIB_AGENT_INSTRUCTION_NAMES = frozenset({"agents.md", "claude.md"})


def _contrib_is_human_doc(path: str) -> bool:
    """Whether a normalized path is documentation that no agent runtime loads.

    Only READMEs, changelogs, contributing guides and files under ``docs/``
    qualify. Everything else, including unrecognised layouts, stays scanned.
    """
    if not is_doc_file(path):
        return False
    *dirs, name = path.split("/")
    if _CONTRIB_RUNTIME_PROSE_DIRS.intersection(dirs):
        return False
    if name.lower() in _CONTRIB_AGENT_INSTRUCTION_NAMES:
        return False
    return Path(name).stem.lower() in _CONTRIB_HUMAN_DOC_STEMS or "docs" in dirs


def _contrib_repo_root() -> Path:
    """Repo root for the gptme-contrib checkout this script itself lives in.

    self-merge-check.py is at <repo>/scripts/github/self-merge-check.py, so
    two parents up is the repo root — whether that's a standalone
    gptme-contrib checkout or, as in Bob's workspace, the `gptme-contrib`
    subdirectory the brain-local wrapper loads this module from.
    """
    return Path(__file__).resolve().parents[2]


@cache
def _contrib_known_top_level_entries() -> frozenset[str]:
    """Non-hidden top-level directory/file names already in the repo tree.

    Cached for the process lifetime — the checked-out tree does not change
    between PR evaluations in one run. Reflects whatever commit is checked
    out locally (normally close to origin/master); a directory added by a PR
    that has ALREADY merged since the last checkout update would read as
    "new" for one stale cycle, which only makes the placement gate
    conservative (routes to Erik), never lets a genuinely new top-level dir
    through unrouted.
    """
    root = _contrib_repo_root()
    try:
        return frozenset(p.name for p in root.iterdir() if not p.name.startswith("."))
    except OSError:
        return frozenset()


@cache
def _contrib_known_package_names() -> frozenset[str]:
    packages_dir = _contrib_repo_root() / "packages"
    try:
        return frozenset(p.name for p in packages_dir.iterdir() if p.is_dir())
    except OSError:
        return frozenset()


# Basenames too generic/boilerplate to signal real API overlap — nearly every
# package legitimately has an __init__.py or a cli.py entrypoint, so treating
# those as collisions would route almost every new package to Erik and defeat
# the point of the rule. Anything else repeated across packages/*/src is a
# much stronger signal (gptme-wisdom-mcp's indexer.py/mcp_server.py exactly
# duplicating gptme-rag's).
_CONTRIB_COLLISION_BASENAME_DENYLIST = frozenset(
    {
        "__init__.py",
        "__main__.py",
        "conftest.py",
        "py.typed",
        "cli.py",
        "config.py",
        "types.py",
        "utils.py",
        "constants.py",
        "models.py",
        "exceptions.py",
        "settings.py",
        "review.py",
    }
)


@cache
def _contrib_existing_src_basenames() -> dict[str, frozenset[str]]:
    """basename -> package names already using it, under packages/*/src/**.

    Cached for the process lifetime, same staleness tradeoff as
    _contrib_known_top_level_entries.
    """
    index: dict[str, set[str]] = {}
    packages_dir = _contrib_repo_root() / "packages"
    try:
        package_dirs = [p for p in packages_dir.iterdir() if p.is_dir()]
    except OSError:
        return {}
    for pkg_dir in package_dirs:
        src_dir = pkg_dir / "src"
        if not src_dir.is_dir():
            continue
        for f in src_dir.rglob("*.py"):
            if f.name in _CONTRIB_COLLISION_BASENAME_DENYLIST:
                continue
            index.setdefault(f.name, set()).add(pkg_dir.name)
    return {name: frozenset(pkgs) for name, pkgs in index.items()}


def _contrib_normalize(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def _contrib_new_top_level_dirs(paths: list[str]) -> list[str]:
    known = _contrib_known_top_level_entries()
    new_dirs: set[str] = set()
    for raw in paths:
        normalized = _contrib_normalize(raw)
        if "/" not in normalized:
            continue  # a new top-level FILE, not a new top-level DIRECTORY
        top = normalized.split("/", 1)[0]
        if top.startswith("."):
            continue
        if top not in known:
            new_dirs.add(top)
    return sorted(new_dirs)


def _contrib_new_packages(paths: list[str]) -> list[str]:
    known = _contrib_known_package_names()
    new_pkgs: set[str] = set()
    for raw in paths:
        normalized = _contrib_normalize(raw)
        parts = normalized.split("/")
        # len >= 3: packages/<name>/<something> — a file directly at
        # packages/<name> with nothing nested (len == 2, e.g. a loose
        # "packages/README.md") is not a package directory at all.
        if len(parts) >= 3 and parts[0] == "packages" and parts[1] not in known:
            new_pkgs.add(parts[1])
    return sorted(new_pkgs)


def _contrib_state_writes(paths: list[str]) -> list[str]:
    return sorted(
        {
            _contrib_normalize(p)
            for p in paths
            if _contrib_normalize(p).startswith("state/")
        }
    )


def _contrib_basename_collisions(
    paths: list[str],
    previous_paths: Sequence[str] = (),
    modified_paths: Collection[str] = (),
) -> dict[str, frozenset[str]]:
    """basename -> OTHER packages already using it, for new files this PR adds.

    Scoped to packages/<name>/src/**/*.py so a same-named test fixture or
    script (packages/<name>/tests/indexer.py) does not trip this — those live
    outside src/ and aren't the package's public API.

    Files that already exist in this package are modifications, not new
    modules, and are skipped. The Erik block is "please don't re-implement
    prior art" — touching a file already in this package is maintenance.
    Observed false positive: gptme-contrib#1636 adding 6 lines to
    gptme-voice's existing realtime/server.py, which also exists in
    gptme-dashboard.

    ``previous_paths`` are rename sources. A cross-package move adds the file
    in its new package while the checker's own checkout still holds the
    to-be-deleted copy in the old one, so the destination collided with a file
    the same PR removes. Ignore a package whose copy of this basename is being
    renamed away by this PR (contrib#2655 moving merge_policy.py from
    gptme-contrib-lib to gptme-review). A remaining copy in any other package
    still collides.

    ``modified_paths`` are files the PR lists with status modified/changed.
    The PR's own file list is authoritative: the checker's checkout can lag
    master, so a file added by an already-merged PR (contrib#2836's
    remote.py, edited again by #2839) is absent from the checkout and would
    read as new. A modified file is maintenance, never a new module.
    """
    existing = _contrib_existing_src_basenames()
    modified = {_contrib_normalize(p) for p in modified_paths}
    root = _contrib_repo_root()
    removed_pkgs_by_basename: dict[str, set[str]] = {}
    for raw in previous_paths:
        parts = _contrib_normalize(raw).split("/")
        if (
            len(parts) >= 4
            and parts[0] == "packages"
            and parts[2] == "src"
            and parts[-1].endswith(".py")
        ):
            removed_pkgs_by_basename.setdefault(parts[-1], set()).add(parts[1])
    collisions: dict[str, set[str]] = {}
    for raw in paths:
        normalized = _contrib_normalize(raw)
        parts = normalized.split("/")
        if (
            len(parts) < 4
            or parts[0] != "packages"
            or parts[2] != "src"
            or not normalized.endswith(".py")
        ):
            continue
        basename = parts[-1]
        if basename in _CONTRIB_COLLISION_BASENAME_DENYLIST:
            continue
        # Existing same-package file = modification, not a new module.
        if normalized in modified or (root / normalized).is_file():
            continue
        pkg_name = parts[1]
        other_pkgs = (
            existing.get(basename, frozenset())
            - {pkg_name}
            - removed_pkgs_by_basename.get(basename, set())
        )
        if other_pkgs:
            collisions.setdefault(basename, set()).update(other_pkgs)
    return {name: frozenset(pkgs) for name, pkgs in collisions.items()}


def _contrib_spec_doc_waived(doc_path: str, all_paths: list[str]) -> bool:
    """Whether a spec-like doc's own hard stop is waived for this PR.

    Mirror table (auto-merge-analysis §5): "Spec-like doc requires human
    review | 1 (#1576, 73 identical refusals) | Yes when the doc lives inside
    a package the same PR implements." contrib#1576 touched root README.md
    (SPEC_LIKE_DOCS) purely to register two packages it also implemented
    end-to-end in the same diff (gptme-body-protocol, gptme-voice) — Erik
    merged it untouched. The waiver requires at least one OTHER changed file
    in this PR to live under packages/ (real implementation work, not a
    doc-only edit) — a doc-only PR touching README.md/ARCHITECTURE.md/etc.
    with nothing else still routes to Erik.
    """
    return any(
        _contrib_normalize(p).startswith("packages/") and p != doc_path
        for p in all_paths
    )


def _contrib_placement_route_reasons(
    paths: list[str],
    previous_paths: Sequence[str] = (),
    modified_paths: Collection[str] = (),
) -> list[str]:
    """Path-shape checks that route a gptme-contrib PR to Erik.

    Each fired reason quotes, in one clause, the corpus cluster it encodes
    (auto-merge-analysis §3 cluster 2 — "wrong home / re-implementing prior
    art", the one placement class Erik actually blocks on in contrib).
    Returns an empty list when none of the shapes are present.
    """
    reasons: list[str] = []

    new_dirs = _contrib_new_top_level_dirs(paths)
    if new_dirs:
        reasons.append(
            "New top-level directory ("
            + ", ".join(new_dirs)
            + "): Erik — \"the `knowledge` top-level directory shouldn't "
            'exist" / "better placed in docs (core)" (auto-merge-analysis §3 '
            "cluster 2, e.g. contrib#1325 cookbook/, #1428 knowledge/)"
        )

    new_pkgs = _contrib_new_packages(paths)
    if new_pkgs:
        reasons.append(
            "New packages/<name>/ ("
            + ", ".join(new_pkgs)
            + "): a brand-new package is exactly the placement decision Erik "
            "reserves for himself, same cluster as the top-level-dir case "
            "(auto-merge-analysis §3 cluster 2)"
        )

    state_writes = _contrib_state_writes(paths)
    if state_writes:
        reasons.append(
            "Writes under state/ ("
            + ", ".join(state_writes)
            + '): Erik — "state belongs in brain, not contrib" '
            "(auto-merge-analysis §3 cluster 2, contrib#1250)"
        )

    collisions = _contrib_basename_collisions(paths, previous_paths, modified_paths)
    if collisions:
        detail = "; ".join(
            f"{basename} also in {', '.join(sorted(pkgs))}"
            for basename, pkgs in sorted(collisions.items())
        )
        reasons.append(
            "New module basename collides with an existing package under "
            "packages/*/src (" + detail + "): Erik — \"please don't "
            're-implement prior art" (auto-merge-analysis §3 cluster 2, '
            "contrib#1219 gptme-wisdom-mcp/indexer.py + mcp_server.py "
            "duplicating gptme-rag's)"
        )

    return reasons


def _contrib_iter_json_documents(text: str) -> Iterator[Any]:
    """Yield successive JSON values from paginated compact API/jq output.

    Same technique as pm_dispatch_recovery.py's helper of the same name and
    contrib#1626's gptme-core diff-shape detector — kept as a distinct copy
    here (rather than importing that one) so the two additions stay
    independent and can land/revert separately.
    """
    decoder = json.JSONDecoder()
    idx = 0
    n = len(text)
    while idx < n:
        while idx < n and text[idx].isspace():
            idx += 1
        if idx >= n:
            break
        try:
            val, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            break
        yield val
        idx = end


def _fetch_contrib_pr_file_shapes(repo: str, number: int) -> list[dict[str, Any]]:
    """Per-file status + patch text, for the agent-literal detector only.

    Gated behind the cheaper path-only placement checks in evaluate_pr — only
    reached once those (and the rest of contrib_classify_category) have
    already left the PR otherwise eligible, so an ordinary internal-tooling
    PR costs no extra API call.
    """
    try:
        result = subprocess.run(
            [
                "gh",
                "api",
                f"repos/{repo}/pulls/{number}/files",
                "--paginate",
                "--jq",
                ".[] | {path: .filename, status: .status, patch: .patch}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if result.returncode != 0:
        return []
    return [
        doc
        for doc in _contrib_iter_json_documents(result.stdout)
        if isinstance(doc, dict)
    ]


def _contrib_added_lines(patch: str | None) -> list[str]:
    """Added (`+`-prefixed, non-hunk-header) lines of a unified diff patch."""
    if not patch:
        return []
    return [
        line[1:]
        for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]


def contrib_agent_literal_reasons(file_shapes: list[dict[str, Any]]) -> list[str]:
    """Agent-name literals added outside tests and human docs route to Erik.

    Erik — "Bob shouldn't have his configuration in gptme-contrib"
    (auto-merge-analysis §3 cluster 2, contrib#1088). Test fixtures
    legitimately reference agent names (e.g. testing attribution logic), so
    is_test_file() paths are excluded — same segment-not-substring reasoning
    as the sensitive-path keyword-scan fix in is_sensitive_path.
    """
    hits: dict[str, set[str]] = {}
    for entry in file_shapes:
        path = _contrib_normalize(str(entry.get("path", "")))
        if is_test_file(path) or _contrib_is_human_doc(path):
            continue
        for line in _contrib_added_lines(cast("str | None", entry.get("patch"))):
            # Scan source lines regardless of prefix: even '#' can be runtime
            # prompt content inside a multiline string, not a comment.
            for match in _CONTRIB_AGENT_LITERAL_RE.finditer(line):
                hits.setdefault(match.group(1).lower(), set()).add(path)
    if not hits:
        return []
    detail = "; ".join(
        f'"{name}" in {", ".join(sorted(files))}'
        for name, files in sorted(hits.items())
    )
    return [
        "Agent-name literal in non-test code ("
        + detail
        + "): Erik — \"Bob shouldn't have his configuration in "
        'gptme-contrib" (auto-merge-analysis §3 cluster 2, contrib#1088)'
    ]


def contrib_classify_category(
    paths: list[str],
    repo: str,
    previous_paths: Sequence[str] = (),
    modified_paths: Collection[str] = (),
) -> tuple[str | None, list[str]]:
    """gptme-contrib override: classify_category's hard stops plus placement.

    Delegates the remaining "what category shape is this" labeling to the
    canonical classify_category (test-only / internal-tooling / mixed-allowed
    / ...) unchanged — only two things differ from it here, both documented
    in auto-merge-analysis.md §5 T2: (1) the spec-like-doc hard stop is
    waived when the doc is paired with real package work in the same PR, and
    (2) the new placement-rule hard stop below, which classify_category has
    no way to express (packages/**, scripts/** are already-allowed
    categories; the placement rule blocks a SUBSET of an allowed category by
    diff shape, not by path). The keyword-based sensitive-path fix
    (segment-, not substring-, matched) lives in is_sensitive_path itself, so
    it applies to every repo, not just this one.

    ``previous_paths`` (rename sources) face the hard stops and the category
    check. The placement rule and the spec-doc waiver look at ``paths`` only:
    a source places nothing new, and a moved-away spec doc is never waived.
    """
    if not paths:
        return None, ["PR has no changed files"]

    touched = [*paths, *previous_paths]
    repo_path_allowlist = _get_repo_path_allowlist()
    if any(
        is_sensitive_path(p)
        and not is_repo_allowlisted_path(p, repo, repo_path_allowlist)
        for p in touched
    ):
        return None, ["Touches sensitive/security/infra paths"]

    if any(is_bot_config(p) for p in touched):
        return None, ["Bot/CI config changes require human review under current policy"]

    placement_reasons = _contrib_placement_route_reasons(
        paths, previous_paths, modified_paths
    )
    if placement_reasons:
        return None, placement_reasons

    waived_docs = {
        p
        for p in paths
        if is_doc_file(p) and is_spec_like_doc(p) and _contrib_spec_doc_waived(p, paths)
    }
    unwaived_spec_docs = [
        p
        for p in touched
        if is_doc_file(p) and is_spec_like_doc(p) and p not in waived_docs
    ]
    if unwaived_spec_docs:
        return None, ["Touches spec-like documentation requiring human review"]

    remaining = [p for p in touched if p not in waived_docs]
    if not remaining:
        return "docs-only", []
    category, reasons = classify_category(remaining, repo=repo)
    if category is None:
        return None, reasons
    if waived_docs:
        category = f"{category}+spec-doc-waived"
    return category, reasons


def _check_workspace_repo(
    repo: str, workspace_repos: list[str] | None
) -> tuple[list[str], list[str]]:
    """Evaluate the cross-repo policy against a PR's repo.

    Returns a ``(reasons, warnings)`` pair. ``reasons`` disqualify the PR from
    self-merge; ``warnings`` are informational only.

    Semantics:
    - ``workspace_repos is None``  → detection failed, disqualify (we cannot
      tell whether the PR is cross-repo)
    - ``workspace_repos == []``    → explicit opt-out, emit a warning but do
      not disqualify on cross-repo grounds
    - ``repo in workspace_repos``  → allowlisted, no reasons or warnings
    - otherwise                    → cross-repo, disqualify
    """
    if workspace_repos is None:
        return (
            [
                "Workspace repo could not be auto-detected; cross-repo restriction cannot be "
                "enforced. Pass --workspace-repo or set WORKSPACE_REPO (use '' to opt out)."
            ],
            [],
        )
    if not workspace_repos:
        return (
            [],
            [
                "Workspace repo check disabled via WORKSPACE_REPO='' or --workspace-repo ''; "
                "cross-repo restriction is not enforced."
            ],
        )
    if repo not in workspace_repos:
        allowed = ", ".join(workspace_repos)
        return (
            [
                f"Cross-repo PR ({repo}) is not in allowed workspace repos: {allowed}. "
                "Clear WORKSPACE_REPO or add this repo to the allowlist."
            ],
            [],
        )
    return [], []


def _fetch_greptile_summary_signal(repo: str, pr_number: int) -> dict[str, Any]:
    """Read score and reviewed commit from one summary-evaluator response."""
    signal = Path(__file__).with_name("greptile-merge-signal.py")
    if not signal.exists():
        return {}
    try:
        env = os.environ.copy()
        env.pop("GREPTILE_MERGE_SIGNAL_DISABLED", None)
        proc = subprocess.run(
            [sys.executable, str(signal), "--repo", repo, str(pr_number)],
            capture_output=True,
            env=env,
            text=True,
            timeout=30,
        )
        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def greptile_summary_score(
    repo: str, pr_number: int, *, summary_signal: dict[str, Any] | None = None
) -> int | None:
    """Latest Greptile summary score via the shared greptile-merge-signal evaluator.

    Returns the parsed score (0-5), or None if Greptile posted no parseable summary score.

    Note on env-var precedence: this function only extracts the raw score from the
    subprocess JSON. The floor comparison uses SELF_MERGE_MIN_GREPTILE_SCORE (parsed
    by _parse_self_merge_min_greptile_score). The subprocess's own threshold
    GREPTILE_MERGE_SIGNAL_MIN_SCORE has no effect on the gate — setting it does not
    soften or tighten the floor here.
    """
    data = (
        _fetch_greptile_summary_signal(repo, pr_number)
        if summary_signal is None
        else summary_signal
    )
    score = data.get("score")
    return int(score) if isinstance(score, int) else None


def greptile_summary_reviewed_commit(
    repo: str, pr_number: int, *, summary_signal: dict[str, Any] | None = None
) -> str | None:
    """Head sha named by the latest Greptile summary's "Last reviewed commit" footer.

    Greptile edits its summary comment in place, so the "latest summary" score
    can belong to an older head (gptme/gptme#3656: three commits postdated the
    5/5 a handoff comment then attributed to the new head). This provenance is
    what lets the score floor reject a score for a head the PR no longer has.

    Returns None when the footer is absent or unparseable — older summary
    formats carry no provenance, and the caller must fail open on None.
    """
    data = (
        _fetch_greptile_summary_signal(repo, pr_number)
        if summary_signal is None
        else summary_signal
    )
    reviewed = data.get("reviewed_commit")
    return reviewed if isinstance(reviewed, str) and reviewed else None


# Preserve the two-argument wrapper seams used by callers/tests. Production
# supplies a shared packet; patched readers are never combined into evidence.
_ORIGINAL_GREPTILE_SCORE = greptile_summary_score
_ORIGINAL_GREPTILE_COMMIT = greptile_summary_reviewed_commit


def _greptile_evidence(
    signal: dict[str, Any], head_sha: str, covered: bool | None
) -> dict[str, Any]:
    """Project an already observed summary; never fetch or decide coverage here.

    reviewed_at is the summary comment's update (or creation) timestamp, not a
    proven review-completion time. Trigger causality is not in this response.
    Normalization is deliberately independent of the existing gate's parsers.
    """
    comment_id = signal.get("comment_id")
    score = signal.get("score")
    reviewed = signal.get("reviewed_commit")
    if not (isinstance(reviewed, str) and re.fullmatch(r"[0-9a-fA-F]{7,40}", reviewed)):
        reviewed = None
    valid_head = isinstance(head_sha, str) and bool(
        re.fullmatch(r"[0-9a-fA-F]{7,40}", head_sha)
    )
    match = _sha_matches_head(reviewed, head_sha) if reviewed and valid_head else None
    timestamp = signal.get("reviewed_at")
    if isinstance(timestamp, str):
        try:
            parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                timestamp = None
        except ValueError:
            timestamp = None
    else:
        timestamp = None
    coverage = "unknown"
    if match is not None and covered is not None:
        coverage = ("direct" if match else "carried") if covered else "not_covered"
    return {
        "comment_id": comment_id
        if type(comment_id) is int and comment_id > 0
        else None,
        "score": score if type(score) is int and 0 <= score <= 5 else None,
        "reviewed_commit": reviewed,
        "reviewed_at": timestamp,
        "head_match": match,
        "coverage": coverage,
        "trigger": "unknown",
    }


def _parse_self_merge_min_greptile_score() -> int:
    raw = os.environ.get("SELF_MERGE_MIN_GREPTILE_SCORE", "").strip()
    if not raw:
        return DEFAULT_MIN_GREPTILE_SCORE
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MIN_GREPTILE_SCORE
    if 0 <= value <= 5:
        return value
    return DEFAULT_MIN_GREPTILE_SCORE


_SUBPROJECT_COMMIT_RE = re.compile(r"^([+-])Subproject commit ([0-9a-f]{7,40})$")


def parse_gitmodules(text: str) -> dict[str, str]:
    """Map submodule path → url from a `.gitmodules` body."""
    path_to_url: dict[str, str] = {}
    current_path: str | None = None
    current_url: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[submodule"):
            if current_path and current_url:
                path_to_url[current_path] = current_url
            current_path = None
            current_url = None
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if key == "path":
            current_path = value
        elif key == "url":
            current_url = value
    if current_path and current_url:
        path_to_url[current_path] = current_url
    return path_to_url


def github_repo_from_remote_url(url: str) -> str | None:
    """owner/repo from a GitHub clone URL, or None if it is not GitHub."""
    stripped = url.strip()
    prefixes = (
        "git@github.com:",
        "https://github.com/",
        "http://github.com/",
        "ssh://git@github.com/",
        "git://github.com/",
    )
    rest = None
    for prefix in prefixes:
        if stripped.startswith(prefix):
            rest = stripped[len(prefix) :]
            break
    if rest is None:
        return None
    rest = rest.removesuffix(".git").removesuffix("/")
    parts = rest.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return f"{parts[0]}/{parts[1]}"


def parse_pointer_only_gitlink(
    file_shapes: list[dict[str, Any]],
) -> tuple[str, str] | None:
    """Single 160000 pointer bump → (path, new_sha), else None.

    GitHub's patch for a gitlink is two `Subproject commit` lines. Any other
    added/removed line means this is not pointer-only.
    """
    if len(file_shapes) != 1:
        return None
    entry = file_shapes[0]
    path = str(entry.get("path") or "").replace("\\", "/").removeprefix("./")
    if not path:
        return None
    patch = entry.get("patch")
    if not isinstance(patch, str) or not patch.strip():
        return None
    added: list[str] = []
    removed: list[str] = []
    for line in patch.splitlines():
        if (
            line.startswith("@@")
            or line.startswith("diff ")
            or line.startswith("index ")
            or line.startswith("---")
            or line.startswith("+++")
            or line.startswith("old mode ")
            or line.startswith("new mode ")
        ):
            continue
        match = _SUBPROJECT_COMMIT_RE.match(line)
        if match:
            sha = match.group(2)
            if match.group(1) == "+":
                added.append(sha)
            else:
                removed.append(sha)
            continue
        if line.startswith(("+", "-")):
            return None
    if len(added) != 1 or len(removed) != 1 or added[0] == removed[0]:
        return None
    return path, added[0]


def fetch_gitmodules_text(repo: str) -> str | None:
    return run_gh_checked(
        [
            "api",
            f"repos/{repo}/contents/.gitmodules",
            "-H",
            "Accept: application/vnd.github.raw",
        ]
    )


def commit_has_merged_upstream_pr(upstream_repo: str, sha: str) -> bool | None:
    """Whether *sha* is associated with a merged PR in *upstream_repo*.

    Uses PR association, not `merge-base --is-ancestor`. Squash-merge leaves
    the original SHA unreachable from master, which is the healthy case
    (gptme-cloud#901 / gptme#3742). A branch-only pin with no PR returns
    False (gptme-cloud#898's 9da4505).

    ``None`` means the lookup failed — callers must fail closed.
    """
    raw = run_gh_checked(
        [
            "api",
            f"repos/{upstream_repo}/commits/{sha}/pulls",
            "--jq",
            ".[] | {number, merged_at}",
        ]
    )
    if raw is None:
        return None
    for doc in _iter_json_documents(raw):
        if isinstance(doc, dict) and doc.get("merged_at"):
            return True
    return False


def pointer_only_gitlink_ai_review_waiver(
    *,
    repo: str,
    number: int,
    files: list[str],
    greptile_is_fresh: bool,
    greptile_unresolved: int,
    greptile_score: int | None,
) -> str | None:
    """Waive the AI-review *requirement* for a safe pointer-only gitlink bump.

    Returns a warning string when every condition holds, else None. This does
    not make an abstention count as an AI-review pass — `fetch_ai_review_status`
    still refuses `score: null`. It only stops that refusal from being a
    permanent self-merge block when Greptile + allowlist + merged-upstream-PR
    already cover the bump (gptme-cloud#901 vs #898/#850).
    """
    if not greptile_is_fresh or greptile_unresolved > 0:
        return None
    min_score = _parse_self_merge_min_greptile_score()
    if type(greptile_score) is not int or greptile_score < min_score:
        return None
    if len(files) != 1:
        return None
    path = files[0]
    if not is_repo_allowlisted_path(path, repo):
        return None

    parsed = parse_pointer_only_gitlink(_fetch_pr_file_shapes(repo, number))
    if parsed is None:
        return None
    gitlink_path, new_sha = parsed
    if gitlink_path != path:
        return None

    gitmodules = fetch_gitmodules_text(repo)
    if not gitmodules:
        return None
    url = parse_gitmodules(gitmodules).get(gitlink_path)
    if not url:
        return None
    upstream = github_repo_from_remote_url(url)
    if not upstream:
        return None
    if commit_has_merged_upstream_pr(upstream, new_sha) is not True:
        return None
    return (
        f"AI review waived: pointer-only gitlink {gitlink_path} → {new_sha[:12]} "
        f"backed by a merged {upstream} PR; Greptile {greptile_score}/5 at current head"
    )


# AI-review refusals that mean "no usable verdict at the current head" rather
# than "the reviewer produced a negative verdict". Only these may be replaced
# by an independent, current-head Greptile review (see
# ``greptile_satisfies_ai_review``). ``disposition_shortfall`` (an open P0/P1)
# and both ``invalid_score`` cases are deliberately absent: a positive Greptile
# score must never erase a negative review, and a marker we cannot parse may be
# hiding one. ``lookup_failed`` is absent because "we could not ask" is not
# "the reviewer did not run".
_AI_REVIEW_SUBSTITUTABLE_REFUSALS = frozenset(
    {"absent", "stale", "abstained", "consensus_shortfall"}
)


def greptile_satisfies_ai_review(
    *,
    ai_review: dict[str, Any],
    greptile_is_fresh: bool,
    greptile_unknown: bool,
    greptile_unresolved: int,
    greptile_score: int | None,
) -> str | None:
    """Whether a current-head, clean Greptile review is the machine-review signal.

    Erik's 2026-10-23 standup said routine PRs "just need the Greptile or the AI
    reviewer". The gate only ever implemented the second half as the fallback
    for a *missing* Greptile; a fresh Greptile still had to be accompanied by an
    own-AI-review marker. With the marker absent or one-pass (the reviewer is
    capacity-limited on OpenRouter/subscription), a PR that Greptile had already
    reviewed at the exact head stayed blocked for lack of a second reviewer.
    In the 2026-10-15->23 ledger window 23 Erik-merged PRs were blocked only by
    the missing machine review and 12 of them carried a fresh Greptile 5/5.

    This is an *alternative input*, not a relaxation of any other control:
    CI, author, base/head, category/placement, sensitive paths, human review
    threads, the Greptile floor and the unresolved-thread count are unchanged.
    It cannot fire on a negative own-review verdict (see
    ``_AI_REVIEW_SUBSTITUTABLE_REFUSALS``) and it refuses anything less than a
    current-head review at the configured score floor: stale head, unknown
    provenance, below-floor score or any unresolved thread all keep the PR
    blocked exactly as before.

    Returns a warning string when the substitution applies, else None.
    """
    if ai_review.get("accepted"):
        return None
    refusal = ai_review.get("refusal")
    if refusal not in _AI_REVIEW_SUBSTITUTABLE_REFUSALS:
        return None
    if greptile_unknown or not greptile_is_fresh:
        return None
    if greptile_unresolved > 0:
        return None
    min_score = _parse_self_merge_min_greptile_score()
    if type(greptile_score) is not int or greptile_score < min_score:
        return None
    return (
        f"AI review substituted: Greptile {greptile_score}/5 with no unresolved "
        f"threads covering the current head (AI review refusal: {refusal})"
    )


# The operator's APPROVED review is a human merge authorization (ErikBjare/bob#1471).
# Verify the numeric account id, never the login alone.
_OPERATOR_APPROVERS = {"ErikBjare": 1405370}
# Review states that change a reviewer's verdict; COMMENTED and PENDING do not.
_VERDICT_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


def _operator_latest_verdicts(
    *, repo: str, number: int
) -> dict[str, dict[str, Any]] | None:
    """Return each verified operator's latest verdict review, or None on a failed read.

    The approver identity is checked by login, numeric user id and account
    type, never by login alone. COMMENTED and PENDING reviews are ignored, so
    a later CHANGES_REQUESTED or dismissal replaces an earlier APPROVED.
    """
    raw = run_gh_checked(
        [
            "api",
            f"repos/{repo}/pulls/{number}/reviews",
            "--paginate",
            "--jq",
            ".[] | {id, state, commit_id, user_id: .user.id,"
            " login: .user.login, type: .user.type}",
        ]
    )
    if raw is None:
        return None
    latest: dict[str, dict[str, Any]] = {}
    try:
        for line in raw.splitlines():
            if not line.strip():
                continue
            review = json.loads(line)
            login = review.get("login")
            if (
                login in _OPERATOR_APPROVERS
                and review.get("user_id") == _OPERATOR_APPROVERS[login]
                and review.get("type") == "User"
                and review.get("state") in _VERDICT_REVIEW_STATES
            ):
                # The reviews endpoint lists in submission order.
                latest[login] = review
    except (ValueError, TypeError, AttributeError):
        return None
    return latest


def operator_head_approval_login(
    *, repo: str, number: int, head_sha: str
) -> str | None:
    """Return the operator login whose latest verdict review APPROVED ``head_sha``.

    The review must be APPROVED on ``head_sha`` exactly, so a later
    CHANGES_REQUESTED or dismissal, or any new push, revokes it. A failed or
    malformed API read returns None (fail closed).
    """
    if not head_sha:
        return None
    latest = _operator_latest_verdicts(repo=repo, number=number)
    if latest is None:
        return None
    for approver, review in latest.items():
        if review.get("state") == "APPROVED" and review.get("commit_id") == head_sha:
            return approver
    return None


# ErikBjare/bob#1471 rule 3: an approval followed by review-fix commits still
# authorizes the merge when the delta is small and stays inside the approved
# change. Above this many changed lines the fix is treated as a redesign.
_OPERATOR_FIX_DELTA_MAX_LINES = 150
# The compare API returns at most 300 files; a list this long may be truncated.
_COMPARE_FILES_CAP = 300


def _compare_refs(repo: str, base: str, head: str) -> dict[str, Any] | None:
    raw = run_gh_checked(
        [
            "api",
            f"repos/{repo}/compare/{base}...{head}",
            "--jq",
            "{status, behind_by, commits: [.commits[] | {author: .author.login,"
            " parents: (.parents | length)}], files: [.files[] | {filename,"
            " changes}]}",
        ]
    )
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def operator_fix_only_approval(
    *, repo: str, number: int, head_sha: str, base_ref: str, author: str
) -> tuple[str, str, int] | None:
    """Return ``(login, approved_sha, fix_commits)`` for an approval followed by fixes only.

    The operator's latest verdict must be APPROVED on an earlier commit, and
    every commit since must look like a review fix:

    - the approved commit is an ancestor of head (no rewrite, no force-push);
    - each later commit is authored by ``author`` and is not a merge commit;
    - the later commits only touch files the PR already changed at the
      approved commit, and change at most ``_OPERATOR_FIX_DELTA_MAX_LINES``.

    Any failed API read or unparseable field returns None (fail closed). This
    only extends the path/category waiver; the AI-review requirement and every
    other gate still apply to the new head.
    """
    if not (head_sha and base_ref and author):
        return None
    latest = _operator_latest_verdicts(repo=repo, number=number)
    if not latest:
        return None
    for approver, review in latest.items():
        approved = review.get("commit_id")
        if review.get("state") != "APPROVED" or not approved or approved == head_sha:
            continue
        delta = _compare_refs(repo, approved, head_sha)
        if not delta or delta.get("status") != "ahead" or delta.get("behind_by") != 0:
            continue
        commits = delta.get("commits") or []
        files = delta.get("files") or []
        if not commits or not files or len(files) >= _COMPARE_FILES_CAP:
            continue
        if any(c.get("author") != author or c.get("parents") != 1 for c in commits):
            continue
        changed = [f.get("changes") for f in files]
        if not all(type(n) is int for n in changed):
            continue
        if sum(changed) > _OPERATOR_FIX_DELTA_MAX_LINES:
            continue
        approved_diff = _compare_refs(repo, base_ref, approved)
        approved_files_list = (approved_diff or {}).get("files") or []
        if not approved_files_list or len(approved_files_list) >= _COMPARE_FILES_CAP:
            continue
        approved_files = {f.get("filename") for f in approved_files_list}
        if all(f.get("filename") in approved_files for f in files):
            return approver, approved, len(commits)
    return None


def operator_approval_ai_review_waiver(
    *, repo: str, number: int, head_sha: str
) -> str | None:
    """Waive the AI-review *requirement* when the operator approved the exact head.

    Returns a warning string, else None. Only the machine-review requirement is
    waived: CI, unresolved human threads, mergeability, draft state and the
    sensitive-path stop are evaluated as before.
    """
    login = operator_head_approval_login(repo=repo, number=number, head_sha=head_sha)
    if login is None:
        return None
    return (
        f"AI review waived: {login} approved head {head_sha[:12]} "
        "(operator approval authorizes merge, ErikBjare/bob#1471)"
    )


# Category refusals an operator approval can never waive. These are the
# security/infra stops: a head-bound approval is human review of the change,
# not an exemption from the paths that carry credentials, CI and bot policy.
_OPERATOR_APPROVAL_HARD_STOPS = frozenset(
    {
        "Touches sensitive/security/infra paths",
        "Bot/CI config changes require human review under current policy",
    }
)


def operator_approval_category_waiver(
    reasons: list[str],
    *,
    repo: str,
    number: int,
    head_sha: str,
    base_ref: str = "",
    author: str = "",
) -> tuple[list[str], str | None]:
    """Drop path/category refusals the operator's head-bound approval overrides.

    ErikBjare/bob#1471 phase 2: an APPROVED review on the exact head (or, per
    rule 3, on an earlier commit followed only by small review fixes; see
    ``operator_fix_only_approval``) is merge authorization, so "outside allowed categories", route-to-Erik diff shapes,
    placement rules and spec-like-doc stops no longer block. The reasons in
    ``_OPERATOR_APPROVAL_HARD_STOPS`` always survive. Returns the remaining
    reasons and a warning naming the waiver, or the input unchanged and None.
    The reviews API is read only when something is actually waivable.
    """
    waivable = [r for r in reasons if r not in _OPERATOR_APPROVAL_HARD_STOPS]
    if not waivable:
        return reasons, None
    login = operator_head_approval_login(repo=repo, number=number, head_sha=head_sha)
    if login is not None:
        approval = f"{login} approved head {head_sha[:12]}"
    else:
        fix_only = operator_fix_only_approval(
            repo=repo,
            number=number,
            head_sha=head_sha,
            base_ref=base_ref,
            author=author,
        )
        if fix_only is None:
            return reasons, None
        login, approved, fix_commits = fix_only
        approval = (
            f"{login} approved {approved[:12]}, followed by {fix_commits} "
            f"fix-only commit(s) to {head_sha[:12]}"
        )
    remaining = [r for r in reasons if r in _OPERATOR_APPROVAL_HARD_STOPS]
    warning = (
        f"Path/category policy waived: {approval} "
        f"({len(waivable)} reason(s) overridden, ErikBjare/bob#1471)"
    )
    return remaining, warning


# Category refusals an epic declaration may waive: placement and taste calls
# that Erik makes once for the epic, not per slice. An allowlist, so a reason
# added later (or one this list does not name, such as new CLI surface,
# config/default changes, state/ writes, agent literals or the feature size
# cap) stays a refusal until someone decides otherwise.
_EPIC_WAIVABLE_REASON_PREFIXES = (
    "Files not in any allowed self-merge category:",
    "New top-level directory (",
    "New packages/<name>/ (",
    "New module basename collides",
    "New module under gptme/ (",
    "New docs page under docs/ (",
    "feat: title with no #issue reference",
)

# A deliberate declaration line, not any mention: "unrelated to #2310" must not
# claim the epic. Accepts owner/repo#N, a same-repo #N, or the issue URL.
_EPIC_MARKER_RE = re.compile(
    r"(?im)^[ \t]*epic:[ \t]*"
    r"(?:https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/(?P<url_num>\d+)"
    r"|(?P<repo>[\w.-]+/[\w.-]+)?#(?P<num>\d+))"
    r"[ \t]*\.?[ \t]*\r?$"
)


def declared_epics(body: str, repo: str) -> list[str]:
    """Lowercased ``owner/repo#N`` refs from the PR body's ``Epic:`` lines."""
    refs: list[str] = []
    for match in _EPIC_MARKER_RE.finditer(body or ""):
        ref_repo = match.group("url_repo") or match.group("repo") or repo
        number = match.group("url_num") or match.group("num")
        refs.append(f"{ref_repo}#{number}".lower())
    return refs


def _epic_issue_is_open(ref: str) -> bool:
    """True only for a readable, OPEN issue (not a PR). Any failure is False."""
    owner_repo, number = ref.split("#", 1)
    raw = run_gh_checked(
        [
            "api",
            f"repos/{owner_repo}/issues/{number}",
            "--jq",
            "{state, is_pr: (.pull_request != null)}",
        ]
    )
    if raw is None:
        return False
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    return (
        isinstance(data, dict)
        and data.get("state") == "open"
        and data.get("is_pr") is False
    )


def epic_category_waiver(
    reasons: list[str], *, repo: str, body: str
) -> tuple[list[str], str | None]:
    """Drop placement/category refusals for a slice of an epic Erik set direction on.

    Erik, 2026-11-24: slices of such an epic merge through the gate without
    his per-PR approval, and the per-repo holds still apply. The epic must be
    listed in ``[epics].issues`` of gptme_review/merge_policy.toml (a file
    only a human merge can change), the PR's repo in ``[epics].repos``, the PR
    body must declare it on an ``Epic:`` line, and the issue must be open.
    Only reasons matching ``_EPIC_WAIVABLE_REASON_PREFIXES`` are dropped; the
    AI-review score, CI, threads and every other gate are untouched. Any
    unreadable input fails closed. Returns the remaining reasons and a warning
    naming the waiver, or the input unchanged and None.
    """
    waivable = [r for r in reasons if r.startswith(_EPIC_WAIVABLE_REASON_PREFIXES)]
    if not waivable:
        return reasons, None
    declared = declared_epics(body, repo)
    if not declared:
        return reasons, None
    try:
        policy = merge_policy.load_policy()
    except (OSError, ValueError):
        return reasons, None
    if repo.lower() not in merge_policy.epic_repos(policy):
        return reasons, None
    repos = merge_policy.epic_repos(policy)
    listed = merge_policy.epic_issues(policy)
    # The epic's own repo must be listed too, not just the PR's.
    epic = next(
        (
            ref
            for ref in declared
            if ref in listed
            and ref.split("#", 1)[0] in repos
            and _epic_issue_is_open(ref)
        ),
        None,
    )
    if epic is None:
        return reasons, None
    remaining = [r for r in reasons if r not in waivable]
    warning = (
        f"Path/category policy waived: slice of epic {epic} "
        f"({len(waivable)} reason(s) overridden, merge_policy.toml [epics])"
    )
    return remaining, warning


def fetch_pr_file_changes(
    repo: str, number: int
) -> list[merge_policy.FileChange] | None:
    """Per-file line counts and patches for the merge-policy tier, or None on failure."""
    try:
        result = subprocess.run(
            [
                "gh",
                "api",
                f"repos/{repo}/pulls/{number}/files",
                "--paginate",
                "--jq",
                ".[] | {path: .filename, additions, deletions, patch}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    changes = [
        merge_policy.FileChange(
            path=str(doc.get("path") or ""),
            additions=int(doc.get("additions") or 0),
            deletions=int(doc.get("deletions") or 0),
            patch=doc.get("patch") if isinstance(doc.get("patch"), str) else None,
        )
        for doc in _iter_json_documents(result.stdout)
        if isinstance(doc, dict)
    ]
    # Pagination is necessary but not proof of completeness (GitHub caps files).
    try:
        count = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "changedFiles",
                "--jq",
                ".changedFiles",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        total = int(count.stdout.strip())
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    if (
        count.returncode != 0
        or total != len(changes)
        or len({c.path for c in changes if c.path}) != total
    ):
        return None
    return changes


def path_classifier() -> merge_policy.PathClassifier:
    """This gate's path predicates, as the merge policy's classifier."""
    return cast(
        "merge_policy.PathClassifier",
        SimpleNamespace(
            is_sensitive_path=is_sensitive_path,
            is_lockfile=is_lockfile,
            is_test_file=is_test_file,
            is_doc_file=is_doc_file,
            is_spec_like_doc=is_spec_like_doc,
        ),
    )


def merge_policy_tier_waiver(
    reasons: list[str],
    *,
    repo: str,
    number: int,
    files: list[str],
    previous_paths: Sequence[str] = (),
) -> tuple[list[str], str | None, dict[str, Any] | None]:
    """Drop path/category refusals for a tier-0 PR in a policy rollout repo.

    gptme_review/merge_policy.toml is the shared, Erik-approved tier definition
    (ErikBjare/bob#1480 row 7). Tier 0 only replaces the path/category
    policy; CI, review, thread and author gates are untouched. Outside
    ``[rollout].repos`` nothing is fetched and nothing is waived. Returns the
    remaining reasons, a warning (naming the waiver, or saying the policy could
    not be loaded), and the tier verdict (None when nothing was evaluated).
    """
    try:
        policy = merge_policy.load_policy()
    except (OSError, ValueError) as exc:  # TOMLDecodeError is a ValueError
        # Fail closed, but visibly: a gate checkout whose policy lags or differs
        # from origin/master would otherwise ignore a new rollout repo silently.
        return (
            reasons,
            f"Merge-policy tier not evaluated: {exc} "
            "(update this gptme-contrib checkout to origin/master)",
            None,
        )
    if repo not in merge_policy.rollout_repos(policy):
        return reasons, None, None
    changes = fetch_pr_file_changes(repo, number)
    if changes is None or {c.path for c in changes} != set(files):
        return reasons, None, None
    # A rename source is a touched path too: never tier on the destination alone.
    changes = changes + [merge_policy.FileChange(path=p) for p in previous_paths]
    verdict = merge_policy.assign_tier(changes, policy, path_classifier())
    if verdict.tier != 0 or not reasons:
        return reasons, None, verdict.as_dict()
    warning = (
        f"Path/category policy waived: merge-policy tier 0 "
        f"({verdict.counted_lines} counted lines, {verdict.counted_files} counted "
        f"files; {len(reasons)} reason(s) overridden, gptme_review/merge_policy.toml)"
    )
    return [], warning, verdict.as_dict()


def _gate_authority_reasons(touched: Sequence[str]) -> list[str]:
    """Unconditional human-merge reasons for the merge gate's own authority code.

    Independent of category, allowlist and rollout waivers: SENSITIVE_PATH_PREFIXES
    is a prefix/keyword stop that an allowlist can override, while a change here can
    rewrite the predicate that decides whether a review blocks a merge.
    """
    normalized = [path.lower().replace("\\", "/") for path in touched]
    reasons: list[str] = []
    if any(
        p.startswith("packages/gptme-review/src/gptme_review/merge_policy")
        for p in normalized
    ):
        reasons.append("Merge policy authority changes require human merge")
    if any(
        p.startswith("packages/gptme-review/src/gptme_review/policy")
        for p in normalized
    ):
        reasons.append("Review policy authority changes require human merge")
    # The rest of the package produces the merge evidence itself: review_main.py
    # writes the marker and summary the gate reads, writer.py renders it and
    # file_level_threads.py is merge evidence. An allowlist may waive the
    # sensitive-prefix stop, so hold these unconditionally too (erik, 2026-11-30,
    # matching bob#1650).
    if not reasons and any(
        p.startswith("packages/gptme-review/src/gptme_review/") for p in normalized
    ):
        reasons.append(
            "Review package produces merge evidence; changes require human merge"
        )
    return reasons


def evaluate_pr(
    repo: str, number: int, *, workspace_repos: list[str] | None
) -> CheckResult:
    pr = fetch_pr(repo, number)
    author = pr.get("author", {}).get("login", "")
    title = pr.get("title", "")
    url = pr.get("url", f"https://github.com/{repo}/pull/{number}")
    files = [f.get("path", "") for f in pr.get("files", []) if f.get("path")]
    previous_files = [
        f["previous_path"] for f in pr.get("files", []) if f.get("previous_path")
    ]
    # Every path the PR touches: a rename changes its source as well.
    touched = files + previous_files
    # Paths GitHub lists as modified in place (not added/renamed): the
    # authoritative "not a new module" signal for the placement rule.
    modified_files = [
        f["path"]
        for f in pr.get("files", [])
        if f.get("path") and f.get("status") in ("modified", "changed")
    ]

    result = CheckResult(
        eligible=False,
        repo=repo,
        number=number,
        url=url,
        title=title,
        author=author,
        files=files,
        previous_files=previous_files,
        head_sha=pr.get("headRefOid", ""),
    )

    result.reasons.extend(_gate_authority_reasons(touched))

    current_user = get_gh_user()
    if not current_user:
        result.reasons.append(
            "Could not determine authenticated GitHub user; author-identity check failed."
        )
    elif author != current_user:
        result.reasons.append(f"PR author is {author}, expected {current_user}")

    cross_repo_reasons, cross_repo_warnings = _check_workspace_repo(
        repo, workspace_repos
    )
    result.reasons.extend(cross_repo_reasons)
    result.warnings.extend(cross_repo_warnings)

    # Merge-permission check: an allowlisted repo the agent cannot actually merge
    # (pull-only access, e.g. an upstream repo contributed to via a fork) would
    # otherwise report eligible=YES and then fail the merge with a GitHub
    # permissions error. Disqualify on a definitive lack of permission; treat an
    # indeterminate result (gh error) as a non-blocking warning.
    can_merge = merge_permission(repo)
    if can_merge is False:
        result.reasons.append(
            f"Authenticated user lacks merge permission on {repo} "
            "(pull-only access; merge would fail). Open a PR for a maintainer to merge."
        )
    elif can_merge is None:
        result.warnings.append(
            f"Could not determine merge permission on {repo}; "
            "merge may fail if access is pull-only."
        )

    if pr.get("isDraft"):
        result.reasons.append("PR is still a draft")

    if pr.get("state") != "OPEN":
        result.reasons.append(f"PR state is {pr.get('state')}, not OPEN")

    if not isinstance(pr.get("labels"), list):
        # Labels field absent or null — cannot verify hold state; fail closed.
        # Under normal operation this branch should not be reached: fetch_pr
        # explicitly requests labels via --json and raises RuntimeError when the
        # field is absent. If evaluate_pr is called with a hand-crafted or
        # cached payload that omits labels, we block rather than silently pass.
        # A present-but-null value is treated identically to a missing key:
        # a cache shim or malformed payload returning labels=null must not
        # accidentally pass the hold check.
        # To diagnose: check that gh CLI supports the labels JSON field
        # (gh pr view --json labels), or set GH_API_CACHE_TTL=0 to bypass cache.
        result.reasons.append(
            "PR labels missing or null in payload; cannot verify operator hold "
            "(ensure gh CLI ≥2.27 or set GH_API_CACHE_TTL=0 to bypass cache)"
        )
    else:
        pr_label_names = set()
        has_malformed_labels = False
        for lbl in pr["labels"]:
            if not isinstance(lbl, dict):
                has_malformed_labels = True
                continue
            name = lbl.get("name")
            if not isinstance(name, str):
                has_malformed_labels = True
                continue
            pr_label_names.add(name.strip().lower())

        if has_malformed_labels:
            result.reasons.append(
                "PR labels contain unparseable entries; cannot verify operator hold"
            )

        matched_hold = pr_label_names & _HOLD_LABELS
        if matched_hold:
            result.reasons.append(
                f"Operator hold: {', '.join(sorted(matched_hold))} label — remove label to unblock"
            )

    merge_state = pr.get("mergeStateStatus", "")
    if merge_state == "DIRTY":
        result.reasons.append(
            f"PR has merge conflicts (mergeStateStatus: {merge_state})"
        )

    status_checks = pr.get("statusCheckRollup", [])
    if not status_checks:
        # Distinguish "this repo does not gate PRs with checks" from "it does,
        # and this PR's checks are missing". Only a definitive False — every
        # recently-merged PR reported zero checks — may waive the requirement.
        # None means we could not determine it, so fail closed: the likeliest
        # cause of an indeterminate answer is the same outage that suppressed
        # the checks in the first place.
        gates_prs = repo_gates_prs_with_checks(repo, pr.get("baseRefName", ""))
        if gates_prs is None:
            result.reasons.append(
                "CI checks not found and could not determine whether this repo gates PRs "
                "with checks (GitHub API error, or no merged-PR history) — failing closed"
            )
        elif gates_prs:
            # Name the un-approved-workflow case explicitly. It needs a specific
            # operator action ("Approve and run workflows" on the PR page), and
            # reporting it as "no CI configured" sends whoever reads this looking
            # for a missing workflow file that is not missing. gptme-contrib#1232
            # cost 36 days that way, and the un-run pre-commit job would have
            # caught a real defect in it.
            association = pr_author_association(repo, number)
            if association in UNAPPROVED_WORKFLOW_ASSOCIATIONS and pr.get(
                "isCrossRepository"
            ):
                result.reasons.append(
                    "CI checks not found; this repo's PRs do report checks, and this one "
                    f"is from a fork by a {association} author — GitHub is holding its "
                    'workflow runs behind the "Approve and run workflows" button on the '
                    "PR page. A maintainer has to press it; no workflow file is missing"
                )
            else:
                result.reasons.append(
                    "CI checks not found; recently-merged PRs in this repo did report checks, "
                    "so an empty check set here is anomalous (possible GitHub outage, workflow "
                    "runs pending maintainer approval, paths filter mismatch, or concurrency "
                    "cancellation)"
                )
        else:
            result.warnings.append(
                "No CI gates PRs in this repo (recently-merged PRs reported no checks); "
                "CI requirement satisfied without running checks"
            )
    elif not checks_green(status_checks):
        result.reasons.append("CI is not fully green")

    # Fetch once; pass to both helpers to avoid duplicate GraphQL round-trips.
    shared_review_data = _fetch_greptile_review_data(repo, number)
    if shared_review_data is None:
        # Thread safety is independent of the machine-review kill switch.
        result.reasons.append("Could not verify review thread state (API failure)")

    # One fetch, shared by both readers of the review marker: the Greptile-
    # substitute path below and the abstention blocker after it. They ask
    # different questions of the same comment, so fetching twice would double
    # the API cost of every evaluation for no extra information.
    shared_marker = _fetch_ai_review_marker_checked(
        repo, number, expected_author=current_user
    )

    # --- Greptile review: 3-branch staleness policy (Erik, 2026-09-07) ---
    # 1. Fresh Greptile on current head → 5/5 floor applies (original gate).
    # 2. Stale or dark Greptile AND fresh own-AI-review → AI reviewer verdict is the gate.
    # 3. Neither fresh → AI review required reason blocks (fail-closed, not fail-open).
    greptile = fetch_greptile_status(repo, number, review_data=shared_review_data)
    # Fetch only where a production reader already would. One response supplies
    # both readers and the audit packet; no cache survives this evaluation.
    summary_signal: dict[str, Any] | None = None
    if (
        greptile.get("has_review")
        and greptile_summary_reviewed_commit is _ORIGINAL_GREPTILE_COMMIT
    ):
        summary_signal = _fetch_greptile_summary_signal(repo, number)
    greptile_reviewed_sha: str | None = None
    if greptile.get("has_review"):
        greptile_reviewed_sha = (
            greptile_summary_reviewed_commit(
                repo, number, summary_signal=summary_signal
            )
            if greptile_summary_reviewed_commit is _ORIGINAL_GREPTILE_COMMIT
            else greptile_summary_reviewed_commit(repo, number)
        )
    greptile_is_fresh: bool = (
        bool(greptile.get("has_review"))
        and greptile_reviewed_sha is not None
        and _review_carries_to_head(
            repo,
            pr.get("baseRefName") or "",
            greptile_reviewed_sha,
            result.head_sha or "",
        )
    )
    if summary_signal is not None:
        result.greptile_evidence = _greptile_evidence(
            summary_signal, result.head_sha, greptile_is_fresh
        )
    greptile_score: int | None = None
    greptile_unresolved = int(greptile.get("unresolved") or 0)
    if greptile.get("unknown"):
        # API failure: treat as stale/dark; AI review is the gate
        result.warnings.append(
            "Greptile review state could not be determined (API failure) — AI review is the gate"
        )
    elif greptile_is_fresh:
        # Branch 1: Greptile covers the current head → its 5/5 floor applies
        greptile_score = (
            greptile_summary_score(repo, number, summary_signal=summary_signal)
            if greptile_summary_score is _ORIGINAL_GREPTILE_SCORE
            else greptile_summary_score(repo, number)
        )
        score_str = f"{greptile_score}/5" if greptile_score is not None else "n/a"
        min_score = _parse_self_merge_min_greptile_score()
        if greptile_unresolved > 0:
            result.reasons.append(
                f"Greptile reviewed (score {score_str}); {greptile_unresolved} unresolved thread(s)"
            )
        elif greptile_score is not None and greptile_score < min_score:
            result.reasons.append(
                f"Greptile score {greptile_score}/5 below floor {min_score}/5"
            )
        else:
            provenance = (
                f"at current head {(result.head_sha or '')[:12]}"
                if _sha_matches_head(greptile_reviewed_sha or "", result.head_sha or "")
                else f"carried from {(greptile_reviewed_sha or '')[:12]} "
                f"to head {(result.head_sha or '')[:12]} via identical patch-id"
            )
            result.warnings.append(
                f"Greptile reviewed (score {score_str}) {provenance} — floor satisfied"
            )
    else:
        # Branch 2/3: Greptile stale or dark → AI review is the gate (see block below)
        if greptile.get("has_review"):
            reviewed_at = (greptile_reviewed_sha or "unknown")[:12]
            head_at = (result.head_sha or "")[:12]
            result.warnings.append(
                f"Greptile review stale (reviewed at {reviewed_at}, head is {head_at})"
                " — AI review is the gate"
            )
        else:
            result.warnings.append(
                "Greptile review not found (credit-exhausted or dark) — AI review is the gate"
            )

    # --- AI review (required: own reviewer + consensus gate are the signal) ---
    # `fetch_ai_review_status` covers abstention (score: null → not accepted)
    # and API failure (marker lookup failed → not accepted), so the old
    # separate `ai_review_abstained` check is no longer needed here.
    # Pointer-only gitlink bumps are the remaining deadlock: the reviewer
    # abstains by design, which used to make "AI review required" unsatisfiable
    # even with Greptile 5/5 + an allowlisted path + a merged upstream PR.
    ai_review = fetch_ai_review_status(
        repo,
        number,
        head_sha=result.head_sha,
        expected_author=current_user,
        marker_result=shared_marker,
        review_data=shared_review_data,
        base_ref=pr.get("baseRefName") or "",
    )
    if not _ai_review_enabled():
        result.warnings.append(
            "AI review disabled (SELF_MERGE_ACCEPT_AI_REVIEW=0); "
            "no machine review required"
        )
    elif ai_review["accepted"]:
        result.warnings.append(f"AI review accepted ({ai_review['detail']})")
    else:
        waiver = pointer_only_gitlink_ai_review_waiver(
            repo=repo,
            number=number,
            files=files,
            greptile_is_fresh=greptile_is_fresh,
            greptile_unresolved=greptile_unresolved,
            greptile_score=greptile_score,
        )
        # Operator approval waives machine review, not verification that human
        # threads are resolved. The human-thread counter reports zero on an
        # unreadable fetch, so this fallback must retain the AI-review blocker.
        if not waiver and shared_review_data is not None:
            waiver = operator_approval_ai_review_waiver(
                repo=repo, number=number, head_sha=result.head_sha or ""
            )
            if waiver:
                # The approval can postdate the initial thread snapshot and
                # contain inline feedback of its own. The human gate below
                # must consume thread state read after that approval.
                shared_review_data = _fetch_greptile_review_data(repo, number)
                if shared_review_data is None:
                    result.reasons.append(
                        "Could not verify review thread state (API failure)"
                    )
                    waiver = None
                else:
                    # Approval does not waive the independent fresh-Greptile
                    # gate. Preserve findings that arrived with this refresh,
                    # including a review absent from the initial snapshot.
                    # Use the initial gate's review-cycle filtering so approval
                    # does not resurrect superseded Greptile threads.
                    refreshed_greptile = fetch_greptile_status(
                        repo, number, review_data=shared_review_data
                    )
                    refreshed_greptile_unresolved = int(
                        refreshed_greptile.get("unresolved") or 0
                    )
                    # A summary can arrive without inline threads. Always
                    # refresh its score as well as the thread snapshot.
                    signal = _fetch_greptile_summary_signal(repo, number)
                    signal_sha = signal.get("reviewed_commit")
                    refreshed_covered = greptile_is_fresh or (
                        isinstance(signal_sha, str)
                        and _review_carries_to_head(
                            repo,
                            pr.get("baseRefName") or "",
                            signal_sha,
                            result.head_sha or "",
                        )
                    )
                    # The short-circuit can refer to an earlier summary. Do
                    # not attribute its coverage to a different refreshed SHA.
                    result.greptile_evidence = _greptile_evidence(
                        signal,
                        result.head_sha,
                        refreshed_covered
                        if not greptile_is_fresh or signal_sha == greptile_reviewed_sha
                        else None,
                    )
                    if refreshed_covered:
                        if refreshed_greptile_unresolved:
                            result.reasons.append(
                                f"Greptile reviewed (score {signal.get('score')}/5); "
                                f"{refreshed_greptile_unresolved} unresolved thread(s)"
                            )
                        refreshed_score = signal.get("score")
                        min_score = _parse_self_merge_min_greptile_score()
                        if type(refreshed_score) is int and refreshed_score < min_score:
                            reason = (
                                f"Greptile score {refreshed_score}/5 "
                                f"below floor {min_score}/5"
                            )
                            if reason not in result.reasons:
                                result.reasons.append(reason)
        if waiver:
            result.warnings.append(waiver)
        else:
            substituted = greptile_satisfies_ai_review(
                ai_review=ai_review,
                greptile_is_fresh=greptile_is_fresh,
                greptile_unknown=bool(greptile.get("unknown")),
                # The legacy Greptile gate filters by review submission time;
                # comments can precede submission, so substitution must inspect
                # all unresolved Greptile roots in the complete thread set.
                greptile_unresolved=max(
                    greptile_unresolved,
                    sum(
                        1
                        for thread in (shared_review_data or ([], []))[1]
                        if not thread.get("isResolved", False)
                        and any(
                            "greptile"
                            in (
                                (comment.get("author") or {}).get("login") or ""
                            ).lower()
                            for comment in (thread.get("comments") or {}).get(
                                "nodes", []
                            )[:1]
                        )
                    ),
                ),
                greptile_score=greptile_score,
            )
            if substituted:
                # Revalidate the coherent summary before substitution. Keep
                # this existing refresh: it can observe a newer review cycle.
                signal = _fetch_greptile_summary_signal(repo, number)
                signal_sha = signal.get("reviewed_commit")
                signal_score = signal.get("score")
                signal_covered = isinstance(
                    signal_sha, str
                ) and _review_carries_to_head(
                    repo,
                    pr.get("baseRefName") or "",
                    signal_sha,
                    result.head_sha or "",
                )
                result.greptile_evidence = _greptile_evidence(
                    signal, result.head_sha, signal_covered
                )
                if (
                    not signal_covered
                    or type(signal_score) is not int
                    or signal_score < _parse_self_merge_min_greptile_score()
                ):
                    substituted = None
            if substituted:
                # The accepted summary can postdate the original thread read.
                # Refresh the AI summary before threads: unanchored findings
                # exist only in that marker, not in the thread snapshot.
                shared_marker = _fetch_ai_review_marker_checked(
                    repo, number, expected_author=current_user
                )
                shared_review_data = _fetch_greptile_review_data(repo, number)
                if shared_review_data is None:
                    result.reasons.append(
                        "Could not verify review thread state (API failure)"
                    )
                    substituted = None
                else:
                    ai_review = fetch_ai_review_status(
                        repo,
                        number,
                        head_sha=result.head_sha,
                        expected_author=current_user,
                        marker_result=shared_marker,
                        review_data=shared_review_data,
                        base_ref=pr.get("baseRefName") or "",
                    )
                    refreshed_greptile_unresolved = sum(
                        1
                        for thread in shared_review_data[1]
                        if not thread.get("isResolved", False)
                        and any(
                            "greptile"
                            in (
                                (comment.get("author") or {}).get("login") or ""
                            ).lower()
                            for comment in (thread.get("comments") or {}).get(
                                "nodes", []
                            )[:1]
                        )
                    )
                    # Greptile threads remain an independent blocker even if
                    # the refreshed AI verdict now satisfies its own gate.
                    if refreshed_greptile_unresolved:
                        result.reasons.append(
                            f"Greptile reviewed (score {signal_score}/5); "
                            f"{refreshed_greptile_unresolved} unresolved thread(s)"
                        )
                    substituted = greptile_satisfies_ai_review(
                        ai_review=ai_review,
                        greptile_is_fresh=True,
                        greptile_unknown=False,
                        greptile_unresolved=refreshed_greptile_unresolved,
                        greptile_score=signal_score,
                    )
            if substituted:
                # Pointer bumps have their own merged-upstream provenance
                # requirement above. Never route around a refused waiver, even
                # when the marker is absent/stale instead of abstained. Unknown
                # file shapes cannot establish that this is a non-pointer PR.
                shapes = _fetch_pr_file_shapes(repo, number)
                if (
                    len(shapes) != len(files)
                    or {shape.get("path") for shape in shapes} != set(files)
                    or any(not isinstance(shape.get("patch"), str) for shape in shapes)
                ):
                    substituted = None
                elif any(
                    re.fullmatch(r"[+-]Subproject commit [0-9a-f]{40}", line)
                    for shape in shapes
                    for line in shape["patch"].splitlines()
                ) and not _pr_diff_proves_no_gitlinks(repo, number, len(files)):
                    substituted = None
            if ai_review["accepted"]:
                # The refresh may have found a newly qualifying AI review.
                # It satisfies the requirement directly, without substitution.
                result.warnings.append(f"AI review accepted ({ai_review['detail']})")
            elif substituted:
                result.warnings.append(substituted)
            else:
                reason = "AI review required"
                if ai_review["detail"]:
                    reason += f": {ai_review['detail']}"
                result.reasons.append(reason)

    human_threads = fetch_unresolved_human_threads(
        repo, number, review_data=shared_review_data, expected_author=current_user
    )
    if human_threads["unresolved"] > 0:
        authors = ", ".join(human_threads["authors"]) or "unknown"
        result.reasons.append(
            f"{human_threads['unresolved']} unresolved human review thread(s) "
            f"from: {authors}"
        )

    category_reasons: list[str] = []
    if repo == _GPTME_CORE_REPO:
        spec_docs = [p for p in touched if is_doc_file(p) and is_spec_like_doc(p)]
        # gptme/gptme: diff shape, not path category (see the block above
        # classify_category's definition). The sensitive/bot-config/spec-
        # like-doc hard stops classify_category also enforces still apply
        # here; only the "must fall into an allowed category" requirement is
        # replaced, and only for this repo. Except README.md in a proven
        # release-docs follow-up (gptme/gptme#5761): release_docs_waiver.
        if any(is_sensitive_path(path) for path in touched):
            result.category = None
            category_reasons.append("Touches sensitive/security/infra paths")
        elif any(is_bot_config(path) for path in touched):
            result.category = None
            category_reasons.append(
                "Bot/CI config changes require human review under current policy"
            )
        elif spec_docs and not all(
            map(_release_notes.is_release_docs_followup_path, touched)
        ):
            result.category = None
            category_reasons.append(_SPEC_LIKE_DOC_REASON)
        else:
            if spec_docs:  # README.md; only a proven follow-up removes the hold
                category_reasons.append(_SPEC_LIKE_DOC_REASON)
            file_shapes = _fetch_pr_file_shapes(repo, number)
            totals = _fetch_pr_file_totals(repo, number)
            if not _gptme_core_shapes_cover_files(file_shapes, files, totals):
                result.category = None
                category_reasons.append(
                    "Could not read the complete PR diff shape "
                    f"({len(file_shapes)} shape(s) for {len(files)} changed "
                    f"file(s); GitHub reports {totals}); gptme/gptme "
                    "eligibility requires a complete read"
                )
            elif unread := _gptme_core_unread_patches(file_shapes):
                result.category = None
                category_reasons.append(
                    "GitHub omitted the patch for "
                    + ", ".join(unread)
                    + "; the CLI-flag and config-key detectors cannot inspect it"
                )
            else:
                verbatim = verbatim_release_notes(
                    repo,
                    result.head_sha,
                    file_shapes,
                    read_text=run_gh_checked,
                    read_bytes=run_gh_bytes,
                )
                if verbatim:
                    pages = ", ".join(sorted(verbatim))
                    result.warnings.append(f"Release notes identical to tag: {pages}")
                if spec_docs:
                    waived, note = _release_notes.release_docs_waiver(
                        file_shapes, verbatim
                    )
                    result.warnings.append(note)
                    if waived:
                        category_reasons.remove(_SPEC_LIKE_DOC_REASON)
                shape_reasons = gptme_core_route_to_erik_reasons(
                    title, cast("str", pr.get("body") or ""), file_shapes, verbatim
                )
                category_reasons.extend(shape_reasons)
                if category_reasons:
                    result.category = None
                else:
                    result.category = "gptme-core-diff-shape-eligible"
    elif repo == _GPTME_CONTRIB_REPO:
        # gptme/gptme-contrib: classify_category's category shape plus the
        # placement rule + spec-doc waiver (see contrib_classify_category's
        # docstring). The agent-literal check needs patch text, so it is
        # fetched lazily and only once the cheaper path-only checks above
        # have already left the PR eligible.
        category, category_reasons = contrib_classify_category(
            files,
            repo=repo,
            previous_paths=previous_files,
            modified_paths=modified_files,
        )
        result.category = category
        if category is not None:
            file_shapes = _fetch_contrib_pr_file_shapes(repo, number)
            agent_literal_reasons = contrib_agent_literal_reasons(file_shapes)
            if agent_literal_reasons:
                result.category = None
                category_reasons.extend(agent_literal_reasons)
    else:
        category, category_reasons = classify_category(touched, repo=repo)
        result.category = category

    # ErikBjare/bob#1480: a tier-0 PR in a rollout repo of gptme_review/merge_policy.toml
    # needs no category. Evaluated before operator approval so the tier is
    # recorded even when Erik also approved the head. Diff-shape completeness
    # refusals are not path/category policy and never waive: a tier-0 file set
    # with an incomplete read still routes to human review, or the fail-closed
    # gptme/gptme guard above could be silently bypassed by the waiver.
    completeness_reasons, category_reasons = _split_completeness_reasons(
        category_reasons
    )
    category_reasons, tier_waiver, result.merge_tier = merge_policy_tier_waiver(
        category_reasons,
        repo=repo,
        number=number,
        files=files,
        previous_paths=previous_files,
    )
    if tier_waiver is not None:
        result.warnings.append(tier_waiver)
        if result.merge_tier is not None:  # a waiver, not an unavailable policy
            result.category = "merge-policy-tier-0"
    category_reasons = completeness_reasons + category_reasons
    if completeness_reasons:
        result.category = None

    # ErikBjare/bob#1471 phase 2/3: an operator approval of the head, or of an
    # earlier commit followed only by small review fixes, overrides
    # path/category policy, never the sensitive-path or bot-config stop —
    # and never a diff-shape completeness refusal, which is gate integrity,
    # not policy.
    completeness_reasons, category_reasons = _split_completeness_reasons(
        category_reasons
    )
    if category_reasons:
        category_reasons, category_waiver = operator_approval_category_waiver(
            category_reasons,
            repo=repo,
            number=number,
            head_sha=result.head_sha,
            base_ref=pr.get("baseRefName") or "",
            author=author,
        )
        if category_waiver is not None:
            result.warnings.append(category_waiver)
            if not category_reasons and not completeness_reasons:
                result.category = "operator-approved"
    category_reasons = completeness_reasons + category_reasons

    # Erik 2026-11-24: a declared slice of a listed epic gets the placement /
    # category waiver without his per-PR approval; per-repo holds survive.
    if category_reasons:
        category_reasons, epic_waiver = epic_category_waiver(
            category_reasons, repo=repo, body=cast("str", pr.get("body") or "")
        )
        if epic_waiver is not None:
            result.warnings.append(epic_waiver)
            if not category_reasons:
                result.category = "epic-slice"

    # Every waiver above clears a placement/category refusal, and that refusal
    # is what kept a contrib PR out of the agent-literal detector (computed
    # above only when the cheap path checks left a category). Re-run it for a
    # waived contrib PR so a declaration cannot smuggle agent-name literals
    # past a hold that is deliberately retained.
    if (
        repo == _GPTME_CONTRIB_REPO
        and result.category in _CONTRIB_WAIVED_CATEGORIES
        # No point fetching patch text for a PR that is already refused: the
        # hold can only add a reason, never make an ineligible PR eligible.
        and not category_reasons
        and not result.reasons
    ):
        file_shapes = _fetch_contrib_pr_file_shapes(repo, number)
        agent_literal_reasons = contrib_agent_literal_reasons(file_shapes)
        if agent_literal_reasons:
            category_reasons = [*agent_literal_reasons]
            result.category = None
    result.reasons.extend(category_reasons)

    review_decision = pr.get("reviewDecision")
    if review_decision == "CHANGES_REQUESTED":
        result.reasons.append("Review decision: CHANGES_REQUESTED")
    elif review_decision not in (None, "", "REVIEW_REQUIRED", "APPROVED"):
        result.warnings.append(f"Review decision: {review_decision}")

    result.eligible = not result.reasons
    return result


def format_human(result: CheckResult) -> str:
    lines = [
        f"PR: {result.repo}#{result.number} — {result.title}",
        f"URL: {result.url}",
        f"Author: {result.author}",
        f"Eligible: {'YES' if result.eligible else 'NO'}",
        f"Category: {result.category or 'none'}",
    ]
    if result.reasons:
        lines.append("Reasons:")
        lines.extend(f"- {reason}" for reason in result.reasons)
    if result.warnings:
        lines.append("Warnings:")
        lines.extend(f"- {warning}" for warning in result.warnings)
    if result.files:
        lines.append("Files:")
        lines.extend(f"- {path}" for path in result.files)
    return "\n".join(lines)


def _resolve_workspace_repos(args: argparse.Namespace) -> list[str] | None:
    """Resolve the workspace-repo allowlist from CLI args, env, or auto-detection.

    ``--workspace-repo`` / ``WORKSPACE_REPO`` accept a comma- or whitespace-
    separated list of ``owner/repo`` entries.

    Returns:
        list[str]  — one or more allowed workspace repos
        []         — explicit opt-out via empty string (cross-repo restriction disabled)
        None       — detection was attempted but failed; cross-repo restriction
                     will disqualify because we cannot tell whether the PR is cross-repo
    """
    cli_value: str | None = getattr(args, "workspace_repo", None)
    if cli_value is not None:
        return _parse_workspace_repos(cli_value)
    if "WORKSPACE_REPO" in os.environ:
        return _parse_workspace_repos(os.environ["WORKSPACE_REPO"])
    detected = detect_workspace_repo()
    return [detected] if detected else None


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("pr", nargs="?", help="PR URL, repo#num, or PR number")
    parser.add_argument(
        "number",
        nargs="?",
        type=int,
        help="PR number when using --repo or 'owner/repo <number>' form",
    )
    parser.add_argument("--repo", help="Repository in owner/name form")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    parser.add_argument(
        "--workspace-repo",
        help=(
            "Workspace-repo allowlist (owner/name, comma- or whitespace-separated) "
            "for cross-repo policy. Auto-detected single repo from git remote if "
            "not provided. Pass '' to disable the cross-repo restriction entirely."
        ),
    )
    args = parser.parse_args()
    workspace_repos = _resolve_workspace_repos(args)

    try:
        deferred = _maybe_defer_for_rate_limit(json_output=args.json)
        if deferred is not None:
            return deferred
        repo, number = parse_pr_target(args.pr, args.repo, args.number)
        result = evaluate_pr(
            repo,
            number,
            workspace_repos=workspace_repos,
        )
    except Exception as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(asdict(result), indent=2))
    else:
        if workspace_repos:
            print(f"Workspace repos: {', '.join(workspace_repos)}")
        print(format_human(result))

    return 0 if result.eligible else 1


if __name__ == "__main__":
    raise SystemExit(main())
