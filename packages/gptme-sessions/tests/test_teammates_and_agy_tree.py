"""Tests for Claude Code Agent Teams teammates, agy subagents/swarms, and Codex SessionTree."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_session_records.comparison import compare_records
from gptme_session_records.record import SessionRecord
from gptme_sessions.signals import extract_from_path
from gptme_sessions.subagent_summary import summarize_session_tree
from gptme_sessions.transcript import (
    SessionTree,
    SubagentNode,
    claude_teammate_metadata,
    read_session_tree,
    subagent_record_files,
)


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Claude Code Agent Teams ("teammates") fixtures
# ---------------------------------------------------------------------------


def _cc_assistant(
    ts: str,
    *,
    session_id: str,
    model: str = "claude-opus-5-5",
    tool_name: str | None = None,
    tool_id: str | None = None,
    tool_input: dict | None = None,
    text: str | None = None,
    usage: dict | None = None,
    team_name: str | None = None,
    agent_name: str | None = None,
    entrypoint: str | None = None,
) -> dict:
    content: list[dict] = []
    if text is not None:
        content.append({"type": "text", "text": text})
    if tool_name is not None:
        block: dict = {"type": "tool_use", "name": tool_name, "input": tool_input or {}}
        if tool_id is not None:
            block["id"] = tool_id
        content.append(block)
    rec: dict = {
        "type": "assistant",
        "timestamp": ts,
        "sessionId": session_id,
        "message": {"role": "assistant", "model": model, "content": content},
    }
    if usage is not None:
        rec["message"]["usage"] = usage
    if team_name is not None:
        rec["teamName"] = team_name
    if agent_name is not None:
        rec["agentName"] = agent_name
    if entrypoint is not None:
        rec["entrypoint"] = entrypoint
    return rec


def _cc_teammate_spawn_result(
    ts: str,
    *,
    session_id: str,
    tool_use_id: str,
    team_name: str,
    member_name: str,
    tmux_pane_id: str,
    prompt: str = "do work",
) -> dict:
    return {
        "type": "user",
        "timestamp": ts,
        "sessionId": session_id,
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"Spawned successfully.\n"
                                f"agent_id: {member_name}@{team_name}\n"
                                f"name: {member_name}\n"
                            ),
                        }
                    ],
                }
            ],
        },
        "toolUseResult": {
            "status": "teammate_spawned",
            "prompt": prompt,
            "agentId": f"{member_name}@{team_name}",
            "teammate_id": f"{member_name}@{team_name}",
            "name": member_name,
            "team_name": team_name,
            "tmux_pane_id": tmux_pane_id,
            "is_splitpane": True,
            "model": "sonnet",
            "resolvedModel": "claude-sonnet-5-5",
        },
    }


def _write_team_config(
    teams_dir: Path,
    *,
    team_name: str,
    lead_session_id: str,
    members: list[dict],
) -> Path:
    cfg_path = teams_dir / team_name / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "name": team_name,
                "createdAt": 1796567361122,
                "leadAgentId": f"team-lead@{team_name}",
                "leadSessionId": lead_session_id,
                "members": [
                    {
                        "agentId": f"team-lead@{team_name}",
                        "name": "team-lead",
                        "agentType": "team-lead",
                        "joinedAt": 1796567361122,
                        "tmuxPaneId": "leader",
                        "cwd": "/work/lead",
                        "subscriptions": [],
                        "backendType": "in-process",
                    },
                    *members,
                ],
            }
        ),
        encoding="utf-8",
    )
    return cfg_path


def test_claude_teammates_cross_cwd_and_nested_subagent(tmp_path: Path) -> None:
    """Resolve same-cwd + cross-cwd teammates, nested subagents, and subagent_summary."""
    claude_home = tmp_path / "claude"
    lead_id = "ff6d9e0f-0f91-4fd2-a2e7-d9acc8fb0e4a"
    tm_a_id = "f1eabe66-bdc3-49e9-a0d2-715fbd4c5da0"
    tm_b_id = "98ce13e8-b289-4ef8-ae08-dd5e430ef0ea"
    team_name = "session-ff6d9e0f"

    lead_path = claude_home / "projects" / "-work-lead" / f"{lead_id}.jsonl"
    _write_jsonl(
        lead_path,
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T14:44:00Z",
                "sessionId": lead_id,
                "entrypoint": "cli",
                "message": {"role": "user", "content": "triage PRs in parallel"},
            },
            _cc_assistant(
                "2026-12-06T14:44:10Z",
                session_id=lead_id,
                tool_name="Agent",
                tool_id="tool_spawn_a",
                tool_input={
                    "name": "triage-A",
                    "description": "Review batch A",
                    "prompt": "review batch A",
                },
                usage={"input_tokens": 100, "output_tokens": 20},
            ),
            _cc_teammate_spawn_result(
                "2026-12-06T14:44:11Z",
                session_id=lead_id,
                tool_use_id="tool_spawn_a",
                team_name=team_name,
                member_name="triage-A",
                tmux_pane_id="%490",
                prompt="review batch A",
            ),
            _cc_assistant(
                "2026-12-06T14:44:12Z",
                session_id=lead_id,
                tool_name="Agent",
                tool_id="tool_spawn_b",
                tool_input={
                    "name": "triage-B",
                    "subagent_type": "general-purpose",
                    "description": "Fix batch B",
                    "prompt": "fix batch B",
                },
                usage={"input_tokens": 50, "output_tokens": 10},
            ),
            _cc_teammate_spawn_result(
                "2026-12-06T14:44:13Z",
                session_id=lead_id,
                tool_use_id="tool_spawn_b",
                team_name=team_name,
                member_name="triage-B",
                tmux_pane_id="%491",
                prompt="fix batch B",
            ),
            # Lead keeps working while both teammates run
            _cc_assistant(
                "2026-12-06T14:44:25Z",
                session_id=lead_id,
                tool_name="Read",
                tool_id="tool_lead_read",
                tool_input={"file_path": "README.md"},
            ),
        ],
    )

    _write_team_config(
        claude_home / "teams",
        team_name=team_name,
        lead_session_id=lead_id,
        members=[
            {
                "agentId": f"triage-A@{team_name}",
                "name": "triage-A",
                "tmuxPaneId": "%490",
                "cwd": "/work/lead",
                "backendType": "tmux",
                "prompt": "review batch A",
            },
            {
                "agentId": f"triage-B@{team_name}",
                "name": "triage-B",
                "agentType": "general-purpose",
                "tmuxPaneId": "%491",
                "cwd": "/work/other-repo",
                "backendType": "tmux",
                "prompt": "fix batch B",
            },
            # Missing teammate on disk must be skipped gracefully
            {
                "agentId": f"triage-missing@{team_name}",
                "name": "triage-missing",
                "tmuxPaneId": "%499",
                "cwd": "/work/lead",
                "backendType": "tmux",
            },
        ],
    )
    # Malformed sibling team config must not abort team discovery
    bad_cfg = claude_home / "teams" / "broken-team" / "config.json"
    bad_cfg.parent.mkdir(parents=True, exist_ok=True)
    bad_cfg.write_text("{not valid json", encoding="utf-8")

    # Teammate A in lead's project dir (readonly), spawns its own nested subagent
    tm_a_path = claude_home / "projects" / "-work-lead" / f"{tm_a_id}.jsonl"
    _write_jsonl(
        tm_a_path,
        [
            {"type": "mode", "mode": "normal", "sessionId": tm_a_id},
            {
                "type": "user",
                "timestamp": "2026-12-06T14:44:15Z",
                "sessionId": tm_a_id,
                "teamName": team_name,
                "agentName": "triage-A",
                "message": {"role": "user", "content": "<teammate-message>go</teammate-message>"},
            },
            _cc_assistant(
                "2026-12-06T14:44:20Z",
                session_id=tm_a_id,
                model="claude-sonnet-5-5",
                tool_name="Agent",
                tool_id="tool_nested_1",
                tool_input={"subagent_type": "Explore", "prompt": "check"},
                usage={"input_tokens": 200, "output_tokens": 40},
                team_name=team_name,
                agent_name="triage-A",
            ),
            _cc_assistant(
                "2026-12-06T14:44:40Z",
                session_id=tm_a_id,
                model="claude-sonnet-5-5",
                text="Batch A done",
                team_name=team_name,
                agent_name="triage-A",
            ),
        ],
    )
    nested_sub_dir = tm_a_path.parent / tm_a_id / "subagents"
    nested_sub_path = _write_jsonl(
        nested_sub_dir / "agent-n1.jsonl",
        [
            _cc_assistant(
                "2026-12-06T14:44:22Z",
                session_id="agent-n1",
                model="claude-haiku-5-5",
                tool_name="Grep",
                tool_id="g1",
                tool_input={"pattern": "TODO"},
                usage={"input_tokens": 30, "output_tokens": 10},
            )
        ],
    )
    _write_jsonl(
        nested_sub_dir / "agent-n1.meta.json",
        [
            {
                "agentType": "Explore",
                "description": "nested grep",
                "toolUseId": "tool_nested_1",
                "spawnDepth": 1,
            }
        ],
    )

    # Teammate B in a DIFFERENT project dir (acting: writes a file)
    tm_b_path = claude_home / "projects" / "-work-other-repo" / f"{tm_b_id}.jsonl"
    _write_jsonl(
        tm_b_path,
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T14:44:16Z",
                "sessionId": tm_b_id,
                "teamName": team_name,
                "agentName": "triage-B",
                "message": {"role": "user", "content": "fix it"},
            },
            _cc_assistant(
                "2026-12-06T14:44:35Z",
                session_id=tm_b_id,
                model="claude-sonnet-5-5",
                tool_name="Write",
                tool_id="w1",
                tool_input={"file_path": "/work/other-repo/fix.py", "content": "x = 1"},
                usage={"input_tokens": 300, "output_tokens": 60},
                team_name=team_name,
                agent_name="triage-B",
            ),
        ],
    )

    # Unrelated session in another project dir must NOT be included
    _write_jsonl(
        claude_home / "projects" / "-work-other-repo" / "unrelated-0000.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T14:44:00Z",
                "sessionId": "unrelated-0000",
                "teamName": "other-team",
                "agentName": "other",
                "message": {"role": "user", "content": "hi"},
            }
        ],
    )

    tree = read_session_tree(lead_path)
    assert isinstance(tree, SessionTree)
    assert tree.total_subagents == 3  # triage-A, nested agent-n1, triage-B
    assert len(tree.teammates) == 2
    assert [n.member_name for n in tree.teammates] == ["triage-A", "triage-B"]

    node_a = tree.teammates[0]
    assert isinstance(node_a, SubagentNode)
    assert node_a.kind == "teammate"
    assert node_a.session_id == tm_a_id
    assert node_a.team_name == team_name
    assert node_a.tmux_pane_id == "%490"
    assert node_a.backend_type == "tmux"
    assert node_a.tool_use_id == "tool_spawn_a"
    assert node_a.spawn_depth == 1
    assert len(node_a.children) == 1
    assert node_a.children[0].session_id == "agent-n1"
    assert node_a.children[0].spawn_depth == 2
    assert node_a.children[0].kind == "subagent"

    node_b = tree.teammates[1]
    assert node_b.kind == "teammate"
    assert node_b.session_id == tm_b_id
    assert node_b.agent_type == "general-purpose"
    assert node_b.tmux_pane_id == "%491"
    assert node_b.tool_use_id == "tool_spawn_b"

    # subagent_record_files includes teammates + nested subagent
    assert set(subagent_record_files(lead_path)) == {tm_a_path, nested_sub_path, tm_b_path}

    # Reading a teammate directly does NOT pull in the lead or sibling teammates
    tm_b_tree = read_session_tree(tm_b_path)
    assert tm_b_tree.total_subagents == 0

    # extract_from_path + summarize_session_tree parity
    extracted = extract_from_path(lead_path)
    summary = extracted["subagent_summary"]
    tree_summary = summarize_session_tree(tree)
    assert summary["subagents_total"] == 3
    assert summary["teammates_total"] == 2
    assert summary["spawns_total"] == 2
    assert summary["subagents_depth_max"] == 2
    assert summary["subagents_acting"] == 1
    assert summary["subagents_readonly"] == 2
    assert summary["spawns_parent_kept_working"] == 2
    assert summary["subagent_tokens_total"] == 640  # (200+40) + (30+10) + (300+60)
    assert summary == tree_summary

    # Child rows expose teammate provenance
    by_name = {row.get("member_name"): row for row in summary["subagent_children"]}
    assert by_name["triage-A"]["kind"] == "teammate"
    assert by_name["triage-A"]["team_name"] == team_name
    assert by_name["triage-A"]["tmux_pane_id"] == "%490"
    assert by_name["triage-B"]["label"] == "acting"
    assert by_name["triage-B"]["agent_type"] == "general-purpose"

    # Lead's own usage & deliverables stay isolated from standalone teammate sessions
    # so fleet-wide sums across discover_cc_sessions() do not double-count teammates.
    assert extracted["usage"]["total_tokens"] == 180
    assert extracted["usage"]["model"] == "claude-opus-5-5"
    # Each teammate owns its own tokens (including its nested inline subagent).
    assert extract_from_path(tm_a_path)["usage"]["total_tokens"] == 240 + 40
    assert extract_from_path(tm_b_path)["usage"]["total_tokens"] == 360

    # In a comparison the lead's run contains its teammates, each counted once.
    records = [
        SessionRecord(
            session_id=path.stem,
            harness="claude-code",
            trajectory_path=str(path),
            subagent_summary=result["subagent_summary"],
            comparison_metrics=result["comparison_metrics"],
        )
        for path in (lead_path, tm_a_path, tm_b_path)
        for result in [extract_from_path(path, comparison=True)]
    ]
    rows = compare_records(records, roll_up=True)
    assert [row["session_id"] for row in rows] == [lead_path.stem]
    assert rows[0]["subagent_count"] == 3
    assert rows[0]["missing_subagent_count"] == 0
    assert rows[0]["total_tokens"] == extracted["usage"]["total_tokens"] + 640


def test_claude_teammates_resolved_after_config_cleanup_via_tool_use_result(
    tmp_path: Path,
) -> None:
    """Teammates removed from config.json still link via parent toolUseResult."""
    lead_id = "fd1bea83-878b-4557-bfc4-280b2d6ff438"
    tm_id = "509cc76f-5c27-46d1-bbbb-c959f8f0dfeb"
    team_name = "session-fd1bea83"

    lead_path = tmp_path / "projects" / "-work-lead" / f"{lead_id}.jsonl"
    _write_jsonl(
        lead_path,
        [
            _cc_assistant(
                "2026-12-06T10:00:00Z",
                session_id=lead_id,
                tool_name="Agent",
                tool_id="tool_u1",
                tool_input={"name": "retired-worker", "description": "historical batch"},
            ),
            _cc_teammate_spawn_result(
                "2026-12-06T10:00:01Z",
                session_id=lead_id,
                tool_use_id="tool_u1",
                team_name=team_name,
                member_name="retired-worker",
                tmux_pane_id="%60",
            ),
        ],
    )
    # Note: NO teams/<team>/config.json written at all!
    tm_path = tmp_path / "projects" / "-work-sub" / f"{tm_id}.jsonl"
    _write_jsonl(
        tm_path,
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:02Z",
                "sessionId": tm_id,
                "teamName": team_name,
                "agentName": "retired-worker",
                "message": {"role": "user", "content": "work"},
            }
        ],
    )

    tree = read_session_tree(lead_path)
    assert tree.total_subagents == 1
    assert len(tree.teammates) == 1
    tm = tree.teammates[0]
    assert tm.session_id == tm_id
    assert tm.team_name == team_name
    assert tm.member_name == "retired-worker"
    assert tm.tmux_pane_id == "%60"
    assert tm.tool_use_id == "tool_u1"


def test_claude_teammates_respects_claude_home_and_explicit_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLAUDE_HOME and explicit teams_dir/projects_dir overrides work deterministically."""
    lead_id = "11111111-1111-1111-1111-111111111111"
    tm_id = "22222222-2222-2222-2222-222222222222"
    team_name = "custom-team"

    # Flat layout (no projects/ parent) using explicit teams_dir + projects_dir
    flat_dir = tmp_path / "flat"
    custom_teams = tmp_path / "custom-teams"
    lead_path = _write_jsonl(
        flat_dir / f"{lead_id}.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:00Z",
                "sessionId": lead_id,
                "message": {"role": "user", "content": "go"},
            }
        ],
    )
    tm_path = _write_jsonl(
        flat_dir / f"{tm_id}.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:02Z",
                "sessionId": tm_id,
                "teamName": team_name,
                "agentName": "worker-1",
                "message": {"role": "user", "content": "working"},
            }
        ],
    )
    _write_team_config(
        custom_teams,
        team_name=team_name,
        lead_session_id=lead_id,
        members=[
            {
                "agentId": f"worker-1@{team_name}",
                "name": "worker-1",
                "agentType": "researcher",
                "tmuxPaneId": "%10",
                "backendType": "tmux",
            }
        ],
    )

    # Without teams_dir or CLAUDE_HOME, flat dir does not touch live ~/.claude/teams
    assert claude_teammate_metadata(lead_path) == []

    # With explicit teams_dir override
    tree = read_session_tree(lead_path, teams_dir=custom_teams)
    assert len(tree.teammates) == 1
    assert tree.teammates[0].trajectory_path == str(tm_path)
    assert tree.teammates[0].agent_type == "researcher"

    # With CLAUDE_HOME env var pointing at a root containing teams/
    env_home = tmp_path / "env-claude-home"
    _write_team_config(
        env_home / "teams",
        team_name=team_name,
        lead_session_id=lead_id,
        members=[{"agentId": f"worker-1@{team_name}", "name": "worker-1", "tmuxPaneId": "%11"}],
    )
    monkeypatch.setenv("CLAUDE_HOME", str(env_home))
    env_tree = read_session_tree(lead_path)
    assert len(env_tree.teammates) == 1
    assert env_tree.teammates[0].tmux_pane_id == "%11"


