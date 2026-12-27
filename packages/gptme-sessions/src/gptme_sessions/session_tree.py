"""Session tree resolution across agent harnesses.

Resolves parent → child session trees for:
- Claude Code subagents (``<session-id>/subagents/*.jsonl``) and Agent Teams
  teammates (``~/.claude/teams/<team>/config.json`` + sibling ``*.jsonl``)
- Native ``gptme`` sibling ``subagent-*/subagent-meta.json`` trees
- Native ``agy`` subagent (``invoke_subagent``) and ``/swarm`` child brains
- Codex child rollouts (``thread_spawn.parent_thread_id``)
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .agy import agy_subagent_records, agy_subagent_tree_entries, is_agy_native
from .discovery import (
    DEFAULT_CC_PROJECTS_DIR,
    DEFAULT_CC_TEAMS_DIR,
    _get_cc_extra_projects_dirs,
    _get_cc_projects_dir,
    _get_cc_teams_dir,
)
from .trajectory import parse_trajectory

if TYPE_CHECKING:
    from .transcript import NormalizedMessage, SessionTranscript


@dataclass
class SubagentNode:
    """A resolved subagent or teammate transcript with provenance.

    Fields
    ------
    session_id : str
        Child session id (the ``agent-<id>`` file stem, teammate UUID, agy
        conversation UUID, or Codex thread id).
    agent_type : str | None
        ``agentType`` from the child's ``.meta.json`` (e.g. ``"Explore"``,
        ``"workflow-subagent"``), team member ``agentType``, agy ``TypeName``,
        Codex ``agent_role``, or the parent tool's ``subagent_type``.
    description : str | None
        Task description from ``.meta.json``, team config prompt, agy role/brief,
        Codex ``agent_path``, or the parent tool input.
    spawn_depth : int
        Nesting depth. ``1`` is a direct child of the parent session.
    tool_use_id : str | None
        The parent's ``tool_use.id`` that spawned this child (``None`` when
        no tool-use link exists).
    trajectory_path : str
        Absolute path to the child JSONL file.
    transcript : SessionTranscript
        Normalized transcript of the child session.
    records : list[dict]
        Raw harness JSONL records of the child (for signal extraction).
    children : list[SubagentNode]
        Nested subagents spawned by this child.
    kind : str
        Orchestration relationship: ``"subagent"`` (default), ``"teammate"``
        (Claude Code Agent Teams sibling session), or ``"swarm"`` (agy swarm worker).
    team_name : str | None
        Team name for Claude Code Agent Teams teammates (e.g. ``"session-ff6d9e0f"``).
    member_name : str | None
        Named member/role identifier (teammate name, agy role/roster name, or
        Codex ``agent_nickname``).
    tmux_pane_id : str | None
        tmux pane id for pane-backed teammates (e.g. ``"%490"``).
    backend_type : str | None
        Teammate execution backend (e.g. ``"tmux"``, ``"in-process"``).
    """

    session_id: str
    trajectory_path: str
    transcript: SessionTranscript
    records: list[dict] = field(default_factory=list)
    children: list["SubagentNode"] = field(default_factory=list)
    agent_type: str | None = None
    description: str | None = None
    spawn_depth: int = 1
    tool_use_id: str | None = None
    kind: str = "subagent"
    team_name: str | None = None
    member_name: str | None = None
    tmux_pane_id: str | None = None
    backend_type: str | None = None


@dataclass
class SessionTree:
    """A session with its subagents and teammates resolved into a tree.

    ``parent`` is the root transcript. ``subagents`` holds the direct
    children (spawn depth 1 — subagents, teammates, and swarm workers), each
    of which may itself have ``children``.
    """

    parent: SessionTranscript
    parent_records: list[dict] = field(default_factory=list)
    subagents: list[SubagentNode] = field(default_factory=list)

    @property
    def total_subagents(self) -> int:
        """Total number of child nodes in the tree (all depths)."""

        def count(nodes: list[SubagentNode]) -> int:
            return sum(1 + count(n.children) for n in nodes)

        return count(self.subagents)

    @property
    def teammates(self) -> list[SubagentNode]:
        """All teammate nodes in the tree (all depths, pre-order)."""
        out: list[SubagentNode] = []

        def walk(nodes: list[SubagentNode]) -> None:
            for n in nodes:
                if n.kind == "teammate":
                    out.append(n)
                walk(n.children)

        walk(self.subagents)
        return out

    def flatten_records(self) -> list[dict]:
        """Raw JSONL records: parent first, then all descendants pre-order.

        Suitable for feeding harness signal extractors so subagent tool calls,
        tokens, file writes and commits count toward the parent session.
        """
        out = list(self.parent_records)

        def walk(nodes: list[SubagentNode]) -> None:
            for n in nodes:
                out.extend(n.records)
                walk(n.children)

        walk(self.subagents)
        return out

    def flatten_messages(self) -> list[NormalizedMessage]:
        """Normalized messages: parent first, then all descendants pre-order."""
        out = list(self.parent.messages)

        def walk(nodes: list[SubagentNode]) -> None:
            for n in nodes:
                out.extend(n.transcript.messages)
                walk(n.children)

        walk(self.subagents)
        return out


def _resolve_parent_jsonl(path: Path) -> Path:
    """Resolve a session path (directory or JSONL file) to its parent JSONL."""
    if path.is_dir():
        jsonl = path / "conversation.jsonl"
        if jsonl.exists():
            return jsonl
        raise FileNotFoundError(f"{path} is a directory and does not contain conversation.jsonl")
    return path


def _find_subagents_dir(parent_jsonl: Path) -> Path | None:
    """Locate the ``subagents/`` directory for a session, or ``None``.

    Claude Code stores subagents under ``<session-id>/subagents/`` next to the
    ``<session-id>.jsonl`` parent. Also covers legacy session-local layouts;
    native gptme siblings are resolved separately through parent_logdir.
    """
    candidates = (
        parent_jsonl.parent / parent_jsonl.stem / "subagents",  # claude-code
        parent_jsonl.parent / "subagents",  # gptme session dir
    )
    for c in candidates:
        if c.is_dir():
            return c
    return None


def _is_within_dir(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _resolve_cc_teams_dirs(parent_jsonl: Path, teams_dir: Path | None = None) -> list[Path]:
    """Locate Claude Code ``teams/`` directories relevant to *parent_jsonl*.

    Explicit *teams_dir* wins. Otherwise prefers a sibling ``teams/`` beside
    ``projects/`` (covering both live ``~/.claude`` and isolated test roots),
    then ``$CLAUDE_HOME/teams`` if set, and finally ``DEFAULT_CC_TEAMS_DIR``
    only when *parent_jsonl* lives under a real/configured CC projects root.
    """
    if teams_dir is not None:
        return [teams_dir] if teams_dir.is_dir() else []

    candidates: list[Path] = []
    if parent_jsonl.parent.parent.name == "projects":
        candidates.append(parent_jsonl.parent.parent.parent / "teams")
    if os.environ.get("CLAUDE_HOME"):
        candidates.append(_get_cc_teams_dir())
    elif _is_within_dir(parent_jsonl, DEFAULT_CC_PROJECTS_DIR) or any(
        _is_within_dir(parent_jsonl, root) for root in _get_cc_extra_projects_dirs()
    ):
        candidates.append(DEFAULT_CC_TEAMS_DIR)

    out: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        out.append(candidate)
    return out


def _resolve_cc_teammate_search_dirs(
    parent_jsonl: Path,
    *,
    projects_dir: Path | None = None,
) -> list[Path]:
    """Return candidate project directories that may hold teammate JSONL files.

    Teammates can run with a different ``cwd`` than the lead session and write
    their ``<uuid>.jsonl`` into that ``cwd``'s project slug directory under
    ``<claude_home>/projects/``.
    """
    dirs: list[Path] = [parent_jsonl.parent]
    roots: list[Path] = []
    if projects_dir is not None:
        dirs.append(projects_dir)
        roots.append(projects_dir)
    elif parent_jsonl.parent.parent.name == "projects":
        roots.append(parent_jsonl.parent.parent)
        if _is_within_dir(parent_jsonl, _get_cc_projects_dir()):
            roots.extend(_get_cc_extra_projects_dirs())
    elif os.environ.get("CLAUDE_HOME"):
        roots.append(_get_cc_projects_dir())

    for root in roots:
        if not root.is_dir():
            continue
        try:
            for entry in sorted(root.iterdir()):
                if entry.is_dir():
                    dirs.append(entry)
        except OSError:
            continue

    out: list[Path] = []
    seen: set[Path] = set()
    for d in dirs:
        if not d.is_dir():
            continue
        resolved = d.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        out.append(d)
    return out


def _cc_parent_teammate_spawns(
    parent_records: list[dict[str, Any]],
) -> tuple[set[str], dict[tuple[str, str], dict[str, Any]]]:
    """Extract teammate spawn metadata from the lead transcript's ``toolUseResult`` rows.

    Claude Code records ``toolUseResult.status == "teammate_spawned"`` on the
    user tool-result turn for each spawned teammate, preserving ``team_name``,
    ``name``, ``tmux_pane_id``, and ``tool_use_id`` even after a teammate is
    removed from ``~/.claude/teams/<team>/config.json``.
    """
    agent_inputs: dict[str, dict[str, Any]] = {}
    for tool_id, block in _agent_tool_use_ids(parent_records):
        inp = block.get("input")
        if isinstance(inp, dict):
            agent_inputs[tool_id] = inp

    team_names: set[str] = set()
    member_meta: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in parent_records:
        if not isinstance(rec, dict):
            continue
        tur = rec.get("toolUseResult")
        if not isinstance(tur, dict) or tur.get("status") != "teammate_spawned":
            continue
        team_name = tur.get("team_name")
        member_name = tur.get("name")
        if not isinstance(team_name, str) or not team_name:
            continue
        team_names.add(team_name)
        if not isinstance(member_name, str) or not member_name:
            continue

        tool_use_id: str | None = None
        msg = rec.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    tid = block.get("tool_use_id")
                    if isinstance(tid, str) and tid:
                        tool_use_id = tid
                        break

        call_inp: dict[str, Any] = agent_inputs.get(tool_use_id or "") or {}
        agent_type = call_inp.get("subagent_type")
        description = call_inp.get("description") or tur.get("prompt")
        pane = tur.get("tmux_pane_id")
        backend = "tmux" if (tur.get("is_splitpane") or pane) else None
        member_meta[(team_name, member_name)] = {
            "agent_type": agent_type if isinstance(agent_type, str) and agent_type else None,
            "description": description if isinstance(description, str) and description else None,
            "tool_use_id": tool_use_id,
            "tmux_pane_id": pane if isinstance(pane, str) and pane else None,
            "backend_type": backend,
        }
    return team_names, member_meta


def _read_cc_team_configs(
    parent_session_id: str,
    teams_dirs: list[Path],
) -> tuple[set[str], dict[tuple[str, str], dict[str, Any]]]:
    """Read Claude Code team ``config.json`` files led by *parent_session_id*."""
    team_names: set[str] = set()
    member_meta: dict[tuple[str, str], dict[str, Any]] = {}
    if not parent_session_id:
        return team_names, member_meta

    for teams_dir in teams_dirs:
        try:
            entries = sorted(teams_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            cfg_path = entry / "config.json"
            if not cfg_path.is_file():
                continue
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(cfg, dict):
                continue
            if cfg.get("leadSessionId") != parent_session_id:
                continue
            raw_name = cfg.get("name")
            team_name = raw_name if isinstance(raw_name, str) and raw_name else entry.name
            team_names.add(team_name)
            lead_agent_id = cfg.get("leadAgentId")
            members = cfg.get("members")
            if not isinstance(members, list):
                continue
            for member in members:
                if not isinstance(member, dict):
                    continue
                if lead_agent_id and member.get("agentId") == lead_agent_id:
                    continue
                if member.get("tmuxPaneId") == "leader":
                    continue
                mname = member.get("name")
                if not isinstance(mname, str) or not mname:
                    continue
                atype = member.get("agentType")
                pane = member.get("tmuxPaneId")
                backend = member.get("backendType")
                prompt = member.get("prompt")
                member_meta[(team_name, mname)] = {
                    "agent_type": atype if isinstance(atype, str) and atype else None,
                    "description": prompt if isinstance(prompt, str) and prompt else None,
                    "tmux_pane_id": pane if isinstance(pane, str) and pane else None,
                    "backend_type": backend if isinstance(backend, str) and backend else None,
                }
    return team_names, member_meta


def _peek_cc_teammate_header(
    path: Path,
    team_names: set[str],
) -> tuple[str, str, str | None] | None:
    """Return ``(team_name, agent_name, session_id)`` if *path* belongs to a team in *team_names*."""
    try:
        with path.open("rb") as fh:
            for _idx, raw_line in zip(range(30), fh):
                try:
                    line = raw_line.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                if not any(tn in line for tn in team_names):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                team_name = row.get("teamName")
                agent_name = row.get("agentName")
                if (
                    isinstance(team_name, str)
                    and team_name in team_names
                    and isinstance(agent_name, str)
                    and agent_name
                ):
                    sid = row.get("sessionId")
                    return (
                        team_name,
                        agent_name,
                        sid if isinstance(sid, str) and sid else None,
                    )
    except OSError:
        return None
    return None


def _cc_session_id_from_records(records: list[dict[str, Any]], path: Path) -> str:
    for rec in records[:20]:
        if isinstance(rec, dict):
            sid = rec.get("sessionId")
            if isinstance(sid, str) and sid:
                return sid
    return path.stem


def claude_teammate_metadata(
    parent_jsonl: Path,
    *,
    parent_records: list[dict[str, Any]] | None = None,
    teams_dir: Path | None = None,
    projects_dir: Path | None = None,
) -> list[tuple[Path, dict[str, Any], int]]:
    """Resolve Claude Code Agent Teams teammate transcripts led by *parent_jsonl*.

    Deterministic linkage (no mtime guessing):
    1. Identifies teams led by *parent_jsonl* from ``<teams_dir>/<team>/config.json``
       (``leadSessionId == parent_session_id``) and from the parent's own
       ``toolUseResult.status == "teammate_spawned"`` records.
    2. Scans candidate project directories for sibling ``*.jsonl`` files whose
       header records carry matching ``teamName`` and ``agentName``.
    """
    if (
        parent_jsonl.name in ("conversation.jsonl", "transcript.jsonl")
        or parent_jsonl.name.startswith("rollout-")
        or parent_jsonl.suffix != ".jsonl"
    ):
        return []

    try:
        records = parent_records if parent_records is not None else parse_trajectory(parent_jsonl)
    except FileNotFoundError:
        return []
    parent_session_id = _cc_session_id_from_records(records, parent_jsonl)

    teams_dirs = _resolve_cc_teams_dirs(parent_jsonl, teams_dir=teams_dir)
    cfg_teams, cfg_members = _read_cc_team_configs(parent_session_id, teams_dirs)
    spawn_teams, spawn_members = _cc_parent_teammate_spawns(records)

    team_names = cfg_teams | spawn_teams
    if not team_names:
        return []

    merged_members: dict[tuple[str, str], dict[str, Any]] = {}
    for key in set(cfg_members) | set(spawn_members):
        c = cfg_members.get(key, {})
        s = spawn_members.get(key, {})
        merged_members[key] = {
            "agent_type": c.get("agent_type") or s.get("agent_type"),
            "description": s.get("description") or c.get("description"),
            "tool_use_id": s.get("tool_use_id"),
            "tmux_pane_id": c.get("tmux_pane_id") or s.get("tmux_pane_id"),
            "backend_type": c.get("backend_type") or s.get("backend_type"),
        }

    parent_resolved = parent_jsonl.resolve()
    search_dirs = _resolve_cc_teammate_search_dirs(parent_jsonl, projects_dir=projects_dir)
    found: list[tuple[tuple[str, str, str], Path, dict[str, Any]]] = []
    seen_paths: set[Path] = {parent_resolved}

    for search_dir in search_dirs:
        try:
            jsonl_files = sorted(search_dir.glob("*.jsonl"))
        except OSError:
            continue
        for candidate in jsonl_files:
            resolved = candidate.resolve()
            if resolved in seen_paths:
                continue
            header = _peek_cc_teammate_header(candidate, team_names)
            if header is None:
                continue
            team_name, agent_name, child_sid = header
            if child_sid == parent_session_id or candidate.stem == parent_session_id:
                continue
            info = merged_members.get((team_name, agent_name))
            if info is None:
                continue
            seen_paths.add(resolved)
            meta: dict[str, Any] = {
                "kind": "teammate",
                "team_name": team_name,
                "member_name": agent_name,
                "agentType": info.get("agent_type") or "teammate",
                "description": info.get("description"),
                "toolUseId": info.get("tool_use_id"),
                "tmux_pane_id": info.get("tmux_pane_id"),
                "backend_type": info.get("backend_type"),
                "session_id": child_sid or candidate.stem,
                "spawnDepth": 1,
            }
            found.append(((team_name, agent_name, str(candidate)), candidate, meta))

    found.sort(key=lambda item: item[0])
    return [(path, meta, 1) for _sort_key, path, meta in found]


def _local_subagent_metadata(
    parent_jsonl: Path,
    *,
    depth_offset: int = 0,
) -> list[tuple[Path, dict[str, Any], int]]:
    """Collect ``agent-*.jsonl`` and ``workflows/*/agent-*.jsonl`` under *parent_jsonl*'s subagents dir."""
    sub_dir = _find_subagents_dir(parent_jsonl)
    if sub_dir is None:
        return []
    files = sorted(sub_dir.glob("agent-*.jsonl"))
    files += sorted(sub_dir.glob("workflows/*/agent-*.jsonl"))
    out: list[tuple[Path, dict[str, Any], int]] = []
    for file in files:
        meta = read_subagent_metadata(file)
        try:
            depth = int(meta.get("spawnDepth") or 1) + depth_offset
        except (TypeError, ValueError):
            depth = 1 + depth_offset
        out.append((file, meta, depth))
    return out


