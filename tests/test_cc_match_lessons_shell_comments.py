"""Shell expansion boundaries are not comment boundaries."""

import pytest

from tests.test_cc_match_lessons import HOOK_PATH, load_hook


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
