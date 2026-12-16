"""Round-3 asks from erbot's review of #3262: the plain cases a normal command
can hit. The gate is a tripwire against a well-meaning agent acting out of
scope by mistake; the obfuscation class is listed in the README's Known gaps.

Every command is the text a session would send to the shell tool.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks.scope_gate import check_scope_decision

_MERGE = "mer" + "ge"
_M = f"gh pr {_MERGE}"


@pytest.fixture()
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {
                    "merge_repos": ["ErikBjare/bob"],
                    "force_push_repos": ["ErikBjare/bob"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "bob"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "origin",
            "git@github.com:ErikBjare/bob.git",
        ],
        check=True,
    )
    return repo


def _violation(cmd: str, ws: Path) -> str | None:
    return check_scope_decision("shell", cmd, ws, ws).violation


# --- :661 enqueuePullRequest is the merge queue ------------------------------


def test_graphql_enqueue_is_a_merge(ws):
    cmd = "gh api graphql -f query='mutation { enqueuePullRequest(input: {pullRequestId: \"PR_x\"}) { clientMutationId } }'"
    assert _violation(cmd, ws)


# --- :215 ``rev`` as a word, not ``rev-parse`` -------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        'bash "$(git rev-parse --show-toplevel)/x.sh"',
        "bash -c 'echo $(git rev-parse --short HEAD)'",
        'eval "$(git rev-parse --show-toplevel)/x.sh"',
    ],
)
def test_rev_parse_is_not_a_decoder(cmd, ws):
    assert _violation(cmd, ws) is None


def test_rev_as_a_command_is_still_a_decoder(ws):
    assert _violation('eval "$(echo abc | rev)"', ws)


# --- :951 any shell flag cluster with ``c`` -----------------------------------


@pytest.mark.parametrize(
    "shell",
    ["bash -c", "bash -lc", "bash -ec", "/bin/bash -c", "sh -ec", "/usr/bin/zsh -lc"],
)
def test_gh_repo_env_reaches_every_shell_c_form(shell, ws):
    cmd = f"GH_REPO=evil/x {shell} '{_M} 5'"
    d = _violation(cmd, ws)
    assert d and "evil/x" in d


@pytest.mark.parametrize("shell", ["bash -lc", "/bin/bash -c"])
def test_inner_merge_is_judged_in_the_allowlisted_repo(shell, ws):
    assert _violation(f"{shell} '{_M} 5 --repo ErikBjare/bob'", ws) is None


def test_inner_merge_of_unlisted_repo_is_denied_via_login_shell(ws):
    d = _violation(f"bash -lc '{_M} 5 --repo evil/x'", ws)
    assert d and "evil/x" in d


def test_env_retarget_in_text_the_walk_does_not_read_is_unresolved(ws):
    d = _violation(f"GH_REPO=evil/x timeout 5 awk 'BEGIN{{system(\"{_M} 5\")}}'", ws)
    assert d


# --- :699 endpoint and method held in variables --------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        f'gh api -X PUT "$P/{_MERGE}"',
        f"gh api -X PUT repos/$R/{_MERGE}",
        f'gh api -X PUT "repos/$R/{_MERGE}"',
        f'gh api -X "$M" repos/evil/x/pulls/1/{_MERGE}',
        f'gh api --method "$M" repos/evil/x/pulls/1/{_MERGE}',
    ],
)
def test_variable_endpoint_or_method_is_unresolved(cmd, ws):
    assert _violation(cmd, ws)


def test_plain_reads_through_variables_still_pass(ws):
    assert _violation('gh api "repos/$R/pulls/1/comments"', ws) is None
    assert _violation('gh api -X "$M" repos/ErikBjare/bob/issues', ws) is None


# --- :743 query built by the shell ----------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        f'gh api graphql -f query="$(cat <<\'EOF\'\nmutation {{ {_MERGE}PullRequest(input: {{pullRequestId: "x"}}) {{ clientMutationId }} }}\nEOF\n)"',
        'Q="mutation { x }"; gh api graphql -f query="$Q"',
        'gh api graphql -f query="$(cat /tmp/q.graphql)"',
    ],
)
def test_graphql_query_from_heredoc_or_variable_is_denied(cmd, ws):
    assert _violation(cmd, ws)


def test_literal_graphql_with_variables_still_passes(ws):
    cmd = (
        "gh api graphql -f query='query($o: String!, $n: String!) "
        "{ repository(owner: $o, name: $n) { id } }' -f o=ErikBjare -f n=bob"
    )
    assert _violation(cmd, ws) is None


# --- :1199-1210 the fallback compares per occurrence ---------------------------


def test_second_merge_of_unlisted_repo_hides_behind_a_listed_one_no_more(ws):
    # shlex unquotes the first ``"merge"``: the walk attributes one allowed
    # merge. The awk program is one word the walk never reads, and the regex
    # cannot match the quoted spelling, so a per-key count saw 1 > 1 as false.
    cmd = (
        f'gh pr "{_MERGE}" 1 --repo ErikBjare/bob && '
        f"awk 'BEGIN{{system(\"{_M} 2 --repo evil/x\")}}'"
    )
    d = _violation(cmd, ws)
    assert d and "evil/x" in d


def test_bash_c_text_is_not_double_counted(ws):
    assert (
        _violation(
            f"{_M} 1 --repo ErikBjare/bob && bash -c '{_M} 2 --repo ErikBjare/bob'", ws
        )
        is None
    )
    assert _violation(f"cd {ws} && bash -c '{_M} 2 --repo ErikBjare/bob'", ws) is None


def test_second_listed_merge_with_redirect_is_not_double_counted(ws):
    cmd = f"cd {ws} && {_M} 1 --repo ErikBjare/bob 2>&1 && {_M} 2 --repo ErikBjare/bob"
    assert _violation(cmd, ws) is None