def subagent_record_files(
    path: Path,
    *,
    teams_dir: Path | None = None,
    projects_dir: Path | None = None,
    brain_dir: Path | None = None,
) -> list[Path]:
    """JSONL files of every subagent/teammate spawned by the session at ``path``.

    Accepts a JSONL file or a gptme session directory. Covers Claude Code
    ``agent-*.jsonl`` subagents (including workflow agents) and Agent Teams
    teammates, native gptme sibling directories with explicit
    ``subagent-meta.json.parent_logdir``, and native ``agy`` subagent / swarm
    child brains. No name/mtime inference is used.
    """
    return [
        file
        for file, _meta, _depth in subagent_record_metadata(
            path,
            teams_dir=teams_dir,
            projects_dir=projects_dir,
            brain_dir=brain_dir,
        )
    ]


def subagent_record_metadata(
    path: Path,
    *,
    parent_records: list[dict[str, Any]] | None = None,
    teams_dir: Path | None = None,
    projects_dir: Path | None = None,
    brain_dir: Path | None = None,
) -> list[tuple[Path, dict, int]]:
    """Resolved transcripts, provenance and depth for signal extraction."""
    parent_jsonl = _resolve_parent_jsonl(path)
    out: list[tuple[Path, dict, int]] = []
    seen: set[Path] = {parent_jsonl.resolve()}

    def _add(file: Path, meta: dict, depth: int) -> bool:
        resolved = file.resolve()
        if resolved in seen:
            return False
        seen.add(resolved)
        out.append((file, meta, depth))
        return True

    def _collect_teammates(
        src_jsonl: Path,
        depth_offset: int,
        src_records: list[dict[str, Any]] | None = None,
    ) -> None:
        for tm_file, tm_meta, tm_depth in claude_teammate_metadata(
            src_jsonl,
            parent_records=src_records,
            teams_dir=teams_dir,
            projects_dir=projects_dir,
        ):
            eff_depth = tm_depth + depth_offset
            meta_copy = dict(tm_meta)
            meta_copy["spawnDepth"] = eff_depth
            # Top-level teammate transcripts are discovered independently by
            # discover_cc_sessions(); mark standalone so extract_from_path()
            # feeds them to subagent_summary only and avoids double-counting
            # their tokens/deliverables across fleet totals.
            meta_copy["standalone_session"] = True
            if _add(tm_file, meta_copy, eff_depth):
                for nested_file, nested_meta, nested_depth in _local_subagent_metadata(
                    tm_file, depth_offset=eff_depth
                ):
                    nested_copy = dict(nested_meta)
                    # Already folded into the teammate's own session extraction.
                    nested_copy["standalone_session"] = True
                    _add(nested_file, nested_copy, nested_depth)
                _collect_teammates(tm_file, eff_depth)

    for file, meta, depth in _local_subagent_metadata(parent_jsonl):
        _add(file, meta, depth)
    for file, meta, depth in _native_subagents(parent_jsonl):
        _add(file, meta, depth)
    _collect_teammates(parent_jsonl, 0, src_records=parent_records)
    if parent_records is None or is_agy_native(parent_records):
        for agy_file, agy_meta, agy_depth in agy_subagent_records(
            parent_jsonl,
            parent_records=parent_records,
            brain_dir=brain_dir,
        ):
            agy_copy = dict(agy_meta)
            # Child agy brains live under brain/<uuid>/ and are discovered
            # independently by discover_agy_sessions().
            agy_copy["standalone_session"] = True
            _add(agy_file, agy_copy, agy_depth)
    return out


