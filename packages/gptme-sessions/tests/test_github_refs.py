"""Tests for github_refs: normalized-turn GitHub PR/issue reference extractor."""

from __future__ import annotations

import json
import shlex
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from gptme_sessions.github_refs import (
    ParsedRef,
    extract_refs,
    extract_transcript_refs,
    parse_ref,
    resolve_repo_from_dir,
)
from gptme_sessions.transcript import NormalizedMessage, _normalize_codex, read_transcript


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gptme/gptme#123", ParsedRef("gptme/gptme", 123, "unknown")),
        ("GPTME/GPTME-CONTRIB#3045", ParsedRef("gptme/gptme-contrib", 3045, "unknown")),
        ("https://github.com/gptme/gptme/pull/123", ParsedRef("gptme/gptme", 123, "pr")),
        ("https://github.com/gptme/gptme/pull/123/", ParsedRef("gptme/gptme", 123, "pr")),
        (
            "https://github.com/gptme/gptme/pull/123/files",
            ParsedRef("gptme/gptme", 123, "pr"),
        ),
        (
            "https://github.com/ErikBjare/bob/issues/1971#issuecomment-7516920684",
            ParsedRef("erikbjare/bob", 1971, "issue"),
        ),
        (
            "HTTPS://GITHUB.COM/ActivityWatch/aw-webui/PULL/42/commits?w=1",
            ParsedRef("activitywatch/aw-webui", 42, "pr"),
        ),
        ("not-a-ref", None),
        ("#123", None),
        ("https://github.com/gptme/gptme/commits/master", None),
        ("", None),
    ],
)
def test_parse_ref(raw: str, expected: ParsedRef | None) -> None:
    assert parse_ref(raw) == expected


@pytest.mark.parametrize(
    ("harness", "session_name", "expected_command"),
    [
        ("claude-code", None, ["claude", "--resume"]),
        ("codex", None, ["codex", "resume"]),
        ("gptme", None, ["gptme", "--name"]),
        ("gptme", "session name's punctuation", ["gptme", "--name"]),
    ],
)
@pytest.mark.parametrize("project", [None, "/home/u/My Project's workspace"])
def test_resume_hint_quotes_arguments(
    harness: str, session_name: str | None, expected_command: list[str], project: str | None
) -> None:
    from gptme_sessions.session_index import resume_hint

    session_id = "session id's punctuation"
    hint = resume_hint(harness, session_id, project, session_name)
    assert hint is not None
    expected = expected_command + [session_name or session_id]
    if harness == "claude-code" and project:
        expected = ["cd", project, "&&"] + expected
    assert shlex.split(hint) == expected