def test_claude_teammates_cycle_guard(tmp_path: Path) -> None:
    """Mutually referencing teams must not cause infinite recursion."""
    claude_home = tmp_path / "claude"
    a_id = "aaaa0000-0000-0000-0000-000000000001"
    b_id = "bbbb0000-0000-0000-0000-000000000002"

    a_path = _write_jsonl(
        claude_home / "projects" / "-work" / f"{a_id}.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:00Z",
                "sessionId": a_id,
                "teamName": "team-b",
                "agentName": "member-a",
                "message": {"role": "user", "content": "hi"},
            }
        ],
    )
    _write_jsonl(
        claude_home / "projects" / "-work" / f"{b_id}.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:01Z",
                "sessionId": b_id,
                "teamName": "team-a",
                "agentName": "member-b",
                "message": {"role": "user", "content": "hi"},
            }
        ],
    )
    _write_team_config(
        claude_home / "teams",
        team_name="team-a",
        lead_session_id=a_id,
        members=[{"agentId": "member-b@team-a", "name": "member-b", "tmuxPaneId": "%1"}],
    )
    _write_team_config(
        claude_home / "teams",
        team_name="team-b",
        lead_session_id=b_id,
        members=[{"agentId": "member-a@team-b", "name": "member-a", "tmuxPaneId": "%2"}],
    )

    tree = read_session_tree(a_path)
    assert tree.total_subagents == 1
    assert tree.subagents[0].session_id == b_id
    assert tree.subagents[0].children == []