def _codex_rollout_linkage_detail(
    path: Path,
) -> tuple[str | None, str | None, int, dict[str, Any]]:
    """``(thread_id, parent_thread_id, depth, meta_extra)`` from a Codex rollout's ``session_meta``.

    Cached per file version: every Codex session scans the rollouts of its own
    and all later days, so a process reading many sessions would otherwise
    re-read the same headers once per session.
    """
    try:
        stat = path.stat()
        thread_id, parent, depth, meta_extra = _read_codex_rollout_linkage(
            path, (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        )
    except (OSError, UnicodeDecodeError):
        return None, None, 1, {}
    return thread_id, parent, depth, dict(meta_extra)


@lru_cache(maxsize=65536)
def _read_codex_rollout_linkage(
    path: Path,
    version: tuple[int, int, int, int],
) -> tuple[str | None, str | None, int, dict[str, Any]]:
    """Read the header of ``path``; ``version`` only keys the cache.

    Read errors propagate, so a failed read is never cached.
    """
    thread_id: str | None = None
    parent: str | None = None
    depth = 1
    meta_extra: dict[str, Any] = {}
    with path.open(encoding="utf-8") as handle:
        for _index, line in zip(range(20), handle):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            payload = row.get("payload") if isinstance(row, dict) else None
            if not isinstance(payload, dict) or row.get("type") != "session_meta":
                continue
            value = payload.get("id") or payload.get("session_id")
            thread_id = value if isinstance(value, str) and value else None
            source = payload.get("source")
            subagent = source.get("subagent") if isinstance(source, dict) else None
            spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
            # A user-initiated fork is independent work, not a spawned child.
            # Older subagent rollouts may carry only forked_from_id as lineage.
            boundary = payload.get("subagent_history_start_ordinal")
            legacy_subagent = source is None and (
                isinstance(payload.get("agent_path"), str)
                and bool(payload["agent_path"])
                or isinstance(boundary, int)
                and not isinstance(boundary, bool)
                and boundary >= 0
            )
            is_subagent = (
                source == "subagent"
                or isinstance(source, dict)
                and "subagent" in source
                or legacy_subagent
            )
            raw_parent = (
                (spawn.get("parent_thread_id") if isinstance(spawn, dict) else None)
                or payload.get("parent_thread_id")
                or (payload.get("forked_from_id") if is_subagent else None)
            )
            parent = raw_parent if isinstance(raw_parent, str) and raw_parent else None
            try:
                depth = max(1, int(spawn.get("depth") or 1)) if isinstance(spawn, dict) else 1
            except (TypeError, ValueError):
                depth = 1
            if isinstance(spawn, dict):
                role = spawn.get("agent_role")
                nickname = spawn.get("agent_nickname") or payload.get("agent_nickname")
                agent_path = spawn.get("agent_path") or payload.get("agent_path")
            else:
                role = None
                nickname = payload.get("agent_nickname")
                agent_path = payload.get("agent_path")
            if isinstance(role, str) and role:
                meta_extra["agentType"] = role
            if isinstance(nickname, str) and nickname:
                meta_extra["member_name"] = nickname
            if isinstance(agent_path, str) and agent_path:
                meta_extra["description"] = agent_path
            break
    return thread_id, parent, depth, meta_extra


def _codex_rollout_linkage(path: Path) -> tuple[str | None, str | None, int]:
    """(thread_id, parent_thread_id, depth) from a Codex rollout's leading ``session_meta``."""
    thread_id, parent, depth, _extra = _codex_rollout_linkage_detail(path)
    return thread_id, parent, depth


def _codex_subagent_tree_entries(
    parent_jsonl: Path,
) -> list[tuple[Path, str, str, dict[str, Any], int]]:
    """Return ``(file, thread_id, direct_parent_thread_id, meta, depth)`` for Codex children."""
    if not parent_jsonl.name.startswith("rollout-"):
        return []
    parent_id, _, _, _ = _codex_rollout_linkage_detail(parent_jsonl)
    if not parent_id:
        return []
    dirs = [parent_jsonl.parent]
    try:
        year, month, day = (int(part) for part in parent_jsonl.parent.parts[-3:])
        start = datetime(year, month, day)
    except (ValueError, IndexError):
        pass  # Non-calendar layouts resolve siblings only.
    else:
        root = parent_jsonl.parent.parents[2]
        for directory in sorted(root.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]")):
            try:
                year, month, day = (int(part) for part in directory.parts[-3:])
                candidate = datetime(year, month, day)
            except ValueError:
                continue
            if candidate > start and directory.is_dir():
                dirs.append(directory)
    by_parent: dict[str, list[tuple[Path, str, dict[str, Any]]]] = {}

    for directory in dirs:
        for file in sorted(directory.glob("rollout-*.jsonl")):
            if file == parent_jsonl:
                continue
            thread_id, parent, _, extra = _codex_rollout_linkage_detail(file)
            if thread_id and parent:
                by_parent.setdefault(parent, []).append((file, thread_id, extra))
    out: list[tuple[Path, str, str, dict[str, Any], int]] = []
    seen = {parent_id}

    def walk(thread: str, depth: int) -> None:
        for file, thread_id, extra in by_parent.get(thread, []):
            if thread_id in seen:
                continue
            seen.add(thread_id)
            meta = {"session_id": thread_id, **extra}
            # Depth is relative to the selected parent, not Codex's root thread.
            out.append((file, thread_id, thread, meta, depth))
            walk(thread_id, depth + 1)

    walk(parent_id, 1)
    return out


def codex_subagent_rollouts(parent_jsonl: Path) -> list[tuple[Path, dict, int]]:
    """Child rollouts of a Codex parent, resolved by exact ``parent_thread_id``.

    Codex stores each child as its own ``rollout-*.jsonl`` thread, dated by its
    start, so children live beside the parent or in a later day directory, even
    months later after a resume. Index rollout headers in the parent's day and
    all later day directories under the same sessions root, then walk exact
    parent links. Dates bound the scan only; they never establish parentage.
    """
    return [
        (file, {"session_id": thread_id}, depth)
        for file, thread_id, _parent_id, _meta, depth in _codex_subagent_tree_entries(parent_jsonl)
    ]


def read_subagent_metadata(path: Path) -> dict:
    """Read child provenance in either CC or native gptme layout."""
    native = path.name == "conversation.jsonl"
    meta_path = path.parent / "subagent-meta.json" if native else path.with_suffix(".meta.json")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(meta, dict):
        return {}
    if native:
        return {
            **meta,
            "agentType": meta.get("profile") or meta.get("agent_type"),
            "description": meta.get("prompt"),
            "session_id": meta.get("agent_id") or path.parent.name,
        }
    return meta


def _native_subagents(parent_jsonl: Path) -> list[tuple[Path, dict, int]]:
    """Resolve native siblings by exact parent identity, never time/name proximity.

    Scan only the parent's logs root. Retained roots and legacy roots share the
    same layout; an absent/invalid parent_logdir is intentionally not inferred.
    """
    if parent_jsonl.name != "conversation.jsonl":
        return []
    by_parent: dict[Path, list[tuple[Path, dict]]] = {}
    for meta_path in sorted(parent_jsonl.parent.parent.glob("subagent-*/subagent-meta.json")):
        file = meta_path.parent / "conversation.jsonl"
        if not file.is_file():
            continue
        meta = read_subagent_metadata(file)
        identity = meta.get("parent_logdir")
        if not isinstance(identity, str) or not identity or not Path(identity).is_absolute():
            continue
        by_parent.setdefault(Path(identity).resolve(), []).append((file, meta))
    out: list[tuple[Path, dict, int]] = []
    visited = {parent_jsonl.resolve()}

    def walk(parent: Path, depth: int) -> None:
        for file, meta in by_parent.get(parent.resolve(), []):
            resolved = file.resolve()
            if resolved in visited:
                continue
            visited.add(resolved)
            out.append((file, meta, depth))
            walk(file.parent, depth + 1)

    walk(parent_jsonl.parent, 1)
    return out


def _agent_tool_use_ids(records: list[dict]) -> list[tuple[str, dict]]:
    """Return ``(tool_use_id, block)`` for each ``Agent`` tool use in records."""
    out: list[tuple[str, dict]] = []
    for r in records:
        if r.get("type") != "assistant":
            continue
        message = r.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content", [])
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") == "Agent"
            ):
                tool_id = block.get("id")
                if tool_id is not None:
                    out.append((tool_id, block))
    return out


