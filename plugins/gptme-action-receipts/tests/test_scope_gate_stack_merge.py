"""``gh stack merge`` (the gh-stack extension) merges PRs like ``gh pr merge``.

It must be scope-checked the same way in every spelling
(gptme/gptme-contrib#3342). The extension has no ``--repo`` flag and takes only
a number, so it always acts on the checkout's repo or ``GH_REPO``.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

import pytest
from gptme_action_receipts.hooks.merge_scan import MERGE_FALLBACK_PATTERN
from gptme_action_receipts.hooks.scope_gate import check_scope_decision

SPELLINGS = [
    "gh stack merge 7",
    "gh stack merge --yes --squash",
    "gh stack merge --merge-method squash 7",
    "gh extension exec stack merge 7",
    "gh extensions exec stack merge 7",
    "gh ext exec stack merge 7",
    "gh-stack merge 7",
    "/home/u/.local/share/gh/extensions/gh-stack/gh-stack merge 7",
]


def _checkout(path: Path, origin: str) -> Path:
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "remote", "add", "origin", origin], check=True
    )
    return path


@pytest.fixture
def repos(tmp_path, monkeypatch):
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        json.dumps({"violation_action": "block", "scopes": {"merge_repos": ["a/b"]}})
    )
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.delenv("GH_REPO", raising=False)
    return (
        _checkout(tmp_path / "ok", "https://github.com/a/b.git"),
        _checkout(tmp_path / "evil", "https://github.com/evil/x.git"),
    )


@pytest.mark.parametrize("cmd", SPELLINGS)
def test_stack_merge_is_scope_checked(repos, cmd):
    ok, evil = repos
    denied = check_scope_decision("shell", cmd, evil, evil).violation
    assert denied and "evil/x" in denied
    assert check_scope_decision("shell", cmd, ok, ok).violation is None


@pytest.mark.parametrize("cmd", SPELLINGS)
def test_stack_merge_follows_gh_repo(repos, cmd):
    ok, _ = repos
    denied = check_scope_decision("shell", f"GH_REPO=evil/x {cmd}", ok, ok).violation
    assert denied and "evil/x" in denied


@pytest.mark.parametrize("cmd", SPELLINGS)
def test_stack_merge_honours_env_taint_from_an_earlier_call(repos, cmd):
    ok, _ = repos

    def call(text: str) -> str | None:
        return check_scope_decision(
            "shell", text, ok, ok, session_id=cmd, remember=True
        ).violation

    assert call("export GH_REPO=evil/x") is None
    assert call(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "gh stack merge 7 --repo a/b",
        "gh stack merge https://github.com/a/b/pull/7",
        "gh ext exec stack merge a/b#7",
    ],
)
def test_arguments_cannot_vouch_for_another_checkout(repos, cmd):
    _, evil = repos
    denied = check_scope_decision("shell", cmd, evil, evil).violation
    assert denied and "evil/x" in denied


@pytest.mark.parametrize("cmd", SPELLINGS)
def test_wrapped_stack_merge_is_unresolved(repos, cmd):
    ok, _ = repos
    assert check_scope_decision("shell", f"ssh host '{cmd}'", ok, ok).violation


@pytest.mark.parametrize(
    "args", ["7 --repo a/b", "7 -R a/b", "https://github.com/a/b/pull/7"]
)
@pytest.mark.parametrize("cmd", ["gh stack merge", "gh-stack merge"])
def test_wrapped_stack_merge_arguments_cannot_vouch(repos, cmd, args):
    ok, _ = repos
    for text in (f"ssh host '{cmd} {args}'", f"sudo -u bob {cmd} {args}"):
        _, evil = repos
        assert check_scope_decision("shell", text, evil, evil).violation, text
    assert check_scope_decision("shell", f"ssh h '{cmd} {args}'", ok, ok).violation
    # The sudo spelling keeps the directory, so the ok checkout must be allowed:
    # otherwise the deny above could come from the repo argument being ignored.
    assert (
        check_scope_decision("shell", f"sudo -u bob {cmd} {args}", ok, ok).violation
        is None
    )


@pytest.mark.parametrize(
    "cmd", ["gh -R evil/x stack merge 7", "gh --repo=evil/x stack merge 7"]
)
def test_global_repo_flag_names_the_stack_target(repos, cmd):
    """``-R`` before the subcommand is gh's own flag and does name the target."""
    ok, _ = repos
    denied = check_scope_decision("shell", cmd, ok, ok).violation
    assert denied and "evil/x" in denied
    assert (
        check_scope_decision("shell", "gh -R a/b stack merge 7", ok, ok).violation
        is None
    )