# ---------------------------------------------------------------------------
# Antigravity CLI (agy) subagents & /swarm workers fixtures
# ---------------------------------------------------------------------------


def _agy_brain_path(brain_root: Path, conv_id: str) -> Path:
    return brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"


def _agy_spawn_generic(
    step_index: int,
    ts: str,
    child_id: str,
    child_path: Path,
    *,
    truncated: bool = False,
) -> dict:
    if truncated:
        # Matches real agy compact log truncation mid-JSON (before closing '}')
        content = (
            f"Created At: {ts}\n"
            f"Completed At: {ts}\n"
            "Created the following subagent:\n"
            "{\n"
            f'  "conversationId":  "{child_id}",\n'
            f'  "logAbsoluteUri":  "{child_path.as_uri()}",\n'
            '  "workspaceUris":  [\n'
            '    "file:///U'
        )
        return {
            "step_index": step_index,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": ts,
            "content": content,
            "truncated_fields": ["content"],
        }
    payload = json.dumps(
        {
            "conversationId": child_id,
            "logAbsoluteUri": child_path.as_uri(),
            "workspaceUris": ["file:///work"],
        },
        indent=2,
    )
    return {
        "step_index": step_index,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "DONE",
        "created_at": ts,
        "content": (
            f"Created At: {ts}\nCompleted At: {ts}\n"
            f"Created the following subagent:\n{payload}\n"
            "The subagent will send you a message when it has completed its task."
        ),
    }