def _init_git_repo(path: Path, remotes: dict[str, tuple[str, str | None]]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    for name, (url, gh_resolved) in remotes.items():
        subprocess.run(["git", "remote", "add", name, url], cwd=path, check=True)
        if gh_resolved is not None:
            subprocess.run(
                ["git", "config", f"remote.{name}.gh-resolved", gh_resolved],
                cwd=path,
                check=True,
            )


def test_resolve_repo_prefers_gh_resolved_base(tmp_path: Path) -> None:
    repo_dir = tmp_path / "fork-repo"
    _init_git_repo(
        repo_dir,
        {
            "origin": ("git@github.com:TimeToBuildBob/gptme.git", None),
            "upstream": ("https://github.com/gptme/gptme.git", "base"),
        },
    )
    assert resolve_repo_from_dir(str(repo_dir)) == "gptme/gptme"
    # Explicit preferred_remote (e.g. git push origin) resolves that remote
    assert resolve_repo_from_dir(str(repo_dir), preferred_remote="origin") == "timetobuildbob/gptme"
    # Missing directory -> None (never guess)
    assert resolve_repo_from_dir(str(tmp_path / "does-not-exist")) is None


def test_extract_refs_shell_actions_and_negatives(tmp_path: Path) -> None:
    repo_dir = tmp_path / "bob"
    _init_git_repo(repo_dir, {"origin": ("https://github.com/ErikBjare/bob.git", None)})

    msgs = [
        # User/system turns with refs must be ignored
        NormalizedMessage(role="user", content="Please check gptme/gptme#999"),
        NormalizedMessage(
            role="system", content="Context: https://github.com/gptme/gptme/pull/888"
        ),
        # 2: gh pr view with -R
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "gh pr view 12 -R gptme/gptme"},
            tool_call_id="c1",
            timestamp="2026-12-10T10:00:00Z",
        ),
        NormalizedMessage(
            role="tool_result",
            content="title: fix",
            tool_result="title: fix",
            tool_call_id="c1",
        ),
        # 4: gh pr merge failed -> ok=0
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "gh pr merge 55 --squash"},
            tool_call_id="c2",
            cwd=str(repo_dir),
            timestamp="2026-12-10T10:01:00Z",
        ),
        NormalizedMessage(
            role="tool_result",
            content="merge failed",
            tool_result="merge failed",
            tool_call_id="c2",
            is_error=True,
        ),
        # 6: Output-only negative: gh pr list output mentions #9 and Merged pull request #9
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "gh pr list -R gptme/gptme"},
            tool_call_id="c3",
        ),
        NormalizedMessage(
            role="tool_result",
            content="Merged pull request #9 https://github.com/gptme/gptme/pull/9",
            tool_result="Merged pull request #9 https://github.com/gptme/gptme/pull/9",
            tool_call_id="c3",
        ),
        # 8: Heredoc body negative: refs inside cat <<'EOF' must not count
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={
                "command": "cat <<'EOF' > /tmp/note.md\nSee gptme/gptme#777\ngh pr merge 777\nEOF"
            },
            tool_call_id="c4",
        ),
        NormalizedMessage(role="tool_result", content="", tool_result="", tool_call_id="c4"),
        # 10: gh pr create with --body "Closes #42" -> created from result URL + linked #42
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={
                "command": 'gh pr create -R gptme/gptme --head feat/x --title "t" --body "Closes #42 and mentions gptme/gptme#999"'
            },
            tool_call_id="c5",
        ),
        NormalizedMessage(
            role="tool_result",
            content="https://github.com/gptme/gptme/pull/101\n",
            tool_result="https://github.com/gptme/gptme/pull/101\n",
            tool_call_id="c5",
        ),
        # 12: Multi-command shell call -> ok=None (uncertainty preserved)
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": f"cd {repo_dir} && gh pr checks 77"},
            tool_call_id="c6",
        ),
        NormalizedMessage(role="tool_result", content="ok", tool_result="ok", tool_call_id="c6"),
        # 14: Unresolved repo (missing dir) -> repo=None
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "gh issue view 33"},
            tool_call_id="c7",
            cwd=str(tmp_path / "gone"),
        ),
        NormalizedMessage(role="tool_result", content="ok", tool_result="ok", tool_call_id="c7"),
    ]

    events = extract_refs(msgs)
    by_action = {(e.repo, e.number, e.action): e for e in events}

    assert ("gptme/gptme", 12, "viewed") in by_action
    assert by_action[("gptme/gptme", 12, "viewed")].ok == 1

    assert ("erikbjare/bob", 55, "merged") in by_action
    assert by_action[("erikbjare/bob", 55, "merged")].ok == 0

    assert ("gptme/gptme", 101, "created") in by_action
    assert by_action[("gptme/gptme", 101, "created")].branch == "feat/x"
    assert ("gptme/gptme", 42, "linked") in by_action

    # Multi-command call retains ok=None
    assert ("erikbjare/bob", 77, "ci") in by_action
    assert by_action[("erikbjare/bob", 77, "ci")].ok is None

    # Unresolved repo preserved as None
    assert (None, 33, "viewed") in by_action

    # Negatives must not appear
    numbers = {e.number for e in events}
    assert 999 not in numbers
    assert 888 not in numbers
    assert 9 not in numbers
    assert 777 not in numbers