def test_gh_tool_stack_merge_is_scope_checked(repos):
    _, evil = repos
    assert check_scope_decision("gh", "gh stack merge 7", evil, evil).violation


@pytest.mark.parametrize(
    "cmd",
    [
        "gh stack view",
        "gh stack submit",
        "gh extension list",
        "gh ext exec stack view",
        "gh-stack view",
        "gh pr list --search stack merge 7",
        "gh extension list --search stack merge 7",
        "rg 'gh-stack merge' plugins/",
        'gh issue list --search "stack merge"',
        'gh pr comment 7 --body "run gh stack merge 7"',
        "rg 'gh stack merge' plugins/",
    ],
)
def test_other_commands_are_not_merges(repos, cmd):
    _, evil = repos
    assert check_scope_decision("shell", cmd, evil, evil).violation is None


@pytest.mark.parametrize(
    "cmd",
    [
        "timeout 60 gh-stack merge 7",
        "nice -n 10 gh-stack merge 7",
        "sudo -u bob gh-stack merge 7",
        "timeout 60 gh stack merge 7",
    ],
)
def test_same_dir_wrapper_does_not_hide_the_merge(repos, cmd):
    """A wrapper that keeps the directory is walked, not treated as opaque.

    ``gh-stack`` is the extension's own binary, so it must be re-anchored like
    ``gh``: a same-directory prefix (``timeout 60``, ``nice -n 10``,
    ``sudo -u bob``) neither hides the merge nor makes it unresolved.
    """
    ok, evil = repos
    denied = check_scope_decision("shell", cmd, evil, evil).violation
    assert denied and "evil/x" in denied
    assert check_scope_decision("shell", cmd, ok, ok).violation is None


@pytest.mark.parametrize(
    "cmd",
    [
        'gh stack merge "$PR"',
        "gh stack merge 7 --merge-method $METHOD",
        'gh ext exec stack merge "$(cat /tmp/pr)"',
    ],
)
def test_stack_merge_shell_expansion_cannot_retarget(repos, cmd):
    """An expansion cannot change the target, so it must not deny the merge.

    ``gh stack merge`` has no ``--repo`` and takes only a number; an unknown
    flag such as ``-R`` is rejected by the extension, so a shell-expanded
    selector or flag value cannot point the merge at another repo.
    """
    ok, evil = repos
    assert check_scope_decision("shell", cmd, ok, ok).violation is None
    denied = check_scope_decision("shell", cmd, evil, evil).violation
    assert denied and "evil/x" in denied


@pytest.mark.parametrize(
    "cmd",
    [
        "gh $GH_FLAGS stack merge 7",
        "gh $GH_FLAGS stack merge --squash 7",
        "gh $X ext exec stack merge 7",
    ],
)
def test_expansion_before_the_subcommand_cannot_hide_the_merge(repos, cmd):
    """An unquoted expansion is dropped by the shell when empty.

    ``gh $GH_FLAGS stack merge 7`` runs as ``gh stack merge 7``, but the gate
    tokenized ``$GH_FLAGS`` as a positional and read no scope at all
    (gptme/gptme-contrib#3401 review). It must resolve to an unresolved stack
    merge and be denied in every checkout: no argument can vouch for it.
    """
    ok, evil = repos
    assert check_scope_decision("shell", cmd, evil, evil).violation, cmd
    assert check_scope_decision("shell", cmd, ok, ok).violation, cmd


def test_quoted_stack_merge_is_not_swallowed_by_a_later_pr_merge(repos):
    """The lazy prefix before ``pr`` must not cross a quote or a separator.

    In ``ssh host 'gh stack merge 7'; gh pr merge 3 -R a/b`` the prefix ran
    from the quoted ``gh`` through ``'; gh `` to the later ``pr merge``, so the
    match named an allowed repo and ``finditer`` resumed past the stack merge
    (gptme/gptme-contrib#3401 review, 2/2 passes).
    """
    ok, _ = repos
    cmd = "ssh host 'gh stack merge 7'; gh pr merge 3 -R a/b"
    assert check_scope_decision("shell", cmd, ok, ok).violation, cmd


