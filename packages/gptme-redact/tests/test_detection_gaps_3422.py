"""Regression tests for gptme/gptme-contrib#3422.

``secret_assignment`` matched ``PASSWORD``/``PASSWD``/``TOKEN``/``KEY`` but not
the ``PASS`` suffix (``DB_PASS``, ``MYSQL_PASS``) or plural keywords
(``GITHUB_TOKENS``, ``OPENAI_API_KEYS``), which is how ``.env`` files name
rotation lists. Fixtures are synthetic; ``literals=[]`` keeps the env layer out.
"""

from __future__ import annotations

import pytest
from redact import Severity, redact

SECRET = "Zq9xVb7mN3kL2pR8"


def _categories(text: str) -> list[tuple[str, Severity]]:
    return [(f.category, f.severity) for f in redact(text, literals=[]).findings]


@pytest.mark.parametrize(
    "text",
    [
        "DB_PASS=" + SECRET,
        "MYSQL_PASS=" + SECRET,
        "db_pass: " + SECRET,
        "GITHUB_TOKENS=" + SECRET,
        "OPENAI_API_KEYS=" + SECRET,
        "CREDENTIALS=" + SECRET,
        "SERVICE_SECRETS=" + SECRET,
    ],
)
def test_pass_suffix_and_plural_keywords_are_secret_assignments(text: str) -> None:
    result = redact(text, literals=[])
    assert SECRET not in result.redacted
    assert result.blocked
    assert ("secret_assignment", Severity.CRITICAL) in _categories(text)


@pytest.mark.parametrize(
    "text",
    [
        "bypass = true",
        "compass: north",
        # Test-runner output: the bare word PASS is not a secret name.
        "--- PASS: TestLogin (0.00s)",
        "PASS: test-name",
        "PASS: TestLogin",
        # Plurals are uppercase-only: an ordinary count must survive.
        "max_tokens=4096",
        "num_keys=12",
        "tokens: 128",
        # Uppercase env-style counters (review P1 on #3438).
        "MAX_TOKENS=4096",
        "OPENAI_MAX_TOKENS=4096",
        "NUM_KEYS=12",
        "MAX_TOKENS=1000000",
        "GPTME_SHELL_TRUNC_POST_TOKENS=4",
        'MAX_TOKENS="4096"',
        # Same counters through the escaped-JSON (JSONL transcript) and
        # hash-rocket patterns, which build their own regex.
        r"{\"MAX_TOKENS\": \"4096\"}",
        r"{\\\"NUM_KEYS\\\": \\\"12\\\"}",
        "['MAX_TOKENS' => '4096']",
        '["NUM_KEYS" => "12"]',
        "MAX_TOKENS: |\n  4096",
        # Trailing punctuation is captured into the unquoted value (review P1).
        "client(MAX_TOKENS=4096)",
        "export MAX_TOKENS=4096;",
        "dict(NUM_KEYS=12, other=1)",
        '{"MAX_TOKENS": 4096, "n": 1}',
    ],
)
def test_non_secret_names_are_not_redacted(text: str) -> None:
    assert _categories(text) == []


def test_secret_env_name_rule_accepts_pass_suffix(monkeypatch) -> None:
    """The env layer collects ``DB_PASS``/``MYSQL_PASS`` but not ``BYPASS``."""
    import os

    from redact import secret_env_names

    # Hermetic: start from an empty environment so ambient variables cannot
    # leak into (or mask) the assertions below.
    for ambient in list(os.environ):
        monkeypatch.delenv(ambient)

    for name in ("DB_PASS", "MYSQL_PASS", "GITHUB_TOKENS", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, SECRET)
    for name in ("BYPASS", "COMPASS", "PASSIVE"):
        monkeypatch.setenv(name, SECRET)

    names = secret_env_names()

    for name in ("DB_PASS", "MYSQL_PASS", "GITHUB_TOKENS", "OPENAI_API_KEY"):
        assert name in names
    for name in ("BYPASS", "COMPASS", "PASSIVE"):
        assert name not in names


@pytest.mark.parametrize(
    "text",
    [
        "GITHUB_TOKENS=ghp_abcdefghij1234567890,ghp_zyxwvutsrq0987654321",
        "OPENAI_API_KEYS=abcdef123456789",
        "PASSWORD=12345678",
        "API_KEY=12345678",
        r"{\"GITHUB_TOKENS\": \"abcdef123456789\"}",
        "['OPENAI_API_KEYS' => 'abcdef123456789']",
        r"{\"MAX_TOKEN\": \"4096\"}",
        # A long all-digit value is a numeric credential, not a count.
        "SECRETS=424242424242",
        # 8- and 9-digit values sit just above the count cutoff (review P1 on #3438).
        "GITHUB_TOKENS=12345678",
        "SERVICE_SECRETS=123456789",
        "DB_PASSWORDS=123456789",
        "OPENAI_API_KEYS=987654321",
        "GITHUB_TOKENS=12345678901234567890123456789012",
        r"{\"SERVICE_SECRETS\": \"424242424242\"}",
        "SERVICE_SECRETS: |\n  424242424242",
    ],
)
def test_plural_count_exemption_keeps_real_secrets(text: str) -> None:
    assert ("secret_assignment", Severity.CRITICAL) in _categories(text), text


@pytest.mark.parametrize(
    "text",
    [
        "client(GITHUB_TOKENS=12345678)",
        "export SERVICE_SECRETS=123456789;",
    ],
)
def test_punctuation_does_not_hide_long_numeric_secrets(text: str) -> None:
    assert ("secret_assignment", Severity.CRITICAL) in _categories(text), text
