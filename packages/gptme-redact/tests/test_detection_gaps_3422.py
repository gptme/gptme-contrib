"""Regression tests for gptme/gptme-contrib#3422.

``secret_assignment`` matched ``PASSWORD``/``PASSWD``/``TOKEN``/``KEY`` but not
the ``PASS`` suffix (``DB_PASS``, ``MYSQL_PASS``). Plural keywords
(``GITHUB_TOKENS``) are tracked separately: telling ``max_tokens=4096`` from a
credential needs a value-shape rule, not another name regex. Fixtures are
synthetic; ``literals=[]`` keeps the env layer out.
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
        'DB_PASS="' + SECRET + '"',
        '{"db_pass": "' + SECRET + '"}',
        "['DB_PASS' => '" + SECRET + "']",
        # A numeric password is still a password; only short counters are exempt.
        "DB_PASS=12345678",
        "DB_PASS=123456",
        # Trailing ``!``/``?`` are password bytes, not sentence punctuation.
        "DB_PASS=1234!",
        "DB_PASS=true!",
    ],
)
def test_pass_suffix_is_a_secret_assignment(text: str) -> None:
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
        # Flags and counters that end in ``_pass`` (review P1 on #3438).
        "first_pass=true",
        "forward_pass=12",
        "FIRST_PASS=false",
        "retry_pass: 3",
        '{"first_pass": true, "n": 1}',
        "dict(second_pass=2, other=1)",
        "export SKIP_PASS=1;",
        "render_pass = create_render_pass(device)",
        "render_pass = self.create_render_pass(device)",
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

    for name in ("DB_PASS", "MYSQL_PASS", "DB_PASS1", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, SECRET)
    for name in ("BYPASS", "COMPASS", "PASSIVE"):
        monkeypatch.setenv(name, SECRET)

    names = secret_env_names()

    for name in ("DB_PASS", "MYSQL_PASS", "DB_PASS1", "OPENAI_API_KEY"):
        assert name in names
    for name in ("BYPASS", "COMPASS", "PASSIVE"):
        assert name not in names
