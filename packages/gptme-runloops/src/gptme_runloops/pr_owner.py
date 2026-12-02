"""Which session owns a PR, and how should an event on that PR reach it?

Project monitoring starts a fresh session per PR event, which re-gathers what
the session that wrote the PR already knew. This module answers, read-only:

1. **Owner** - the session named by the ``Git-Session-Id`` trailer on the
   newest non-merge commit, i.e. the latest pusher. One PR that went through
   several fix rounds is owned by the last one.
2. **Route** - ``message`` the owner if it is still running, ``resume`` it when
   the policy says that is cheap, else ``fresh`` (today's behaviour). Every
   decision carries a reason, and a doubt always resolves to ``fresh``.

Nothing here launches, resumes or messages a session, and project monitoring
does not call it yet; ``gptme-runloops pr-owner`` exposes it so resume and
fresh can be compared on real events first (gptme/gptme-contrib#2692).

Trailers are PR-supplied text. A trailer only names an owner on a PR opened by
a trusted author, and only if it matches a local session record or live
process; a copied id on somebody else's PR never selects a session to resume.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gptme_runloops.utils.executor import EXECUTORS

ROUTE_MESSAGE = "message"
ROUTE_RESUME = "resume"
ROUTE_FRESH = "fresh"

_REF_RE = re.compile(r"([\w.-]+/[\w.-]+)#(\d+)")
_TRAILER_RE = re.compile(
    r"^Git-Session-Id:[ \t]*(\S+)[ \t]*$", re.IGNORECASE | re.MULTILINE
)
# Only full UUIDs identify one session. The 4-hex autonomous labels recur
# across days, so resuming by label could wake an unrelated session.
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
# A Codex rollout is named after its start time and native thread id; only the
# id is what ``codex exec resume`` takes.
_CODEX_ROLLOUT_RE = re.compile(
    rf"rollout-\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}-\d{{2}}-\d{{2}}-({_UUID_RE.pattern})",
    re.IGNORECASE,
)
_SESSION_ENV = (
    "AGENT_SESSION_ID",
    "CC_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "GROK_BUILD_SESSION_ID",
    "PI_SESSION_ID",
)
_AGENT_BINARIES = frozenset({"claude", "gptme", "codex", "grok", "pi", "copilot"})


@dataclass(frozen=True)
class ResumePolicy:
    """When resuming an idle owner counts as cheap.

    ``cold_max_context_tokens`` has no default on purpose: how large a cold
    context may be before re-gathering is cheaper is what the #2692 comparison
    measures. Unset, only a cache-warm owner is resumed.
    """

    # The prompt-cache TTL is a property of the request, not of the record. Five
    # minutes is the shortest one in use, so "warm" is never claimed too late.
    cache_ttl: timedelta = timedelta(minutes=5)
    cold_max_context_tokens: int | None = None


@dataclass(frozen=True)
class Owner:
    session_id: str
    harness: str | None = None
    model: str | None = None
    ended_at: str | None = None
    context_peak_tokens: int | None = None
    summarized: bool = False
    # Was the session launched for this PR (so its context is about it)?
    bound_to_pr: bool = False
    # Backend-native id for ``gptme-runloops run --resume``.
    resume_id: str | None = None
    # gptme only: the run's GPTME_LOGS_HOME. Runners use a per-run one, so
    # ``gptme --name <resume_id>`` finds nothing in the default logs home.
    logs_home: str | None = None


@dataclass(frozen=True)
class RouteDecision:
    ref: str
    route: str
    reason: str
    head_sha: str | None = None
    owner: Owner | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_ref(ref: str) -> tuple[str, int]:
    match = _REF_RE.fullmatch(ref.strip())
    if not match:
        raise ValueError(f"expected OWNER/REPO#N, got {ref!r}")
    return match[1], int(match[2])


def trailer_session_id(message: str) -> str | None:
    """Last ``Git-Session-Id`` in the message; ``None`` unless it is a full UUID."""
    found = _TRAILER_RE.findall(message or "")
    if not found or not _UUID_RE.fullmatch(found[-1]):
        return None
    return str(found[-1]).lower()


def owner_session_id(commits: Sequence[Mapping[str, Any]]) -> tuple[str | None, str]:
    """``(session id, reason)`` for oldest-first GitHub PR commits.

    Merge commits (GitHub "Update branch") are skipped. A newer non-merge commit
    without a usable trailer stops the search: someone else has changed the
    branch since, and the earlier session does not know about it.
    """
    for commit in reversed(commits):
        if len(commit.get("parents") or ()) > 1:
            continue
        sid = trailer_session_id(str((commit.get("commit") or {}).get("message") or ""))
        return (sid, "ok") if sid else (None, "head-commit-has-no-session-trailer")
    return None, "no-non-merge-commit"


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _resume_handle(
    harness: str | None, trajectory: str | None
) -> tuple[str | None, str | None]:
    """``(resume id, logs home)``; ``(None, None)`` when the state is gone."""
    if not trajectory or not Path(trajectory).is_file():
        return None, None
    path = Path(trajectory)
    if harness == "claude-code":
        return path.stem, None
    if harness == "gptme":
        return path.parent.name, str(path.parent.parent)
    if harness == "codex":
        match = _CODEX_ROLLOUT_RE.fullmatch(path.stem)
        return (match[1] if match else None), None
    return None, None


def owner_from_records(
    session_id: str, ref: str, records: Iterable[Any]
) -> Owner | None:
    """Build the owner from the newest record carrying this session id.

    Takes ``gptme_sessions`` ``SessionRecord`` objects. The id is matched against
    ``session_id`` and ``cc_session_uuid``; PM runs write a second, short-id row
    per session that must not be matched by anything looser.

    A record without an end time is ordered by its creation time, but that time
    is never reported as ``ended_at``: it says nothing about when the session,
    and with it the prompt cache, was last active.
    """
    best: Any = None
    best_order: datetime | None = None
    for record in records:
        ids = {
            str(getattr(record, name, None) or "").lower()
            for name in ("session_id", "cc_session_uuid")
        }
        if session_id not in ids:
            continue
        order = _parse_ts(record.end_time) or _parse_ts(record.timestamp)
        if best is None or (
            order is not None and (best_order is None or order >= best_order)
        ):
            best, best_order = record, order
    if best is None:
        return None
    ended = _parse_ts(best.end_time)
    cause = best.dispatch_cause if isinstance(best.dispatch_cause, dict) else {}
    resume_id, logs_home = _resume_handle(best.harness, best.trajectory_path)
    return Owner(
        session_id=session_id,
        harness=best.harness,
        model=best.model,
        ended_at=ended.isoformat() if ended else None,
        context_peak_tokens=best.context_peak_tokens,
        summarized=bool(best.summarizer_fired),
        bound_to_pr=str(cause.get("pr") or "").lower() == ref.lower(),
        resume_id=resume_id,
        logs_home=logs_home,
    )


def _launches_agent(argv: Sequence[str]) -> bool:
    """Does this command line launch an agent binary?

    Covers direct invocations (``claude``, ``node /usr/bin/claude``) and the
    module form (``python -m gptme``, ``python3 -m claude``) where the binary
    name is the third token, not the first two.
    """
    if not argv:
        return False
    if any(os.path.basename(arg) in _AGENT_BINARIES for arg in argv[:2]):
        return True
    # Wrapper and module forms put the agent third: ``pipx run claude``,
    # ``npm exec claude``, ``python3 -m gptme``. A bare ``uvx claude`` /
    # ``bunx claude`` is already caught above (binary is argv[1]).
    return (
        len(argv) >= 3
        and not argv[2].startswith("-")
        and os.path.basename(argv[2]) in _AGENT_BINARIES
    )


def session_is_live(session_id: str, proc_root: Path = Path("/proc")) -> bool:
    """Is an agent process of this session still running?

    Only agent binaries count: a daemon the session left behind inherits its
    environment and would otherwise look like the session forever.
    """
    needles = {f"{name}={session_id}" for name in _SESSION_ENV}
    try:
        pids = [entry for entry in proc_root.iterdir() if entry.name.isdigit()]
    except OSError:
        return False
    for entry in pids:
        try:
            argv = (entry / "cmdline").read_bytes().decode(errors="replace").split("\0")
            if not _launches_agent(argv):
                continue
            environ = (
                (entry / "environ").read_bytes().decode(errors="replace").split("\0")
            )
        except OSError:
            continue
        if needles.intersection(environ):
            return True
    return False


def decide_route(
    owner: Owner, *, live: bool, now: datetime, policy: ResumePolicy
) -> tuple[str, str]:
    """PURE: ``(route, reason)`` for a known owner."""
    if live:
        return ROUTE_MESSAGE, "owner-running"
    if not owner.harness:
        return ROUTE_FRESH, "owner-harness-unknown"
    executor = EXECUTORS.get(owner.harness)
    if executor is None or not executor.supports_resume:
        return ROUTE_FRESH, "harness-cannot-resume"
    if not owner.resume_id:
        return ROUTE_FRESH, "resume-state-missing"
    if owner.summarized:
        return ROUTE_FRESH, "owner-context-compacted"
    ended = _parse_ts(owner.ended_at)
    if ended is None:
        return ROUTE_FRESH, "owner-end-time-unknown"
    # ``ended`` in the future means clock skew (or a later activity timestamp):
    # never let a negative age read as "warm" and resume an old session.
    if ended <= now and now - ended <= policy.cache_ttl:
        return ROUTE_RESUME, "cache-warm"
    limit = policy.cold_max_context_tokens
    if limit is None:
        return ROUTE_FRESH, "cold-and-no-measured-threshold"
    if owner.context_peak_tokens is None:
        return ROUTE_FRESH, "cold-and-context-size-unknown"
    if owner.context_peak_tokens <= limit:
        return ROUTE_RESUME, "cold-but-short"
    return ROUTE_FRESH, "cold-and-long"


def gh_json(path: str) -> Any:
    """GET a (possibly paginated) GitHub API path.

    Failures surface as ``subprocess.SubprocessError`` so the CLI can turn them
    into one readable error: a missing ``gh`` binary, a non-zero exit, or a
    response that is not JSON all mean "could not read GitHub", not a crash.
    """
    try:
        proc = subprocess.run(
            ["gh", "api", "--paginate", "--slurp", path],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    except FileNotFoundError as e:
        raise subprocess.SubprocessError("gh executable not found") from e
    try:
        pages = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise subprocess.SubprocessError(
            f"gh returned non-JSON output: {proc.stdout[:200]!r}"
        ) from e
    if isinstance(pages, list) and pages and isinstance(pages[0], list):
        return [row for page in pages for row in page]
    # A single-object endpoint yields ``[object]``; an empty list endpoint
    # (e.g. a PR with no commits) yields ``[]`` and must not be indexed.
    if isinstance(pages, list):
        return pages[0] if pages else []
    return pages


def route_pr_event(
    ref: str,
    *,
    trusted_authors: Iterable[str],
    load_records: Callable[[], Iterable[Any]],
    policy: ResumePolicy = ResumePolicy(),
    now: datetime | None = None,
    fetch: Callable[[str], Any] = gh_json,
    is_live: Callable[[str], bool] = session_is_live,
) -> RouteDecision:
    """Resolve the owner of ``ref`` and decide how an event should reach it."""
    repo, number = parse_ref(ref)
    ref = f"{repo}#{number}"
    trusted = {author.lower() for author in trusted_authors if author}
    pull = fetch(f"repos/{repo}/pulls/{number}")
    head_sha = (pull.get("head") or {}).get("sha")
    author = str((pull.get("user") or {}).get("login") or "")
    if author.lower() not in trusted:
        return RouteDecision(ref, ROUTE_FRESH, "untrusted-pr-author", head_sha)
    commits = fetch(f"repos/{repo}/pulls/{number}/commits?per_page=100")
    # The endpoint caps at 250 commits; past that its last row is not the head.
    if not commits or commits[-1].get("sha") != head_sha:
        return RouteDecision(ref, ROUTE_FRESH, "head-commit-not-listed", head_sha)
    session_id, reason = owner_session_id(commits)
    if session_id is None:
        return RouteDecision(ref, ROUTE_FRESH, reason, head_sha)

    live = is_live(session_id)
    owner = owner_from_records(session_id, ref, load_records())
    if owner is None and not live:
        return RouteDecision(ref, ROUTE_FRESH, "owner-session-unrecorded", head_sha)
    owner = owner or Owner(session_id=session_id)
    route, why = decide_route(
        owner, live=live, now=now or datetime.now(timezone.utc), policy=policy
    )
    notes = [] if owner.bound_to_pr else ["owner was not dispatched for this PR"]
    return RouteDecision(ref, route, why, head_sha, owner, notes)
