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
        # A comment naming the in-scope repo does not hide the real ``-R``.
        f"cd ~/bob && {_M} 5 -R evil/x # note --repo ErikBjare/bob",
        # ...nor does it when the merge sits in a string the walk does not read.
        f'script -qc "{_M} 5 -R evil/x # note --repo ErikBjare/bob" /dev/null',
    ],
)
def test_body_text_cannot_choose_the_repo_when_the_command_has_two(cmd, ws):
    assert _violation(cmd, ws)


@pytest.mark.parametrize(
    "cmd",
    [
        # erbot, review of 557037f9b4: bash keeps ``#`` mid-word as a literal,
        # shlex does not, so ``comments=True`` dropped the real ``-R evil/x``.
        f'script -qc "{_M} 5 --body https://github.com/o/r/pull/3#issuecomment-1 -R evil/x" /dev/null',
        f'script -qc "{_M} 5 --subject fix#12 -R evil/x" /dev/null',
        f'script -qc "{_M} 5 --body x# -R evil/x" /dev/null',
    ],
)
def test_a_hash_inside_a_word_does_not_drop_the_real_repo_flag(cmd, ws):
    assert _violation(cmd, ws)


def test_an_apostrophe_in_an_earlier_comment_does_not_cut_off_the_real_flag(ws):
    # erbot, review of 557037f9b4: the raw quote scan reads the ``'`` of
    # ``# don't`` as an open quote, so the quote-aware cut ended at ``'x'`` and
    # lost ``-R evil/x``. The plain cut still sees it and the two disagree.
    cmd = f"# don't touch\nssh host \"{_M} 5 --body 'x' -R evil/x\""
    assert _violation(cmd, ws)
    heredoc = f"cat <<EOF\nit's here\nEOF\nssh host \"{_M} 5 --body 'x' -R evil/x\""
    assert _violation(heredoc, ws)


def test_repo_case_does_not_make_two_flags_two_repos(ws):
    # The same repo in two spellings is one repo (the allowlist itself is
    # case-sensitive, so the last spelling is what it is judged on).
    ok = f'script -qc "{_M} 5 -R erikbjare/bob --repo ErikBjare/bob" /dev/null'
    assert _violation(ok, ws) is None
    other = f'script -qc "{_M} 5 -R ErikBjare/bob --repo erikbjare/bob" /dev/null'
    assert "--repo names" not in (_violation(other, ws) or "")


@pytest.mark.parametrize(
    "cmd",
    [
        f'script -qc "{_M} 5 -R ErikBjare/bob" session.log',
        f'script -qc "{_M} 5 -R ErikBjare/bob" "session.log"',
        f'script -qc "{_M} 5 --repo ErikBjare/bob" "session.log"',
    ],
)
def test_a_wrappers_output_file_is_not_part_of_the_repo(cmd, ws):
    # Greptile, 430642620: the plain cut kept the wrapper's closing quote and the
    # next argument, so ``-R ErikBjare/bob" "session.log`` read as one malformed
    # repo and an in-scope merge was denied as "cuts disagree".
    assert _violation(cmd, ws) is None


def test_heredoc_data_does_not_change_the_next_commands_quote_state(ws):
    cmd = f"cd ~/bob && cat > n.md <<EOF\nit's done\nEOF\n{_M} 5 --squash --subject 'Release'"
    assert _violation(cmd, ws) is None


def test_repo_recovery_keeps_an_unresolved_longest_parseable_prefix():
    from gptme_action_receipts.hooks.scope_gate import _repo_before_quote_debris

    def extract(text, workspace):
        if text == "first 'body' final":
            return "<unresolved: conflicting repositories>"
        return "owner/repo"

    assert _repo_before_quote_debris(
        "first 'body' final\" \"output.log", extract, "owner/repo"
    ).startswith("<unresolved")


def test_fallback_reads_an_explicit_in_scope_pr_selector(ws):
    from gptme_action_receipts.hooks.scope_gate import _extract_gh_repo

    for selector in ("https://github.com/ErikBjare/bob/pull/5",):
        assert _extract_gh_repo(f"{_M} {selector}", None) == "ErikBjare/bob"
        assert _violation(f'ssh host "{_M} {selector}"', ws) is None


