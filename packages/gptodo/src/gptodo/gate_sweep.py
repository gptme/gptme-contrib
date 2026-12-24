"""One gate sweep for every waiting task (``gptodo gate sweep [--apply]``).

``gptodo gate watch`` resolves one task's wait inside a session. The sweep runs
the same resolution over every ``state: waiting`` task so a workspace can put a
single command on a timer instead of growing its own evaluator:

* ``pr`` / ``issue`` gates: all refs resolved in one batched GraphQL query
  (a PR resolves when merged or closed, an issue when closed);
* ``time`` gates: the deadline has passed;
* ``task`` gates: every effective dependency is terminal (as ``gate watch``);
* ``event`` gates: the authored ``probe:``, at most once per
  ``--event-interval`` per task (the receipt's ``next_eligible``);
* ``decision`` gates: never resolved by a probe; only the deadline acts.

A waiting task with no ``gate:`` is evaluated (its ``probe:`` or
``waiting_for``) for the receipt only and never released. Its probe runs at
most once per ``--ungated-interval`` (defaults to ``--event-interval``); an
agent whose own releaser owns legacy waits can lengthen it so report-only
probes do not spend API quota at the event-gate rate.

``--force`` ignores both intervals for that run, including the report-only
probe's.

A gate whose deadline passed unresolved runs its ``on_timeout``:

* ``default``: only for ``reversible: true`` gates. The task is released to
  ``todo`` with ``next_action`` naming the recorded default. Anything else
  falls back to ``escalate``;
* ``escalate``: stamps ``gate.escalated`` and reports the task once; later
  sweeps leave the decision to the owner;
* ``drop``: cancels the task and appends a visible notice to its body.

Without ``--apply`` nothing is written to task files; the planned action is
reported. Ungated waiting tasks are evaluated and reported, never released.

Every evaluation writes a receipt (``last_checked``, ``result``, ``source``,
``next_eligible``) to ``state/gate-receipts.json`` next to ``tasks/`` (override
with ``GPTODO_GATE_RECEIPTS``), shown by ``gptodo show``/``explain``/
``check-waiting``. Fail-safe like ``gate watch``: an unreachable API or a
failing probe reads as still waiting, never as resolved.
"""

from __future__ import annotations

try:
    import fcntl

    _HAVE_FLOCK = True
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]
    _HAVE_FLOCK = False

import json
import os
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gptodo.frontmatter_compat import frontmatter
from gptodo.gate import Gate, GateKind, OnTimeout, parse_gate, parse_github_ref, validate_gate
from gptodo.gate_watch import _depends, _deps_terminal, _is_url_dep, resolve_watch
from gptodo.lifecycle import StaleTaskError, TransitionError, mutate_task
from gptodo.utils import get_task_stores, parse_wait

RECEIPTS_ENV = "GPTODO_GATE_RECEIPTS"
DEFAULT_EVENT_INTERVAL = timedelta(minutes=15)
# Upper bound for any sweep interval: ``now + interval`` must stay inside
# datetime's range (year 9999). The CLI enforces this bound while parsing its
# options, but ``sweep()`` is public and its callers pass timedeltas directly,
# so the bound is also validated at the point of use.
MAX_INTERVAL = timedelta(days=100 * 365)
GRAPHQL_BATCH = 50

# (owner, repo, number, kind) — kind is the gate kind value ("pr" or "issue").
# The kind is part of the key so a ref of the wrong GitHub type cannot resolve
# a gate (a closed Issue is not a closed PR).
GithubKey = tuple[str, str, int, str]
# Maps a key to the GitHub state, or None when unknown.
GithubFetcher = Callable[[list[GithubKey]], dict[GithubKey, str | None]]

_GRAPHQL_TYPENAMES = {GateKind.PR.value: "PullRequest", GateKind.ISSUE.value: "Issue"}


