"""Act on a :mod:`gptme_runloops.pr_owner` decision from ``run-item``.

Off by default. ``pr_owner_mode = "shadow"`` only logs what *would* happen at
event time, which is the data the resume thresholds should come from. ``"on"``
acts, for items whose event types are all listed in ``pr_owner_event_types``:

* **message** - a running ``claude-code`` owner gets the event through its
  inbox (``scripts/claude-code-hooks/pr-event-inbox.py``). If the hook does not
  pick it up within ``pr_owner_message_wait_sec`` it is withdrawn and the item
  runs fresh, so an event is delivered once or handled as before, never lost.
* **resume** - an idle owner is resumed as a fork
  (``claude --resume <owner> --fork-session``). The fork gets this run's session
  id, so the commits it pushes name it as the next owner and the original
  transcript is never appended to. A ``gptme`` owner is forked the same way:
  the runner copies its conversation into this run's logs home
  (``--gptme-fork-from``) and continues the copy.
* **queue** - while one resume of an owner is in flight, further events for
  that owner are deferred to the next dispatcher cycle instead of starting a
  second session.
* **fresh** - everything else, including any error here.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any

from gptme_runloops.pr_owner import (
    ROUTE_FRESH,
    ROUTE_MESSAGE,
    ROUTE_RESUME,
    Owner,
    ResumePolicy,
    RouteDecision,
)

# Shared with run_item so progress lines reach the slot journal.
logger = logging.getLogger("gptme_runloops.run_item")

MODES = ("off", "shadow", "on")
ACTION_FRESH = "fresh"
ACTION_RESUME = "resume"
ACTION_DELIVERED = "delivered"
ACTION_DEFER = "defer"
# The only backend with both a verified headless resume and a delivery hook.
BACKEND = "claude-code"
# Backends whose owners the routed path can fork and resume.
RESUMABLE_BACKENDS = frozenset({BACKEND, "gptme"})

RESUME_PREAMBLE = """\
You are resuming the session that last pushed to {ref}: a new event arrived on
that PR. Your earlier context explains why the code looks the way it does, but
repository state may have moved since. Fetch and check the PR head before
editing, and recreate your worktree if it is gone. The instructions below are
for this event and take precedence over earlier ones.

"""


@dataclass
class Routing:
    action: str
    reason: str
    decision: RouteDecision | None = None
    lock: IO[str] | None = None

    def release(self) -> None:
        if self.lock is not None:
            self.lock.close()  # closing drops the flock
            self.lock = None


def parse_types(value: str) -> frozenset[str]:
    return frozenset(value.replace(",", " ").split())


def policy_from(cache_ttl_sec: int, cold_max_context_tokens: int) -> ResumePolicy:
    return ResumePolicy(
        cache_ttl=timedelta(seconds=cache_ttl_sec),
        cold_max_context_tokens=cold_max_context_tokens or None,
    )


def log_route(state_dir: Path, row: Mapping[str, Any]) -> None:
    """Append one row to ``routes.jsonl``; join to session records by session id."""
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat()
        with (state_dir / "routes.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": stamp, **row}) + "\n")
    except OSError as exc:
        logger.warning(f"WARN: pr-owner route log failed: {exc}")


# --- Delivery to a running owner ---


def deliver_message(
    inbox_dir: Path,
    session_id: str,
    text: str,
    wait_sec: float,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Post ``text`` to a session's inbox and wait for its hook to take it.

    The hook takes a message by renaming it away from ``*.pending``; giving up
    renames it too. Rename is atomic, so exactly one side wins and ``False``
    guarantees the session will never see this message.
    """
    box = inbox_dir / session_id
    box.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}-{uuid.uuid4().hex[:8]}"
    pending = box / f"{name}.pending"
    tmp = box / f"{name}.tmp"
    tmp.write_text(text, encoding="utf-8")
    tmp.rename(pending)
    deadline = clock() + wait_sec
    try:
        while pending.exists() and clock() < deadline:
            sleep(1.0)
    finally:
        # Also runs on SIGTERM: never leave a message that could arrive after
        # this run has given up and the event has been re-dispatched.
        try:
            pending.rename(box / f"{name}.withdrawn")
            taken = False
        except FileNotFoundError:
            taken = True
    return taken


# --- One owner, one resume at a time ---


def lock_owner(state_dir: Path, session_id: str) -> IO[str] | None:
    """Non-blocking flock on the owner; ``None`` if a resume already holds it."""
    path = state_dir / "locks" / f"{session_id}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


# --- Decide and act ---


