"""Bob-workspace StatusProvider for ``gptme-util status``.

Registers as the ``bob`` entry point under the ``gptme.status_providers``
group.  Only contributes data when running inside Bob's workspace (detected by
the presence of a ``tasks/`` directory and ``gptme.toml``).  Returns empty
data everywhere else so the provider is safe to install globally.

Entry-point registration (``pyproject.toml``):

.. code-block:: toml

    [project.entry-points."gptme.status_providers"]
    bob = "gptme_bob_status.provider:make_provider"
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

try:
    from gptme.status_provider import StatusProvider
except ImportError:
    # Fallback: define StatusProvider as a Protocol if not available in gptme
    @runtime_checkable
    class StatusProvider(Protocol):  # type: ignore[no-redef]
        """Protocol for status providers."""

        name: str

        def collect(self) -> dict[str, Any]:
            """Collect status data."""
            ...

        def narrative_sections(self) -> list[str]:
            """Generate narrative status sections."""
            ...


try:
    from gptme.util.git_cmd import GIT_CMD
except ImportError:
    GIT_CMD = "git"

logger = logging.getLogger(__name__)

# (repo, attention watermark). The watermark is a *rot-attention* threshold, not a
# cap: crossing it means "triage this queue for stale/red/duplicate PRs", never
# "stop opening PRs". Queue depth must never gate work.
_TRACKED_REPOS: list[tuple[str, int | None]] = [
    ("gptme/gptme", 10),
    ("gptme/gptme-contrib", None),
    ("gptme/gptme-cloud", 3),
    ("ErikBjare/bob", None),
]


def _run(cmd: list[str], *, timeout: int = 10) -> str:
    try:
        return subprocess.check_output(
            cmd, text=True, stderr=subprocess.DEVNULL, timeout=timeout
        ).strip()
    except Exception:
        return ""


def _git_root() -> Path | None:
    raw = _run([GIT_CMD, "rev-parse", "--show-toplevel"])
    return Path(raw) if raw else None


def _is_bob_workspace() -> bool:
    root = _git_root() or Path.cwd()
    return (root / "tasks").is_dir() and (root / "gptme.toml").is_file()


def _active_tasks(lines: int = 3) -> list[dict]:
    raw = _run(["gptodo", "status", "--compact"], timeout=15)
    if not raw:
        return []
    tasks: list[dict] = []
    # --compact groups rows under section headers ("📥 BACKLOG (1):",
    # "🏃 ACTIVE (2):", ...); only rows under the ACTIVE header are active.
    in_active = False
    for line in raw.splitlines():
        line = line.strip()
        if re.match(r"^\S+\s+[A-Z][A-Z_-]*\s+\(\d+\):$", line):
            in_active = line.split()[1] == "ACTIVE"
            continue
        if (
            not in_active
            or not line
            or line.startswith("📋")
            or line.startswith("Summary")
            or line == "0 tasks"
        ):
            continue
        parts = line.split(None, 1)
        if len(parts) >= 2:
            task_id = parts[0]
            # gptodo compact recency is "(5m ago)" / "(<1m ago)": digit+unit then
            # "ago" with no space between number and unit letter.  Anchor on that
            # digit+unit shape so broader parentheticals like "(approved 2 days ago)"
            # are left intact.
            title = re.sub(r"\s+\(<?\d+\w+\s+ago\)\s*$", "", parts[1]).strip()
            tasks.append({"id": task_id, "title": title})
    return tasks[:lines]


def _pr_queue() -> list[dict]:
    """Open-PR depth per tracked repo.

    Delegates to gptme's generic ``cmd_status._pr_queue`` when available (it is
    exposed for StatusProvider implementations); the local copy below is only a
    fallback for gptme versions that predate it.  Upstream names the watermark
    ``cap``; we surface it as ``watermark`` because queue depth is a
    rot-attention signal here, never a cap.
    """
    try:
        from gptme.cli.cmd_status import _pr_queue as _upstream_pr_queue
    except ImportError:
        return _pr_queue_local()
    try:
        rows = _upstream_pr_queue(_TRACKED_REPOS)
        return [
            {"repo": row["repo"], "count": row["count"], "watermark": row["cap"]}
            for row in rows
        ]
    except Exception:
        # Upstream is a private helper: if it raises or changes shape, degrade to
        # the local loop instead of aborting status collection entirely.
        logger.warning("Upstream PR queue failed; using local fallback", exc_info=True)
        return _pr_queue_local()


def _pr_queue_local() -> list[dict]:
    author = _run(["gh", "api", "user", "--jq", ".login"], timeout=10)
    if not author:
        return []
    rows: list[dict] = []
    for repo, watermark in _TRACKED_REPOS:
        prs_json = _run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                repo,
                "--author",
                author,
                "--state",
                "open",
                "--json",
                "number,title",
            ],
            timeout=15,
        )
        if not prs_json:
            continue
        try:
            prs = json.loads(prs_json)
        except json.JSONDecodeError:
            continue
        rows.append({"repo": repo, "count": len(prs), "watermark": watermark})
    return rows


def _show_units(pattern: str, *properties: str) -> list[dict[str, str]]:
    """Return ``systemctl --user show`` properties, one dict per matched unit."""
    out = _run(
        [
            "systemctl",
            "--user",
            "show",
            "--all",
            "--no-pager",
            f"--property={','.join(properties)}",
            pattern,
        ]
    )
    return [
        dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        for block in out.split("\n\n")
        if block.strip()
    ]


def _unit_prefix() -> str:
    """Prefix of the agent's systemd units: ``[agent] name`` in ``gptme.toml``.

    Empty when unset, so that no unit name is assumed.
    """
    root = _git_root() or Path.cwd()
    try:
        import tomlkit  # a gptme dependency

        config = tomlkit.parse((root / "gptme.toml").read_text(encoding="utf-8"))
        return str(config["agent"]["name"]).strip().lower()  # type: ignore[index]
    except Exception:
        return ""


def _service_status() -> list[dict]:
    prefix = _unit_prefix()
    if not prefix:
        return []
    services = [
        ("Operator loop", f"{prefix}-operator-loop.service"),
        ("Autonomous", f"{prefix}-autonomous.service"),
    ]
    results: list[dict] = []
    for label, unit in services:
        rows = _show_units(unit, "ActiveState", "Type", "LoadState")
        props = rows[0] if rows else {}
        status = props.get("ActiveState") or "unknown"
        if status == "active":
            icon = "✓"
        elif status == "activating":
            icon = "⚠"
        elif (
            status == "inactive"
            and props.get("Type") == "oneshot"
            and props.get("LoadState") == "loaded"
        ):
            # A oneshot unit is inactive between runs; that is not an outage.
            icon = "·"
            status = "idle"
        else:
            icon = "✗"
        results.append({"label": label, "icon": icon, "status": status})
    return results


def _dead_timers() -> int:
    """Count the agent's enabled timers that are stopped or failed.

    A deliberately disabled timer is not dead, and a failed one is.
    """
    prefix = _unit_prefix()
    if not prefix:
        return 0
    return sum(
        props.get("ActiveState") in {"inactive", "failed"}
        and props.get("UnitFileState") == "enabled"
        for props in _show_units(f"{prefix}-*.timer", "ActiveState", "UnitFileState")
    )


def _task_summary(t: dict) -> dict:
    """Return a compact summary of a task for use in status table cells.

    Full task objects from ``gptodo --jsonl`` are ~30+ fields; table cells only
    need id/title/priority for at-a-glance status. Narrative sections render
    these compact fields directly.
    """
    task_id = t.get("id", "?")
    summary: dict = {"id": task_id, "title": t.get("name") or task_id}
    if t.get("priority"):
        summary["priority"] = t["priority"]
    return summary


def _first_nonempty_line(value: object, limit: int) -> str:
    """Return the first non-empty stripped line, truncated to ``limit`` chars."""
    return next(
        (
            line.strip()[:limit]
            for line in str(value or "").splitlines()
            if line.strip()
        ),
        "",
    )


def _blockers(limit: int = 3) -> list[dict]:
    # `gptodo ready --state` has no "waiting" choice; list all and filter.
    raw = _run(["gptodo", "list", "--jsonl"], timeout=15)
    if not raw:
        return []
    blockers: list[dict] = []
    for line in raw.splitlines():
        try:
            t = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(t, dict) or t.get("state") != "waiting":
            continue
        wf = _first_nonempty_line(t.get("waiting_for"), 70)
        if not wf:
            continue
        s = _task_summary(t)
        s["waiting_for"] = wf
        since = t.get("waiting_since")
        if since:
            s["waiting_since"] = since
        blockers.append(s)
    return blockers[:limit]


def _ready_tasks(limit: int = 3) -> list[dict]:
    raw = _run(["gptodo", "ready", "--state", "backlog", "--jsonl"], timeout=15)
    if not raw:
        return []
    tasks: list[dict] = []
    for line in raw.splitlines():
        try:
            t = json.loads(line)
        except json.JSONDecodeError:
            continue
        if t.get("waiting_for") or t.get("wait"):
            continue
        tasks.append(_task_summary(t))
    return tasks[:limit]


def _journal_entries(limit: int = 5) -> list[str]:
    root = _git_root()
    if not root:
        return []
    journal_dir = root / "journal"
    if not journal_dir.is_dir():
        return []
    entries: list[Path] = []
    for day_dir in sorted(journal_dir.iterdir(), reverse=True):
        # Only YYYY-MM-DD day dirs; skip e.g. journal/templates/.
        if not day_dir.is_dir() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_dir.name):
            continue
        day_entries = [
            entry.relative_to(root)
            for entry in sorted(day_dir.iterdir(), reverse=True)
            if entry.is_file() and entry.suffix == ".md"
        ]
        entries.extend(day_entries)
        if len(entries) >= limit:
            break
    return [str(e) for e in entries[:limit]]


def _pr_queue_display(count: int, watermark: int | None) -> str:
    """Render open-PR depth against its attention watermark.

    Crossing the watermark is a rot-attention signal — triage the queue for
    stale, CI-red, or duplicate PRs. It never means "stop opening PRs".
    """
    if watermark is not None:
        suffix = " ⚠ triage" if count >= watermark else ""
        return f"{count}/{watermark}{suffix}"
    return str(count)


class BobStatusProvider:
    """StatusProvider for Bob's agent workspace.

    Only contributes data inside Bob's workspace — safe to install globally.
    """

    name = "bob"

    def collect(self) -> dict[str, object]:
        if not _is_bob_workspace():
            return {}
        return {
            "bob_active_tasks": _active_tasks(3),
            "bob_pr_queue": _pr_queue(),
            "bob_services": _service_status(),
            "bob_dead_timers": _dead_timers(),
            "bob_blockers": _blockers(3),
            "bob_ready_tasks": _ready_tasks(3),
            "bob_journal_entries": _journal_entries(5),
        }

    def narrative_sections(self) -> list[str]:
        if not _is_bob_workspace():
            return []
        sections: list[str] = []

        # Active tasks
        tasks = _active_tasks(3)
        if tasks:
            lines = ["## Active Tasks"]
            for t in tasks:
                lines.append(f"- `{t['id']}` — {t.get('title', '')[:65]}")
            sections.append("\n".join(lines))

        # PR queue
        rows = _pr_queue()
        if rows:
            lines = ["## PR Queue", "| Repo | Open |", "|------|------|"]
            for row in rows:
                display = _pr_queue_display(row["count"], row["watermark"])
                lines.append(f"| {row['repo']} | {display} |")
            sections.append("\n".join(lines))

        # Services
        services = _service_status()
        if services:
            lines = ["## Services"]
            lines.extend(
                f"- {svc['label']}: {svc['icon']} {svc['status']}" for svc in services
            )
            dead = _dead_timers()
            if dead:
                lines.append(f"- ⚠ {dead} dead {_unit_prefix()}-* timer(s)")
            sections.append("\n".join(lines))

        # Waiting tasks, in gptodo's order (not ranked by severity)
        blockers = _blockers(3)
        lines = ["## Waiting Tasks (first 3)"]
        if blockers:
            for t in blockers:
                wf = _first_nonempty_line(t.get("waiting_for"), 70)
                since = t.get("waiting_since", "")
                since_str = f" (since {since})" if since else ""
                lines.append(f"- `{t.get('id', '?')}`: {wf}{since_str}")
        else:
            lines.append("- No waiting tasks with waiting_for set")
        sections.append("\n".join(lines))

        # Ready next
        ready = _ready_tasks(3)
        lines = ["## Ready Next (top 3)"]
        if ready:
            for i, t in enumerate(ready, 1):
                title = str(t.get("title", t.get("id", "")))[:65]
                lines.append(f"{i}. `{t.get('id', '?')}` — {title}")
        else:
            lines.append("- No ready backlog tasks found")
        sections.append("\n".join(lines))

        return sections


def make_provider() -> StatusProvider:
    """Factory function registered as the ``bob`` entry point."""
    return BobStatusProvider()