def test_shell_shorthand_selector_does_not_assume_native_tool_semantics(ws):
    from gptme_action_receipts.hooks.scope_gate import _extract_gh_repo

    assert _extract_gh_repo(f"{_M} ErikBjare/bob#5", None).startswith("<unresolved")


def test_a_wrappers_output_file_does_not_hide_a_lost_repo_flag(ws):
    # The same debris must not let a flag the quote-aware cut lost through.
    cmd = f'# don\'t touch\nscript -qc "{_M} 5 --body \'x\' -R evil/x" "session.log"'
    assert _violation(cmd, ws)


# erbot, review of e76c027144: a merge the walk does not parse is never judged
# against the current directory. A PR URL names the repo; otherwise exactly one
# ``-R``/``--repo`` both cuts read the same; else unresolved.


def test_heredoc_apostrophe_does_not_open_an_ambient_quote_for_a_wrapped_merge(ws):
    # Passed because the ambient quote was computed on text that still held the
    # heredoc body; neither cut found a repo and the in-scope cwd was used.
    cmd = f"cat <<EOF\nit's here\nEOF\nssh host \"{_M} 5 --body 'a; b' -R evil/x\""
    assert _violation(cmd, ws)


def test_heredoc_apostrophe_with_an_even_quote_count_still_denies(ws):
    # Not saved by an odd quote count: two apostrophes in the heredoc body.
    cmd = f"cat <<EOF\nit's the dev's\nEOF\nssh host \"{_M} 5 --body 'a; b' -R evil/x\""
    assert _violation(cmd, ws)


def test_wrapped_pull_url_is_judged_on_its_own_repo_not_the_cwd(ws):
    cmd = f'script -qc "{_M} https://github.com/evil/x/pull/5" /dev/null'
    assert _violation(cmd, ws)
    ok = f'script -qc "{_M} https://github.com/ErikBjare/bob/pull/5" /dev/null'
    assert _violation(ok, ws) is None


def test_wrapped_merge_without_a_repo_is_unresolved_not_the_cwd(ws):
    for cmd in (
        f'script -qc "{_M} 5" /dev/null',
        f'ssh host "{_M} 5"',
    ):
        assert "unresolved" in (_violation(cmd, ws) or "")


def test_wrapped_trailing_comment_naming_a_repo_does_not_pick_it(tmp_path, ws):
    out_of_scope = tmp_path / "elsewhere"
    out_of_scope.mkdir()
    subprocess.run(["git", "init", "-q", str(out_of_scope)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(out_of_scope),
            "remote",
            "add",
            "origin",
            "https://github.com/evil/x.git",
        ],
        check=True,
    )
    cmd = f'ssh host "{_M} 5 # see -R ErikBjare/bob"'
    assert check_scope_decision("shell", cmd, ws, out_of_scope).violation


def test_wrapped_two_repos_with_a_trailing_wrapper_argument_stay_unresolved(ws):
    # Greptile thread: the debris recovery must not turn two repos into the
    # earlier allowed one.
    cmd = f"script -qc \"{_M} 5 -R ErikBjare/bob --body 'x' -R evil/x\" session.log"
    assert _violation(cmd, ws)


@pytest.mark.parametrize(
    "cmd",
    [
        # erbot's post-#3308 review: a quoted word starting with ``#`` is a
        # word, not a comment, so the ``-R evil/x`` after it still counts.
        f'{_M} 5 -t "#12 fix" -R evil/x',
        f"{_M} 5 -t '#12 fix' -R evil/x",
        f"{_M} 5 -t \\#12 -R evil/x",
        f'{_M} 5 -t ""#12 -R evil/x',
    ],
)
def test_quoted_hash_word_does_not_hide_a_later_repo_flag(cmd, ws):
    assert _violation(cmd, ws) is not None


def test_unquoted_hash_comment_still_ends_the_command(ws):
    # bash drops everything after a real comment, so this merges in ``ws``.
    assert _violation(f"{_M} 5 --squash # -R evil/x", ws) is None


@pytest.mark.parametrize(
    "cmd",
    [
        # Inert mentions of a merge and a ``#N`` in text that is not a merge.
        f'git commit -m "docs: run {_M} 5 after #4 lands"',
        f'gh pr comment 7 --body "run {_M} 5 when #4 is in"',
    ],
)
def test_hash_in_inert_commit_or_comment_text_is_not_denied(cmd, ws):
    assert _violation(cmd, ws) is None
