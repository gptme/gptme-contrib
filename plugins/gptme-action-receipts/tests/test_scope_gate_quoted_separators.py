"""Round-3 follow-up from erbot's review of #3262: a merge the walk read must be
consumed by the per-occurrence fallback even when its text holds a shell
separator inside quotes, and a push is judged against every pushurl.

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


@pytest.mark.parametrize(
    "cmd",
    [
        # The four commands from erbot's review.
        f'cd ~/bob && {_M} 5 --squash --body "line1\nline2"',
        f'cd ~/bob && {_M} 5 --squash --subject "R&D fix"',
        f'GH_REPO=ErikBjare/bob {_M} 5 --body "a; b"',
        f"cd ~/bob && bash -c '{_M} 5 --subject \"x y\"'",
        # Same class: other separators and single quotes inside the text.
        f"cd ~/bob && {_M} 5 --body 'a | b'",
        f"cd ~/bob && {_M} 5 --body 'a && b'",
        f"cd ~/bob && bash -c \"{_M} 5 --body 'a; b'\"",
    ],
)
def test_quoted_separator_does_not_deny_an_in_scope_merge(cmd, ws):
    assert _violation(cmd, ws) is None


@pytest.mark.parametrize(
    "cmd",
    [
        f'cd ~/bob && {_M} 5 --repo evil/x --body "a; b"',
        f'GH_REPO=evil/x {_M} 5 --body "a; b"',
        f"cd ~/bob && bash -c '{_M} 5 --repo evil/x --subject \"x y\"'",
    ],
)
def test_quoted_separator_still_denies_an_out_of_scope_merge(cmd, ws):
    assert _violation(cmd, ws)


def test_a_command_after_a_real_separator_is_still_judged_separately(ws):
    cmd = f'cd ~/bob && {_M} 5 --body "a; b" ; {_M} 6 --repo evil/x'
    d = _violation(cmd, ws)
    assert d and "evil/x" in d


def test_push_fallback_reads_every_pushurl(ws):
    # A remote with two push URLs: the second names another repo.
    for url in ("git@github.com:ErikBjare/bob.git", "git@github.com:evil/x.git"):
        subprocess.run(
            [
                "git",
                "-C",
                str(ws),
                "remote",
                "set-url",
                "--add",
                "--push",
                "origin",
                url,
            ],
            check=True,
        )
    d = _violation("git push --force origin main", ws)
    assert d and "evil/x" in d
