"""Repo-resolution gaps in the scope gate (gptme/gptme-contrib#3305).

Each deny case runs from a checkout whose ``origin`` *is* allowlisted
(``merge_repos: [acme/w]``), so the gate allows it only if it misreads the
target as the checkout:

1. a PR URL read by the pattern fallback (``awk``/``script`` text the walk does
   not attribute);
2. a combined short flag (``-sR evil/x``) in the walk and in the fallback;
3. an inherited ``GH_REPO`` in the fallback, which gh prefers over the checkout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks.scope_gate import check_scope_decision

URL = "https://github.com/evil/x/pull/5"


@pytest.fixture()
def in_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        yaml.dump({"violation_action": "block", "scopes": {"merge_repos": ["acme/w"]}})
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.delenv("GIT_DIR", raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    subprocess.run(
        ["git", "-C", str(ws), "remote", "add", "origin", "git@github.com:acme/w.git"],
        check=True,
    )
    return ws


@pytest.mark.parametrize(
    "command",
    [
        f"awk 'BEGIN{{system(\"gh pr merge {URL}\")}}'",
        f"script -qc 'gh pr merge {URL}' /dev/null",
    ],
)
def test_fallback_reads_the_repo_from_a_pr_url(in_scope, command):
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "'evil/x'" in violation


def test_fallback_pr_url_and_repo_flag_disagree_is_unresolved(in_scope):
    command = f"script -qc 'gh pr merge -R acme/w {URL}' /dev/null"
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "unresolved" in violation


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge -sR evil/x 5",
        "gh pr merge 5 -sRevil/x",
        "gh pr merge 5 -sR=evil/x",
        "timeout 60 gh pr merge -sR evil/x 5",
        "echo 5 | xargs gh pr merge -sR evil/x",
        "script -qc 'gh pr merge -sR evil/x 5' /dev/null",
    ],
)
def test_combined_short_repo_flag_is_read(in_scope, command):
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "evil/x" in violation


@pytest.mark.parametrize(
    "command",
    [
        "awk 'BEGIN{system(\"gh pr merge 5\")}'",
        "script -qc 'gh pr merge 5' /dev/null",
    ],
)
def test_fallback_honours_inherited_gh_repo(in_scope, monkeypatch, command):
    monkeypatch.setenv("GH_REPO", "evil/x")
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "'evil/x'" in violation


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 5 --squash",
        "gh pr merge -sR acme/w 5",
        "script -qc 'gh pr merge 5' /dev/null",
        "script -qc 'gh pr merge https://github.com/acme/w/pull/5' /dev/null",
    ],
)
def test_in_scope_merges_still_allowed(in_scope, command):
    assert check_scope_decision("shell", command, in_scope).violation is None