def route_item(
    *,
    ref: str,
    types: tuple[str, ...],
    mode: str,
    event_types: str,
    state_dir: Path,
    policy: ResumePolicy,
    message_wait_sec: float,
    backend: str,
    session_id: str,
    transcript_dir: Path | None,
    message: str,
    resolve: Callable[[str, ResumePolicy], RouteDecision],
    deliver: Callable[[Path, str, str, float], bool] = deliver_message,
) -> Routing:
    """Resolve the owner of ``ref`` and carry out what can be done before launch.

    ``transcript_dir`` is where ``claude`` will look for a session to resume
    from this run's working directory; an owner that ran elsewhere (a removed
    worktree, another account) has no transcript there and starts fresh.
    """
    if mode not in MODES:
        logger.warning(f"WARN: unknown pr_owner_mode {mode!r}; routing is off")
        return Routing(ACTION_FRESH, "mode-unknown")
    if mode == "off":
        return Routing(ACTION_FRESH, "mode-off")
    routing = Routing(ACTION_FRESH, "mode-shadow")
    try:
        decision = resolve(ref, policy)
        routing.decision = decision
        if mode == "on":
            if not set(types) <= parse_types(event_types):
                routing.reason = "event-type-not-adopted"
            else:
                routing = _act(
                    decision,
                    state_dir=state_dir,
                    message_wait_sec=message_wait_sec,
                    backend=backend,
                    transcript_dir=transcript_dir,
                    message=message,
                    deliver=deliver,
                )
    except Exception as exc:  # routing is an optimisation: never lose the event
        logger.warning(f"WARN: pr-owner routing failed for {ref}: {exc}")
        routing = Routing(ACTION_FRESH, "routing-error", routing.decision)
    decision_ = routing.decision
    log_route(
        state_dir,
        {
            "phase": "route",
            "ref": ref,
            "types": list(types),
            "mode": mode,
            "backend": backend,
            "session_id": session_id,
            "action": routing.action,
            "action_reason": routing.reason,
            "decision": decision_.to_dict() if decision_ else None,
        },
    )
    if mode == "on" or decision_ is not None:
        logger.info(
            f"PR owner routing ({mode}) {ref}: "
            f"route={decision_.route if decision_ else 'unknown'} "
            f"action={routing.action} ({routing.reason})"
        )
    return routing


def _act(
    decision: RouteDecision,
    *,
    state_dir: Path,
    message_wait_sec: float,
    backend: str,
    transcript_dir: Path | None,
    message: str,
    deliver: Callable[[Path, str, str, float], bool],
) -> Routing:
    def fresh(reason: str) -> Routing:
        return Routing(ACTION_FRESH, reason, decision)

    owner = decision.owner
    if decision.route == ROUTE_FRESH or owner is None:
        return fresh(decision.reason)
    if decision.route == ROUTE_MESSAGE:
        # An unrecorded live owner has no harness; the inbox is only drained by
        # the Claude Code hook, so an unread message just gets withdrawn.
        if owner.harness not in (None, BACKEND) or message_wait_sec <= 0:
            return fresh("owner-running-no-delivery-channel")
        # The hook knows its session by Claude Code's own id (the transcript name).
        target = owner.resume_id or owner.session_id
        if deliver(state_dir / "inbox", target, message, message_wait_sec):
            return Routing(ACTION_DELIVERED, "owner-took-message", decision)
        return fresh("owner-did-not-take-message")
    assert decision.route == ROUTE_RESUME
    if backend != owner.harness or backend not in RESUMABLE_BACKENDS:
        return fresh("resume-unsupported-for-backend")
    if backend == "gptme":
        source = gptme_conversation(owner)
        if source is None or not source.is_file():
            return fresh("owner-transcript-not-resumable-here")
    elif (
        transcript_dir is None
        or not (transcript_dir / f"{owner.resume_id}.jsonl").is_file()
    ):
        return fresh("owner-transcript-not-resumable-here")
    lock = lock_owner(state_dir, owner.session_id)
    if lock is None:
        return Routing(ACTION_DEFER, "owner-resume-in-flight", decision)
    return Routing(ACTION_RESUME, decision.reason, decision, lock)


def resume_argv(
    runner_argv: list[str],
    resume_id: str,
    ref: str,
    *,
    gptme_source: Path | None = None,
) -> list[str]:
    """Turn a fresh runner argv (prompt last) into a forked resume.

    Claude Code needs a runner that forwards ``--claude-args`` to ``claude``
    next to its own ``--session-id``; gptme (``gptme_source`` set, the owner's
    conversation directory) needs one that copies that directory into its logs
    home under the run's conversation name (``--gptme-fork-from``). ``run.sh``
    does both.
    """
    *head, prompt = runner_argv
    if gptme_source is not None:
        fork_args = ["--gptme-fork-from", str(gptme_source)]
    else:
        fork_args = ["--claude-args", f"--resume {resume_id} --fork-session"]
    return [*head, *fork_args, RESUME_PREAMBLE.format(ref=ref) + prompt]


