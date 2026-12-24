"""Regression tests ensuring shell-parsing fast-path prefilters preserve exact behavior."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from gptme_sessions import github_refs, session_index
from gptme_sessions.github_posts import is_single_creating_post
from gptme_sessions.github_refs import extract_refs
from gptme_sessions.shell_parse import (
    _command_substitutions,
    _gh_api_args,
    _mask_substitutions,
    _split_shell_segments,
    _strip_heredoc_bodies,
    _subshell_spans,
    bash_heredoc_write_paths,
    has_git_commit_command,
    has_git_push_command,
    has_pr_create_command,
)
from gptme_sessions.signals import _GH_COMMENT_CMD_RE, _gh_cmd_matches, _github_side_write
from gptme_sessions.transcript import NormalizedMessage


@pytest.mark.parametrize(
    "cmd",
    [
        "",
        "pytest tests/test_foo.py -q",
        "python3 -c 'print(1 + 2)'",
        "git status && git diff --stat",
        "rg 'some pattern' src/ | head -20",
        "echo 'hello world' > out.txt",
        "cat src/main.py",
    ],
)
def test_shell_helpers_fast_path_on_ordinary_commands(cmd: str) -> None:
    assert bash_heredoc_write_paths(cmd) == []
    assert has_git_commit_command(cmd) is False
    assert has_git_push_command(cmd) is False
    assert has_pr_create_command(cmd) is False
    assert _strip_heredoc_bodies(cmd) == cmd
    assert _command_substitutions(cmd) == []
    assert _mask_substitutions(cmd) == cmd
    assert _gh_api_args(cmd) is None
    assert is_single_creating_post(cmd) is False
    assert _gh_cmd_matches(_GH_COMMENT_CMD_RE, cmd) is False
    assert _github_side_write(cmd) is False


def test_shell_prefilters_do_not_skip_edge_cases() -> None:
    # Single-segment commands without separators stay intact
    assert _split_shell_segments("echo hello") == ["echo hello"]
    assert _split_shell_segments("a && b") == ["a ", " b"]
    assert _split_shell_segments("echo hi # comment") == ["echo hi "]

    # Subshell spans only empty when no parens
    assert _subshell_spans("echo hello") == []
    assert _subshell_spans("(cd /tmp && ls)") == [(0, 14)]

    # Command/process substitutions
    assert _command_substitutions("echo $(date)") == ["date"]
    assert _command_substitutions("diff <(ls a) <(ls b)") == ["ls a", "ls b"]
    assert _command_substitutions("echo `pwd`") == ["pwd"]
    assert _mask_substitutions("echo $(date)") == "echo SUBST"

    # Heredoc writes and stripping
    heredoc_cmd = "cat > notes.md <<'EOF'\ngh pr comment 1 -b hi\nEOF\n"
    assert bash_heredoc_write_paths(heredoc_cmd) == ["notes.md"]
    assert "gh pr comment" not in _strip_heredoc_bodies(heredoc_cmd)

    # GitHub side-writes: wrapper scripts without 'gh' or 'push', and force pushes
    assert _github_side_write("scripts/comment-from-stdin.sh 123") is True
    assert _github_side_write("scripts/reply-to-thread.py --id 1") is True
    assert _github_side_write("scripts/greptile-helper.sh trigger") is True
    assert _github_side_write("scripts/greptile-helper.sh status") is False
    assert _github_side_write("git push --force-with-lease origin feat") is True
    assert _github_side_write("git push origin feat") is False
    assert _github_side_write("bash -c 'gh pr comment 42 -b ok'") is True

    # Single creating post
    assert is_single_creating_post("gh pr comment 42 -b 'looks good'") is True
    assert is_single_creating_post("gh api repos/o/r/issues/42/comments -f body=hi") is True

    # PR creation wrapper without 'gh'
    assert has_pr_create_command("safe-pr-create.sh --repo o/r --title x") is True
    assert has_pr_create_command("gh pr create --title x --body y") is True
    assert has_pr_create_command("g\\h pr create --title x --body y") is True
    # Quotes are stripped by the lexer, so they defeat a raw-substring prefilter too
    assert has_pr_create_command("g'h' pr create --title x --body y") is True
    assert has_pr_create_command('safe-pr-"create".sh --title x') is True


def test_extract_refs_prefilter_preserves_all_ref_shapes_and_branch_reset() -> None:
    msgs = [
        # Ordinary shell commands skipped by prefilter
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "pytest tests/ -q && git status"},
            tool_call_id="c0",
        ),
        # Mixed-case GitHub URL (no 'gh' substring, tests case-insensitive github.com)
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "curl -s https://GitHub.com/Org/Repo/pull/77"},
            tool_call_id="c1",
        ),
        # Slug ref with '#' (no 'gh' or 'git')
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "echo org/repo#88"},
            tool_call_id="c2",
        ),
        # git push + git switch + gh pr view
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "git push origin feat-x"},
            tool_call_id="c3",
        ),
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "git switch main"},
            tool_call_id="c4",
        ),
        NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "gh pr view 99 -R org/repo"},
            tool_call_id="c5",
        ),
    ]
    events = extract_refs(msgs)
    summary = [(e.repo, e.number, e.branch, e.action) for e in events]
    assert ("org/repo", 77, None, "referenced") in summary
    assert ("org/repo", 88, None, "referenced") in summary
    assert (None, None, "feat-x", "pushed") in summary
    assert ("org/repo", 99, None, "viewed") in summary


def test_build_index_shares_repo_cache_across_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/gptme/gptme-contrib.git"],
        cwd=repo,
        check=True,
    )

    paths: list[Path] = []
    for i in range(4):
        p = tmp_path / f"sess-{i}.jsonl"
        rows = [
            {
                "type": "assistant",
                "uuid": f"a-{i}",
                "cwd": str(repo),
                "timestamp": f"2026-06-0{i + 1}T10:00:00Z",
                "message": {
                    "role": "assistant",
                    "model": "claude-opus-4-6",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"tu-{i}",
                            "name": "Bash",
                            "input": {"command": f"gh pr view {100 + i}"},
                        }
                    ],
                },
            }
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        paths.append(p)

    idx = tmp_path / "index.db"
    orig_run = github_refs.subprocess.run
    git_config_calls = 0

    def counting_run(*args, **kwargs):
        nonlocal git_config_calls
        if args and args[0][:2] == ["git", "config"]:
            git_config_calls += 1
        return orig_run(*args, **kwargs)

    with patch.object(github_refs.subprocess, "run", side_effect=counting_run):
        stats = session_index.build_index(idx, rebuild=True, paths=paths)

    assert stats.indexed == 4
    # Shared repo_cache across all 4 files means git config runs once, not 4 times.
    assert git_config_calls == 1
    res = session_index.refs_for("gptme/gptme-contrib#102", path=idx)
    assert len(res.sessions) == 1


def test_resolve_repo_from_dir_does_not_cache_a_transient_failure(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/gptme/gptme-contrib.git"],
        cwd=repo,
        check=True,
    )
    orig_run = github_refs.subprocess.run
    calls = 0

    def flaky_run(*args, **kwargs):
        nonlocal calls
        if args and args[0][:2] == ["git", "config"]:
            calls += 1
            if calls == 1:
                raise subprocess.TimeoutExpired(args[0], 5)
        return orig_run(*args, **kwargs)

    cache: dict[str, str | None] = {}
    with patch.object(github_refs.subprocess, "run", side_effect=flaky_run):
        assert github_refs.resolve_repo_from_dir(str(repo), cache) is None
        assert cache == {}
        assert github_refs.resolve_repo_from_dir(str(repo), cache) == "gptme/gptme-contrib"
        assert github_refs.resolve_repo_from_dir(str(repo), cache) == "gptme/gptme-contrib"
    assert calls == 2