def test_harness_fixtures_cc_codex_gptme_agy(tmp_path: Path) -> None:
    # 1. Claude Code JSONL
    cc_path = tmp_path / "cc.jsonl"
    cc_lines = [
        {
            "type": "assistant",
            "timestamp": "2026-12-10T10:00:00Z",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_1",
                        "name": "Bash",
                        "input": {"command": "gh pr review 10 -R gptme/gptme --approve"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "timestamp": "2026-12-10T10:00:01Z",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "Approved"}]
            },
        },
    ]
    cc_path.write_text("\n".join(json.dumps(x) for x in cc_lines) + "\n")
    cc_events = extract_transcript_refs(read_transcript(cc_path))
    assert len(cc_events) == 1
    assert (cc_events[0].repo, cc_events[0].number, cc_events[0].action, cc_events[0].ok) == (
        "gptme/gptme",
        10,
        "reviewed",
        1,
    )

    # 2. Codex JSONL
    codex_path = tmp_path / "codex.jsonl"
    codex_lines = [
        {"type": "session_meta", "payload": {"id": "cx1", "cwd": str(tmp_path)}},
        {
            "type": "response_item",
            "timestamp": "2026-12-10T10:00:00Z",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "call_1",
                "arguments": json.dumps({"cmd": "gh issue comment 20 -R gptme/gptme -b 'done'"}),
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-10T10:00:01Z",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "Exit code: 0\nhttps://github.com/gptme/gptme/issues/20#issuecomment-1",
            },
        },
    ]
    codex_path.write_text("\n".join(json.dumps(x) for x in codex_lines) + "\n")
    codex_events = extract_refs(_normalize_codex(codex_lines))
    assert len(codex_events) == 1
    assert (
        codex_events[0].repo,
        codex_events[0].number,
        codex_events[0].action,
        codex_events[0].ok,
    ) == ("gptme/gptme", 20, "commented", 1)

    # 3. gptme JSONL
    gptme_dir = tmp_path / "2026-12-10-gptme-test"
    gptme_dir.mkdir()
    gptme_path = gptme_dir / "conversation.jsonl"
    gptme_lines = [
        {
            "role": "assistant",
            "content": "```shell\ngh pr diff 30 -R gptme/gptme\n```",
            "timestamp": "2026-12-10T10:00:00Z",
        },
        {
            "role": "system",
            "content": "Ran command: `gh pr diff 30 -R gptme/gptme`\n\ndiff --git a/x b/x",
            "timestamp": "2026-12-10T10:00:01Z",
        },
    ]
    gptme_path.write_text("\n".join(json.dumps(x) for x in gptme_lines) + "\n")
    gptme_events = extract_transcript_refs(read_transcript(gptme_path))
    assert any((e.repo, e.number, e.action) == ("gptme/gptme", 30, "viewed") for e in gptme_events)

    # 4. agy (no tool_call_id): created without URL is dropped, other rows get ok=None
    agy_msgs = [
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="run_command",
            tool_input={"CommandLine": "gh pr create -R gptme/gptme --title x --body y"},
            tool_call_id=None,
        ),
        NormalizedMessage(
            role="tool_result",
            content="https://github.com/gptme/gptme/pull/999",
            tool_result="https://github.com/gptme/gptme/pull/999",
            tool_call_id=None,
        ),
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="run_command",
            tool_input={"CommandLine": "gh pr view 40 -R gptme/gptme"},
            tool_call_id=None,
        ),
    ]
    agy_events = extract_refs(agy_msgs)
    assert len(agy_events) == 1
    assert (agy_events[0].repo, agy_events[0].number, agy_events[0].action, agy_events[0].ok) == (
        "gptme/gptme",
        40,
        "viewed",
        None,
    )


@pytest.mark.parametrize("old_version", [3, 4, 5])
def test_session_index_refs_v6_rebuild_incremental_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_version: int
) -> None:
    import sqlite3
    from click.testing import CliRunner

    from gptme_sessions import session_index
    from gptme_sessions.cli import cli

    assert session_index.INDEX_VERSION > old_version
    assert "session_refs" in session_index.PUBLIC_TABLES

    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir, {"origin": ("https://github.com/gptme/gptme.git", None)})

    # Build two CC trajectories: one creates PR #50 on branch feat/demo, another pushes to feat/demo
    s1 = tmp_path / "s1.jsonl"
    s1.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-10T10:00:00Z",
                    "cwd": str(repo_dir),
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t1",
                                "name": "Bash",
                                "input": {
                                    "command": "gh pr create --head feat/demo --title t --body 'Closes #12'"
                                },
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "timestamp": "2026-12-10T10:00:01Z",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "t1",
                                "content": "https://github.com/gptme/gptme/pull/50",
                            }
                        ]
                    },
                },
            ]
        )
        + "\n"
    )
    s2 = tmp_path / "s2.jsonl"
    s2.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {
                    "type": "assistant",
                    "timestamp": "2026-12-10T11:00:00Z",
                    "cwd": str(repo_dir),
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t2",
                                "name": "Bash",
                                "input": {"command": "git push origin feat/demo"},
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "timestamp": "2026-12-10T11:00:01Z",
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t2", "content": "pushed"}
                        ]
                    },
                },
            ]
        )
        + "\n"
    )

    idx_path = tmp_path / "index.sqlite"
    # Build once, then simulate an old version-3 index (missing session_refs) to verify auto-rebuild
    session_index.build_index(path=idx_path, paths=[s1])
    with closing(sqlite3.connect(idx_path)) as conn, conn:  # closed, or the rebuild waits for it
        conn.execute("UPDATE meta SET value = ? WHERE key = 'version'", (str(old_version),))
        conn.execute("DROP TABLE session_refs")
        conn.commit()

    # Incremental: rebuilds from v3 on s1, then adds s2 incrementally
    session_index.build_index(path=idx_path, paths=[s1])
    session_index.build_index(path=idx_path, paths=[s1, s2])
    with sqlite3.connect(idx_path) as c_inc:
        inc_digest = session_index.content_digest(c_inc)

    # Full rebuild: s1+s2 from scratch
    idx_full = tmp_path / "index_full.sqlite"
    session_index.build_index(path=idx_full, paths=[s1, s2], rebuild=True)
    with sqlite3.connect(idx_full) as c_full:
        full_digest = session_index.content_digest(c_full)

    assert inc_digest == full_digest

    # refs_for maps both created (s1) and pushed (s2 via feat/demo)
    res = session_index.refs_for("gptme/gptme#50", path=idx_path)
    assert res.ref == "gptme/gptme#50"
    assert res.head_branch == "feat/demo"
    actions = {h.session_id: h.strongest_action for h in res.sessions}
    assert actions == {"s1": "created", "s2": "pushed"}

    # refs_of returns created #50 and linked #12 for s1
    s1_refs = session_index.refs_of("s1", path=idx_path)
    assert {(r.ref, r.strongest_action) for r in s1_refs} == {
        ("gptme/gptme#50", "created"),
        ("gptme/gptme#12", "linked"),
    }

    # CLI tests: refs <ref> --json and refs --session
    monkeypatch.setenv(session_index.INDEX_ENV, str(idx_path))
    runner = CliRunner()
    r_fwd = runner.invoke(cli, ["refs", "https://github.com/gptme/gptme/pull/50/files", "--json"])
    assert r_fwd.exit_code == 0, r_fwd.output
    payload = json.loads(r_fwd.output)
    assert payload["ref"] == "gptme/gptme#50"
    assert len(payload["sessions"]) == 2

    r_rev = runner.invoke(cli, ["refs", "--session", "s1", "--json"])
    assert r_rev.exit_code == 0, r_rev.output
    rev_payload = json.loads(r_rev.output)
    assert len(rev_payload) == 2