@dataclass
class Receipt:
    """The record of one evaluation. ``result`` is one of:

    ``resolved``, ``waiting``, ``timeout``, ``error``, ``uncheckable``,
    ``invalid`` (malformed gate) or ``skipped`` (event probe not yet eligible;
    never persisted, the previous receipt stands).
    """

    task: str
    last_checked: str
    result: str
    source: str
    detail: str
    next_eligible: str | None = None
    action: str | None = None  # release | default | escalate | drop
    applied: bool = False
    # Written by the report-only probe of a task without a ``gate:``. The
    # throttle reads this instead of parsing ``detail`` (kept in the JSON so a
    # later sweep can tell an ungated receipt from a gated one).
    ungated: bool = False


def _to_utc(dt: datetime) -> datetime:
    """Convert to UTC, saturating instead of overflowing.

    The conversion can exceed datetime's year bounds, for a stored offset
    (``9999-12-31T23:59:59-05:00``) or in libc's intermediate local-time
    conversion for naive year 1/9999. One such value in a task or receipt must
    not abort the sweep for every other task.
    """
    try:
        return dt.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        bound = datetime.min if dt.year == 1 else datetime.max
        return bound.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return _to_utc(dt).isoformat(timespec="seconds")


def _wait_floor(value: Any) -> datetime | None:
    """An aware instant, preserving gptodo's local-time naive/date semantics."""
    parsed = parse_wait(value)
    if parsed is None:
        return None
    if not isinstance(parsed, datetime):
        parsed = datetime(parsed.year, parsed.month, parsed.day)
    # astimezone interprets naive datetimes in the host's local timezone,
    # using the offset at the floor (not today's offset across a DST change).
    return _to_utc(parsed)


def _wait_unparseable(value: Any) -> bool:
    """True when ``wait:`` is set but names no instant the sweep can honour."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return False
    return parse_wait(value) is None


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _norm_key(key: GithubKey) -> GithubKey:
    return key[0].lower(), key[1].lower(), key[2], key[3]


# --- receipts ---------------------------------------------------------------


def receipts_path(tasks_dir: Path) -> Path:
    override = os.environ.get(RECEIPTS_ENV)
    if override:
        return Path(override)
    return tasks_dir.parent / "state" / "gate-receipts.json"


def load_receipts(path: Path) -> dict[str, dict[str, Any]]:
    """Receipts by task name; a missing or corrupt file reads as empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def receipt_for(tasks_dir: Path, task_name: str) -> dict[str, Any] | None:
    return load_receipts(receipts_path(tasks_dir)).get(task_name)


def task_receipt_line(task: Any) -> str | None:
    """Find the original store's receipt, including for archived task files."""
    roots = [root for _, root in (get_task_stores() or [])]
    roots.extend(parent for parent in task.path.parents if parent.name == "tasks")
    root = next(
        (
            root
            for root in sorted(roots, key=lambda p: len(p.parts), reverse=True)
            if task.path.is_relative_to(root)
        ),
        task.path.parent,
    )
    receipt = receipt_for(root, task.name)
    if receipt is not None:
        return format_receipt(receipt)
    if "gate" in task.metadata and task.state == "waiting":
        return "never checked by gptodo gate sweep"
    return None


def format_receipt(receipt: dict[str, Any]) -> str:
    """One line for ``show``/``explain``/``check-waiting``."""
    parts = [
        f"{receipt.get('result', '?')} at {receipt.get('last_checked', '?')}",
        f"via {receipt.get('source', '?')}",
    ]
    if receipt.get("next_eligible"):
        parts.append(f"next eligible {receipt['next_eligible']}")
    if receipt.get("action"):
        verb = "applied" if receipt.get("applied") else "planned"
        parts.append(f"{verb}: {receipt['action']}")
    detail = receipt.get("detail")
    line = "; ".join(parts)
    return f"{line} — {detail}" if detail else line


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    with open(lock, "a") as handle:
        if _HAVE_FLOCK:
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if _HAVE_FLOCK:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _store_receipts(path: Path, receipts: list[Receipt]) -> None:
    """Merge *receipts* into the file (atomic replace). The caller holds ``_locked(path)``."""
    if not receipts:
        return
    data = load_receipts(path)
    for receipt in receipts:
        data[receipt.task] = {k: v for k, v in asdict(receipt).items() if k != "task"}
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