def gptme_conversation(owner: Owner) -> Path | None:
    """The owner's gptme ``conversation.jsonl``, or ``None`` without a handle."""
    if not owner.logs_home or not owner.resume_id:
        return None
    return Path(owner.logs_home) / owner.resume_id / "conversation.jsonl"


def count_lines(path: Path) -> int:
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


def write_line_delta(fork: Path, inherited: int, dest: Path) -> Path:
    """Copy a forked gptme conversation without its first ``inherited`` lines.

    gptme messages carry no id, but a fork only appends to the copied log, so
    the owner's history is exactly the leading lines. Same reason as
    :func:`write_delta`: accounting must not bill the owner's turns again.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
    with fork.open("rb") as src, tmp.open("wb") as out:
        for index, line in enumerate(src):
            if index >= inherited:
                out.write(line)
    tmp.replace(dest)
    return dest


def transcript_uuids(path: Path) -> frozenset[str]:
    found = set()
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                value = json.loads(line).get("uuid")
            except (ValueError, AttributeError):
                continue
            if value:
                found.add(str(value))
    return frozenset(found)


def write_delta(fork: Path, inherited: frozenset[str], dest: Path) -> Path:
    """Copy a forked transcript without the history it inherited.

    ``--fork-session`` copies the owner's records (same ``uuid``) into the new
    file; accounting the whole file would bill the owner's tokens and tool calls
    to this run again. The full fork stays where ``claude`` wrote it.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
    with (
        fork.open(encoding="utf-8", errors="replace") as src,
        tmp.open("w", encoding="utf-8") as out,
    ):
        for line in src:
            try:
                if json.loads(line).get("uuid") in inherited:
                    continue
            except (ValueError, AttributeError, TypeError):
                pass
            out.write(line)
    tmp.replace(dest)
    return dest


def with_prompt(
    plan: Any, resume_id: str, ref: str, *, gptme_source: Path | None = None
) -> Any:
    """Copy of an ``ItemPlan`` whose runner resumes ``resume_id``."""
    argv = resume_argv(plan.runner_argv, resume_id, ref, gptme_source=gptme_source)
    return replace(plan, runner_argv=argv, prompt=argv[-1])


def resume_gptme(
    owner: Owner,
    plan: Any,
    state_dir: Path,
    execute: Callable[[Any], Any],
) -> tuple[Any, Any]:
    """Resume a gptme owner by forking its conversation (``--gptme-fork-from``).

    ``execute`` runs a plan and returns its outcome. The fork's path is only
    known after the run (the runner names it), so "started" means the run
    reported a conversation longer than the one it copied; the inherited lines
    are dropped from the accounted trajectory. A resume that never started
    falls back to the fresh plan in the same dispatch.
    """
    source = gptme_conversation(owner)
    try:
        if source is None:
            raise OSError("owner has no gptme logs home")
        inherited = count_lines(source)
    except OSError as exc:
        logger.warning(f"WARN: owner conversation unreadable ({exc}); starting fresh")
        return plan, execute(plan)
    resumed = with_prompt(
        plan,
        owner.resume_id or "",
        f"{plan.repo}#{plan.number}",
        gptme_source=source.parent,
    )
    outcome = execute(resumed)
    fork = Path(outcome.trajectory_path) if outcome.trajectory_path else None
    # Never account inherited history, even if the fork never grew or cannot
    # be read. Only a successfully separated delta is safe to account.
    outcome.trajectory_path = ""
    try:
        started = fork is not None and count_lines(fork) > inherited
    except OSError:
        started = False
    log_route(
        state_dir,
        {
            "phase": "resume-result",
            "session_id": plan.session_id,
            "owner_session_id": owner.session_id,
            "started": started,
            "exit_code": outcome.exit_code,
            "duration_seconds": outcome.duration_seconds,
        },
    )
    if started and fork is not None:
        try:
            delta = write_line_delta(
                fork, inherited, state_dir / "trajectories" / f"{plan.session_id}.jsonl"
            )
            outcome.trajectory_path = str(delta)
        except OSError as exc:
            # The fork still holds the owner's already-accounted history, so
            # accounting it would count those records twice. Account nothing.
            logger.warning(
                f"WARN: could not separate resumed conversation, not accounting it: {exc}"
            )
        return resumed, outcome
    if outcome.counted_failure and not (outcome.rate_limited or outcome.infra_failure):
        logger.warning(
            "WARN: resume did not start a session; falling back to a fresh one"
        )
        return plan, execute(plan)
    return resumed, outcome