@pytest.mark.parametrize(
    "command",
    [
        "echo gh pr merge 55 -R gptme/gptme",
        "printf '%s ' gh issue close 55 -R gptme/gptme",
        "echo git push origin feat/demo",
        "echo gh api repos/gptme/gptme/pulls/55/merge -X PUT",
    ],
)
def test_command_arguments_are_not_mutations(command: str) -> None:
    messages = [
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": command},
            tool_call_id="call",
        ),
        NormalizedMessage(role="tool_result", content="printed", tool_call_id="call"),
    ]
    assert extract_refs(messages) == []


@pytest.mark.parametrize("prefix", ["", "env LANG=C ", "timeout 30 ", "command "])
def test_wrapped_command_is_mutation(prefix: str) -> None:
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                tool_input={"command": prefix + "gh pr merge 55 -R gptme/gptme"},
            )
        ]
    )
    assert [(e.number, e.action) for e in events] == [(55, "merged")]


def test_codex_custom_exec_refs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"origin": ("https://github.com/gptme/gptme.git", None)})
    args = json.dumps({"cmd": "gh pr review 10 --approve", "workdir": str(repo)})
    records = [
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "exec1",
                "input": f"const r = await tools.exec_command({args});",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "exec1",
                "output": "Exit code: 0\nApproved",
            },
        },
    ]
    events = extract_refs(_normalize_codex(records))
    assert [(e.repo, e.number, e.action, e.ok) for e in events] == [
        ("gptme/gptme", 10, "reviewed", 1)
    ]


def test_refs_of_duplicate_session_and_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner
    from gptme_sessions import session_index
    from gptme_sessions.cli import cli

    paths = []
    for subdir in ("a", "b"):
        path = tmp_path / subdir / "same.jsonl"
        path.parent.mkdir()
        records = [
            {
                "type": "assistant",
                "timestamp": ts,
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{number}",
                            "name": "Bash",
                            "input": {"command": f"gh pr view {number} -R gptme/gptme"},
                        }
                    ]
                },
            }
            for number, ts in [(10, "2026-12-09T10:00:00Z"), (20, "2026-12-10T10:00:00Z")]
        ]
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        paths.append(path)
    idx = tmp_path / "index.sqlite"
    session_index.build_index(path=idx, paths=paths)
    with pytest.raises(session_index.SessionIndexError, match="more than one session"):
        session_index.refs_of("same", path=idx)
    hits = session_index.refs_of(str(paths[0]), path=idx, since="2026-12-10T00:00:00Z")
    assert [h.number for h in hits] == [20]
    monkeypatch.setenv(session_index.INDEX_ENV, str(idx))
    result = CliRunner().invoke(
        cli,
        [
            "refs",
            "--session",
            str(paths[0]),
            "--since",
            "2026-12-10T00:00:00Z",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert [h["number"] for h in json.loads(result.output)] == [20]


def test_grok_terminal_refs(tmp_path: Path) -> None:
    from gptme_sessions.transcript import _normalize_grok

    records = [
        {
            "type": "tool_call",
            "toolName": "run_terminal_command",
            "toolCallId": "g1",
            "rawInput": {"command": "gh pr review 10 -R gptme/gptme --approve"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "g1",
            "status": "completed",
            "rawOutput": {"stdout": "Approved", "exit_code": 0},
        },
    ]
    events = extract_refs(_normalize_grok(records))
    assert [(e.repo, e.number, e.action, e.ok) for e in events] == [
        ("gptme/gptme", 10, "reviewed", 1)
    ]


def test_refs_for_since_compares_instants(tmp_path: Path) -> None:
    from gptme_sessions import session_index

    transcript = tmp_path / "offset.jsonl"
    transcript.write_text(
        "\n".join(
            json.dumps(
                {
                    "type": "assistant",
                    "timestamp": ts,
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Bash",
                                "id": str(i),
                                "input": {"command": "gh pr view 50 -R gptme/gptme"},
                            }
                        ]
                    },
                }
            )
            for i, ts in enumerate(
                [
                    "2026-12-10T10:00:00+02:00",
                    "2026-12-10T08:30:00-02:00",
                ]
            )
        )
        + "\n"
    )
    idx = tmp_path / "index.sqlite"
    session_index.build_index(path=idx, paths=[transcript])
    result = session_index.refs_for("gptme/gptme#50", path=idx, since="2026-12-10T09:00:00+00:00")
    assert len(result.sessions) == 1
    assert result.sessions[0].action_counts == {"viewed": 1}
    assert result.sessions[0].first_citation.endswith(":1")


