"""Tests for the cross-harness journal lifecycle hook (skills/journal/scripts/journal-hook.py)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

HOOK_PATH = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "journal"
    / "scripts"
    / "journal-hook.py"
)


def _load_hook() -> Any:
    spec = importlib.util.spec_from_file_location("gptme_journal_hook", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> str:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return str(path)


def _agy_user(idx: int = 0, content: str = "hello") -> dict[str, Any]:
    return {
        "step_index": idx,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "content": content,
    }


def _agy_cmd(idx: int, cmd: str) -> dict[str, Any]:
    return {
        "step_index": idx,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "tool_calls": [
            {"name": "run_command", "args": {"CommandLine": json.dumps(cmd)}}
        ],
    }


def _agy_write(idx: int, path: str, tool: str = "edit_file") -> dict[str, Any]:
    return {
        "step_index": idx,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "tool_calls": [{"name": tool, "args": {"Path": json.dumps(path)}}],
    }


def _cc_user(content: str = "hello", sidechain: bool = False) -> dict[str, Any]:
    return {
        "type": "user",
        "isSidechain": sidechain,
        "message": {"role": "user", "content": content},
    }


def _cc_bash(cmd: str, sidechain: bool = False) -> dict[str, Any]:
    return {
        "type": "assistant",
        "isSidechain": sidechain,
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": cmd}}
            ],
        },
    }


def _cc_edit(path: str, tool: str = "Edit", sidechain: bool = False) -> dict[str, Any]:
    return {
        "type": "assistant",
        "isSidechain": sidechain,
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "name": tool, "input": {"file_path": path}}
            ],
        },
    }


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Path]:
    repo = tmp_path / "agent-repo"
    (repo / "journal").mkdir(parents=True)
    state = tmp_path / "state"
    skip = tmp_path / "fleet-agent"
    skip.mkdir()
    for key in list(os.environ):
        if key.startswith("JOURNAL_HOOK_"):
            monkeypatch.delenv(key, raising=False)
    mod = _load_hook()
    cfg = mod.build_config(
        [
            "--journal-repo",
            str(repo),
            "--state-dir",
            str(state),
            "--skip-workspace",
            str(skip),
        ]
    )
    return mod, cfg, repo


# --- Harness detection & SessionStart ----------------------------------------


def test_session_start_formats_per_harness(env: tuple[Any, Any, Path]) -> None:
    mod, cfg, repo = env

    out_agy, code_agy = mod.run_hook(
        cfg, {"hookEventName": "SessionStart", "conversationId": "a1", "cwd": str(repo)}
    )
    assert code_agy == 0
    parsed = json.loads(out_agy)
    msg = parsed["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Journal procedure" in msg
    assert "Choose the date" in msg

    out_cc, code_cc = mod.run_hook(
        cfg, {"hook_event_name": "SessionStart", "session_id": "c1", "cwd": str(repo)}
    )
    assert code_cc == 0
    assert out_cc.startswith("## Journal procedure")
    assert "Choose the date" in out_cc


# --- Antigravity (agy) PreInvocation & Stop ----------------------------------


def test_agy_stop_noop_on_read_only_and_single_edit(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    tr = _write_jsonl(
        tmp_path / "qa.jsonl",
        [
            _agy_user(0),
            _agy_cmd(1, "git status -sb"),
            _agy_write(2, "/workspace/proj/a.py"),
            _agy_write(3, "/tmp/scratch1.py"),
            _agy_write(4, "/tmp/scratch2.py"),
            _agy_write(5, "/tmp/scratch3.py"),
        ],
    )
    out, _ = mod.run_hook(
        cfg,
        {
            "hookEventName": "Stop",
            "conversationId": "a-qa",
            "transcriptPath": tr,
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
    )
    assert json.loads(out) == {}


def test_agy_stop_continues_once_on_milestone_and_respects_guards(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    tr = _write_jsonl(
        tmp_path / "work.jsonl",
        [_agy_user(0), _agy_cmd(1, "gh pr merge 1468 --squash")],
    )
    base = {
        "hookEventName": "Stop",
        "conversationId": "a-work",
        "transcriptPath": tr,
        "cwd": str(repo),
        "terminationReason": "NO_TOOL_CALL",
    }
    assert (
        json.loads(
            mod.run_hook(
                cfg, {**base, "fullyIdle": False, "continuationActive": False}
            )[0]
        )
        == {}
    )
    assert (
        json.loads(
            mod.run_hook(cfg, {**base, "fullyIdle": True, "continuationActive": True})[
                0
            ]
        )
        == {}
    )
    assert (
        json.loads(
            mod.run_hook(
                cfg,
                {
                    **base,
                    "terminationReason": "USER_CANCELED",
                    "fullyIdle": True,
                    "continuationActive": False,
                },
            )[0]
        )
        == {}
    )

    out1, _ = mod.run_hook(
        cfg, {**base, "fullyIdle": True, "continuationActive": False}
    )
    parsed1 = json.loads(out1)
    assert parsed1["decision"] == "continue"
    assert "gh pr merge" in parsed1["reason"]

    # Debounced on identical transcript state.
    out2, _ = mod.run_hook(
        cfg, {**base, "fullyIdle": True, "continuationActive": False}
    )
    assert json.loads(out2) == {}


def test_agy_stop_silent_after_journal_write_and_push(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    jpath = str(repo / "journal" / "2026-12-10" / "agy-deploy.md")
    tr = _write_jsonl(
        tmp_path / "journaled.jsonl",
        [
            _agy_user(0),
            _agy_cmd(1, "gh workflow run promote-to-production.yml"),
            _agy_cmd(2, "bash skills/journal/scripts/journal-new.sh agy-deploy"),
            _agy_write(3, jpath, tool="write_file"),
            _agy_cmd(
                4,
                f"git -C {repo} add journal/2026-12-10/agy-deploy.md && git -C {repo} commit -m 'journal: deploy'",
            ),
            _agy_cmd(5, f"git -C {repo} safe-push-master"),
        ],
    )
    out, _ = mod.run_hook(
        cfg,
        {
            "hookEventName": "Stop",
            "conversationId": "a-done",
            "transcriptPath": tr,
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
    )
    assert json.loads(out) == {}


def test_agy_pre_invocation_injects_once_per_checkpoint(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    tr = _write_jsonl(
        tmp_path / "cp.jsonl",
        [
            _agy_user(0),
            _agy_cmd(1, "git commit -m 'feat: x'"),
            {
                "step_index": 2,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "content": "...",
            },
        ],
    )
    assert (
        json.loads(
            mod.run_hook(
                cfg,
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 1,
                    "conversationId": "a-cp",
                    "transcriptPath": tr,
                    "cwd": str(repo),
                },
            )[0]
        )
        == {}
    )

    out, _ = mod.run_hook(
        cfg,
        {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "a-cp",
            "transcriptPath": tr,
            "cwd": str(repo),
        },
    )
    msg = json.loads(out)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "CHECKPOINT step 2" in msg
    assert "git commit" in msg

    # Second PreInvocation for same checkpoint is a no-op.
    out2, _ = mod.run_hook(
        cfg,
        {
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "conversationId": "a-cp",
            "transcriptPath": tr,
            "cwd": str(repo),
        },
    )
    assert json.loads(out2) == {}


# --- Claude Code Stop, PreCompact, PostCompact -------------------------------


def test_claude_code_stop_blocks_once_and_skips_sidechain(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    tr = _write_jsonl(
        tmp_path / "cc.jsonl",
        [
            _cc_user("ship the fix"),
            _cc_edit(str(tmp_path / "a.py")),
            _cc_bash("git commit -m 'fix: thing' && git push"),
        ],
    )
    payload = {
        "hook_event_name": "Stop",
        "session_id": "cc-1",
        "transcript_path": tr,
        "cwd": str(repo),
        "stop_hook_active": False,
    }
    out, _ = mod.run_hook(cfg, payload)
    parsed = json.loads(out)
    assert parsed["decision"] == "block"
    assert "git commit" in parsed["reason"]

    # Respects stop_hook_active and per-step debounce.
    assert mod.run_hook(cfg, {**payload, "stop_hook_active": True})[0] == ""
    assert mod.run_hook(cfg, payload)[0] == ""

    # Sidechain (subagent) transcript is skipped.
    side_tr = _write_jsonl(
        tmp_path / "side.jsonl",
        [
            _cc_user("sub", sidechain=True),
            _cc_bash("git commit -m 'sub'", sidechain=True),
        ],
    )
    assert (
        mod.run_hook(
            cfg,
            {
                "hook_event_name": "Stop",
                "session_id": "cc-side",
                "transcript_path": side_tr,
                "cwd": str(repo),
                "stop_hook_active": False,
            },
        )[0]
        == ""
    )


def test_claude_code_precompact_and_postcompact_create_append_and_refuse_secrets(
    env: tuple[Any, Any, Path],
) -> None:
    mod, cfg, repo = env
    pre_out, _ = mod.run_hook(
        cfg,
        {
            "hook_event_name": "PreCompact",
            "session_id": "cc-pc",
            "trigger": "auto",
            "cwd": str(repo),
        },
    )
    assert "<journal-entry>" in pre_out

    summary = """Summary text...
