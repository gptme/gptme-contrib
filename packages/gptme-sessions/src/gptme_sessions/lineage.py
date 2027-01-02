"""Where a session came from: its Claude Code subagents, kind of run and host.

The transcript alone does not settle any of these, so this module works them out
for the index and selects sessions by them.
"""

from __future__ import annotations

import json
import os
import platform
import re
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from . import discovery
from .config import configured_hosts

KINDS = ("work", "eval", "test", "unknown")
# What a search or report covers unless told otherwise. Evals run the same tasks
# over and over, so they would crowd out real work.
DEFAULT_KINDS = tuple(kind for kind in KINDS if kind != "eval")

# pytest's ``tmp_path``, on any host and under any temp directory.
_PYTEST_DIR = re.compile(r"(?:^|/)pytest-of-[^/]+/pytest-\d+(?:/|$)")
_TEST_NAME = re.compile(r"test(?:[-_\d]|$)")


def discover_cc_subagents(start: date, roots: Sequence[Path] | None = None) -> list[Path]:
    """Claude Code subagent and workflow transcripts written since *start*.

    They sit in ``<project>/<session-id>/subagents/``, workflow agents some
    levels deeper. One present in more than one root is reported once, from the
    first. *roots* replace the default and env-configured roots.
    """
    if roots is None:
        dirs = discovery._cc_roots(None, None)
    else:
        dirs = [discovery._nested_root(root, "projects") for root in roots]
    found: dict[Path, Path] = {}
    for root in dirs:
        for subagents in root.glob("*/*/subagents"):
            for path in subagents.rglob("agent-*.jsonl"):
                with suppress(OSError):
                    st = path.stat()
                    if st.st_size and date.fromtimestamp(st.st_mtime) >= start:
                        found.setdefault(path.relative_to(subagents.parents[1]), path)
    return sorted(found.values())


def infer_kind(harness: str, session_id: str, project: str | None) -> str:
    """The kind of run, as far as its name and workspace tell.

    A name that starts with ``test`` is only a hint that it was not work, so it
    gives ``unknown``; a pytest temp directory as workspace gives ``test``.
    """
    name = discovery._strip_date_prefix(session_id) if harness == "gptme" else ""
    if name.startswith("gptme-evals-"):
        return "eval"
    if project and _PYTEST_DIR.search(project.replace("\\", "/")):
        return "test"
    if not project or _TEST_NAME.match(name):
        return "unknown"
    return "work"


def recorded_kind(harness: str, path: str) -> str | None:
    """The kind of run gptme saved when the conversation started, if it did.

    See ``GPTME_RUN_KIND`` in gptme; other harnesses record nothing.
    """
    if harness != "gptme":
        return None
    kind = discovery.parse_gptme_config(Path(path).parent)["run_kind"]
    return kind if kind in KINDS and kind != "unknown" else None


def host_name() -> str:
    """This machine's name without its domain, which changes with the network."""
    return platform.node().partition(".")[0]


def own_roots() -> list[Path]:
    """The directories this host's harnesses write to, resolved.

    Env-configured extra roots are not among them: those can hold copies from
    other hosts.
    """
    roots = [
        discovery._get_gptme_logs_dir(),
        discovery._get_cc_projects_dir(),
        discovery._get_codex_sessions_dir(),
        discovery._get_copilot_state_dir(),
        discovery._get_agy_brain_dir(),
    ]
    with suppress(ValueError):  # a malformed Pi setting
        roots.append(discovery._get_pi_sessions_dir())
    return [root.resolve() for root in roots]


