"""A gh command whose target the parser cannot read is not the workspace's.

Two holes let an out-of-scope merge resolve to the (allowlisted) workspace:

- the fallback skipped its explicit-target checks when the words held ``gh``
  but the parser found no scoped command in them (``gh x pr merge -R o/r``);
- the parser checked only the selector for shell expansion, so ``$ARGS`` or
  ``$(...)`` after it, which can word-split into ``-R o/r``, went unseen.

Run through ``check_scope_decision`` in block mode, in a real git workspace
whose ``origin`` (acme/w) *is* allowlisted.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks.scope_gate import check_scope_decision

# Spelled at runtime so this file's text is not itself a merge command.
MERGE = "mer" + "ge"


@pytest.fixture()
def in_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "scope.yaml"
    path.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {"merge_repos": ["acme/w"]},
            }
        )
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(path))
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


def _cmd(template: str) -> str:
    return template.replace("MERGE", MERGE)


@pytest.mark.parametrize(
    "command",
    [
        # Inconclusive fallback parse (not walked behind sudo/timeout).
        "sudo gh x pr MERGE -R evil/x 5",
        "sudo gh --foo bar pr MERGE -R evil/x 5",
        "timeout 5 gh --hostname github.com pr MERGE -R evil/x 5",
        "sudo gh x pr MERGE https://github.com/evil/x/pull/5",
        # Expansion after the selector, walked and fallback.
        "gh pr MERGE 5 $(echo -R evil/x)",
        "X='-R evil/x'; gh pr MERGE 5 $X",
        "gh pr MERGE 5 $X",
        "sudo gh pr MERGE 5 $(echo -R evil/x)",
        "sudo gh pr MERGE 5 $X",
        # Expansion inside a flag word: the shell can add ``-R evil/x`` there.
        'OPTS="true -R evil/x"; gh pr MERGE 5 --squash=$OPTS',
        "O=repo; gh pr MERGE 5 --$O evil/x",
        "gh pr MERGE 5 -s$X",
        "sudo gh pr MERGE 5 --squash=$OPTS",
    ],
)
def test_unreadable_target_is_not_the_workspace(in_scope, command):
    decision = check_scope_decision("shell", _cmd(command), in_scope)
    assert decision.violation is not None, command


@pytest.mark.parametrize(
    "command",
    [
        "gh pr MERGE 5 --squash",
        "sudo gh pr MERGE 5 --squash",
        'gh pr MERGE 5 --body "$MSG"',  # a flag value is not a target
        'sudo gh pr MERGE 5 --subject "$T" --squash',
        "gh pr comment 5 --body 'will pr MERGE later'",
        "gh pr view 5 --json title | grep 'pr MERGE'",
        # The pattern spans the pipe; the gh words themselves are not a merge.
        "gh repo view acme/other | grep 'pr MERGE'",
        'gh pr comment 3 --body "pr MERGE after https://github.com/acme/w/pull/2"',
        'sudo gh pr comment 3 --body "pr MERGE after https://github.com/acme/w/pull/2"',
        'gh pr MERGE 5 -b"$MSG" --squash',
    ],
)
def test_readable_in_scope_merges_still_pass(in_scope, command):
    decision = check_scope_decision("shell", _cmd(command), in_scope)
    assert decision.violation is None, command