def test_agy_subagent_tree_nested_truncated_and_summary(tmp_path: Path) -> None:
    """Resolve agy invoke_subagent trees (including nested + truncated compact log)."""
    brain_root = tmp_path / "brain"
    parent_id = "80f94500-9574-4ba7-b3e1-9dde6fde9067"
    child_a_id = "e93ba939-9840-4448-8c09-506bcad541b1"
    child_b_id = "7aaa68a0-6dd9-4220-92eb-5333c0359441"
    grandchild_id = "99999999-1111-2222-3333-444444444444"
    missing_id = "00000000-0000-0000-0000-000000000000"

    parent_path = _agy_brain_path(brain_root, parent_id)
    child_a_path = _agy_brain_path(brain_root, child_a_id)
    child_b_path = _agy_brain_path(brain_root, child_b_id)
    grandchild_path = _agy_brain_path(brain_root, grandchild_id)
    missing_path = _agy_brain_path(brain_root, missing_id)

    _write_jsonl(
        parent_path,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:00Z",
                "content": "implement feature in parallel",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:10Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 1000,
                "cache_read_tokens": 200,
                "output_tokens": 100,
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": '"git status"'}},
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": '"self"',
                            "Role": '"Subagent Engineer"',
                            "Prompt": '"Extend SessionTree"',
                        },
                    },
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": '"research"',
                            "Role": '"Codebase Researcher"',
                            "Prompt": '"Audit callers"',
                        },
                    },
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": '"self"',
                            "Role": '"Vanished Worker"',
                            "Prompt": '"Missing brain"',
                        },
                    },
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:11Z",
                "content": "Command exited with code 0.\nOn branch master",
            },
            _agy_spawn_generic(3, "2026-12-06T22:49:12Z", child_a_id, child_a_path),
            _agy_spawn_generic(4, "2026-12-06T22:49:13Z", child_b_id, child_b_path, truncated=True),
            _agy_spawn_generic(5, "2026-12-06T22:49:14Z", missing_id, missing_path),
            # Parent keeps working while children run
            {
                "step_index": 6,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:30Z",
                "model": "gemini-4-neon-high",
                "input_tokens": 500,
                "cache_read_tokens": 1000,
                "output_tokens": 50,
                "tool_calls": [{"name": "read_file", "args": {"Path": '"/work/README.md"'}}],
            },
            {
                "step_index": 7,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:31Z",
                "content": "Showing lines 1-10 of 10\nREADME",
            },
        ],
    )

    # Child A: acting (edit_file + git commit) AND spawns grandchild
    _write_jsonl(
        child_a_path,
        [
            {
                "step_index": 0,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:15Z",
                "content": "[Message] sender=80f94500 content=Extend SessionTree",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:20Z",
                "model": "gemini-4-neon-medium",
                "input_tokens": 400,
                "cache_read_tokens": 100,
                "output_tokens": 80,
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": '"/work/transcript.py"'}},
                    {
                        "name": "invoke_subagent",
                        "args": {
                            "TypeName": '"research"',
                            "Role": '"Nested Helper"',
                            "Prompt": '"Check schema"',
                        },
                    },
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:21Z",
                "content": "Applied 1 edit",
            },
            _agy_spawn_generic(3, "2026-12-06T22:49:22Z", grandchild_id, grandchild_path),
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:50Z",
                "model": "gemini-4-neon-medium",
                "input_tokens": 200,
                "cache_read_tokens": 400,
                "output_tokens": 40,
                "tool_calls": [
                    {
                        "name": "send_message",
                        "args": {"Recipient": f'"{parent_id}"', "Message": '"Done"'},
                    }
                ],
            },
        ],
    )

    # Grandchild: readonly
    _write_jsonl(
        grandchild_path,
        [
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:25Z",
                "model": "gemini-4-flash",
                "input_tokens": 100,
                "cache_read_tokens": 0,
                "output_tokens": 20,
                "tool_calls": [{"name": "read_file", "args": {"Path": '"/work/schema.json"'}}],
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:28Z",
                "content": "schema contents",
            },
        ],
    )

    # Child B: readonly (and reads parent transcript — must NOT trigger false positive!)
    _write_jsonl(
        child_b_path,
        [
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:18Z",
                "model": "gemini-4-flash",
                "input_tokens": 300,
                "cache_read_tokens": 0,
                "output_tokens": 50,
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": f'"{parent_path}"'}},
                ],
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-06T22:49:45Z",
                "content": (
                    "Showing lines 1-5 of 5\n"
                    'Created the following subagent:\n{"conversationId": "'
                    + child_a_id
                    + '", "logAbsoluteUri": "'
                    + child_a_path.as_uri()
                    + '"}'
                ),
            },
        ],
    )

    tree = read_session_tree(parent_path)
    assert tree.parent.session_id == parent_id
    assert tree.total_subagents == 3  # child_a, grandchild, child_b (missing skipped)
    assert len(tree.subagents) == 2
    assert [n.session_id for n in tree.subagents] == [child_a_id, child_b_id]

    a_node, b_node = tree.subagents
    assert a_node.kind == "subagent"
    assert a_node.agent_type == "self"
    assert a_node.member_name == "Subagent Engineer"
    assert a_node.spawn_depth == 1
    assert len(a_node.children) == 1
    assert a_node.children[0].session_id == grandchild_id
    assert a_node.children[0].spawn_depth == 2
    assert a_node.children[0].member_name == "Nested Helper"

    assert b_node.agent_type == "research"
    assert b_node.member_name == "Codebase Researcher"
    # Reading parent's transcript via read_file did NOT falsely spawn child_a under child_b!
    assert b_node.children == []

    # subagent_record_files matches all 3 resolved brains
    assert subagent_record_files(parent_path) == [child_a_path, grandchild_path, child_b_path]

    # extract_from_path + summarize_session_tree
    extracted = extract_from_path(parent_path)
    summary = extracted["subagent_summary"]
    assert summary == summarize_session_tree(tree)
    assert summary["session_kind"] == "interactive"
    assert summary["subagents_total"] == 3
    assert summary["teammates_total"] == 0
    assert summary["spawns_total"] == 2
    assert summary["subagents_depth_max"] == 2
    assert summary["subagents_acting"] == 1  # child_a edited a file
    assert summary["subagents_readonly"] == 2  # grandchild + child_b
    assert summary["spawns_parent_kept_working"] == 2  # parent ran read_file at 22:49:30
    assert summary["subagents_max_concurrent"] == 3  # all 3 overlapped at 22:49:25..28
    # Child token totals: a=(600+500+120=1220), gc=(120), b=(350) => 1690
    assert summary["subagent_tokens_total"] == 1690
    assert summary["subagent_tool_output_bytes"] > 0

    # Parent usage & file_writes stay isolated from standalone child agy brains
    # (discovered separately by discover_agy_sessions()) to avoid double-counting;
    # tree-wide totals remain available in subagent_summary and via combine_agy_usage.
    usage = extracted["usage"]
    assert usage["model"] == "gemini-4-neon-high"
    assert usage["sys_prompt_tokens"] == 1200
    assert usage["context_peak_tokens"] == 1500
    assert usage["total_tokens"] == 1300 + 1550
    assert "/work/transcript.py" not in extracted["file_writes"]
    # Child brain owns its own unquoted file_writes & tokens when extracted directly.
    child_a_extracted = extract_from_path(child_a_path)
    assert "/work/transcript.py" in child_a_extracted["file_writes"]
    assert child_a_extracted["usage"]["total_tokens"] == 1220