@pytest.mark.parametrize("head", ["feat/fork", "TimeToBuildBob:feat/fork"])
def test_refs_for_fork_pushes(tmp_path: Path, head: str) -> None:
    from gptme_sessions import session_index

    repo = tmp_path / "fork"
    _init_git_repo(
        repo,
        {
            "origin": ("git@github.com:TimeToBuildBob/gptme.git", None),
            "upstream": ("https://github.com/gptme/gptme.git", "base"),
        },
    )
    paths = []
    for name, command, output in [
        (
            "create",
            f"gh pr create -R gptme/gptme --head {head} --title t --body b",
            "https://github.com/gptme/gptme/pull/50",
        ),
        ("push", "git push origin feat/fork", "pushed"),
        ("unrelated", "git push https://github.com/other/gptme.git feat/fork", "pushed"),
    ]:
        path = tmp_path / f"{name}.jsonl"
        path.write_text(
            "\n".join(
                json.dumps(r)
                for r in [
                    {
                        "type": "assistant",
                        "cwd": str(repo),
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "name": "Bash",
                                    "id": name,
                                    "input": {"command": command},
                                }
                            ]
                        },
                    },
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {"type": "tool_result", "tool_use_id": name, "content": output}
                            ]
                        },
                    },
                ]
            )
            + "\n"
        )
        paths.append(path)
    idx = tmp_path / "index.sqlite"
    session_index.build_index(path=idx, paths=paths)
    result = session_index.refs_for("gptme/gptme#50", path=idx)
    assert {h.session_id: h.strongest_action for h in result.sessions} == {
        "create": "created",
        "push": "pushed",
    }


def test_refs_gh_uses_head_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner
    from gptme_sessions import index_cli, session_index
    from gptme_sessions.cli import cli

    transcript = tmp_path / "push.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "id": "p",
                            "input": {
                                "command": "git push https://github.com/TimeToBuildBob/gptme.git feat/fork"
                            },
                        }
                    ]
                },
            }
        )
        + "\n"
    )
    idx = tmp_path / "index.sqlite"
    session_index.build_index(path=idx, paths=[transcript])
    monkeypatch.setenv(session_index.INDEX_ENV, str(idx))
    calls = []

    def gh_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(
            args,
            0,
            json.dumps(
                {
                    "headRefName": "feat/fork",
                    "headRepository": {"name": "gptme"},
                    "headRepositoryOwner": {"login": "TimeToBuildBob"},
                }
            ),
        )

    monkeypatch.setattr(index_cli.subprocess, "run", gh_run)
    result = CliRunner().invoke(cli, ["refs", "gptme/gptme#50", "--gh", "--json"])
    assert result.exit_code == 0, result.output
    assert [s["session_id"] for s in json.loads(result.output)["sessions"]] == ["push"]
    assert len(calls) == 1


@pytest.mark.parametrize(
    "script",
    [
        "gh pr review 10 -R gptme/gptme --approve",
        "echo gh pr merge 55 -R gptme/gptme; gh pr review 10 -R gptme/gptme --approve",
    ],
)
def test_refs_shell_interpreter(script: str) -> None:
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                tool_input={"command": "bash -lc " + shlex.quote(script)},
            )
        ]
    )
    assert [(e.number, e.action) for e in events] == [(10, "reviewed")]


def test_codex_failed_merge_status() -> None:
    records = [
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "c",
                "arguments": json.dumps({"cmd": "gh pr merge 55 -R gptme/gptme"}),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "c",
                "output": "Process exited with code 1\nOutput:\nmerge failed",
            },
        },
    ]
    events = extract_refs(_normalize_codex(records))
    assert [(e.number, e.action, e.ok) for e in events] == [(55, "merged", 0)]


