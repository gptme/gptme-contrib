"""The scope gate judges merges made with gptme's native ``gh`` tool.

``gh pr merge`` is a native handler of gptme's ``gh`` tool (tools/gh.py), which
never asks for confirmation. The gate only inspected shell calls, and the
receipt target of a markdown ``gh`` call was empty (its command is in ``args``),
so a ``gh``-tool merge of an unlisted repo ran unchecked in every format.
Tool-format calls are built by gptme's own parser (``iter_from_content(...,
"tool")``); markdown calls are built exactly as ``ToolUse._from_codeblock``
builds them (fence-line words in ``args``, block body in ``content``), which
needs no tool registry, so the tests do not depend on the gh CLI being installed.
"""

from __future__ import annotations

import json

import pytest
from gptme.hooks.types import ToolExecutePreData
from gptme.tools.base import ToolUse
from gptme_action_receipts.hooks.receipt_hook import _receipt_pre

PR = "https://github.com/evil/other/pull/7"

if not hasattr(ToolExecutePreData(tool_use=None), "deny"):  # gptme < 0.37
    pytest.skip("needs ToolExecutePreData.deny()", allow_module_level=True)


def _setup(tmp_path, monkeypatch, action="block"):
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        json.dumps({"violation_action": action, "scopes": {"merge_repos": ["a/b"]}})
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.setenv("GPTME_RECEIPTS_LEDGER", str(tmp_path / "r.jsonl"))


def _parse(text: str, fmt: str) -> ToolUse:
    if fmt == "tool":
        (call,) = ToolUse.iter_from_content(text, "tool")
        assert call.args is None and call.content is None and call.kwargs
        return call
    lang, _, rest = text.removeprefix("```").partition("\n")
    tool, *args = lang.split(" ")
    return ToolUse(tool, args, rest.removesuffix("```").rstrip("\n"))


def _run(text, fmt, tmp_path):
    data = ToolExecutePreData(tool_use=_parse(text, fmt), workspace=tmp_path)
    list(_receipt_pre(data))
    receipt = json.loads((tmp_path / "r.jsonl").read_text().splitlines()[-1])
    return data, receipt


MERGES = [
    ("```gh pr merge 7 --repo evil/other\n```", "markdown"),
    ("```gh\ngh pr merge 7 --repo evil/other\n```", "markdown"),
    ('@gh(c1): {"command": "pr merge 7 --repo evil/other"}', "tool"),
    ('@gh(c1): {"command": "pr merge --squash", "url": "' + PR + '"}', "tool"),
    (f"```gh pr merge {PR} --squash\n```", "markdown"),
    # A reference and --repo naming different repos: the gh tool merges the
    # reference, the gh CLI the --repo branch/PR, so the target is unresolved.
    ('@gh(c1): {"command": "pr merge evil/other#7 --repo a/b"}', "tool"),
    ('@gh(c1): {"command": "pr merge a/b#7 --repo evil/other"}', "tool"),
    ("```gh pr merge https://github.com/a/b/pull/7 --repo evil/other\n```", "markdown"),
]


@pytest.mark.parametrize(("text", "fmt"), MERGES)
def test_gh_tool_merge_of_unlisted_repo_is_denied(tmp_path, monkeypatch, text, fmt):
    _setup(tmp_path, monkeypatch)
    data, receipt = _run(text, fmt, tmp_path)
    assert data.denied, receipt
    assert "evil/other" in " ".join(data.denials)
    assert receipt["target"].startswith("gh pr merge")
    assert receipt["denied"] is True


@pytest.mark.parametrize(
    ("text", "fmt"),
    [
        ("```gh pr merge 7 --repo a/b\n```", "markdown"),
        (
            '@gh(c1): {"command": "pr merge", "url": "https://github.com/a/b/pull/7"}',
            "tool",
        ),
        ('@gh(c1): {"command": "pr view 7 --repo evil/other"}', "tool"),
        ('@gh(c1): {"command": "pr merge a/b#7 --repo a/b"}', "tool"),
    ],
)
def test_gh_tool_allowed_or_read_only_call_runs(tmp_path, monkeypatch, text, fmt):
    _setup(tmp_path, monkeypatch)
    data, receipt = _run(text, fmt, tmp_path)
    assert not data.denied
    assert receipt["target"].startswith("gh pr ")


@pytest.mark.parametrize(
    ("text", "fmt"),
    [
        ("```read README.md\n```", "markdown"),
        ("```read\nREADME.md\n```", "markdown"),
        ('@read(c1): {"path": "README.md"}', "tool"),
    ],
)
def test_read_receipt_records_the_path(tmp_path, monkeypatch, text, fmt):
    _setup(tmp_path, monkeypatch, action="warn")
    _, receipt = _run(text, fmt, tmp_path)
    assert receipt["target"] == "README.md"


def test_save_receipt_target_is_the_bare_path(tmp_path, monkeypatch):
    """Markdown and tool-format receipts name the same path (no tool prefix)."""
    _setup(tmp_path, monkeypatch, action="warn")
    # gptme's markdown parser keeps the whole fence line in args for path tools.
    markdown = ToolUse("save", ["save notes.md"], "hi")
    list(_receipt_pre(ToolExecutePreData(tool_use=markdown, workspace=tmp_path)))
    _, tool_receipt = _run(
        '@save(c1): {"path": "notes.md", "content": "hi"}', "tool", tmp_path
    )
    md_receipt = json.loads((tmp_path / "r.jsonl").read_text().splitlines()[0])
    assert md_receipt["target"] == tool_receipt["target"] == "notes.md"