def _collect_local_subagents(
    parent_jsonl: Path,
) -> tuple[dict[str, tuple[dict, Path]], list[Path]]:
    """Collect ``toolUseId``-mapped and fallback subagent files under *parent_jsonl*'s ``subagents/``."""
    agent_map: dict[str, tuple[dict, Path]] = {}
    workflow_files: list[Path] = []
    sub_dir = _find_subagents_dir(parent_jsonl)
    if sub_dir is None:
        return agent_map, workflow_files
    for meta_path in sorted(sub_dir.glob("agent-*.meta.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        child_stem = meta_path.name.removesuffix(".meta.json")
        child_path = meta_path.parent / f"{child_stem}.jsonl"
        if not child_path.exists():
            continue
        tool_use_id = meta.get("toolUseId") if isinstance(meta.get("toolUseId"), str) else ""
        if tool_use_id:
            agent_map[tool_use_id] = (meta, child_path)
        else:
            workflow_files.append(child_path)
    # Catch flat and workflow JSONL files whose .meta.json was absent or
    # unreadable. Without a tool-use join they are attached at the root,
    # preserving their work instead of silently dropping it.
    mapped = {c for _, c in agent_map.values()}
    fallback_files = sorted(sub_dir.glob("agent-*.jsonl"))
    wf_dir = sub_dir / "workflows"
    if wf_dir.is_dir():
        fallback_files += sorted(wf_dir.glob("*/agent-*.jsonl"))
    for child_path in fallback_files:
        if child_path not in mapped and child_path not in workflow_files:
            workflow_files.append(child_path)
    return agent_map, workflow_files


def _make_subagent_node(
    child_path: Path,
    meta: dict,
    tool_use_id: str | None,
    parent_depth: int,
    agent_map: dict[str, tuple[dict, Path]],
    visited: set[str],
    *,
    depth_override: int | None = None,
) -> SubagentNode:
    """Build a SubagentNode for ``child_path``, recursing into its children."""
    from .transcript import read_transcript

    child_records = parse_trajectory(child_path)
    visited.add(str(child_path.resolve()))
    if depth_override is not None:
        spawn_depth = depth_override
    else:
        try:
            spawn_depth = int(meta.get("spawnDepth") or parent_depth + 1)
        except (TypeError, ValueError):
            spawn_depth = parent_depth + 1
    return SubagentNode(
        session_id=str(meta.get("session_id") or child_path.stem),
        agent_type=meta.get("agentType"),
        description=meta.get("description"),
        spawn_depth=spawn_depth,
        tool_use_id=tool_use_id if tool_use_id is not None else meta.get("toolUseId"),
        trajectory_path=str(child_path),
        transcript=read_transcript(child_path),
        records=child_records,
        children=_build_subagent_nodes(child_records, agent_map, spawn_depth, visited),
        kind=str(meta.get("kind") or "subagent"),
        team_name=meta.get("team_name"),
        member_name=meta.get("member_name"),
        tmux_pane_id=meta.get("tmux_pane_id"),
        backend_type=meta.get("backend_type"),
    )


def _try_make_subagent_node(
    child_path: Path,
    meta: dict,
    tool_use_id: str | None,
    parent_depth: int,
    agent_map: dict[str, tuple[dict, Path]],
    visited: set[str],
    *,
    depth_override: int | None = None,
) -> SubagentNode | None:
    """Like :func:`_make_subagent_node`, but skip an unreadable child.

    A child JSONL that is still being appended can end in a partial UTF-8
    sequence, and ``parse_trajectory`` re-raises that for non-agy formats.
    One unreadable child must not abort the whole tree, matching the per-child
    skip in ``extract_from_path``.
    """
    try:
        return _make_subagent_node(
            child_path,
            meta,
            tool_use_id,
            parent_depth,
            agent_map,
            visited,
            depth_override=depth_override,
        )
    except (OSError, UnicodeDecodeError):
        return None


def _build_subagent_nodes(
    records: list[dict],
    agent_map: dict[str, tuple[dict, Path]],
    parent_depth: int,
    visited: set[str],
) -> list[SubagentNode]:
    """Resolve the subagents whose tool-use ids appear in ``records``.

    ``visited`` guards against self-loops: a subagent's JSONL carries the
    parent's ``Agent`` tool-use as context, so its own ``toolUseId`` re-matches
    the node itself. Skipping already-visited children also breaks any
    cross-referential cycle.
    """
    nodes: list[SubagentNode] = []
    for tool_use_id, block in _agent_tool_use_ids(records):
        entry = agent_map.get(tool_use_id)
        if entry is None:
            continue
        meta, child_path = entry
        if str(child_path.resolve()) in visited:
            continue
        node = _try_make_subagent_node(
            child_path, meta, tool_use_id, parent_depth, agent_map, visited
        )
        if node is not None:
            nodes.append(node)
    return nodes


def _append_unvisited_subagents(
    nodes: list[SubagentNode],
    agent_map: dict[str, tuple[dict, Path]],
    parent_depth: int,
    visited: set[str],
    *,
    depth_offset: int = 0,
) -> None:
    """Keep mapped descendants whose parent's spawn records were unreadable.

    Resolve normal record-based edges first. Remaining files have known session
    membership but no recoverable parent edge, so attach them at this root while
    preserving their metadata depth. Shallower nodes get the first chance to
    claim their own descendants, independent of filename order.
    """

    def metadata_depth(entry: tuple[str, tuple[dict, Path]]) -> int:
        try:
            return int(entry[1][0].get("spawnDepth") or 1)
        except (TypeError, ValueError):
            return 1

    def offset_depths(node: SubagentNode) -> None:
        node.spawn_depth += depth_offset
        for child in node.children:
            offset_depths(child)

    for tool_id, (meta, child_path) in sorted(agent_map.items(), key=metadata_depth):
        if str(child_path.resolve()) in visited:
            continue
        node = _try_make_subagent_node(
            child_path,
            meta,
            tool_id,
            parent_depth,
            agent_map,
            visited,
            depth_override=metadata_depth((tool_id, (meta, child_path))),
        )
        if node is not None:
            offset_depths(node)
            nodes.append(node)


def read_session_tree(
    path: Path,
    *,
    teams_dir: Path | None = None,
    projects_dir: Path | None = None,
    brain_dir: Path | None = None,
) -> SessionTree:
    """Read a session and resolve its subagent and teammate tree.

    The parent transcript is returned as ``tree.parent``. Resolves:
    - Claude Code ``<session-id>/subagents/*.jsonl`` (by ``toolUseId`` + workflows)
    - Claude Code Agent Teams sibling teammate sessions (``kind="teammate"``)
      via ``~/.claude/teams/<team>/config.json`` and parent ``teammate_spawned``
      tool results (preserving ``team_name``, ``member_name``, ``agent_type``,
      ``tmux_pane_id``, and ``backend_type``)
    - Native ``gptme`` sibling ``subagent-*/subagent-meta.json`` trees
    - Native ``agy`` subagent (``invoke_subagent``) and ``swarm`` child brains
    - Codex child rollouts (``thread_spawn.parent_thread_id``)

    A session without children returns a tree with an empty ``subagents``
    list whose ``flatten_records`` / ``flatten_messages`` are identical to the
    parent transcript alone.
    """
    from .transcript import read_transcript

    parent_jsonl = _resolve_parent_jsonl(path)
    parent_records = parse_trajectory(parent_jsonl)
    parent = read_transcript(parent_jsonl)

    agent_map, workflow_files = _collect_local_subagents(parent_jsonl)

    tree = SessionTree(parent=parent, parent_records=parent_records)
    visited: set[str] = {str(parent_jsonl.resolve())}
    tree.subagents = _build_subagent_nodes(parent_records, agent_map, 0, visited)
    for child_path in workflow_files:
        if str(child_path.resolve()) in visited:
            continue
        node = _try_make_subagent_node(child_path, {}, None, 0, agent_map, visited)
        if node is not None:
            tree.subagents.append(node)
    _append_unvisited_subagents(tree.subagents, agent_map, 0, visited)

    # Native gptme sibling subagents
    native_nodes: dict[Path, SubagentNode] = {}
    for child_path, meta, depth in _native_subagents(parent_jsonl):
        if str(child_path.resolve()) in visited:
            continue
        node = _try_make_subagent_node(
            child_path, meta, None, depth - 1, {}, visited, depth_override=depth
        )
        if node is None:
            continue
        node.session_id = str(meta["session_id"])
        native_nodes[child_path.parent.resolve()] = node
        parent_node = native_nodes.get(Path(meta["parent_logdir"]).resolve())
        if parent_node is not None:
            parent_node.children.append(node)
        else:
            tree.subagents.append(node)

    # Claude Code Agent Teams teammates (sibling top-level JSONL files)
    def _attach_teammates(
        lead_path: Path,
        lead_records: list[dict[str, Any]],
        target_children: list[SubagentNode],
        depth: int,
    ) -> None:
        for tm_path, tm_meta, _ in claude_teammate_metadata(
            lead_path,
            parent_records=lead_records,
            teams_dir=teams_dir,
            projects_dir=projects_dir,
        ):
            if str(tm_path.resolve()) in visited:
                continue
            tm_agent_map, tm_workflows = _collect_local_subagents(tm_path)
            node = _try_make_subagent_node(
                tm_path,
                tm_meta,
                tm_meta.get("toolUseId"),
                depth - 1,
                tm_agent_map,
                visited,
                depth_override=depth,
            )
            # A missing teammate transcript must not hide its independently
            # discovered subagents or sub-team config. No placeholder transcript
            # is invented; surviving children attach to the nearest readable lead.
            children = node.children if node is not None else []
            # Re-level any nested subagents of the teammate relative to the lead.
            for wf_path in tm_workflows:
                if str(wf_path.resolve()) in visited:
                    continue
                wf_node = _try_make_subagent_node(
                    wf_path,
                    {},
                    None,
                    depth,
                    tm_agent_map,
                    visited,
                    depth_override=depth + 1,
                )
                if wf_node is not None:
                    children.append(wf_node)
            _relevel_depths(children, depth + 1)
            _append_unvisited_subagents(children, tm_agent_map, depth, visited, depth_offset=depth)
            # Support nested teams if a teammate itself led a sub-team (cycle-safe via visited).
            visited.add(str(tm_path.resolve()))
            _attach_teammates(
                tm_path, node.records if node is not None else [], children, depth + 1
            )
            if node is not None:
                target_children.append(node)
            else:
                target_children.extend(children)

    _attach_teammates(parent_jsonl, parent_records, tree.subagents, 1)

    # Native agy subagents & /swarm workers (sibling brain directories)
    agy_nodes: dict[Path, SubagentNode] = {}
    for child_path, child_id, direct_parent_resolved, meta, depth in agy_subagent_tree_entries(
        parent_jsonl,
        parent_records=parent_records,
        brain_dir=brain_dir,
    ):
        if str(child_path.resolve()) in visited:
            continue
        node = _try_make_subagent_node(
            child_path, meta, None, depth - 1, {}, visited, depth_override=depth
        )
        if node is None:
            continue
        node.session_id = child_id
        agy_nodes[child_path.resolve()] = node
        parent_node = agy_nodes.get(direct_parent_resolved)
        if parent_node is not None:
            parent_node.children.append(node)
        else:
            tree.subagents.append(node)

    # Codex child rollouts (thread_spawn.parent_thread_id)
    codex_nodes: dict[str, SubagentNode] = {}
    for child_path, thread_id, direct_parent_id, meta, depth in _codex_subagent_tree_entries(
        parent_jsonl
    ):
        if str(child_path.resolve()) in visited:
            continue
        node = _try_make_subagent_node(
            child_path, meta, None, depth - 1, {}, visited, depth_override=depth
        )
        if node is None:
            continue
        node.session_id = thread_id
        codex_nodes[thread_id] = node
        parent_node = codex_nodes.get(direct_parent_id)
        if parent_node is not None:
            parent_node.children.append(node)
        else:
            tree.subagents.append(node)

    return tree


def _relevel_depths(nodes: list[SubagentNode], depth: int) -> None:
    """Normalize ``spawn_depth`` recursively under a teammate node."""
    for node in nodes:
        node.spawn_depth = depth
        _relevel_depths(node.children, depth + 1)