# --- GitHub ------------------------------------------------------------------


def build_graphql_query(keys: list[GithubKey]) -> str:
    fields = []
    for i, (owner, repo, number, _kind) in enumerate(keys):
        # parse_github_ref restricts owner/repo to [\w.-]+; json.dumps quotes them.
        # __typename is retained so a ref of the wrong GitHub type (an Issue for
        # a ``pr`` gate) is rejected instead of read as a PR state.
        fields.append(
            f"r{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(repo)}) "
            f"{{ issueOrPullRequest(number: {int(number)}) "
            "{ __typename ... on PullRequest { state } ... on Issue { state } } }"
        )
    return "query { " + " ".join(fields) + " }"


def fetch_github_states(
    keys: list[GithubKey], runner: Callable[..., Any] = subprocess.run
) -> dict[GithubKey, str | None]:
    """Resolve every ref with one ``gh api graphql`` call per batch of 50.

    GraphQL returns partial data next to errors (e.g. one deleted repo), so a
    bad ref only blanks its own alias. A failed call leaves the whole batch
    ``None`` (still waiting).
    """
    unique = list(dict.fromkeys(_norm_key(k) for k in keys))
    states: dict[GithubKey, str | None] = {k: None for k in unique}
    for start in range(0, len(unique), GRAPHQL_BATCH):
        batch = unique[start : start + GRAPHQL_BATCH]
        try:
            proc = runner(
                ["gh", "api", "graphql", "-f", f"query={build_graphql_query(batch)}"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            payload = json.loads(proc.stdout or "null")
        except (OSError, subprocess.TimeoutExpired, ValueError):
            continue
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            continue
        for i, key in enumerate(batch):
            repo = data.get(f"r{i}")
            item = repo.get("issueOrPullRequest") if isinstance(repo, dict) else None
            if not isinstance(item, dict):
                continue
            # A ref of the wrong type (e.g. an Issue named by a ``pr`` gate)
            # must stay unknown: a closed Issue is not a closed PR.
            typename = item.get("__typename")
            if typename and typename != _GRAPHQL_TYPENAMES.get(key[3]):
                continue
            state = item.get("state")
            states[key] = state if isinstance(state, str) else None
    return states


# --- evaluation ----------------------------------------------------------------

_RESOLVED_STATES = {GateKind.PR: {"MERGED", "CLOSED"}, GateKind.ISSUE: {"CLOSED"}}


def _github_key(gate: Gate) -> GithubKey | None:
    if gate.kind in _RESOLVED_STATES and gate.ref:
        parsed = parse_github_ref(gate.ref)
        if not parsed:
            return None
        owner, repo, number = parsed
        return _norm_key((owner, repo, number, gate.kind.value))
    return None


_UNGATED_NOTE = " (no gate: report only)"


def _evaluate(
    name: str,
    path: Path,
    metadata: dict[str, Any],
    tasks_dir: Path,
    *,
    now: datetime,
    github: dict[GithubKey, str | None],
    prior: dict[str, Any] | None,
    event_interval: timedelta,
    force: bool,
    ungated_interval: timedelta | None = None,
    apply: bool = False,
) -> tuple[Receipt, Gate | None]:
    stamp = _iso(now)

    def receipt(result: str, source: str, detail: str, nxt: datetime | None = None) -> Receipt:
        return Receipt(name, stamp, result, source, detail, _iso(nxt) if nxt else None)

    if "gate" in metadata:
        gate = parse_gate(metadata)
        if gate is None:
            return receipt("invalid", "gate", "; ".join(validate_gate(metadata))), None
    else:
        gate = None

    # ``wait:`` is a floor: nothing probes, releases or times out the task
    # before it, so a sweep must not act on a task its author deferred.
    # A floor the sweep cannot read fails closed: releasing early is the
    # irreversible direction, and lint-frontmatter already flags the value.
    raw_wait = metadata.get("wait")
    if _wait_unparseable(raw_wait):
        return (
            receipt("waiting", "wait", f"unparseable wait: {raw_wait!r}; holding until fixed"),
            gate,
        )
    floor = _wait_floor(raw_wait)
    if floor is not None and now < floor:
        return receipt("waiting", "wait", f"wait floor {_iso(floor)} not reached", floor), gate

    def throttled(source: str, cap: timedelta | None = None) -> Receipt | None:
        # A floor receipt records authored deferral, not an executed probe.
        # The current metadata above is authoritative after wait edits/removal.
        if prior and prior.get("source") == "wait":
            return None
        eligible = _parse_iso((prior or {}).get("next_eligible"))
        # A gated probe never waits longer than *cap* since the last check when
        # the prior receipt came from a gateless probe (a longer --ungated-interval;
        # the gate was added afterwards), otherwise its timeout would slip. A
        # prior gated receipt keeps its own stored next_eligible.
        last = _parse_iso((prior or {}).get("last_checked"))
        # The structured flag is authoritative; ``source``/``detail`` are read
        # only for receipts written before it existed, so a hand-edited or
        # unrelated receipt can never be mistaken for an ungated one.
        if "ungated" in (prior or {}):
            prior_ungated = bool((prior or {})["ungated"])
        else:
            prior_ungated = (prior or {}).get("source") == "no gate" or str(
                (prior or {}).get("detail", "")
            ).endswith(_UNGATED_NOTE)
        if cap is not None and prior_ungated and eligible is not None and last is not None:
            try:
                eligible = min(eligible, last + cap)
            except OverflowError:
                pass
        # An --apply sweep must not sit behind the throttle of a sweep that only
        # planned the action (dry run) or failed to apply it. Report-only sweeps
        # keep the throttle, so a scheduled dry run does not re-probe every time.
        unapplied = bool(prior and prior.get("action") and not prior.get("applied"))
        if not force and not (apply and unapplied) and eligible is not None and now < eligible:
            return receipt(
                "skipped", source, f"probe not eligible until {_iso(eligible)}", eligible
            )
        return None

    def run_watch(source_prefix: str, interval: timedelta | None) -> Receipt:
        watch = resolve_watch(path, tasks_dir)
        if watch is None:
            return receipt("uncheckable", source_prefix, "no checkable condition")
        nxt = now + interval if interval else None
        try:
            ok, detail = watch.check()
        except Exception as exc:  # fail-safe: an error is still waiting
            return receipt("error", watch.source, f"{exc} (still waiting)", nxt)
        return receipt("resolved" if ok else "waiting", watch.source, detail, nxt)

    if gate is None:
        if skip := throttled("no gate"):
            return skip, None
        result = run_watch(
            "no gate", event_interval if ungated_interval is None else ungated_interval
        )
        result.ungated = True
        result.detail += _UNGATED_NOTE
        return result, None

    kind = gate.kind
    if kind in _RESOLVED_STATES:
        key = _github_key(gate)
        state = github.get(key) if key else None
        source = f"gate:{kind.value} {gate.ref} (graphql)"
        if state is None:
            result = receipt("error", source, "GitHub state unavailable (still waiting)")
        elif state in _RESOLVED_STATES[kind]:
            result = receipt("resolved", source, f"state {state}")
        else:
            result = receipt("waiting", source, f"state {state}")
    elif kind is GateKind.TIME:
        assert gate.deadline is not None  # validate_gate requires it
        ok = now >= gate.deadline
        result = receipt(
            "resolved" if ok else "waiting",
            f"gate:time {_iso(gate.deadline)}",
            "deadline reached" if ok else "deadline not reached",
        )
    elif kind is GateKind.TASK:
        result = throttled("gate:task", event_interval) or run_watch("gate:task", event_interval)
    elif kind is GateKind.EVENT:
        result = throttled("gate:event probe", event_interval) or run_watch(
            "gate:event", event_interval
        )
    else:  # decision: only a human answer (an edit to the task) resolves it
        result = receipt("waiting", "gate:decision", f"awaiting {gate.actor}: {gate.question}")

    if (
        result.result == "waiting"
        and kind is not GateKind.TIME
        and gate.deadline is not None
        and now >= gate.deadline
    ):
        detail = f"deadline {_iso(gate.deadline)} passed; {result.detail}"
        result = Receipt(name, stamp, "timeout", result.source, detail, result.next_eligible)
    return result, gate


def _timeout_action(gate: Gate) -> str | None:
    if gate.on_timeout is OnTimeout.DROP:
        return "drop"
    if gate.on_timeout is OnTimeout.DEFAULT and gate.reversible is True and gate.default:
        return "default"
    if gate.on_timeout is not None:  # escalate, or a default that may not auto-apply
        return None if gate.escalated is not None else "escalate"
    return None


def _apply(action: str, path: Path, gate: Gate, now: datetime, metadata: dict[str, Any]) -> None:
    def prepare(post: Any) -> list[tuple[str, str, Any]]:
        # External checks were made against the snapshot, not this locked file.
        # Abort on any metadata change rather than replaying stale evidence or
        # running network/probe commands while holding the mutation lock.
        if post.metadata != metadata:
            raise StaleTaskError("Task changed during evaluation; retry next sweep")
        if action == "release":
            return [("set", "state", "todo")]
        if action == "default":
            return [
                ("set", "state", "todo"),
                ("set", "next_action", f"Gate timed out; apply default: {gate.default}"),
            ]
        if action == "escalate":
            raw = dict(post.metadata["gate"])
            raw["escalated"] = _iso(now)
            return [("set", "gate", raw)]
        if action == "drop":
            notice = (
                f"\n\n> **Dropped by `gptodo gate sweep` at {_iso(now)}**: the {gate.kind.value} "
                f"gate deadline ({_iso(gate.deadline) if gate.deadline else '?'}) passed "
                "unresolved and `on_timeout: drop` is set.\n"
            )
            return [
                ("set", "state", "cancelled"),
                ("set_body", "", post.content.rstrip("\n") + notice),
            ]
        raise ValueError(action)  # pragma: no cover - closed set above

    mutate_task(path, prepare=prepare, expected_state="waiting", now=now)


def _waiting_tasks(tasks_dir: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    waiting: list[tuple[str, Path, dict[str, Any]]] = []
    for path in sorted(tasks_dir.glob("*.md")):
        try:
            metadata = frontmatter.load(path).metadata
        except Exception:
            continue
        if metadata.get("state") == "waiting":
            waiting.append((path.stem, path, metadata))
    return waiting


def sweep(
    tasks_dir: Path,
    *,
    apply: bool = False,
    now: datetime | None = None,
    event_interval: timedelta = DEFAULT_EVENT_INTERVAL,
    force: bool = False,
    ungated_interval: timedelta | None = None,
    github_fetcher: GithubFetcher | None = None,
    write_receipts: bool = True,
    timeout_actions: frozenset[str] | None = None,
) -> list[Receipt]:
    """Evaluate every waiting task in *tasks_dir*; act on them when *apply*.

    *ungated_interval* throttles the report-only probe of tasks without a
    ``gate:`` (``None``: same as *event_interval*). ``timedelta(0)`` keeps its
    old meaning of "no throttle". A negative interval, or one larger than
    :data:`MAX_INTERVAL`, is rejected here (``ValueError``) rather than
    overflowing ``now + interval`` later.

    *timeout_actions* limits which ``on_timeout`` actions (``default``,
    ``escalate``, ``drop``) this sweep may plan; ``None`` allows all. A held
    action is reported in the receipt detail and left to the agent's own
    policy, so an agent can adopt the sweep before it trusts every action.

    Sweeps that write receipts run one at a time: a second one waits, then
    reads the tasks and receipts the first one left. Otherwise both would run
    every probe, and the later writer could replace an applied receipt with
    its own failed attempt.
    """
    for label, interval in (
        ("event_interval", event_interval),
        ("ungated_interval", ungated_interval),
    ):
        if interval is not None and not (timedelta(0) <= interval <= MAX_INTERVAL):
            raise ValueError(f"{label} must be between zero and 100 years, got {interval!r}")
    if not _waiting_tasks(tasks_dir):
        return []  # nothing to check, so don't create the receipts directory or lock
    store = receipts_path(tasks_dir)
    with _locked(store) if write_receipts else nullcontext():
        receipts = _evaluate_all(
            tasks_dir,
            store,
            apply=apply,
            # Read after the lock, so a sweep that had to wait is not in the past.
            now=now or datetime.now(timezone.utc),
            event_interval=event_interval,
            force=force,
            ungated_interval=ungated_interval,
            github_fetcher=github_fetcher,
            timeout_actions=timeout_actions,
        )
        if write_receipts:
            _store_receipts(store, [r for r in receipts if r.result != "skipped"])
    return receipts


def _evaluate_all(
    tasks_dir: Path,
    store: Path,
    *,
    apply: bool,
    now: datetime,
    event_interval: timedelta,
    force: bool,
    ungated_interval: timedelta | None,
    github_fetcher: GithubFetcher | None,
    timeout_actions: frozenset[str] | None,
) -> list[Receipt]:
    """The body of :func:`sweep`: evaluate, and act when *apply*. Stores nothing."""
    priors = load_receipts(store)
    waiting = _waiting_tasks(tasks_dir)

    keys = []
    for _name, _path, metadata in waiting:
        if _wait_unparseable(metadata.get("wait")):
            continue
        floor = _wait_floor(metadata.get("wait"))
        if floor is not None and now < floor:
            continue
        gate = parse_gate(metadata)
        key = _github_key(gate) if gate else None
        if key:
            keys.append(key)
    github = (github_fetcher or fetch_github_states)(keys) if keys else {}

    receipts: list[Receipt] = []
    for name, path, metadata in waiting:
        result, gate = _evaluate(
            name,
            path,
            metadata,
            tasks_dir,
            now=now,
            github=github,
            prior=priors.get(name),
            event_interval=event_interval,
            force=force,
            ungated_interval=ungated_interval,
            apply=apply,
        )
        if gate is not None:
            if result.result == "resolved":
                result.action = "release"
            elif result.result == "timeout":
                result.action = _timeout_action(gate)
                deps = _depends(metadata)
                deps_held = False
                if result.action == "default" and deps:
                    # A default answer must not release work whose prerequisites
                    # are still open; the task would be picked up blocked.
                    # URL dependencies cost a GitHub call, so a hold is only
                    # rechecked once per event_interval. Task files are free.
                    remote = any(_is_url_dep(d) for d in deps)
                    prior = priors.get(name) or {}
                    # Only a hold stamped by this block throttles the URL lookup; a
                    # planned or applied action carries the probe throttle instead.
                    recheck = (
                        _parse_iso(prior.get("next_eligible"))
                        if remote
                        and not force
                        and prior.get("result") == "timeout"
                        and not prior.get("action")
                        and "on_timeout default held" in str(prior.get("detail", ""))
                        else None
                    )
                    if recheck is not None and now < recheck:
                        deps_done = False
                        deps_detail = f"URL dependencies not rechecked until {_iso(recheck)}"
                    else:
                        deps_done, deps_detail = _deps_terminal(tasks_dir, deps)
                        recheck = now + event_interval if remote else None
                    if not deps_done:
                        # Local-only deps have no recheck of their own: keep the probe
                        # throttle run_watch stamped instead of clearing it.
                        if recheck is not None:
                            result.next_eligible = _iso(recheck)
                        result.detail += f"; on_timeout default held: {deps_detail}"
                        result.action = None
                        deps_held = True
                if (
                    result.action is not None
                    and timeout_actions is not None
                    and result.action not in timeout_actions
                ):
                    result.detail += (
                        f"; on_timeout {result.action} held: not enabled for this sweep"
                    )
                    result.action = None
                elif result.action is None and not deps_held:
                    result.detail += (
                        f"; already escalated {_iso(gate.escalated)}, owner decides"
                        if gate.escalated
                        else "; no on_timeout set"
                    )
            if apply and result.action:
                try:
                    _apply(result.action, path, gate, now, metadata)
                    result.applied = True
                except (StaleTaskError, TransitionError, OSError) as exc:
                    result.result = "error"
                    result.detail += f"; {result.action} failed: {exc}"
        receipts.append(result)
    return receipts