def test_agy_swarm_workers_and_cycle_guard(tmp_path: Path) -> None:
    """Resolve agy /swarm workers (including sharded multi-worker) and guard cycles."""
    brain_root = tmp_path / "brain"
    coord_id = "coord-0001"
    w1_id = "worker-0001"
    w2_id = "worker-0002"

    coord_path = _agy_brain_path(brain_root, coord_id)
    w1_path = _agy_brain_path(brain_root, w1_id)
    w2_path = _agy_brain_path(brain_root, w2_id)

    swarm_result_json = json.dumps(
        {
            "workers": [
                {"conversationId": w1_id, "logAbsoluteUri": w1_path.as_uri()},
                {"conversationId": w2_id, "logAbsoluteUri": w2_path.as_uri()},
                # Path traversal attempt must be rejected
                {"conversationId": "../escape", "logAbsoluteUri": "http://example.com/bad"},
            ]
        }
    )

    _write_jsonl(
        coord_path,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-06T23:00:00Z",
                "content": "/swarm audit packages",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T23:00:05Z",
                "model": "gemini-4-neon-high",
                "tool_calls": [
                    {
                        "name": "swarm",
                        "args": {
                            "action": '"add"',
                            "name": '"auditor"',
                            "brief": '"Audit assigned package"',
                            "n": "2",
                        },
                    }
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-06T23:00:06Z",
                "content": f"Spawned swarm workers:\n{swarm_result_json}",
            },
        ],
    )
    # Worker 1 attempts a cycle back to coordinator!
    _write_jsonl(
        w1_path,
        [
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T23:00:10Z",
                "model": "gemini-4-neon-high",
                "tool_calls": [
                    {
                        "name": "invoke_subagent",
                        "args": {"TypeName": '"self"', "Role": '"Cycle"', "Prompt": '"loop"'},
                    }
                ],
            },
            _agy_spawn_generic(1, "2026-12-06T23:00:11Z", coord_id, coord_path),
        ],
    )
    _write_jsonl(
        w2_path,
        [
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-06T23:00:12Z",
                "model": "gemini-4-neon-high",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": '"git commit -m fix"'}}
                ],
            }
        ],
    )

    tree = read_session_tree(coord_path)
    assert tree.total_subagents == 2
    assert [(n.session_id, n.kind, n.member_name) for n in tree.subagents] == [
        (w1_id, "swarm", "auditor-1"),
        (w2_id, "swarm", "auditor-2"),
    ]
    # Cycle back to coord_id was blocked
    assert tree.subagents[0].children == []

    summary = summarize_session_tree(tree)
    assert summary["subagents_total"] == 2
    assert summary["subagents_acting"] == 1  # w2 ran git commit
    assert summary["subagent_children"][0]["kind"] == "swarm"
    assert summary["subagent_children"][1]["member_name"] == "auditor-2"


