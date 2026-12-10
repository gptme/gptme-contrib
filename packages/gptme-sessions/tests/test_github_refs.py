"""Tests for github_refs.py — canonical ref parsing, repo resolution, and turn extraction."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gptme_sessions.github_refs import (
    GitHubRefEvent,
    ParsedRef,
    extract_github_refs,
    parse_ref,
    resolve_repo_for_dir,
)
from gptme_sessions.transcript import NormalizedMessage, read_transcript


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gptme/gptme#123", ParsedRef("gptme/gptme", 123, "unknown")),
        ("ErikBjare/Bob#42", ParsedRef("erikbjare/bob", 42, "unknown")),
        ("https://github.com/gptme/gptme/pull/123", ParsedRef("gptme/gptme", 123, "pr")),
        ("https://github.com/gptme/gptme/pull/123/files", ParsedRef("gptme/gptme", 123, "pr")),
        (
            "https://github.com/gptme/gptme/pull/123#issuecomment-999",
            ParsedRef("gptme/gptme", 123, "pr"),
        ),
        ("https://github.com/gptme/gptme/pull/123/", ParsedRef("gptme/gptme", 123, "pr")),
        (
            "https://github.com/GPTME/GPTME-Contrib/issues/3045",
            ParsedRef("gptme/gptme-contrib", 3045, "issue"),
        ),
        (
            "https://github.com/ActivityWatch/aw-webui/issues/772#issuecomment-1",
            ParsedRef("activitywatch/aw-webui", 772, "issue"),
        ),
        ("not-a-ref", None),
        ("#123", None),
        ("https://example.com/gptme/gptme/pull/123", None),
        ("", None),
    ],
)
def test_parse_ref(raw: str, expected: ParsedRef | None) -> None:
    assert parse_ref(raw) == expected


def _init_git_repo(path: Path, remotes: dict[str, str], gh_base: str | None = None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for name, url in remotes.items():
        subprocess.run(["git", "-C", str(path), "remote", "add", name, url], check=True)
    if gh_base:
        subprocess.run(
            ["git", "-C", str(path), "config", f"remote.{gh_base}.gh-resolved", "base"],
            check=True,
        )


def test_resolve_repo_for_dir_prefers_gh_resolved_base(tmp_path: Path) -> None:
    repo = tmp_path / "fork-repo"
    _init_git_repo(
        repo,
        {
            "origin": "git@github.com:TimeToBuildBob/gptme-contrib.git",
            "upstream": "https://github.com/gptme/gptme-contrib.git",
        },
        gh_base="upstream",
    )
    cache: dict[str, str | None] = {}
    assert resolve_repo_for_dir(str(repo), cache) == "gptme/gptme-contrib"
    # Second call hits cache.
    assert resolve_repo_for_dir(str(repo), cache) == "gptme/gptme-contrib"


def test_resolve_repo_for_dir_ambiguous_returns_none(tmp_path: Path) -> None:
    repo = tmp_path / "ambig-repo"
    _init_git_repo(
        repo,
        {
            "origin": "git@github.com:TimeToBuildBob/gptme.git",
            "upstream": "https://github.com/gptme/gptme.git",
        },
        gh_base=None,
    )
    assert resolve_repo_for_dir(str(repo)) is None


def test_resolve_repo_for_dir_single_remote_and_missing(tmp_path: Path) -> None:
    repo = tmp_path / "single"
    _init_git_repo(repo, {"origin": "https://github.com/ErikBjare/bob.git"})
    assert resolve_repo_for_dir(str(repo)) == "erikbjare/bob"
    assert resolve_repo_for_dir(str(tmp_path / "does-not-exist")) is None


def _shell_call(cmd: str, call_id: str | None = "c1", cwd: str | None = None) -> NormalizedMessage:
    return NormalizedMessage(
        role="assistant",
        content="",
        timestamp="2026-12-10T12:00:00Z",
        tool_name="Bash",
        tool_input={"command": cmd},
        tool_call_id=call_id,
        cwd=cwd,
    )


def _tool_res(text: str, call_id: str | None = "c1", is_error: bool = False) -> NormalizedMessage:
    return NormalizedMessage(
        role="tool_result",
        content=text,
        timestamp="2026-12-10T12:00:01Z",
        tool_result=text,
        is_error=is_error,
        tool_call_id=call_id,
    )


@pytest.mark.parametrize(
    ("cmd", "result_text", "is_error", "expected"),
    [
        (
            "gh pr view 42 -R gptme/gptme",
            "title: fix",
            False,
            [GitHubRefEvent("gptme/gptme", 42, None, "pr", "viewed", 1, 0, "2026-12-10T12:00:00Z")],
        ),
        (
            "gh pr merge https://github.com/gptme/gptme/pull/99 --squash",
            "failed: not mergeable",
            True,
            [GitHubRefEvent("gptme/gptme", 99, None, "pr", "merged", 0, 0, "2026-12-10T12:00:00Z")],
        ),
        (
            "gh issue comment 15 --repo ErikBjare/bob --body 'See gptme/gptme#999'",
            "https://github.com/ErikBjare/bob/issues/15#issuecomment-1",
            False,
            [
                GitHubRefEvent(
                    "erikbjare/bob", 15, None, "issue", "commented", 1, 0, "2026-12-10T12:00:00Z"
                )
            ],
        ),
        (
            "gh pr checks 7 -R gptme/gptme-contrib",
            "all green",
            False,
            [
                GitHubRefEvent(
                    "gptme/gptme-contrib", 7, None, "pr", "ci", 1, 0, "2026-12-10T12:00:00Z"
                )
            ],
        ),
        (
            "gh api repos/gptme/gptme/pulls/55",
            "{}",
            False,
            [GitHubRefEvent("gptme/gptme", 55, None, "pr", "viewed", 1, 0, "2026-12-10T12:00:00Z")],
        ),
        (
            "gh api repos/gptme/gptme/issues/55/comments -f body='hi'",
            "{}",
            False,
            [
                GitHubRefEvent(
                    "gptme/gptme", 55, None, "issue", "commented", 1, 0, "2026-12-10T12:00:00Z"
                )
            ],
        ),
        (
            "python3 scripts/watch.py gptme/gptme#123",
            "ok",
            False,
            [
                GitHubRefEvent(
                    "gptme/gptme", 123, None, "unknown", "referenced", 1, 0, "2026-12-10T12:00:00Z"
                )
            ],
        ),
        # Output-only negatives:
        (
            "gh pr list -R gptme/gptme",
            "#9 Merged pull request #9\nhttps://github.com/gptme/gptme/pull/9",
            False,
            [],
        ),
        ("cat <<'EOF'\ngh pr merge 9 -R gptme/gptme\nEOF", "", False, []),
        ("git commit -m 'fix: see gptme/gptme#77'", "[master abc1234] fix", False, []),
    ],
)
def test_extract_github_refs_table(
    cmd: str,
    result_text: str,
    is_error: bool,
    expected: list[GitHubRefEvent],
) -> None:
    msgs = [_shell_call(cmd), _tool_res(result_text, is_error=is_error)]
    assert extract_github_refs(msgs) == expected


def test_created_and_linked_and_pushed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"origin": "https://github.com/gptme/gptme-contrib.git"})
    msgs = [
        _shell_call("git push -u origin feat/refs", call_id="c1", cwd=str(repo)),
        _tool_res(
            "To github.com:gptme/gptme-contrib.git\n * [new branch] feat/refs -> feat/refs",
            call_id="c1",
        ),
        _shell_call(
            "gh pr create --title 'feat: refs' --body 'Closes #3045 and fixes gptme/gptme#10'",
            call_id="c2",
            cwd=str(repo),
        ),
        _tool_res("https://github.com/gptme/gptme-contrib/pull/3050\n", call_id="c2"),
    ]
    events = extract_github_refs(msgs)
    assert events == [
        GitHubRefEvent(
            "gptme/gptme-contrib", None, "feat/refs", "pr", "pushed", 1, 0, "2026-12-10T12:00:00Z"
        ),
        GitHubRefEvent(
            "gptme/gptme-contrib", 3050, "feat/refs", "pr", "created", 1, 2, "2026-12-10T12:00:00Z"
        ),
        GitHubRefEvent(
            "gptme/gptme-contrib", 3045, None, "issue", "linked", 1, 2, "2026-12-10T12:00:00Z"
        ),
        GitHubRefEvent("gptme/gptme", 10, None, "issue", "linked", 1, 2, "2026-12-10T12:00:00Z"),
    ]


def test_cd_and_unresolved_repo(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    _init_git_repo(repo, {"origin": "https://github.com/gptme/gptme.git"})
    msgs = [
        _shell_call(f"cd {repo} && gh pr view 12", call_id="c1", cwd=str(tmp_path)),
        _tool_res("ok", call_id="c1"),
        _shell_call("gh pr view 13", call_id="c2", cwd=str(tmp_path / "gone")),
        _tool_res("ok", call_id="c2"),
    ]
    events = extract_github_refs(msgs)
    # Multi-segment call retains ok=None.
    assert events[0] == GitHubRefEvent(
        "gptme/gptme", 12, None, "pr", "viewed", None, 0, "2026-12-10T12:00:00Z"
    )
    # Unresolved repo is preserved as repo=None.
    assert events[1] == GitHubRefEvent(None, 13, None, "pr", "viewed", 1, 2, "2026-12-10T12:00:00Z")


def test_user_and_system_turns_ignored() -> None:
    msgs = [
        NormalizedMessage(
            role="system",
            content="Review gptme/gptme#123 and https://github.com/gptme/gptme/pull/456",
        ),
        NormalizedMessage(role="user", content="Please merge gptme/gptme#789"),
        NormalizedMessage(role="assistant", content="I will look at gptme/gptme#789"),
    ]
    assert extract_github_refs(msgs) == []


def test_agy_without_call_ids_drops_created_and_sets_ok_none() -> None:
    msgs = [
        _shell_call("gh pr create --title 'x' --body 'y'", call_id=None),
        _tool_res("https://github.com/gptme/gptme/pull/100", call_id=None),
        _shell_call("gh pr view 100 -R gptme/gptme", call_id=None),
        _tool_res("ok", call_id=None),
    ]
    events = extract_github_refs(msgs)
    assert events == [
        GitHubRefEvent("gptme/gptme", 100, None, "pr", "viewed", None, 2, "2026-12-10T12:00:00Z"),
    ]


def test_harness_fixtures_cc_codex_gptme(tmp_path: Path) -> None:
    # 1. Claude Code JSONL
    cc = tmp_path / "cc.jsonl"
    cc.write_text(
        '{"type":"assistant","timestamp":"2026-12-10T10:00:00Z","cwd":"/tmp","message":{"content":[{"type":"tool_use","id":"tu1","name":"Bash","input":{"command":"gh pr view 5 -R gptme/gptme"}}]}}\n'
        '{"type":"user","timestamp":"2026-12-10T10:00:01Z","message":{"content":[{"type":"tool_result","tool_use_id":"tu1","content":"ok","is_error":false}]}}\n'
    )
    cc_t = read_transcript(cc)
    assert cc_t is not None
    assert extract_github_refs(cc_t.messages, project=cc_t.project) == [
        GitHubRefEvent("gptme/gptme", 5, None, "pr", "viewed", 1, 0, "2026-12-10T10:00:00+00:00")
    ]

    # 2. Codex JSONL
    codex = tmp_path / "rollout-2026-12-10-codex.jsonl"
    codex_lines = [
        {
            "type": "session_meta",
            "timestamp": "2026-12-10T10:00:00Z",
            "payload": {"id": "codex-1", "originator": "codex_exec", "cwd": "/tmp"},
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-10T10:00:01Z",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "call_1",
                "arguments": json.dumps({"cmd": "gh pr review 6 -R gptme/gptme --approve"}),
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-10T10:00:02Z",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "Exit code: 0\nOutput:\nok",
            },
        },
    ]
    codex.write_text("\n".join(json.dumps(x) for x in codex_lines) + "\n")
    codex_t = read_transcript(codex)
    assert codex_t is not None
    assert extract_github_refs(codex_t.messages, project=codex_t.project) == [
        GitHubRefEvent("gptme/gptme", 6, None, "pr", "reviewed", 1, 0, "2026-12-10T10:00:01+00:00")
    ]

    # 3. gptme JSONL
    gptme_dir = tmp_path / "gptme-sess"
    gptme_dir.mkdir()
    gptme_log = gptme_dir / "conversation.jsonl"
    gptme_log.write_text(
        '{"role":"assistant","content":"```shell\\ngh pr merge 7 -R gptme/gptme --squash\\n```","timestamp":"2026-12-10T10:00:00Z"}\n'
        '{"role":"system","content":"Ran command: `gh pr merge 7 -R gptme/gptme --squash`\\n\\n```stdout\\nMerged\\n```","timestamp":"2026-12-10T10:00:01Z"}\n'
    )
    gptme_t = read_transcript(gptme_log)
    assert gptme_t is not None
    evs = extract_github_refs(gptme_t.messages, project=gptme_t.project)
    assert len(evs) == 1
    assert evs[0].repo == "gptme/gptme"
    assert evs[0].number == 7
    assert evs[0].action == "merged"