def test_fork_implicit_create_after_push(tmp_path: Path) -> None:
    repo = tmp_path / "fork"
    _init_git_repo(
        repo,
        {
            "origin": ("git@github.com:TimeToBuildBob/gptme.git", None),
            "upstream": ("https://github.com/gptme/gptme.git", "base"),
        },
    )
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                tool_input={"command": "git push origin feat/fork"},
                cwd=str(repo),
            ),
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                tool_call_id="c",
                tool_input={"command": "gh pr create -R gptme/gptme --title t --body b"},
                cwd=str(repo),
            ),
            NormalizedMessage(
                role="tool_result",
                content="https://github.com/gptme/gptme/pull/50",
                tool_call_id="c",
            ),
        ]
    )
    created = next(e for e in events if e.action == "created")
    # The named push does not establish the branch used by implicit creation.
    assert (created.branch, created.head_repo) == (None, "timetobuildbob/gptme")


def test_checkout_does_not_invent_head_repository(tmp_path: Path) -> None:
    import sqlite3
    from gptme_sessions import session_index

    path = tmp_path / "checkout.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "name": "Bash",
                                "id": "c",
                                "input": {"command": "gh pr checkout 50 -R gptme/gptme"},
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "c",
                                "content": "Switched to a new branch 'feat/fork'",
                            }
                        ]
                    },
                },
            ]
        )
        + "\n"
    )
    idx = tmp_path / "index.sqlite"
    session_index.build_index(path=idx, paths=[path])
    with sqlite3.connect(idx) as conn:
        key = conn.execute("SELECT key FROM sessions").fetchone()[0]
        conn.execute(
            "INSERT INTO session_refs(session_key,repo,branch,kind,action,seq)"
            " VALUES (?, 'gptme/gptme','feat/fork','pr','pushed',10)",
            (key,),
        )
    result = session_index.refs_for(
        "gptme/gptme#50", path=idx, head_repo="timetobuildbob/gptme", head_branch="feat/fork"
    )
    assert result.sessions[0].action_counts == {"checked_out": 1}


@pytest.mark.parametrize("group,url_kind", [("pr", "pull"), ("issue", "issues")])
def test_create_does_not_attribute_compound_output(group: str, url_kind: str) -> None:
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                tool_call_id="create",
                tool_input={
                    "command": f"printf 'https://github.com/o/r/{url_kind}/10\\n'; "
                    f"gh {group} create -R o/r --title t --body 'Closes #30'"
                },
            ),
            NormalizedMessage(
                role="tool_result",
                content=f"https://github.com/o/r/{url_kind}/10\n"
                f"https://github.com/o/r/{url_kind}/20\n",
                tool_call_id="create",
            ),
        ]
    )
    # The result has no per-command provenance. Do not invent a creation;
    # explicit input references and body links are still useful.
    assert not any(e.action == "created" for e in events)
    assert any(e.action == "linked" and e.number == 30 for e in events)


def test_git_c_does_not_change_following_gh_cwd(tmp_path: Path) -> None:
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    _init_git_repo(repo_a, {"origin": ("https://github.com/o/a.git", None)})
    _init_git_repo(repo_b, {"origin": ("https://github.com/o/b.git", None)})
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                cwd=str(repo_a),
                tool_input={"command": f"git -C {repo_b} push origin feature && gh pr view 12"},
            )
        ]
    )
    assert [(e.repo, e.action) for e in events] == [("o/b", "pushed"), ("o/a", "viewed")]


@pytest.mark.parametrize(
    "command",
    [
        'result="$(gh pr review 10 -R o/r --approve)"',
        'echo "$(gh pr review 10 -R o/r --approve)"',
        "result=`gh pr review 10 -R o/r --approve`",
        "cat <(gh pr review 10 -R o/r --approve)",
        'echo "$(echo $(gh pr review 10 -R o/r --approve))"',
    ],
)
def test_refs_executable_substitutions(command: str) -> None:
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                tool_input={"command": command},
                tool_call_id="sub",
            ),
            NormalizedMessage(role="tool_result", content="", tool_call_id="sub"),
        ]
    )
    assert [(e.repo, e.number, e.action, e.ok) for e in events] == [("o/r", 10, "reviewed", None)]


@pytest.mark.parametrize(
    "command",
    [
        "echo '$(gh pr review 10 -R o/r --approve)'",
        "echo '`gh pr review 10 -R o/r --approve`'",
        "# $(gh pr review 10 -R o/r --approve)",
    ],
)
def test_refs_literal_substitutions_are_not_actions(command: str) -> None:
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant", content="", tool_name="Bash", tool_input={"command": command}
            )
        ]
    )
    assert events == []


def test_refs_substitution_cwd_is_isolated(tmp_path: Path) -> None:
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    _init_git_repo(repo_a, {"origin": ("https://github.com/o/a.git", None)})
    _init_git_repo(repo_b, {"origin": ("https://github.com/o/b.git", None)})
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                cwd=str(repo_a),
                tool_input={"command": f'echo "$(cd {repo_b}; gh pr view 10)"; gh pr view 12'},
            )
        ]
    )
    assert [(e.repo, e.number, e.action) for e in events] == [
        ("o/b", 10, "viewed"),
        ("o/a", 12, "viewed"),
    ]