# ---------------------------------------------------------------------------
# Codex child rollouts in SessionTree
# ---------------------------------------------------------------------------


def _write_codex_rollout(
    path: Path,
    thread_id: str,
    *,
    parent_thread_id: str | None = None,
    depth: int = 1,
    agent_role: str | None = None,
    agent_nickname: str | None = None,
    agent_path: str | None = None,
) -> Path:
    source: object = (
        {
            "subagent": {
                "thread_spawn": {
                    "parent_thread_id": parent_thread_id,
                    "depth": depth,
                    "agent_role": agent_role,
                    "agent_nickname": agent_nickname,
                    "agent_path": agent_path,
                }
            }
        }
        if parent_thread_id
        else "exec"
    )
    payload: dict = {
        "id": thread_id,
        "source": source,
        "originator": "codex-tui",
    }
    if parent_thread_id:
        payload["parent_thread_id"] = parent_thread_id
    rows = [
        {
            "type": "session_meta",
            "timestamp": "2026-09-08T11:54:44Z",
            "payload": payload,
        },
        {
            "type": "response_item",
            "timestamp": "2026-09-08T11:54:50Z",
            "payload": {"type": "message", "role": "assistant", "content": "done"},
        },
    ]
    return _write_jsonl(path, rows)


def test_codex_read_session_tree_resolves_nested_rollouts_and_guards_cycles(
    tmp_path: Path,
) -> None:
    """read_session_tree builds nested Codex trees with nickname/role/path metadata."""
    day = tmp_path / "2026" / "09" / "08"
    parent = _write_codex_rollout(day / "rollout-parent.jsonl", "t-root")
    _write_codex_rollout(
        day / "rollout-child.jsonl",
        "t-child",
        parent_thread_id="t-root",
        depth=1,
        agent_role="explorer",
        agent_nickname="Banach",
        agent_path="/root/ci_sse_flake",
    )
    _write_codex_rollout(
        tmp_path / "2026" / "09" / "09" / "rollout-grandchild.jsonl",
        "t-grand",
        parent_thread_id="t-child",
        depth=2,
        agent_nickname="Noether",
    )
    # Cycle attempt pointing back to t-root via t-grand
    _write_codex_rollout(
        tmp_path / "2026" / "09" / "09" / "rollout-cycle.jsonl",
        "t-root",
        parent_thread_id="t-grand",
        depth=3,
    )

    tree = read_session_tree(parent)
    assert tree.total_subagents == 2
    assert len(tree.subagents) == 1
    child_node = tree.subagents[0]
    assert child_node.session_id == "t-child"
    assert child_node.spawn_depth == 1
    assert child_node.agent_type == "explorer"
    assert child_node.member_name == "Banach"
    assert child_node.description == "/root/ci_sse_flake"
    assert len(child_node.children) == 1
    assert child_node.children[0].session_id == "t-grand"
    assert child_node.children[0].spawn_depth == 2
    assert child_node.children[0].member_name == "Noether"
    assert child_node.children[0].children == []

    summary = summarize_session_tree(tree)
    assert summary["subagents_total"] == 2
    assert summary["spawns_total"] == 1
    assert summary["subagents_depth_max"] == 2
    assert summary["subagent_children"][0]["member_name"] == "Banach"
    assert summary["subagent_children"][0]["agent_type"] == "explorer"


