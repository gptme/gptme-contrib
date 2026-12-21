"""Secrets glued to terminal colour codes or non-ASCII letters (#3588)."""

from __future__ import annotations

import pytest
from redact import redact

VALUE = "Sup3rS3cretValue99"
TOKEN = "abcdefghijklmnopqrstuvwxyz0123456789"


@pytest.mark.parametrize(
    "text",
    [
        f"\x1b[1mDB_PASSWORD={VALUE}\x1b[0m",
        f"\x1b[01;31m\x1b[KDB_PASSWORD\x1b[m\x1b[K={VALUE}",  # grep --color
        f"DB_PASSWORD={VALUE[:6]}\x1b[31m{VALUE[6:]}",
        f"\\u001b[1mDB_PASSWORD={VALUE}\\u001b[0m",  # JSON transcript
        f"\\033[32mDB_PASSWORD={VALUE}",
        f"\x1b(B\x1b[mDB_PASSWORD={VALUE}",  # tput sgr0
        f"\\u001b(B\\u001b[mPASSWORD={VALUE}",  # tput sgr0 in JSON
        f"\\u001b(B\\u001b[mBearer {TOKEN}",
        f"\\u001b]0;title\\u0007DB_PASSWORD={VALUE}",  # OSC in JSON
        f"\\033]8;;https://example.com\\aPASSWORD={VALUE}",
        f"\\u001b]0;title\\u001b\\\\PASSWORD={VALUE}",
        f"请设置DB_PASSWORD={VALUE}",
        f"clé_API_KEY={VALUE}",
        f"ключ_TOKEN={VALUE}",
        f"\x1b[1mBearer {TOKEN}",
        f"请用Bearer {TOKEN}",
        f"é_Bearer {TOKEN}",
        f"令牌123456789:{TOKEN[:35]}结束",
        f"123456789:{TOKEN[:34]}-请",
    ],
)
def test_adjacent_escape_or_non_ascii_letter_is_detected(text: str) -> None:
    result = redact(text)
    assert result.blocked
    assert VALUE not in result.redacted
    assert VALUE[6:] not in result.redacted
    assert TOKEN[:30] not in result.redacted


def test_escape_codes_outside_the_secret_survive() -> None:
    result = redact(f"\x1b[1mDB_PASSWORD={VALUE}\x1b[0m done")
    assert (
        result.redacted == "\x1b[1mDB_PASSWORD=[REDACTED:secret_assignment]\x1b[0m done"
    )
    assert [f.count for f in result.findings] == [1]


def test_nested_json_escapes_leave_no_stray_backslash() -> None:
    text = r"""\"password\": \"\\u001b[1mhunter2xx\\u001b[0m\", \"user\": \"bob\""""
    assert r"""\", \"user\": \"bob\"""" in redact(text).redacted


def test_literal_split_by_escape_codes_is_masked() -> None:
    literal = "correct-horse-battery"
    result = redact("a correct-\x1b[31mhorse\x1b[0m-battery b", literals=[literal])
    assert result.redacted == "a [REDACTED:literal] b"


def test_secret_inside_an_osc_hyperlink_is_still_found() -> None:
    key = "ghp_" + "a" * 36
    result = redact(f"\x1b]8;;https://example.com/{key}\x07link\x1b]8;;\x07")
    assert key not in result.redacted


@pytest.mark.parametrize(
    "text",
    [
        "\x1b[32mPASSED\x1b[0m tests/test_tokens.py",
        "monkey=banana_bread_recipe",
        "clémonkey=banana_bread_recipe",
        "请设置max_tokens=100000000",
    ],
)
def test_ordinary_text_is_not_flagged(text: str) -> None:
    assert redact(text).redacted == text