def test_refs_cd_still_changes_following_gh_cwd(tmp_path: Path) -> None:
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    _init_git_repo(repo_a, {"origin": ("https://github.com/o/a.git", None)})
    _init_git_repo(repo_b, {"origin": ("https://github.com/o/b.git", None)})
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                cwd=str(repo_a),
                tool_input={"command": f"cd {repo_b} && gh pr view 12"},
            )
        ]
    )
    assert [(e.repo, e.number, e.action) for e in events] == [("o/b", 12, "viewed")]


def test_refs_parenthesized_subshell_cwd_is_isolated(tmp_path: Path) -> None:
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    _init_git_repo(repo_a, {"origin": ("https://github.com/o/a.git", None)})
    _init_git_repo(repo_b, {"origin": ("https://github.com/o/b.git", None)})
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                cwd=str(repo_a),
                tool_input={"command": f"(cd {repo_b}; gh pr view 10); gh pr view 12"},
            )
        ]
    )
    assert [(e.repo, e.number, e.action) for e in events] == [
        ("o/b", 10, "viewed"),
        ("o/a", 12, "viewed"),
    ]


def test_refs_running_codex_merge_is_not_success() -> None:
    records = [
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "c",
                "arguments": json.dumps({"cmd": "gh pr merge 55 -R o/r"}),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "c",
                "output": "Process running with session ID 123\nOutput:\n",
            },
        },
    ]
    events = extract_refs(_normalize_codex(records))
    assert [(e.number, e.action, e.ok) for e in events] == [(55, "merged", None)]


def test_refs_branch_switch_invalidates_push_inference(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"origin": ("https://github.com/o/r.git", None)})
    messages = [
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            cwd=str(repo),
            tool_call_id=str(i),
            tool_input={"command": cmd},
        )
        for i, cmd in enumerate(
            [
                "git push origin feature-a",
                "git switch feature-b",
                "gh pr create --title t --body b",
            ]
        )
    ]
    messages.append(
        NormalizedMessage(
            role="tool_result", content="https://github.com/o/r/pull/20", tool_call_id="2"
        )
    )
    created = next(e for e in extract_refs(messages) if e.action == "created")
    assert created.branch is None


@pytest.mark.parametrize("exit_code,expected_ok", [(None, None), (0, 1), (1, 0)])
def test_refs_structured_codex_completion(exit_code: int | None, expected_ok: int | None) -> None:
    records = [
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "c",
                "input": 'await tools.exec_command({"cmd":"gh pr merge 55 -R o/r"})',
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "c",
                "output": [
                    {"type": "input_text", "text": "Script completed"},
                    {
                        "type": "input_text",
                        "text": json.dumps(
                            {
                                "session_id": 123 if exit_code is None else None,
                                "exit_code": exit_code,
                                "output": "",
                            }
                        ),
                    },
                ],
            },
        },
    ]
    events = extract_refs(_normalize_codex(records))
    assert [(e.number, e.action, e.ok) for e in events] == [(55, "merged", expected_ok)]


@pytest.mark.parametrize(
    "operation,expected",
    [
        ("get_pull_request_reviews", "viewed"),
        ("get_issue_comments", "viewed"),
        ("pull_request_read", "viewed"),
        ("add_issue_comment", "commented"),
        ("create_pull_request_review", "reviewed"),
        ("merge_pull_request", "merged"),
        ("update_pull_request", "edited"),
    ],
)
def test_refs_mcp_read_write_actions(operation: str, expected: str) -> None:
    messages = [
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name=f"github.{operation}",
            tool_input={"owner": "o", "repo": "r", "pull_number": 10},
            tool_call_id="c",
        ),
        NormalizedMessage(role="tool_result", content="done", tool_call_id="c"),
    ]
    assert [(e.action, e.ok) for e in extract_refs(messages)] == [(expected, 1)]


@pytest.mark.parametrize("push", ["git push origin feature-a", "git push origin HEAD:feature-a"])
def test_refs_push_destination_is_not_current_branch(tmp_path: Path, push: str) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"origin": ("https://github.com/o/r.git", None)})
    messages = [
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            cwd=str(repo),
            tool_input={"command": push},
        ),
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            cwd=str(repo),
            tool_call_id="c",
            tool_input={"command": "gh pr create --title t --body b"},
        ),
        NormalizedMessage(
            role="tool_result",
            content="https://github.com/o/r/pull/20",
            tool_call_id="c",
        ),
    ]
    events = extract_refs(messages)
    assert next(e for e in events if e.action == "pushed").branch == "feature-a"
    assert next(e for e in events if e.action == "created").branch is None


@pytest.mark.parametrize("suffix", ["2>&1", ">/tmp/refs-output", "2>/dev/null"])
def test_refs_redirected_subshell(suffix: str) -> None:
    events = extract_refs(
        [
            NormalizedMessage(
                role="assistant",
                content="",
                tool_name="Bash",
                tool_input={"command": f"(gh pr review 10 -R o/r --approve) {suffix}"},
            )
        ]
    )
    assert [(e.repo, e.number, e.action, e.ok) for e in events] == [("o/r", 10, "reviewed", None)]