<journal-entry>
file: new
topic: cross-harness-hook
title: Unified cross-harness journal hook
project: gptme-contrib
model: claude-opus-5-5
outcome: done
---
## Context
Testing compaction hook.

## What happened
- Built unified hook.
</journal-entry>
"""
    mod.run_hook(
        cfg,
        {
            "hook_event_name": "PostCompact",
            "session_id": "cc-pc",
            "trigger": "auto",
            "cwd": str(repo),
            "compact_summary": summary,
        },
    )
    created = list((repo / "journal").rglob("claude-code-cross-harness-hook.md"))
    assert len(created) == 1
    assert "Built unified hook." in created[0].read_text(encoding="utf-8")

    # Second PreCompact includes the known journal path; PostCompact appends to it.
    pre_out2, _ = mod.run_hook(
        cfg,
        {
            "hook_event_name": "PreCompact",
            "session_id": "cc-pc",
            "trigger": "manual",
            "cwd": str(repo),
        },
    )
    assert "claude-code-cross-harness-hook.md" in pre_out2

    mod.run_hook(
        cfg,
        {
            "hook_event_name": "PostCompact",
            "session_id": "cc-pc",
            "trigger": "manual",
            "cwd": str(repo),
            "compact_summary": "<journal-entry>\nfile: new\n---\n## What happened\n- Appended part.\n</journal-entry>",
        },
    )
    content = created[0].read_text(encoding="utf-8")
    assert "Before compaction," in content
    assert "Appended part." in content

    # Secret-like tokens are refused.
    mod.run_hook(
        cfg,
        {
            "hook_event_name": "PostCompact",
            "session_id": "cc-sec",
            "trigger": "auto",
            "cwd": str(repo),
            "compact_summary": (
                "<journal-entry>\nfile: new\ntopic: leaked\n---\n"
                "token ghp_1234567890abcdefghij123456\n</journal-entry>"
            ),
        },
    )
    assert not list((repo / "journal").rglob("*leaked*"))

    # Blank / whitespace-only metadata fields (e.g. `outcome:   `) default cleanly.
    mod.run_hook(
        cfg,
        {
            "hook_event_name": "PostCompact",
            "session_id": "cc-blank",
            "trigger": "auto",
            "cwd": str(repo),
            "compact_summary": (
                "<journal-entry>\nfile: new\ntopic: blank-outcome\n"
                "outcome:   \nproject:   \n---\n"
                "## What happened\n- Handled blank outcome.\n</journal-entry>"
            ),
        },
    )
    blank = list((repo / "journal").rglob("claude-code-blank-outcome.md"))
    assert len(blank) == 1
    assert "outcome: partial" in blank[0].read_text(encoding="utf-8")


def test_readonly_journal_commands_do_not_suppress_stop_nudge(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    tr = _write_jsonl(
        tmp_path / "read-journal.jsonl",
        [
            _agy_user(0),
            _agy_cmd(1, "git commit -m 'feat: real change'"),
            _agy_cmd(2, "cat journal/2026-12-09/prev.md"),
            _agy_cmd(3, "ls journal/2026-12-10/"),
            _agy_cmd(4, "grep -r foo journal/2026-12-09/"),
        ],
    )
    out, _ = mod.run_hook(
        cfg,
        {
            "hookEventName": "Stop",
            "conversationId": "a-read-journal",
            "transcriptPath": tr,
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
    )
    parsed = json.loads(out)
    assert parsed["decision"] == "continue"
    assert "git commit" in parsed["reason"]


# --- Shared guards & CLI smoke test ------------------------------------------


def test_skips_subagents_skipped_workspaces_and_disable_env(
    env: tuple[Any, Any, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, cfg, repo = env

    sub_tr = _write_jsonl(
        tmp_path / "sub.jsonl",
        [
            {"step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE"},
            _agy_cmd(1, "git commit -m 'worker'"),
        ],
    )
    assert (
        json.loads(
            mod.run_hook(
                cfg,
                {
                    "hookEventName": "Stop",
                    "conversationId": "sub1",
                    "transcriptPath": sub_tr,
                    "cwd": str(repo),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                },
            )[0]
        )
        == {}
    )

    user_tr = _write_jsonl(
        tmp_path / "user.jsonl",
        [_agy_user(0), _agy_cmd(1, "git commit -m 'fleet'")],
    )
    assert (
        json.loads(
            mod.run_hook(
                cfg,
                {
                    "hookEventName": "Stop",
                    "conversationId": "fleet1",
                    "transcriptPath": user_tr,
                    "cwd": str(tmp_path / "fleet-agent" / "sub"),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                },
            )[0]
        )
        == {}
    )

    monkeypatch.setenv("JOURNAL_HOOK_DISABLE", "1")
    assert (
        json.loads(
            mod.run_hook(
                cfg,
                {
                    "hookEventName": "Stop",
                    "conversationId": "dis1",
                    "transcriptPath": user_tr,
                    "cwd": str(repo),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                },
            )[0]
        )
        == {}
    )


def test_cli_subprocess_smoke(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "journal").mkdir(parents=True)
    tr = _write_jsonl(
        tmp_path / "t.jsonl",
        [
            _agy_user(0),
            _agy_write(1, "/workspace/proj/1.py"),
            _agy_write(2, "/workspace/proj/tmp/2.py"),
            _agy_write(3, "/workspace/proj/3.py"),
        ],
    )
    payload = {
        "hookEventName": "Stop",
        "conversationId": "cli-1",
        "transcriptPath": tr,
        "cwd": str(repo),
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
        "continuationActive": False,
    }
    clean_env = {
        k: v for k, v in os.environ.items() if not k.startswith("JOURNAL_HOOK_")
    }
    proc = subprocess.run(
        [
            sys.executable,
            str(HOOK_PATH),
            "--journal-repo",
            str(repo),
            "--state-dir",
            str(tmp_path / "state"),
        ],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
        env=clean_env,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["decision"] == "continue"
    assert "3 file edits" in parsed["reason"]

    # Invalid JOURNAL_HOOK_FILE_EDIT_THRESHOLD fails open cleanly (falls back to default).
    proc_bad = subprocess.run(
        [
            sys.executable,
            str(HOOK_PATH),
            "--journal-repo",
            str(repo),
            "--state-dir",
            str(tmp_path / "state2"),
        ],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
        env={**clean_env, "JOURNAL_HOOK_FILE_EDIT_THRESHOLD": "not-an-int"},
    )
    assert proc_bad.returncode == 0, proc_bad.stderr
    assert json.loads(proc_bad.stdout)["decision"] == "continue"


def test_conventional_journal_scope_commit_still_triggers_stop(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    tr = _write_jsonl(
        tmp_path / "conv-commit.jsonl",
        [
            _agy_user(0),
            _agy_cmd(
                1,
                'git add skills/journal/scripts/journal-new.sh && git commit -m "fix(journal): handle edge case"',
            ),
        ],
    )
    out, _ = mod.run_hook(
        cfg,
        {
            "hookEventName": "Stop",
            "conversationId": "a-conv",
            "transcriptPath": tr,
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
    )
    parsed = json.loads(out)
    assert parsed["decision"] == "continue"
    assert "git commit" in parsed["reason"]


def test_postcompact_dates_entry_from_transcript_start_timestamp(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    tr = _write_jsonl(
        tmp_path / "old-session.jsonl",
        [
            {
                "type": "user",
                "timestamp": "2026-09-26T12:00:00+00:00",
                "message": {"role": "user", "content": "start"},
            }
        ],
    )
    mod.run_hook(
        cfg,
        {
            "hook_event_name": "PostCompact",
            "session_id": "cc-dated",
            "trigger": "auto",
            "cwd": str(repo),
            "transcript_path": tr,
            "compact_summary": (
                "<journal-entry>\nfile: new\ntopic: dated-session\n"
                "outcome: done\n---\n## What happened\n- Late compaction.\n</journal-entry>"
            ),
        },
    )
    dated = repo / "journal" / "2026-09-26" / "claude-code-dated-session.md"
    assert dated.is_file()
    text = dated.read_text(encoding="utf-8")
    assert "started: 2026-09-26T" in text
    assert "Late compaction." in text


def test_interleaved_sidechain_rows_do_not_suppress_main_session(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    tr = _write_jsonl(
        tmp_path / "interleaved.jsonl",
        [
            _cc_user("implement feature"),
            _cc_bash("git commit -m 'feat: main work'"),
            _cc_user("subagent prompt", sidechain=True),
            _cc_bash("git status", sidechain=True),
        ],
    )
    out, _ = mod.run_hook(
        cfg,
        {
            "hook_event_name": "Stop",
            "session_id": "cc-interleaved",
            "transcript_path": tr,
            "cwd": str(repo),
            "stop_hook_active": False,
        },
    )
    parsed = json.loads(out)
    assert parsed["decision"] == "block"
    assert "git commit" in parsed["reason"]


def test_chained_milestone_after_journal_commit_still_triggers_stop(
    env: tuple[Any, Any, Path], tmp_path: Path
) -> None:
    mod, cfg, repo = env
    tr = _write_jsonl(
        tmp_path / "chained.jsonl",
        [
            _agy_user(0),
            _agy_cmd(
                1,
                "git add journal/2026-12-10/x.md && git commit -m 'journal: x' && gh pr merge 12 --squash",
            ),
        ],
    )
    out, _ = mod.run_hook(
        cfg,
        {
            "hookEventName": "Stop",
            "conversationId": "a-chained",
            "transcriptPath": tr,
            "cwd": str(repo),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        },
    )
    parsed = json.loads(out)
    assert parsed["decision"] == "continue"
    assert "gh pr merge" in parsed["reason"]


def test_postcompact_handles_symlinked_journal_dir(tmp_path: Path) -> None:
    external_journal = tmp_path / "shared-journal"
    external_journal.mkdir()
    repo = tmp_path / "agent-repo"
    repo.mkdir()
    (repo / "journal").symlink_to(external_journal)
    mod = _load_hook()
    cfg = mod.build_config(
        ["--journal-repo", str(repo), "--state-dir", str(tmp_path / "state")]
    )
    mod.run_hook(
        cfg,
        {
            "hook_event_name": "PostCompact",
            "session_id": "cc-symlink",
            "trigger": "auto",
            "cwd": str(repo),
            "compact_summary": (
                "<journal-entry>\nfile: new\ntopic: symlink-test\n"
                "outcome: done\n---\n## What happened\n- Symlink works.\n</journal-entry>"
            ),
        },
    )
    state = mod.load_state(cfg, "claude-code", "cc-symlink")
    assert state["journal_path"].startswith("journal/")
    assert state["journal_path"].endswith("/claude-code-symlink-test.md")
    assert (repo / state["journal_path"]).is_file()
