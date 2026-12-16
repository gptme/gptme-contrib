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
    # Through a program string the walk does not attribute, so the per-occurrence
    # fallback (``_extract_git_push_repo``) is what judges the push. A plain
    # ``git push`` is read by the walk, which already iterates every pushurl, so
    # it would not exercise the fallback.
    cmd = "python3 -c 'import os; os.system(\"git push --force origin main\")'"
    d = _violation(cmd, ws)
    assert d and "reaches" in d and "evil/x" in d


@pytest.mark.parametrize(
    "cmd",
    [
        # Review P1 on #3295: the closing quote of the wrapped command opens a
        # "quote" for a scan that starts at the match, so the real separator
        # after it looked quoted.
        f"cd ~/bob && bash -c '{_M} 5' ; echo 'done'",
        f"cd ~/bob && bash -c '{_M} 5' && echo 'done'",
        f'cd ~/bob && bash -c "{_M} 5" ; echo "done"',
        f"cd ~/bob && bash -c '{_M} 5 --subject \"x y\"' ; echo 'done'",
    ],
)
def test_wrapped_merge_followed_by_a_quoted_argument_stays_in_scope(cmd, ws):
    assert _violation(cmd, ws) is None


def test_wrapped_merge_does_not_inherit_a_later_commands_repo_flag(ws):
    # The segment ends at the wrapper's closing quote: an out-of-scope repo
    # named only by the *next* command is not this merge's repo.
    cmd = f"cd ~/bob && bash -c '{_M} 5' ; echo 'x' --repo evil/x"
    assert _violation(cmd, ws) is None


@pytest.mark.parametrize(
    "cmd",
    [
        # Review P2 on #3295: a repo named inside the --body text won over the
        # real ``-R``; the command is in a program string the walk does not read.
        f"script -qc \"{_M} 5 --body 'a; see -R ErikBjare/bob' -R evil/x\" /dev/null",
        f"script -qc \"{_M} 5 --body 'see --repo=ErikBjare/bob' --repo evil/x\" /dev/null",
        f"script -qc \"{_M} 5 --subject 'x; -R ErikBjare/bob' -Revil/x\" /dev/null",
        # Unbalanced quotes: nothing is read as a repo, so the gate denies.
        f"cd ~/bob && {_M} 5 --body 'a -R ErikBjare/bob' -R evil/x'",
    ],
)
def test_repo_named_in_body_text_does_not_win_over_the_real_flag(cmd, ws):
    assert _violation(cmd, ws)


@pytest.mark.parametrize(
    "cmd",
    [
        # erbot, review of 284a4a8690: escaped quotes leave the body's ``-R``
        # last in the parsed words, so last-wins picked the in-scope repo.
        f'script -qc "{_M} 5 -R evil/x --body \\"see -R ErikBjare/bob for context\\"" /dev/null',
        # One apostrophe fails shlex; the raw-text fallback took the first match.
        f'script -qc "{_M} 5 --body \\"it\'s fine, see -R ErikBjare/bob\\" -R evil/x" /dev/null',
        # Words after ``#`` are a comment, not flags.
        f"cd ~/bob && {_M} 5 -R evil/x # note --repo ErikBjare/bob",
    ],
)
def test_body_text_cannot_choose_the_repo_when_the_command_has_two(cmd, ws):
    assert _violation(cmd, ws)


def test_repo_named_in_body_text_is_not_the_merges_repo(ws):
    # The merge is judged in the checkout (in scope); the body only mentions a repo.
    cmd = f"script -qc \"{_M} 5 --body 'see -R evil/x'\" /dev/null"
    assert _violation(cmd, ws) is None


def test_push_fallback_denies_an_unparseable_pushurl(ws):
    for url in ("git@github.com:ErikBjare/bob.git", "weird-no-repo"):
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
    cmd = "python3 -c 'import os; os.system(\"git push --force origin main\")'"
    d = _violation(cmd, ws)
    assert d and "unparseable pushurl" in d
