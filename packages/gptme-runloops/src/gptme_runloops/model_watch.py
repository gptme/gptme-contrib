"""Watch a public model catalog and run a command once per new official launch.

One poll per invocation; schedule it with cron or a systemd timer. The command is
the caller's own dispatch entry point, so this module knows nothing about how a
session starts. It must queue the work and return within ``COMMAND_TIMEOUT``: a
command that runs the session itself is killed, counted as failed and retried.

- State is per consumer: two agents watching the same catalog need two state files.
- Polls on one state file do not overlap: a poll that finds another running skips.
- The first poll records what is already listed and runs nothing.
- An id is recorded only after its command succeeds, so a failed dispatch is retried
  on the next poll. The command can therefore see an id twice and must tolerate it.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from gptme_runloops.utils.lock import RunLoopLock

CATALOG_URL = "https://openrouter.ai/api/v1/models"
# Anthropic flagship ids, e.g. anthropic/claude-opus-5.6. Patterns match the full
# catalog id, vendor included, so a third party's ``somevendor/claude-opus-6`` does
# not match. Dated snapshots and ``:thinking`` variants do not match either.
DEFAULT_PATTERN = r"anthropic/claude-(?:opus|sonnet|haiku|fable|mythos)-\d+(?:\.\d+)?"
COMMAND_TIMEOUT = 120


class WatchError(Exception):
    """The poll could not be trusted; state was left unchanged."""


@dataclass
class PollResult:
    listed: int = 0  # catalog ids matching the patterns; 0 may be a pattern typo
    seeded: bool = False
    unmatched: list[str] = field(
        default_factory=list
    )  # patterns matching no id: typos?
    busy: bool = False  # another poll holds the state file's lock; nothing was done
    dispatched: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)  # dry run only


def fetch_catalog() -> dict[str, int | None]:
    """Full model id (``vendor/name``) -> publish time in unix seconds, if known."""
    url = CATALOG_URL
    request = urllib.request.Request(url, headers={"User-Agent": "gptme-runloops"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            entries = json.load(response)["data"]
        # Skip an entry without a usable id: one bad row must not stop the poll.
        return {
            e["id"]: e.get("created")
            for e in entries
            if isinstance(e, dict) and isinstance(e.get("id"), str)
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise WatchError(f"cannot read catalog {url}: {exc!r}") from exc


def _load_seen(path: Path) -> set[str] | None:
    """Seen ids, or ``None`` before the first poll. Damaged state is an error:
    treating it as a first poll would silently swallow a launch."""
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))["seen"]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise WatchError(f"cannot read state {path}: {exc!r}") from exc
    if not isinstance(seen, list):
        raise WatchError(f"cannot read state {path}: 'seen' is not a list")
    if not all(isinstance(s, str) for s in seen):
        raise WatchError(f"cannot read state {path}: 'seen' holds non-string ids")
    return set(seen)


def _save_seen(path: Path, seen: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump({"seen": sorted(seen)}, handle, indent=1)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _summary(model: str, created: int | None) -> str:
    unknown = f"New model listed: {model} (publish time unknown)"
    # bool is an int, so `true` would read as 1970-01-01T00:00:01; a non-positive
    # stamp is a placeholder, not a publish date.
    if (
        isinstance(created, bool)
        or not isinstance(created, int | float)
        or created <= 0
    ):
        return unknown
    try:
        when = datetime.fromtimestamp(created, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return unknown  # third-party data; the launch itself still counts
    return f"New model listed: {model} (published {when:%Y-%m-%dT%H:%MZ})"


def _run(argv: list[str]) -> int:
    # Own session, so a timeout can kill what a wrapper script spawned, not just
    # the wrapper: an orphan would keep running while the id is retried.
    try:
        proc = subprocess.Popen(argv, start_new_session=True)
    except OSError as exc:
        print(f"command failed: {exc}")
        return -1
    try:
        return proc.wait(timeout=COMMAND_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        print(f"command failed: {exc}")
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        return -1


def poll(
    state: Path,
    command: Sequence[str],
    **kwargs,
) -> PollResult:
    """Run one poll, or skip if another poll on the same state file is running.

    A poll can outlast a short schedule interval (one command per new id, each up to
    ``COMMAND_TIMEOUT``); an overlapping poll would dispatch the same id twice and
    overwrite the other's records. See ``_poll`` for the arguments.
    """
    lock = RunLoopLock(state.parent, f"model-watch-{state.name}")
    if not lock.acquire(record=False):
        return PollResult(busy=True)
    try:
        return _poll(state, command, **kwargs)
    finally:
        lock.release()


def _poll(
    state: Path,
    command: Sequence[str],
    *,
    patterns: Sequence[str] = (DEFAULT_PATTERN,),
    ok_exits: Sequence[int] = (0,),
    dry_run: bool = False,
    fetch: Callable[[], dict[str, int | None]] = fetch_catalog,
    run: Callable[[list[str]], int] = _run,
) -> PollResult:
    """Run *command* for each matching id not seen before.

    ``{id}`` and ``{summary}`` in any argument are replaced. No shell is involved.
    """
    catalog = fetch()
    if not catalog:
        # Seeding from this would make every existing model look new next time.
        raise WatchError("the catalog is empty")
    try:
        compiled = [re.compile(p) for p in patterns]
    except re.error as exc:
        raise WatchError(f"bad --pattern: {exc}") from exc
    listed = {
        model: created
        for model, created in catalog.items()
        if any(c.fullmatch(model) for c in compiled)
    }
    seen = _load_seen(state)
    if seen is None:
        if not dry_run:
            # Everything listed, not just the matches: a later, widened --pattern
            # must not treat the existing catalog as new launches.
            _save_seen(state, set(catalog))
        return PollResult(listed=len(listed), seeded=True)

    unmatched = [
        p
        for p, c in zip(patterns, compiled)
        if not any(c.fullmatch(m) for m in catalog)
    ]
    result = PollResult(listed=len(listed), unmatched=unmatched)
    # Ids that do not match now are recorded too, so a pattern widened later does
    # not replay models listed since the seed.
    # Not while any pattern matches nothing: that is most likely a typo, and
    # recording the catalog then would swallow the launch it was meant to catch.
    ignored = set(catalog) - set(listed) - seen if not unmatched else set()
    if ignored and not dry_run:
        seen |= ignored
        _save_seen(state, seen)
    for model in sorted(set(listed) - seen):
        if dry_run:
            result.pending.append(model)
            continue
        name = model.split("/", 1)[-1]  # {id} is the bare name, e.g. claude-opus-5.6
        values = {"{id}": name, "{summary}": _summary(name, listed[model])}
        argv = [
            re.sub(r"\{id\}|\{summary\}", lambda m: values[m.group()], arg)
            for arg in command
        ]
        if run(argv) in ok_exits:
            seen.add(model)
            _save_seen(state, seen)
            result.dispatched.append(model)
        else:
            result.failed.append(model)
    return result
