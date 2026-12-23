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
        ("Edit `__init__.py` now", "Edit __init__.py now"),
        ("call `__init__` first", "call __init__ first"),
        ("`*args` and `**kwargs`", "*args and **kwargs"),
        ("`a*b` vs `c*d`", "a*b vs c*d"),
        ("**bold `x_y`**", "bold x_y"),
        ("Write `[label](url)` links", "Write [label](url) links"),
        ("Use `![alt](src.png)` for images", "Use ![alt](src.png) for images"),
    ],
)
def test_markdown_plain(text: str, expected: str) -> None:
    assert markdown_plain(text) == expected
