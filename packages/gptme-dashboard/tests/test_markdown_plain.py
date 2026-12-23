"""markdown_plain strips paired emphasis only (gptme/gptme-contrib#3721)."""

import pytest

from gptme_dashboard.generate import markdown_plain


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("gptme_hooks_plugin does X", "gptme_hooks_plugin does X"),
        ("see `run_all()` and **bold** and *em*", "see run_all() and bold and em"),
        ("_em_ and __strong__ and ***both***", "em and strong and both"),
        ("2 * 3 * 4", "2 * 3 * 4"),
        ("[a link](https://x) ![img](y.png)", "a link"),
    ],
)
def test_markdown_plain(text: str, expected: str) -> None:
    assert markdown_plain(text) == expected
