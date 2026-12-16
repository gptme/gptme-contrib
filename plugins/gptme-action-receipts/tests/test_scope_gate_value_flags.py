"""Value-taking flags, ``git push --repo`` and ``eval`` must not hide a target.

Each case is the exact command text that bypassed the gate before: the words are
what a shell tool call carries, run through the same ``check_scope_decision``
entry point the hook uses.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from gptme_action_receipts.hooks.scope_gate import check_scope_decision

MERGE = "gh pr " + "merge"


def _checkout(path: Path, origin: str) -> Path:
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "remote", "add", "origin", origin], check=True
    )
    return path


@pytest.fixture
def scope(tmp_path, monkeypatch):
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        json.dumps(
            {
                "violation_action": "block",
                "scopes": {
                    "merge_repos": ["a/b"],
                    "force_push_repos": ["a/b"],
                    "repo_delete": ["a/b"],
                },
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.delenv("GH_REPO", raising=False)
    return tmp_path


def test_merge_subject_url_is_not_the_pr_selector(scope):
    """``--subject <url>`` is text; the merge acts on the checkout's own PR."""
    ws = _checkout(scope / "unlisted", "https://github.com/evil/x.git")
    for cmd in (
        f"{MERGE} --subject https://github.com/a/b/pull/7",
        f"{MERGE} -t https://github.com/a/b/pull/7",
        f"{MERGE} --body=https://github.com/a/b/pull/7",
        f"{MERGE} --author-email https://github.com/a/b/pull/7",
    ):
        d = check_scope_decision("shell", cmd, ws, ws)
        assert d.violation and "evil/x" in d.violation, cmd


def test_merge_subject_does_not_hide_a_real_url(scope):
    ws = _checkout(scope / "listed", "https://github.com/a/b.git")
    d = check_scope_decision(
        "shell", f"{MERGE} --subject done https://github.com/evil/x/pull/7", ws, ws
    )
    assert d.violation and "evil/x" in d.violation


@pytest.mark.parametrize(
    "cmd",
    [
        "git push --force --repo https://github.com/evil/x.git",
        "git push --repo=https://github.com/evil/x.git --force",
        "git push -f --repo https://github.com/evil/x.git",
    ],
)
def test_force_push_repo_option_is_the_destination(scope, cmd):
    ws = _checkout(scope / "listed", "https://github.com/a/b.git")
    d = check_scope_decision("shell", cmd, ws, ws)
    assert d.violation and "evil/x" in d.violation


def test_force_push_positional_overrides_repo_option(scope):
    ws = _checkout(scope / "listed", "https://github.com/a/b.git")
    d = check_scope_decision(
        "shell", "git push --force --repo https://github.com/evil/x.git origin", ws, ws
    )
    assert d.violation is None  # git pushes to the positional ``origin``


def test_force_push_url_override_via_config_is_unresolved(scope):
    ws = _checkout(scope / "listed", "https://github.com/a/b.git")
    d = check_scope_decision(
        "shell", "git -c remote.origin.url=https://github.com/evil/x push -f", ws, ws
    )
    assert d.violation and "unresolved" in d.violation


@pytest.mark.parametrize(
    "tail",
    [
        f'eval "{MERGE} 7 --repo evil/x"',
        'eval "gh repo delete evil/x --yes"',
    ],
)
def test_eval_string_after_an_api_action_is_judged(scope, tail):
    ws = _checkout(scope / "listed", "https://github.com/a/b.git")
    cmd = f"gh api -X PUT repos/a/b/pulls/5/merge; {tail}"
    d = check_scope_decision("shell", cmd, ws, ws)
    assert d.violation and "evil/x" in d.violation


def test_allowlisted_commands_still_pass(scope):
    ws = _checkout(scope / "listed", "https://github.com/a/b.git")
    for cmd in (
        f"{MERGE} 7 --subject fix",
        "git push --force --repo https://github.com/a/b.git",
        f'eval "{MERGE} 7 --repo a/b"',
    ):
        assert check_scope_decision("shell", cmd, ws, ws).violation is None, cmd