def _push_messages(command: str, cwd: str, result: str, *, is_error: bool = False) -> list:
    return [
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            cwd=cwd,
            tool_call_id="p",
            tool_input={"command": command},
        ),
        NormalizedMessage(role="tool_result", content=result, tool_call_id="p", is_error=is_error),
    ]


_PUSH_OUTPUT = (
    "remote: \nTo github.com:o/r.git\n * [new branch]      feat/x -> feat/x\n"
    "branch 'feat/x' set up to track 'origin/feat/x'.\n"
)


@pytest.mark.parametrize(
    ("result", "is_error"),
    [
        (_PUSH_OUTPUT, False),
        ("To https://github.com/O/R\n * [new branch]      feat/x -> feat/x\n", False),
        ("To github.com:o/r.git\n ! [rejected]        feat/x -> feat/x (fetch first)\n", True),
    ],
)
def test_refs_push_repo_from_push_output_when_cwd_gone(
    tmp_path: Path, result: str, is_error: bool
) -> None:
    gone = tmp_path / "deleted-worktree"
    events = extract_refs(
        _push_messages("git push -u origin feat/x", str(gone), result, is_error=is_error)
    )
    assert [(e.repo, e.action, e.branch) for e in events] == [("o/r", "pushed", "feat/x")]


@pytest.mark.parametrize(
    ("command", "result"),
    [
        # Compound command: the combined output has no per-command provenance.
        ("git fetch && git push origin feat/x", _PUSH_OUTPUT),
        # Two destinations (e.g. multiple pushurls): ambiguous.
        ("git push origin feat/x", _PUSH_OUTPUT + "To github.com:o/other.git\n"),
        # No destination line at all.
        ("git push origin feat/x", "Everything up-to-date\n"),
        # A hostname suffix or local directory is not GitHub.
        ("git push origin feat/x", "To ssh://git@notgithub.com/o/r.git\n"),
        ("git push origin feat/x", "To /tmp/github.com/o/r.git\n"),
    ],
)
def test_refs_push_repo_from_output_stays_null_without_provenance(
    tmp_path: Path, command: str, result: str
) -> None:
    gone = tmp_path / "deleted-worktree"
    events = [
        e for e in extract_refs(_push_messages(command, str(gone), result)) if e.action == "pushed"
    ]
    assert [e.repo for e in events] == [None]


def test_refs_push_output_does_not_override_resolved_cwd(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"origin": ("https://github.com/o/r.git", None)})
    result = "To github.com:o/other.git\n * [new branch] feat/x -> feat/x\n"
    events = extract_refs(_push_messages("git push origin feat/x", str(repo), result))
    assert [e.repo for e in events] == ["o/r"]


def test_resolve_repo_tolerates_multi_valued_git_config(tmp_path: Path) -> None:
    # Git allows repeated keys (extra fetch refspecs, push protections) and
    # valueless boolean keys; neither may break remote resolution.
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir, {"origin": ("git@github.com:o/r.git", None)})
    for args in (
        ["--add", "remote.origin.fetch", "+refs/pull/*/head:refs/remotes/origin/pr/*"],
        ["--add", "push.extra", "a"],
        ["--add", "push.extra", "b"],
    ):
        subprocess.run(["git", "config", *args], cwd=repo_dir, check=True)
    with (repo_dir / ".git" / "config").open("a") as f:
        f.write("[extra]\n\tflag\n")
    assert resolve_repo_from_dir(str(repo_dir)) == "o/r"
    assert resolve_repo_from_dir(str(repo_dir), preferred_remote="origin") == "o/r"


@pytest.mark.parametrize("preferred_remote", [None, "origin"])
def test_resolve_repo_uses_first_remote_url(tmp_path: Path, preferred_remote: str | None) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"origin": ("git@github.com:o/r.git", None)})
    subprocess.run(
        ["git", "remote", "set-url", "--add", "origin", "git@github.com:o/mirror.git"],
        cwd=repo,
        check=True,
    )
    assert (
        subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=repo, text=True).strip()
        == "git@github.com:o/r.git"
    )
    assert resolve_repo_from_dir(str(repo), preferred_remote=preferred_remote) == "o/r"


@pytest.mark.parametrize(
    "url",
    [
        "https://x-access-token:example@github.com/o/r.git",
        "https://example@github.com/o/r.git",
        "ssh://git@github.com/o/r.git",
        "git+ssh://git@github.com/o/r.git",
        "ssh+git://git@github.com/o/r.git",
        "git@github.com:o/r.git",
    ],
)
def test_resolve_repo_authenticated_remote(tmp_path: Path, url: str) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"origin": (url, None)})
    assert resolve_repo_from_dir(str(repo)) == "o/r"