def test_agy_fallback_rejects_non_spawn_output_starting_at_offset_zero() -> None:
    """GENERIC results starting with 'Showing lines ' or 'Command exited ' are rejected even at offset 0."""
    from gptme_sessions.agy import extract_agy_child_spawns

    records = [
        {"type": "USER_INPUT", "content": "spawn worker and read another transcript"},
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {
                    "name": "invoke_subagent",
                    "args": {"TypeName": '"self"', "Role": '"Worker"', "Prompt": '"go"'},
                },
                {
                    "name": "read_file",
                    "args": {"Path": '"/tmp/other/transcript.jsonl"'},
                },
            ],
        },
        # Only 1 GENERIC for 2 calls (spawn result missing) — triggers fallback loop.
        # Content starts at offset 0 with "Showing lines " (no leading newline).
        {
            "type": "GENERIC",
            "content": (
                "Showing lines 1-10 of 10\n"
                '{"conversationId": "99999999-aaaa-bbbb-cccc-dddddddddddd", '
                '"logAbsoluteUri": "file:///brain/99999999-aaaa-bbbb-cccc-dddddddddddd/.system_generated/logs/transcript.jsonl"}'
            ),
        },
    ]
    assert extract_agy_child_spawns(records) == []


def test_claude_teammates_rejects_unrelated_member_when_team_name_reused(
    tmp_path: Path,
) -> None:
    """Reusing a team name across sessions must not attach another lead's teammates."""
    claude_home = tmp_path / "claude"
    lead_a = "aaaaaaaa-1111-2222-3333-444444444444"
    tm_a = "aaaaaaaa-5555-6666-7777-888888888888"
    tm_other = "bbbbbbbb-5555-6666-7777-888888888888"
    team = "reused-team"

    lead_path = claude_home / "projects" / "-work-a" / f"{lead_a}.jsonl"
    _write_jsonl(
        lead_path,
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:00Z",
                "sessionId": lead_a,
                "message": {"role": "user", "content": "go"},
            },
            _cc_assistant(
                "2026-12-06T10:00:01Z",
                session_id=lead_a,
                tool_name="Agent",
                tool_id="ta1",
                tool_input={"name": "worker-a"},
            ),
            _cc_teammate_spawn_result(
                "2026-12-06T10:00:02Z",
                session_id=lead_a,
                tool_use_id="ta1",
                team_name=team,
                member_name="worker-a",
                tmux_pane_id="%10",
            ),
        ],
    )
    _write_jsonl(
        claude_home / "projects" / "-work-a" / f"{tm_a}.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:03Z",
                "sessionId": tm_a,
                "teamName": team,
                "agentName": "worker-a",
                "message": {"role": "user", "content": "hi"},
            }
        ],
    )
    # Later session reused team="reused-team" with a different member name "worker-b".
    _write_jsonl(
        claude_home / "projects" / "-work-b" / f"{tm_other}.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-12-07T10:00:03Z",
                "sessionId": tm_other,
                "teamName": team,
                "agentName": "worker-b",
                "message": {"role": "user", "content": "unrelated"},
            }
        ],
    )

    found = claude_teammate_metadata(
        lead_path,
        teams_dir=claude_home / "teams",
        projects_dir=claude_home / "projects",
    )
    assert [meta["member_name"] for _, meta, _ in found] == ["worker-a"]