def test_newline_cannot_carry_the_lazy_prefix_to_a_later_pr_merge(repos):
    """A newline ends a command, so the prefix must not cross it.

    With ``gh $X stack merge 7`` on one line and an allowed ``gh pr merge`` on
    the next, the prefix ran over the newline, ``starts[-1]`` picked the second
    command (already in ``seen``) and ``finditer`` resumed past the stack merge
    (gptme/gptme-contrib#3401 review, 2/2 passes).
    """
    ok, _ = repos
    cmd = "gh $X stack merge 7\ngh pr merge 3 -R a/b"
    assert check_scope_decision("shell", cmd, ok, ok).violation, cmd


def test_line_continued_wrapped_pr_merge_is_still_caught(repos):
    """A backslash-newline is one command, so a wrapped ``pr merge`` matches.

    Inside ``ssh host '...'`` the quote walk records no ``gh`` word, so the
    pattern fallback is the only detector. A line continuation before ``pr``
    must not make the merge invisible (gptme/gptme-contrib#3401 review, P1).
    """
    ok, _ = repos
    cmd = "ssh host 'gh \\\npr merge 3 -R evil/x'"
    assert check_scope_decision("shell", cmd, ok, ok).violation, cmd


def test_line_continued_wrapped_stack_merge_is_still_caught(repos):
    """The same continuation rule holds for a wrapped ``stack merge``."""
    ok, _ = repos
    cmd = "ssh host 'gh \\\nstack merge 7'"
    assert check_scope_decision("shell", cmd, ok, ok).violation, cmd


@pytest.mark.parametrize(
    "cmd",
    [
        'gh "$X" pr merge 3',
        'gh "${X}" pr merge 3',
        "gh '$X' pr merge 3",
        'gh "$(printf -- --repo=evil/x)" pr merge 3',
        'gh "$X" stack merge 7',
        'gh "${X}" stack merge 7',
        'gh "$(printf -- --yes=true)" stack merge 7',
        'gh "--repo=evil/x" pr merge 3',
    ],
)
def test_quoted_expansion_before_the_subcommand_cannot_hide_the_merge(repos, cmd):
    """The walk cannot resolve ``gh "$X" pr merge``: shlex strips the quotes and
    ``"$X"`` lands in positionals[0]. The pattern fallback is the only detector,
    so its leading group must cross a quoted word. With ``X=--repo=evil/x`` gh
    honours the flag, so this merge was denied before the leading-word group was
    narrowed (gptme/gptme-contrib#3401 review, P1).
    """
    ok, _ = repos
    assert check_scope_decision("shell", cmd, ok, ok).violation, cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "ssh host 'gh --subject \"a b\" pr merge 3 -R evil/x'",
        "ssh host 'gh --subject \"a b\" stack merge 7'",
        "ssh host \"gh --subject 'a b' pr merge 3 -R evil/x\"",
        'ssh host \'gh --subject "a b" --other "c d" pr merge 3 -R evil/x\'',
    ],
)
def test_wrapped_merge_after_a_flag_with_a_quoted_spaced_value_is_caught(repos, cmd):
    """Cobra reads ``gh --subject "a b" pr merge 3 -R evil/x`` as a merge. The
    walk sees no ``gh`` word inside ``ssh '...'``, so the pattern fallback is the
    only detector, and its flag group must take a quoted value that holds
    whitespace (gptme/gptme-contrib#3401 review, P1).
    """
    ok, _ = repos
    assert check_scope_decision("shell", cmd, ok, ok).violation, cmd


@pytest.mark.parametrize(
    "cmd",
    [
        # erbot's round-2 misses: an escaped quote in the value, a newline in
        # it, and a quoted value joined to more text.
        'ssh host \'gh --subject "a\\" b" pr merge 3 -R evil/x\'',
        "ssh host 'gh --subject \"a\nb\" pr merge 3 -R evil/x'",
        "ssh host 'gh --subject \"a b\"c pr merge 3 -R evil/x'",
        # A quoted word that starts like a flag but holds spaces.
        "ssh host 'gh --subject \"-a b c\" pr merge 3 -R evil/x'",
    ],
)
def test_wrapped_merge_after_an_escaped_multiline_or_suffixed_value_is_caught(
    repos, cmd
):
    ok, _ = repos
    assert check_scope_decision("shell", cmd, ok, ok).violation, cmd


