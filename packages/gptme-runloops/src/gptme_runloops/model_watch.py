"""Watch a public model catalog and run a command once per new official launch.

One poll per invocation; schedule it with cron or a systemd timer. The command is
the caller's own dispatch entry point, so this module knows nothing about how a
session starts. It must queue the work and return within ``COMMAND_TIMEOUT``: a
command that runs the session itself is killed, counted as failed and retried.

- State is per consumer: two agents watching the same catalog need two state files.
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
        return {e["id"]: e.get("created") for e in entries}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise WatchError(f"cannot read catalog {url}: {exc!r}") from exc


def _load_seen(path: Path) -> set[str] | None:
    """Seen ids, or ``None`` before the first poll. Damaged state is an error:
    treating it as a first poll would silently swallow a launch."""
    try:
        seen = json.loads(path.read_text())["seen"]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise WatchError(f"cannot read state {path}: {exc!r}") from exc
    if not isinstance(seen, list):
        raise WatchError(f"cannot read state {path}: 'seen' is not a list")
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
    if not created:
        return f"New model listed: {model} (publish time unknown)"
    when = datetime.fromtimestamp(created, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    return f"New model listed: {model} (published {when})"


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

    result = PollResult(listed=len(listed))
    # Ids that do not match now are recorded too, so a pattern widened later does
    # not replay models listed since the seed.
    ignored = set(catalog) - set(listed) - seen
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