def test_nested_subteam_parity_between_read_session_tree_and_extract_from_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sub-teams led by a teammate are collected by both read_session_tree and extract_from_path."""
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    root_id = "11111111-1111-1111-1111-111111111111"
    mid_id = "22222222-2222-2222-2222-222222222222"
    leaf_id = "33333333-3333-3333-3333-333333333333"
    proj = claude_home / "projects" / "-work-nested"

    root_path = proj / f"{root_id}.jsonl"
    _write_jsonl(
        root_path,
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:00Z",
                "sessionId": root_id,
                "message": {"role": "user", "content": "start"},
            },
            _cc_assistant(
                "2026-12-06T10:00:01Z",
                session_id=root_id,
                tool_name="Agent",
                tool_id="t1",
                tool_input={"name": "mid-lead"},
            ),
            _cc_teammate_spawn_result(
                "2026-12-06T10:00:02Z",
                session_id=root_id,
                tool_use_id="t1",
                team_name="team-outer",
                member_name="mid-lead",
                tmux_pane_id="%1",
            ),
        ],
    )
    _write_jsonl(
        proj / f"{mid_id}.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:03Z",
                "sessionId": mid_id,
                "teamName": "team-outer",
                "agentName": "mid-lead",
                "message": {"role": "user", "content": "spawn sub-team"},
            },
            _cc_assistant(
                "2026-12-06T10:00:04Z",
                session_id=mid_id,
                tool_name="Agent",
                tool_id="t2",
                tool_input={"name": "leaf-worker"},
            ),
            _cc_teammate_spawn_result(
                "2026-12-06T10:00:05Z",
                session_id=mid_id,
                tool_use_id="t2",
                team_name="team-inner",
                member_name="leaf-worker",
                tmux_pane_id="%2",
            ),
        ],
    )
    _write_jsonl(
        proj / f"{leaf_id}.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-12-06T10:00:06Z",
                "sessionId": leaf_id,
                "teamName": "team-inner",
                "agentName": "leaf-worker",
                "message": {"role": "user", "content": "done"},
            },
            _cc_assistant(
                "2026-12-06T10:00:07Z",
                session_id=leaf_id,
                tool_name="Read",
                tool_id="r1",
                tool_input={"file_path": "a.py"},
                usage={"input_tokens": 25, "output_tokens": 5},
            ),
        ],
    )

    tree = read_session_tree(
        root_path, teams_dir=claude_home / "teams", projects_dir=claude_home / "projects"
    )
    via_tree = summarize_session_tree(tree)
    via_extract = extract_from_path(root_path)["subagent_summary"]
    assert via_tree["subagents_total"] == via_extract["subagents_total"] == 2
    assert via_tree["teammates_total"] == via_extract["teammates_total"] == 2
    assert via_tree["subagents_depth_max"] == via_extract["subagents_depth_max"] == 2


@pytest.mark.parametrize("child_kind", ["mapped", "workflow", "nested-mapped"])
def test_unreadable_teammate_keeps_discovered_children(tmp_path, monkeypatch, child_kind):
    """A teammate disappearing after discovery must not discard its child files."""
    import gptme_sessions.session_tree as mod

    lead = _write_jsonl(
        tmp_path / "lead.jsonl",
        [_cc_assistant("2026-01-01T00:00:00Z", session_id="lead", text="go")],
    )
    teammate = _write_jsonl(
        tmp_path / "worker.jsonl",
        [_cc_assistant("2026-01-01T00:00:01Z", session_id="worker", text="work")],
    )
    sub = tmp_path / "worker" / "subagents"
    child = sub / "agent-child.jsonl"
    if child_kind == "workflow":
        child = sub / "workflows" / "wf" / "agent-child.jsonl"
    _write_jsonl(child, [_cc_assistant("2026-01-01T00:00:02Z", session_id="child", text="done")])
    if child_kind != "workflow":
        child.with_suffix(".meta.json").write_text(
            json.dumps(
                {"toolUseId": "nested", "spawnDepth": 2 if child_kind == "nested-mapped" else 1}
            )
        )

    original_parse = mod.parse_trajectory

    def parse(path):
        if path == teammate:
            raise FileNotFoundError("teammate disappeared after discovery")
        return original_parse(path)

    def discover(path, **kwargs):
        if path == lead:
            return [(teammate, {"kind": "teammate", "session_id": "worker"}, 1)]
        return []

    monkeypatch.setattr(mod, "parse_trajectory", parse)
    monkeypatch.setattr(mod, "claude_teammate_metadata", discover)
    tree = mod.read_session_tree(lead)
    assert len(tree.subagents) == 1
    assert tree.subagents[0].trajectory_path == str(child)
    assert tree.subagents[0].spawn_depth == (3 if child_kind == "nested-mapped" else 2)
