"""Shell expansion boundaries are not comment boundaries."""

import pytest

from tests.test_cc_match_lessons import HOOK_PATH, load_hook


@pytest.fixture
def hook():
    return load_hook(HOOK_PATH)


@pytest.mark.parametrize(
    "word",
    ["${v:- #}", "${v:-${w:- #}}", "${v:- \\} #}", "${v:- '#' #}"],
)
def test_parameter_expansion_hash_keeps_following_command(word):
    hook = load_hook(HOOK_PATH)
    text = hook._strip_quoted_spans(f"echo {word} && git push --force")
    assert "git push --force" in text


def test_comment_after_parameter_expansion_is_removed():
    hook = load_hook(HOOK_PATH)
    text = hook._strip_quoted_spans("echo ${v:- #} # don't match this\ngit status")
    assert "don't" not in text
    assert "git status" in text


def test_double_quote_inside_single_quotes_keeps_command(hook):
    """gptme/gptme-contrib#3062: `tr -d '"'` must not open a fake double-quoted
    span that swallows `git push --force` and exposes the quoted `done`."""
    cmd = (
        "jq -r '.body' f.json | tr -d '\"' && git push --force origin master"
        ' && echo "done"'
    )
    text = hook.build_pretool_match_text("Bash", {"command": cmd})
    assert "git push --force" in text, repr(text)
    assert "done" not in text, repr(text)


@pytest.mark.parametrize(
    "prefix",
    [
        r"echo don\'t && ",
        r"echo \" && ",
        "# don't match this comment\n",
        "echo ok;# don't match this comment\n",
    ],
)
def test_nonquoting_quotes_keep_command(hook, prefix):
    cmd = prefix + 'git push --force && git commit -m "it\'s done"'
    text = hook.build_pretool_match_text("Bash", {"command": cmd})
    assert "git push --force" in text, repr(text)
    assert "done" not in text, repr(text)


@pytest.mark.parametrize("word", ["foo#bar", "'foo'#bar", r"foo\ #bar", r"\#bar"])
def test_hash_inside_word_is_not_a_comment(hook, word):
    text = hook._strip_quoted_spans(f"echo {word} && git push --force")
    assert "#bar" in text
    assert "git push --force" in text


@pytest.mark.parametrize("separator", ["\u00a0", "\u2003", "\v", "\f", "\r"])
def test_non_shell_whitespace_does_not_start_comment(hook, separator):
    text = hook.build_pretool_match_text(
        "Bash", {"command": f"echo foo{separator}#bar && git push --force"}
    )
    assert "git push --force" in text, repr(text)


def test_line_continuation_inside_quotes_keeps_following_command(hook):
    text = hook.build_pretool_match_text(
        "Bash",
        {"command": 'git commit -m "one \\\ntwo" && git push --force && echo "done"'},
    )
    assert "git push --force" in text, repr(text)
    assert "done" not in text, repr(text)


def test_line_continuation_preserves_comment_boundary(hook):
    # After an escaped newline, # is a comment only if it began a shell word.
    assert hook._strip_quoted_spans("echo \\\n# don't match this") == "echo \\\n"
    assert "#bar" in hook._strip_quoted_spans("echo foo\\\n#bar")
