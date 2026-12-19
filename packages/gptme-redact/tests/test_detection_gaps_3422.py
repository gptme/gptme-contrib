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
        # A numeric password is still a password: numbers are never exempt.
        "DB_PASS=12345678",
        "DB_PASS=1234",
        "MYSQL_PASS=1234",
        "['db_pass' => '1234']",
        # Accepted false positive: a fail-closed redactor does not exempt numbers.
        "forward_pass=12",
        # Trailing ``!``/``?`` are password bytes, not sentence punctuation.
        "DB_PASS=1234!",
        "DB_PASS=true!",
        # A quoted value is a literal, so call-shaped or flag-shaped
        # passwords are not exempt (review P1 on #3438).
        'DB_PASS="Summer(2024)"',
        "DB_PASS='Pass.word(1)'",
        "DB_PASS=Pa55(x)",
        "DB_PASS=Summer(2024)",
        "db_pass = decrypt(Zq9xVb7mN3kL2pR8)",
        # Lowercase and alphanumeric arguments are still secrets (review P1 on
        # #3438): only a ``pass``-named callee with a digit-free identifier
        # argument is exempt.
        "db_pass = decrypt(a9f3c1d2e4b5f607)",
        "DB_PASS=k3v9x2(q8w7e6)",
        "db_pass = render_pass(a9f3c1d2e4b5f607)",
        # Accepted false positive: a call with several arguments.
        "render_pass = create_render_pass(device, config)",
        # YAML block scalars are always strings, so no flag or call exemption.
        "db_pass: |\n  summer(rain)\n",
        "db_pass: >-\n  yes\n",
        "['db_pass' => 'Summer(2024)']",
        '{"db_pass": "Summer(2024)"}',
        'DB_PASS="yes"',
        "db_pass: 'on'",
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
        "FIRST_PASS=false",
        '{"first_pass": true, "n": 1}',
        "dict(second_pass=true, other=1)",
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

    # Hermetic: replace the environment so ambient variables cannot
    # leak into (or mask) the assertions below.
    names_in = ("DB_PASS", "MYSQL_PASS", "DB_PASS1", "OPENAI_API_KEY")
    names_out = ("BYPASS", "COMPASS", "PASSIVE")
    monkeypatch.setattr(os, "environ", dict.fromkeys(names_in + names_out, SECRET))

    names = secret_env_names()

    for name in ("DB_PASS", "MYSQL_PASS", "DB_PASS1", "OPENAI_API_KEY"):
        assert name in names
    for name in ("BYPASS", "COMPASS", "PASSIVE"):
        assert name not in names
