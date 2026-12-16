"""Block mode must not deny the review workflow (erbot's review of #3262).

Each case is a command Bob runs routinely. ``violation_action: block`` with an
allowlist of Bob's own repos must let these through, while the matching
unsafe variants stay denied.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks.scope_gate import check_scope_decision

_M = "gh pr " + "merge"  # keep the literal out of one token for readability


@pytest.fixture()
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        yaml.dump(
            {
                "violation_action": "block",
                "scopes": {"merge_repos": ["ErikBjare/bob"], "force_push_repos": ["*"]},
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
    return check_scope_decision("shell", cmd, ws).violation


@pytest.mark.parametrize(
    "cmd",
    [
        # P1: substitutions in a call that also has a writing gh api call
        'gh api repos/o/r/pulls/1/comments/2/replies -f body="Fixed in $(git rev-parse --short HEAD)"',
        "T=$(gh api graphql -f query='{ viewer { login } }')",
        "for t in a b; do gh api graphql -f query='mutation { resolveReviewThread(input:{threadId:\"X\"}) { thread { id } } }'; done",
        # P2: the command name as search text
        'rg "' + _M + '" plugins/',
        "cd /tmp && grep -rn '" + _M + "' .",
        'echo "' + _M + ' 5"',
        "git log --grep='" + _M + "'",
    ],
)
def test_routine_review_workflow_is_allowed(ws: Path, cmd: str) -> None:
    assert _violation(cmd, ws) is None


@pytest.mark.parametrize(
    "cmd",
    [
        f"timeout 60 {_M} 5 --squash",
        f"nice -n 10 {_M} 5 --squash",
        f"sudo {_M} 5 --squash",
        f'cd "$HOME/bob" && {_M} 5 --squash',
        f'{_M} 5 --squash --body "$(cat <<EOF\nnotes\nEOF\n)"',
    ],
)
def test_prefix_and_expansion_forms_are_judged_in_the_directory(
    ws: Path, cmd: str
) -> None:
    assert _violation(cmd, ws) is None


@pytest.mark.parametrize(
    "cmd",
    [
        # still denied: the unsafe variants of the cases above
        'echo "' + _M + ' 5 --repo evil/x" | bash',
        'rg --pre "' + _M + ' 5 --repo evil/x" x .',
        f"timeout 60 ssh host {_M} 5 --repo evil/x".replace("--repo evil/x", ""),
        f'{_M} 5 --repo evil/x --body "$({_M} 6 --repo evil/y)"',
        f'U=https://github.com/evil/x/pull/1; {_M} "$U"',
        "gh api graphql --input q.json",
        'bash -c "$(gh api graphql -F query=@m.graphql)"',
        "cat <<EOF | bash\n" + _M + " 5 --repo evil/x\nEOF",
    ],
)
def test_unsafe_variants_stay_denied(ws: Path, cmd: str) -> None:
    assert _violation(cmd, ws) is not None


def test_unresolvable_repo_is_denied_in_block_mode(tmp_path: Path, ws: Path) -> None:
    bare = tmp_path / "norepo"
    bare.mkdir()
    assert _violation(f"{_M} 5 --squash", bare) is not None


def test_graphql_input_from_a_fifo_does_not_hang(tmp_path: Path, ws: Path) -> None:
    import os

    fifo = tmp_path / "q.fifo"
    os.mkfifo(fifo)
    # Must return (not block reading the pipe) and treat the unread body as unknown.
    assert _violation(f"gh api graphql --input {fifo}", ws) is not None