def label_sessions(conn: sqlite3.Connection) -> None:
    """Set parent, kind and host of every indexed session.

    They depend on other sessions and on this machine, so every build works them
    out again for all rows: a parent can appear or go while its child's transcript
    stays the same, and the result must equal that of a rebuild.
    """
    rows = conn.execute(
        "SELECT key, session_id, harness, project, path, archived_at,"
        " parent_session_id, parent_reason, kind, kind_source, host FROM sessions ORDER BY path"
    ).fetchall()
    # A Codex child names its parent's thread id, which ends the parent's session id.
    threads = {sid[-36:]: sid for _, sid, harness, *_ in rows if harness == "codex"}
    own: dict[tuple[str, str], tuple[str, str | None]] = {}  # session -> kind, who started it
    parents: dict[int, str | None] = {}
    recorded: dict[int, str | None] = {}
    for key, sid, harness, project, path, archived, parent, reason, kind, source, _ in rows:
        if harness == "codex" and parent:
            parent = threads.get(parent[-36:], parent[-36:])
        parents[key] = parent
        # An archived session's directory may be gone, or hold another session by now.
        stored = kind if source == "recorded" else None
        recorded[key] = stored if archived else recorded_kind(harness, path)
        # A recorded kind is final, also for the subagents below.
        starter = parent if reason == "subagent" and not recorded[key] else None
        own_kind = recorded[key] or infer_kind(harness, sid, project)
        own.setdefault((harness, sid), (own_kind, starter))

    hosts = configured_hosts() | dict.fromkeys(own_roots(), host_name())
    # Longest first: a root can lie inside another.
    roots = sorted(((f"{root}{os.sep}", name) for root, name in hosts.items()), reverse=True)
    updates = []
    for key, sid, harness, project, path, archived, parent, reason, kind, source, host in rows:
        new_kind = recorded[key] or infer_kind(harness, sid, project)
        new_source = "recorded" if recorded[key] else "inferred"
        # A subagent of an eval or a test is one too, at any depth.
        starter = parents[key] if reason == "subagent" and not recorded[key] else None
        seen = {sid}
        while new_kind not in ("eval", "test") and starter and starter not in seen:
            seen.add(starter)
            above, starter = own.get((harness, starter), ("unknown", None))
            if above in ("eval", "test"):
                new_kind = above
        # An archived transcript may be gone from its directory, but its path still says
        # where it lived: a row re-read or carried from an older index has no host stored.
        # A path outside the roots keeps an archived row's stored host (its log directory
        # may have been taken out of the configuration since).
        named = next((name for root, name in roots if path.startswith(root)), None)
        new_host = named or (host if archived else None)
        if (parents[key], new_kind, new_source, new_host) != (parent, kind, source, host):
            updates.append((parents[key], new_kind, new_source, new_host, key))
    conn.executemany(
        "UPDATE sessions SET parent_session_id = ?, kind = ?, kind_source = ?, host = ?"
        " WHERE key = ?",
        updates,
    )


@dataclass
class Coverage:
    """Sessions that a search took in, and that its choice of runs left out."""

    included: dict[str, int] = field(default_factory=dict)  # by kind
    subagents: int = 0  # of those included
    excluded: dict[str, int] = field(default_factory=dict)  # by kind, or "subagent"

    def describe(self) -> str:
        def counts(by_kind: Mapping[str, int]) -> str:
            return ", ".join(f"{n} {kind}" for kind, n in by_kind.items()) or "none"

        text = f"Sessions covered: {counts(self.included)}"
        if self.subagents:
            text += f" ({self.subagents} of them subagents)"
        if self.excluded:
            text += f"; left out: {counts(self.excluded)}"
        return text


def run_filter(kinds: Sequence[str] | None, subagents: bool) -> tuple[str, list[Any]]:
    """SQL condition on ``sessions s`` for the kinds of run to take in."""
    where = "s.kind IN (SELECT value FROM json_each(?))"
    if not subagents:
        where += " AND s.parent_reason IS NOT 'subagent'"
    return where, [json.dumps(list(DEFAULT_KINDS if kinds is None else kinds))]


def coverage(
    conn: sqlite3.Connection,
    kinds: Sequence[str] | None,
    subagents: bool,
    *,
    harness: str | None = None,
    since: str | None = None,
) -> Coverage:
    """Count the sessions of *harness* since *since* that :func:`run_filter` takes in."""
    wanted = DEFAULT_KINDS if kinds is None else kinds
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if harness is not None:
        clauses.append("harness = :harness")
        params["harness"] = harness
    if since is not None:
        clauses.append("recency_at >= :since")
        params["since"] = since
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    out = Coverage()
    for kind, child, n in conn.execute(
        f"SELECT kind, parent_reason IS 'subagent', count(*) FROM sessions{where}"  # noqa: S608
        " GROUP BY 1, 2 ORDER BY 1, 2",
        params,
    ):
        if kind not in wanted:
            out.excluded[kind] = out.excluded.get(kind, 0) + n
        elif child and not subagents:
            out.excluded["subagent"] = out.excluded.get("subagent", 0) + n
        else:
            out.included[kind] = out.included.get(kind, 0) + n
            out.subagents += n if child else 0
    return out