@pytest.mark.parametrize("word", ["-x", "$x", '"$x"', '"-x y"', "-x a"])
def test_a_long_run_of_flag_words_does_not_hang_the_hook(repos, word):
    """The leading words are unambiguous: a word cannot be both a flag and the
    previous flag's value, so ``gh -x -x ...`` is not 2^N work
    (gptme/gptme-contrib#3401 round 2, P1). 20k characters, no merge."""
    ok, _ = repos
    cmd = "echo ok; gh " + (word + " ") * (20_000 // (len(word) + 1))
    start = time.perf_counter()
    check_scope_decision("shell", cmd, ok, ok)
    assert time.perf_counter() - start < 0.5


@pytest.mark.parametrize("filler", ["gh ", "gh -x pr ", "gh \\\n", "gh -x\n"])
def test_many_gh_starts_do_not_make_the_merge_scan_quadratic(repos, filler):
    """Every ``gh`` restarts the fallback pattern; none may rescan the whole tail."""
    ok, _ = repos
    cmd = "echo ok; " + filler * (20_000 // len(filler))
    start = time.perf_counter()
    check_scope_decision("shell", cmd, ok, ok)
    assert time.perf_counter() - start < 0.5


def test_a_merge_after_thousands_of_flag_words_is_still_caught(repos):
    ok, _ = repos
    cmd = "ssh host 'gh " + "-x " * 3000 + "pr merge 3 -R evil/x'"
    start = time.perf_counter()
    assert check_scope_decision("shell", cmd, ok, ok).violation
    assert time.perf_counter() - start < 0.5


@pytest.mark.parametrize("filler", ["gh ", 'gh "-x ', "gh '-x ", "gh -x "])
def test_merge_text_too_long_to_scan_fails_closed(repos, filler):
    """Past the scan ceiling, text naming ``gh`` and ``merge`` is denied, not
    scanned for as long as the input allows (quadratic in the worst case)."""
    ok, _ = repos
    cmd = "ssh host '" + filler * 3000 + " pr merge 3 -R a/b'"
    start = time.perf_counter()
    assert check_scope_decision("shell", cmd, ok, ok).violation
    assert time.perf_counter() - start < 0.5


@pytest.mark.parametrize(
    "cmd",
    [
        # erbot's round-3 misses: a backslash-led flag, a quote inside the quoted
        # value, and a value built from two quoted parts. Master caught all three.
        "ssh host 'gh \\-R evil/x pr merge 3'",
        'ssh host \'gh --subject "a"b"c d" pr merge 3 -R evil/x\'',
    ],
)
def test_wrapped_merge_after_a_multi_segment_or_backslash_led_word_is_caught(
    repos, cmd
):
    ok, _ = repos
    assert check_scope_decision("shell", cmd, ok, ok).violation, cmd


@pytest.mark.parametrize(
    "text",
    [
        r"gh \-R evil/x pr merge 3",
        r'gh --subject "a"b"c d" pr merge 3 -R evil/x',
        r"""gh --subject "a b"'c d' pr merge 3 -R evil/x""",
    ],
)
def test_merge_pattern_reads_a_word_made_of_several_quoted_parts(text):
    """The word grammar is a run of segments, so the pattern, which is the only
    detector inside an ``ssh`` wrapper, crosses ``"a b"'c d'`` as one word."""
    assert re.search(MERGE_FALLBACK_PATTERN, text, re.IGNORECASE), text


@pytest.mark.parametrize("filler", ["agh ", "xgh -x "])
def test_glued_gh_does_not_bypass_the_scan_ceiling(repos, filler):
    """``agh``/``xgh`` is not ``gh``: the ceiling gates on ``\\bgh\\b``, so the
    pattern must not start inside such a word either, or 20k chars of it are
    scanned quadratically (gptme/gptme-contrib#3401 round 3, P1)."""
    ok, _ = repos
    cmd = filler * (20_000 // len(filler)) + "merge"
    start = time.perf_counter()
    check_scope_decision("shell", cmd, ok, ok)
    assert time.perf_counter() - start < 0.5
