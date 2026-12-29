"""Block until a task's wait condition resolves (``gptodo gate watch``).

The in-session counterpart of the durable gates: the same probe the gate
checker uses, evaluated in a loop while a session waits. Run it as a
background task (Claude Code ``run_in_background``, gptme's background shell)
and the session is woken when the command exits.

Probe sources, first match wins:

* ``gate.kind`` ``pr`` / ``issue`` / ``time``: :func:`gptodo.gate.derived_probe`
* ``gate.kind: task``: every effective dependency (nonempty ``requires``,
  otherwise ``depends``) and ``gate.ref``, if it names a task, is terminal;
  a URL dependency resolves when its issue is closed
* ``gate.kind: event``, or no gate: the authored ``probe:`` shell command
* structured ``waiting_for`` conditions: :func:`gptodo.waiting.check_condition`

Fail-safe: an unreachable API, a probe that times out or errors, or a missing
dependency file reads as "still waiting", never as resolved.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gptodo.frontmatter_compat import frontmatter
from gptodo.gate import GateKind, derived_probe, parse_gate
from gptodo.utils import fetch_url_state
from gptodo.waiting import WaitType, check_condition, parse_waiting_for

TERMINAL_STATES = frozenset({"done", "cancelled"})
PROBE_TIMEOUT_S = 60

# (resolved, human-readable detail)
CheckResult = tuple[bool, str]


@dataclass(frozen=True)
class Watch:
    """A resolved probe for one task: what it checks and how."""

    source: str  # e.g. "gate:pr gh pr view ...", "waiting_for", "probe"
    check: Callable[[], CheckResult]


def _task_name(task_id: str) -> str:
    """The task basename ``find_task_file`` resolves, without any ``.md``."""
    name = Path(task_id).name
    return name[: -len(".md")] if name.endswith(".md") else name


def task_exists_lookup(tasks_dir: Path) -> Callable[[str], bool]:
    """``find_task_file(...) is not None`` with the tree scanned once.

    ``find_task_file`` walks the whole tree for every id that has no top-level
    file, so a caller checking many ids (``gptodo lint`` over a waiting stock)
    builds this once and reuses it. Names are read on the first call, so the
    answer reflects the tree at that moment. A top-level file is checked
    directly first, as ``find_task_file`` does, so a case-insensitive
    filesystem matches ``Foo`` to ``foo.md`` the same way in both.
    """
    stems: set[str] | None = None

    def exists(task_id: str) -> bool:
        nonlocal stems
        name = _task_name(task_id)
        try:
            if (tasks_dir / f"{name}.md").is_file():
                return True
        except OSError:
            return False
        if stems is None:
            stems = {p.stem for p in tasks_dir.rglob("*.md")}
        return name in stems

    return exists


def find_task_file(tasks_dir: Path, task_id: str) -> Path | None:
    """Locate ``<task_id>.md`` under *tasks_dir* (including archive subdirs).

    Only the basename is used, like the rest of gptodo (``show``): a task id
    such as ``../other-repo/x`` must not resolve outside the tasks tree.
    """
    name = _task_name(task_id)
    direct = tasks_dir / f"{name}.md"
    try:
        if direct.is_file():
            return direct
    except OSError:
        # Legacy waiting_for prose is also tried as a task reference. It can
        # exceed the filesystem's filename limit (including in encoded bytes).
        # An unstatable reference cannot prove a dependency is terminal.
        return None
    # ``rglob`` treats its argument as a glob, so a task id containing ``[`` or
    # ``*`` would match the wrong file. Compare stems literally instead.
    return _stem_index(tasks_dir).get(name)


# tasks_dir -> (directory mtimes the index was built from, stem -> first path)
_STEM_INDEXES: dict[Path, tuple[tuple[tuple[str, int], ...], dict[str, Path]]] = {}


_SETTLE_NS = 2_000_000_000


def _dir_signature(dirs: tuple[str, ...]) -> tuple[tuple[str, int], ...] | None:
    try:
        return tuple((d, os.stat(d).st_mtime_ns) for d in dirs)
    except OSError:
        return None


def _stem_index(tasks_dir: Path) -> dict[str, Path]:
    """Stem -> the path ``sorted(tasks_dir.rglob("*.md"))`` would find first.

    One sweep resolves many prose ``waiting_for`` strings that name no task, and
    each used to sort a walk of the whole tree (archive included). The index is
    reused while every directory's mtime is unchanged: adding, removing or
    renaming a task file changes its directory's mtime, so an index is only kept once
    the tree has been quiet for a moment. Contents are never read, only names.
    """
    cached = _STEM_INDEXES.get(tasks_dir)
    if cached is not None:
        dirs = tuple(d for d, _ in cached[0])
        if _dir_signature(dirs) == cached[0]:
            return cached[1]
    signature: list[tuple[str, int]] = []
    settled = True
    index: dict[str, Path] = {}
    skipped = False
    pending = [str(tasks_dir)]
    while pending:
        root = pending.pop()
        try:
            # Stat before listing: a change after this point shows as a newer
            # mtime on the next call and rebuilds the index.
            mtime = os.stat(root).st_mtime_ns
            settled = settled and time.time_ns() - mtime > _SETTLE_NS
            entries = list(os.scandir(root))
        except OSError:
            # Like rglob: an unreadable or vanished directory is skipped, the
            # rest of the tree still resolves. Its state is not in the
            # signature, so this index is not kept.
            skipped = True
            continue
        signature.append((root, mtime))
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:  # no d_type and lstat refused: skip it, like rglob
                skipped = True
                continue
            if is_dir:
                pending.append(entry.path)
            elif entry.name.endswith(".md"):
                path = Path(entry.path)
                first = index.get(path.stem)
                if first is None or path < first:
                    index[path.stem] = path
    # Directory mtimes tick coarsely (up to 2 s on some filesystems), so a change
    # soon after a listing can keep the same mtime: only keep an index when every
    # directory had been quiet for _SETTLE_NS *before it was listed*.
    if settled and not skipped:
        _STEM_INDEXES[tasks_dir] = (tuple(signature), index)
    return index


def run_shell_probe(
    command: str, timeout: int = PROBE_TIMEOUT_S, cwd: Path | None = None
) -> CheckResult:
    """Exit 0 means resolved. Errors and timeouts mean still waiting.

    Authored probes use paths relative to the workspace root (``tasks/x.md``),
    so callers run them from there.
    """
    try:
        proc = subprocess.run(
            command, shell=True, capture_output=True, text=True, timeout=timeout, cwd=cwd
        )
    except subprocess.TimeoutExpired:
        return False, f"probe timed out after {timeout}s (still waiting)"
    except OSError as e:
        return False, f"probe failed to start: {e} (still waiting)"
    if proc.returncode == 0:
        return True, f"probe exited 0: {command}"
    return False, f"probe exited {proc.returncode} (still waiting)"


def _tasks_terminal(tasks_dir: Path, task_ids: list[str]) -> CheckResult:
    pending = []
    for task_id in task_ids:
        path = find_task_file(tasks_dir, task_id)
        state = None
        if path is not None:
            try:
                state = frontmatter.load(path).metadata.get("state")
            except Exception:
                state = None
        if state not in TERMINAL_STATES:
            pending.append(f"{task_id}={state or 'missing'}")
    if pending:
        return False, "waiting on task(s): " + ", ".join(pending)
    return True, "task(s) terminal: " + ", ".join(task_ids)


def _is_url_dep(dep: str) -> bool:
    return dep.startswith(("http://", "https://"))


def _urls_closed(urls: list[str]) -> CheckResult:
    """Resolve URL dependencies the way ``ready`` does: a closed issue resolves.

    An unreachable API (``fetch_url_state`` returns ``None``) reads as still
    waiting, matching the module's fail-safe rule.
    """
    pending = []
    for url in urls:
        try:
            info = fetch_url_state(url)
        except Exception:
            info = None
        state = info.get("state") if isinstance(info, dict) else None
        # A merged PR reports ``MERGED``; both are resolved, matching
        # ``is_task_ready`` (only ``OPEN`` blocks) and ``explain``.
        if state not in ("CLOSED", "MERGED"):
            pending.append(f"{url}={state or 'unknown'}")
    if pending:
        return False, "waiting on URL(s): " + ", ".join(pending)
    return True, "URL(s) closed: " + ", ".join(urls)


def _depends(metadata: dict[str, Any]) -> list[str]:
    """Effective dependency list: nonempty ``requires``, otherwise ``depends``.

    Mirrors :func:`gptodo.utils._load_task_info` so a task gate resolves on the
    same dependencies that ``ready``/``explain`` report. Reading only
    ``depends`` would resolve a watch early (``requires: [a, b]`` with ``b``
    still open) or report "no checkable condition" for a valid task gate whose
    ``gate.ref`` is not a task file.
    """
    for field in ("requires", "depends"):
        raw = metadata.get(field)
        if not raw:
            continue
        if not isinstance(raw, (list, tuple)):
            raw = [raw]
        deps = [str(d) for d in raw if d]
        if deps:
            return deps
    return []


def _structured_task_refs(metadata: dict[str, Any]) -> set[str]:
    """Task refs written as an explicit ``{type: task, ref: ...}`` mapping."""
    raw = metadata.get("waiting_for")
    items = raw if isinstance(raw, list) else [raw]
    return {
        str(item["ref"])
        for item in items
        if isinstance(item, dict)
        and str(item.get("type", "task")) == WaitType.TASK.value
        and item.get("ref")
    }


def _waiting_for_check(metadata: dict[str, Any], tasks_dir: Path) -> Watch | None:
    conditions = parse_waiting_for(metadata)
    structured = [c for c in conditions if c.type is not WaitType.TASK]
    task_refs = [c.ref for c in conditions if c.type is WaitType.TASK and c.ref]
    # A bare prose ``waiting_for`` string parses as a legacy TASK condition; only
    # treat it as checkable when it names an existing task file. An explicit
    # ``{type: task}`` mapping is checkable by intent, so a missing file stays
    # "still waiting" instead of making the whole gate uncheckable.
    explicit = _structured_task_refs(metadata)
    task_refs = [r for r in task_refs if r in explicit or find_task_file(tasks_dir, r) is not None]
    if not structured and not task_refs:
        return None

    def check() -> CheckResult:
        details = []
        for cond in structured:
            checked = check_condition(cond)
            if not checked.resolved:
                reason = checked.error or "not yet"
                return False, f"{cond.type.value} {cond.ref}: {reason} (still waiting)"
            details.append(f"{cond.type.value} {cond.ref}")
        if task_refs:
            ok, detail = _tasks_terminal(tasks_dir, task_refs)
            if not ok:
                return False, detail
            details.append(detail)
        return True, "waiting_for resolved: " + "; ".join(details)

    return Watch(source="waiting_for", check=check)


def _deps_terminal(tasks_dir: Path, deps: list[str]) -> CheckResult:
    """Resolve task-file and URL dependencies, each by its own check.

    ``requires`` may name GitHub/Linear URLs (``ready`` resolves those from the
    issue cache); treating them as task ids would look for ``tasks/42.md`` and
    never resolve.
    """
    task_deps = [d for d in deps if not _is_url_dep(d)]
    url_deps = [d for d in deps if _is_url_dep(d)]
    if task_deps:
        ok, detail = _tasks_terminal(tasks_dir, task_deps)
        if not ok:
            return False, detail
    if url_deps:
        return _urls_closed(url_deps)
    return True, "task(s) terminal: " + ", ".join(task_deps)


def resolve_watch(task_path: Path, tasks_dir: Path) -> Watch | None:
    """Return the probe for *task_path*, or ``None`` if nothing is checkable."""
    metadata = frontmatter.load(task_path).metadata
    gate = parse_gate(metadata)
    probe = metadata.get("probe")
    probe = probe.strip() if isinstance(probe, str) and probe.strip() else None

    if gate is not None:
        if gate.kind in (GateKind.PR, GateKind.ISSUE, GateKind.TIME):
            command = derived_probe(gate)
            if command is not None:
                return Watch(
                    source=f"gate:{gate.kind.value} {command}",
                    check=lambda: run_shell_probe(command, cwd=tasks_dir.parent),
                )
        if gate.kind is GateKind.TASK:
            deps = _depends(metadata)
            if (
                gate.ref
                and not _is_url_dep(gate.ref)
                and find_task_file(tasks_dir, gate.ref)
                and gate.ref not in deps
            ):
                deps.append(gate.ref)
            if deps:
                return Watch(
                    source="gate:task " + ", ".join(deps),
                    check=lambda: _deps_terminal(tasks_dir, deps),
                )
            # A task gate with no effective dependency has nothing to watch.
            # Returning None (exit 2) is deliberate: resolving immediately
            # would wake a session on a gate whose ref names no task file, and
            # falling through would silently use an unrelated probe.
            return None

    if probe is not None:
        return Watch(
            source=f"probe {probe}", check=lambda: run_shell_probe(probe, cwd=tasks_dir.parent)
        )

    return _waiting_for_check(metadata, tasks_dir)


def watch_until(
    watch: Watch,
    *,
    timeout: float,
    interval: float,
    follow: bool = False,
    emit: Callable[[str], None],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Poll *watch* until resolved (exit 0) or *timeout* (exit 124).

    By default the first resolution exits 0 — the whole point of a background
    watch is to wake the session. With ``follow`` every state change is emitted
    and polling continues until the timeout; that mode still exits 0 if the
    probe resolved at any point, so a flapping probe (a ``gh`` outage right
    after it fired) never reports "still waiting". One probe per interval,
    never stacked, to keep shared API budgets low.
    """
    deadline = clock() + timeout
    last: bool | None = None
    ever_resolved = False
    while True:
        resolved, detail = watch.check()
        if resolved != last:
            emit(("RESOLVED: " if resolved else "waiting: ") + detail)
            last = resolved
        if resolved:
            ever_resolved = True
            if not follow:
                return 0
        remaining = deadline - clock()
        if remaining <= 0:
            return 0 if ever_resolved else 124
        sleep(min(interval, remaining))
