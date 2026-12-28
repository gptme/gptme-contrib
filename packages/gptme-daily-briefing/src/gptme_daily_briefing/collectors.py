"""Generic collectors for daily-briefing bundles.

Each collector is a small, side-effect-free function that returns a piece
of the bundle. Agents compose them in their own wrapper script.

Design constraint: nothing here may import agent-local packages
(metaproductivity, Bob-specific scripts, agent-specific KPIs). Such
collectors stay in each agent's local wrapper.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 30) -> str:
    """Run a command, return stripped stdout or empty string on failure."""
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(cwd) if cwd else None,
            timeout=timeout,
        )
        return result.stdout.strip()
    except Exception as e:
        print(f"[warn] {cmd[0]}: {e}", file=sys.stderr)
        return ""


def collect_graphql_rate_limit() -> dict[str, Any] | None:
    """Return GitHub GraphQL rate-limit info via REST, or None on failure."""
    out = _run(["gh", "api", "rate_limit"], timeout=10)
    if not out:
        return None
    try:
        resources = json.loads(out).get("resources", {})
    except json.JSONDecodeError:
        return None
    graphql = resources.get("graphql")
    return graphql if isinstance(graphql, dict) else None


def _parse_gh_list(out: str) -> tuple[list[Any], str | None]:
    """Parse the stdout of a ``gh api`` list call into ``(items, error)``.

    ``gh api`` prints its JSON error body (rate limit, auth, 404) on stdout,
    and a successful list call always prints at least ``[]``. Empty,
    unparseable or non-list output is therefore a failure, not "no items".
    """
    if not out:
        return [], "gh api returned no output"
    try:
        batch = json.loads(out)
    except json.JSONDecodeError:
        return [], "unparseable gh api output"
    if not isinstance(batch, list):
        message = batch.get("message") if isinstance(batch, dict) else None
        return [], str(message or "unexpected gh api response")[:200]
    return batch, None


PRIORITY_HIGH_LABEL = "priority:high"


def _is_priority_high(item: dict[str, Any]) -> bool:
    labels = item.get("labels") or []
    return any(
        isinstance(lbl, dict) and str(lbl.get("name", "")).lower() == PRIORITY_HIGH_LABEL
        for lbl in labels
    )


def collect_blockers(repo: str, label: str, limit: int = 6, max_pages: int = 5) -> list[str]:
    """Open issues with `label` in `repo` (excludes PRs).

    Returns formatted strings like ``"#570: Title"``. The label is
    URL-encoded so values containing spaces (``"help wanted"``) or
    ampersands work correctly.

    Ordered ``priority:high`` first, then oldest first. The API default is
    newest first, so a ``per_page=limit`` slice showed only the latest asks
    and let a burst of fresh low-stakes issues push older or urgent ones out
    of the briefing entirely.

    Paginates ``state=open&per_page=100`` the same way ``collect_open_prs``
    does, so a later ``priority:high`` issue is not dropped when more than
    100 matching issues exist. Stops at the first empty/short page or
    ``max_pages`` (default 5 → up to 500 issues scanned).

    A failed fetch is not "no blockers": ``gh api`` prints its JSON error body
    (rate limit, auth, 404) on stdout, and a successful list call always prints
    at least ``[]``. Empty, unparseable or non-list output therefore ends the
    list with a ``"blockers unavailable (...)"`` entry instead of returning
    an empty list.
    """
    encoded_label = quote(label, safe="")
    issues: list[dict[str, Any]] = []
    error: str | None = None
    for page in range(1, max_pages + 1):
        out = _run(
            [
                "gh",
                "api",
                (
                    f"repos/{repo}/issues?labels={encoded_label}&state=open"
                    f"&sort=created&direction=asc&per_page=100&page={page}"
                ),
            ]
        )
        batch, error = _parse_gh_list(out)
        if not batch:
            break
        issues.extend(item for item in batch if "pull_request" not in item)
        if len(batch) < 100:
            break
    # Stable sort keeps the API's oldest-first order within each band.
    issues.sort(key=lambda item: not _is_priority_high(item))
    blockers = []
    for item in issues:
        try:
            blockers.append(f"#{item['number']}: {item['title']}")
        except KeyError:
            error = error or "issue without number/title in gh api response"
    if error:
        print(f"[warn] blockers for {repo} ({label}): {error}", file=sys.stderr)
        unavailable = f"blockers unavailable ({repo}, {label}): {error}"
        return [*blockers[: max(limit - 1, 0)], unavailable]
    return blockers[:limit]


def collect_active_tasks(workspace_root: Path, limit: int = 6) -> list[str]:
    """Active, then todo, task ids via `gptodo list --json` (run inside workspace_root).

    Active tasks always come first. At most ``limit`` entries: if more tasks match,
    the last entry is ``"... and N more"``. With ``limit=1``, keep the first task
    instead of a marker; nonpositive limits return no entries.

    A failed fetch is not "no active tasks": a successful call always prints
    ``{"tasks": [...]}``. Anything else returns a single
    ``"active tasks unavailable: <reason>"`` entry instead of an empty list.
    """

    if limit <= 0:
        return []

    def unavailable(reason: str) -> list[str]:
        print(f"[warn] active tasks: {reason}", file=sys.stderr)
        return [f"active tasks unavailable: {reason}"]

    out = _run(["uv", "run", "gptodo", "list", "--json"], cwd=workspace_root)
    if not out:
        return unavailable("gptodo returned no output")
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return unavailable("unparseable gptodo output")
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list) or not all(isinstance(t, dict) for t in tasks):
        return unavailable("unexpected gptodo output")
    # `gptodo list --json` is oldest-first; take every active task before any todo
    # so old todos can't crowd out the task being worked on, and say so when cut.
    ids = [
        t["id"]
        for state in ("active", "todo")
        for t in tasks
        if t.get("state") == state and t.get("id")
    ]
    if limit == 1:
        return ids[:1]
    if len(ids) > limit:
        keep = limit - 1  # the last entry says how many were cut
        return [*ids[:keep], f"... and {len(ids) - keep} more"]
    return ids


def collect_waiting_tasks(workspace_root: Path, limit: int = 8) -> list[dict[str, str]]:
    """Waiting tasks with `waiting_for`, parsed from ``<workspace>/tasks/*.md`` frontmatter.

    `gptodo list --json` doesn't currently surface ``waiting_for``, so we read
    the YAML frontmatter directly.
    """
    tasks_dir = workspace_root / "tasks"
    if not tasks_dir.is_dir():
        return []
    result: list[dict[str, str]] = []
    for task_file in sorted(tasks_dir.glob("*.md")):
        try:
            text = task_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
        if not m:
            continue
        try:
            fm = yaml.safe_load(m.group(1)) or {}
        except Exception:
            continue
        if not isinstance(fm, dict) or fm.get("state") != "waiting":
            continue
        wf = fm.get("waiting_for")
        if wf:
            result.append({"task": task_file.stem, "waiting_for": str(wf)[:200]})
    return result[:limit]


def collect_recent_highlights(workspace_root: Path, limit: int = 6) -> list[str]:
    """Recent commit subjects from the agent's main integration branch.

    Tries refs in order: ``origin/master`` → ``origin/main`` → ``master`` →
    ``main``. Explicitly avoids logging the bare current ``HEAD`` because on
    a feature branch that would silently surface off-topic commits instead
    of landed integration work.
    """
    fetch_n = max(limit * 2, 10)
    for ref in ("origin/master", "origin/main", "master", "main"):
        out = _run(
            ["git", "log", "--pretty=format:%s", f"-{fetch_n}", ref],
            cwd=workspace_root,
        )
        if out:
            return [line.strip() for line in out.splitlines() if line.strip()][:limit]
    return []


def collect_session_stats(sessions_dir: Path, days: int = 1) -> dict[str, Any]:
    """Session count and category distribution over the last ``days`` days.

    Requires the ``gptme-sessions`` package — install via the ``[sessions]`` extra.
    On any failure (missing package, bad records), returns a stats dict with
    ``count: 0`` and an ``error`` field instead of raising.
    """
    try:
        from gptme_sessions.store import SessionStore

        store = SessionStore(sessions_dir=sessions_dir)
        records = store.load_all()
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)

        recent = []
        for r in records:
            try:
                ts = datetime.fromisoformat(r.timestamp.replace("Z", "+00:00"))
                if ts >= cutoff:
                    recent.append(r)
            except Exception:
                continue

        cats: dict[str, int] = {}
        for r in recent:
            cat = getattr(r, "category", None) or "unknown"
            cats[cat] = cats.get(cat, 0) + 1

        return {"count": len(recent), "categories": cats}
    except Exception as e:
        return {"count": 0, "error": str(e)}


def collect_open_prs(
    repos: list[str],
    username: str,
    limit_per_repo: int = 5,
    max_pages: int = 5,
    errors: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Open PRs by ``username`` across the given repositories.

    Paginates through ``state=open&per_page=100`` results so users with PRs
    beyond the first 100 in a repo aren't silently dropped. Stops at the
    first empty page or when ``max_pages`` is reached (default 5 → up to
    500 PRs scanned per repo).

    A failed fetch is not "no open PRs". Each repo whose listing failed adds an
    ``"open PRs unavailable (<repo>): <reason>"`` entry to ``errors`` (and a
    warning on stderr). PRs fetched before the failure are still returned.
    Pass a list as ``errors`` and store it as ``workstream.open_prs_errors``;
    without it, the return value alone cannot tell failure from "none".
    """
    prs: list[dict[str, Any]] = []
    for repo in repos:
        repo_prs: list[dict[str, Any]] = []
        error: str | None = None
        for page in range(1, max_pages + 1):
            out = _run(["gh", "api", f"repos/{repo}/pulls?state=open&per_page=100&page={page}"])
            batch, error = _parse_gh_list(out)
            if not batch:
                break
            try:
                for pr in batch:
                    if (pr.get("user") or {}).get("login") != username:
                        continue
                    repo_prs.append(
                        {
                            "repo": repo,
                            "number": pr["number"],
                            "title": pr["title"],
                            "draft": pr.get("draft", False),
                            "url": f"https://github.com/{repo}/pull/{pr['number']}",
                        }
                    )
            except KeyError:
                error = "PR without number/title in gh api response"
                break
            if len(batch) < 100:
                break
        if error:
            print(f"[warn] open PRs for {repo}: {error}", file=sys.stderr)
            if errors is not None:
                errors.append(f"open PRs unavailable ({repo}): {error}")
        prs.extend(repo_prs[:limit_per_repo])
    return prs
