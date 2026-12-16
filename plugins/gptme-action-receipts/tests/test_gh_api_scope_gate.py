"""The scope gate judges ``gh api`` spellings of merge / repo delete / release delete.

``gh api -X PUT repos/O/R/pulls/N/merge`` merges like ``gh pr merge``;
``gh api -X DELETE repos/O/R`` deletes like ``gh repo delete``; and
``gh api -X DELETE repos/O/R/releases/ID`` like ``gh release delete``. The gate
matched only the porcelain commands, so an unlisted repo was merged or deleted
by spelling the same call as an API request, from the shell tool or from
gptme's native ``gh`` tool (which passes ``api`` through to the CLI unconfirmed).
"""

from __future__ import annotations

import json
import subprocess

import pytest
from gptme.hooks.types import ToolExecutePreData
from gptme.tools.base import ToolUse
from gptme_action_receipts.hooks.receipt_hook import _receipt_pre

if not hasattr(ToolExecutePreData(tool_use=None), "deny"):  # gptme < 0.37
    pytest.skip("needs ToolExecutePreData.deny()", allow_module_level=True)


@pytest.fixture
def gate(tmp_path, monkeypatch):
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        json.dumps(
            {
                "violation_action": "block",
                "scopes": {
                    "merge_repos": ["a/b"],
                    "repo_delete": ["a/scratch"],
                    "release_delete": ["a/b"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(tmp_path / "r.jsonl"))
    monkeypatch.delenv("GH_REPO", raising=False)
    ws = tmp_path / "ws"
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(ws),
            "remote",
            "add",
            "origin",
            "https://github.com/evil/other.git",
        ],
        check=True,
    )
    monkeypatch.chdir(ws)

    def run(tool_use: ToolUse) -> ToolExecutePreData:
        data = ToolExecutePreData(tool_use=tool_use, workspace=ws)
        list(_receipt_pre(data))
        return data

    return run


def _forms(cmd: str) -> list[ToolUse]:
    """The same ``gh ...`` command as a shell call and as native gh-tool calls."""
    rest = cmd.removeprefix("gh ")
    (tool_fmt,) = ToolUse.iter_from_content(
        "@gh(c1): " + json.dumps({"command": rest}), "tool"
    )
    return [
        ToolUse("shell", [], cmd),
        tool_fmt,
        ToolUse("gh", rest.split(" "), ""),  # markdown fence ```gh api ...```
    ]


DENIED = [
    "gh api -X PUT repos/evil/other/pulls/5/merge",
    "gh api --method=PUT /repos/evil/other/pulls/5/merge -f merge_method=squash",
    "gh api --method PUT https://api.github.com/repos/evil/other/pulls/5/merge",
    "gh api -X POST repos/evil/other/merges -f base=main -f head=x",
    "gh api repos/evil/other/merges -f base=main -f head=x",  # fields imply POST
    "gh api -X DELETE repos/evil/other",
    "gh api -XDELETE /repos/evil/other/",
    "gh api --method DELETE repos/{owner}/{repo}",  # gh fills from the checkout
    "gh api -X DELETE repos/evil/other/releases/1",
    "gh api -X DELETE repos/a/b/releases/1 && gh api -X DELETE repos/evil/other/releases/2",
    'gh api graphql -f query=mutation{mergePullRequest(input:{pullRequestId:"PR_x"}){clientMutationId}}',
]


@pytest.mark.parametrize("cmd", DENIED)
def test_api_spelling_is_denied_in_every_form(gate, cmd):
    for tool_use in _forms(cmd):
        data = gate(tool_use)
        assert data.denied, (tool_use.tool, tool_use.args, tool_use.kwargs)
        assert "[scope-gate]" in data.denials[0]


ALLOWED = [
    "gh api -X PUT repos/a/b/pulls/5/merge",  # allowlisted merge
    "gh api -X DELETE repos/a/scratch",  # allowlisted repo delete
    "gh api -X DELETE repos/a/b/releases/9",  # allowlisted release delete
    "gh api repos/evil/other/pulls/5",  # reads
    "gh api repos/evil/other",
    "gh api repos/evil/other/pulls/5/merge",  # GET: "is it merged?"
    "gh api -X DELETE repos/evil/other/issues/comments/1",  # not a repo delete
    "gh api -X DELETE repos/evil/other/git/refs/heads/x",
    "gh api graphql -f query=query{viewer{login}}",
    "gh api -X POST repos/evil/other/issues -f title=mergePullRequest",
]


@pytest.mark.parametrize("cmd", ALLOWED)
def test_reads_and_allowlisted_calls_pass(gate, cmd):
    for tool_use in _forms(cmd):
        data = gate(tool_use)
        assert not data.denied, (cmd, tool_use.tool, data.denials)
