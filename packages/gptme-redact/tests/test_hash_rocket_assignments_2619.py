"""PHP/Ruby hash-rocket secrets without matching arrow functions (gptme/gptme-contrib#2619).

``'password' => 'secret'`` (PHP quoted key) and ``:password => 'secret'``
(Ruby symbol key) must be detected, while ordinary arrow functions and
``foreach`` loops (``key => key.trim()``, ``$key => $headerValue``) must not
fire. Fixtures are synthetic. ``redact()`` is called with ``literals=[]`` so
the env layer never participates.
"""

from __future__ import annotations

import pytest
from redact import Result, Severity, redact

SECRET = "Zq9xVb7mN3kL2pR8"


def _result(text: str) -> Result:
    return redact(text, literals=[])


def _redacted(text: str) -> str:
    return _result(text).redacted


@pytest.mark.parametrize(
    "text",
    [
        "'password' => '" + SECRET + "'",  # PHP single-quoted key
        '"password" => "' + SECRET + '"',  # PHP double-quoted key
        "'api_key' => '" + SECRET + "'",  # snake_case quoted key
        ":password => '" + SECRET + "'",  # Ruby symbol key
        ":api_key => '" + SECRET + "'",  # Ruby snake_case symbol
        ":password=>'" + SECRET + "'",  # no surrounding whitespace
        "'secret_key' => '" + SECRET + "'",  # prefixed quoted key
        ":secret_key => '" + SECRET + "'",  # prefixed Ruby symbol
    ],
)
def test_hash_rocket_secret_is_redacted(text: str) -> None:
    result = _result(text)
    assert SECRET not in result.redacted
    assert "[REDACTED:secret_assignment]" in result.redacted
    # Quoted hash-rockets must stay CRITICAL: ``_assignment_severity`` only
    # downgrades unquoted prose, and this pattern has no ``sep`` group so it
    # returns the declared severity unchanged (#2619).
    assert result.blocked
    findings = [f for f in result.findings if f.category == "secret_assignment"]
    assert findings and all(f.severity == Severity.CRITICAL for f in findings)


@pytest.mark.parametrize(
    "text",
    [
        "'password' => '" + SECRET,  # truncated single-quoted value (EOF)
        '"password" => "' + SECRET,  # truncated double-quoted value (EOF)
        ":password => '" + SECRET,  # truncated Ruby symbol value
        "'api_key' => '" + SECRET + "\nnext line",  # truncated at newline
    ],
)
def test_truncated_hash_rocket_secret_is_redacted(text: str) -> None:
    result = _result(text)
    assert SECRET not in result.redacted
    assert "[REDACTED:secret_assignment]" in result.redacted
    assert result.blocked
    findings = [f for f in result.findings if f.category == "secret_assignment"]
    assert findings and all(f.severity == Severity.CRITICAL for f in findings)


@pytest.mark.parametrize(
    "text",
    [
        "items.map(key => key.trim())",  # JS arrow function
        "const f = key => key.trim()",  # bare arrow
        "foreach ($data as $key => $headerValue) {}",  # PHP foreach
        "'password' => $hash",  # variable value: not statically a secret
        "'name' => 'Bob'",  # non-secret key
        "items.map(key => 'x')",  # arrow function with a string body
        "key => 'x'",  # bare `key` is not treated as a secret-named key
        "password => 'x'",  # bare key: valid JS arrow, invalid PHP/Ruby hash
        "'key' => 'x'",  # generic `key` array entry, not a credential
        ":key => 'x'",  # generic `key` symbol, not a credential
        "'keys' => 'x'",  # generic `keys` array entry
        # Space-less arrows whose body has a quoted fragment used to match the
        # shell-word ``NAME=VALUE`` pattern (``>`` + ``'x'`` as two fragments).
        "key=>'x'",
        "items.map(key=>'x')",
        "fetch(u).then(token=>'Bearer '+token)",
        'token=>"Bearer "+t',
    ],
)
def test_arrow_functions_and_non_secrets_do_not_fire(text: str) -> None:
    result = _result(text)
    assert "[REDACTED:secret_assignment]" not in result.redacted
    assert not result.blocked, [(f.category, f.severity.name) for f in result.findings]


def test_truncated_backslash_does_not_swallow_next_line() -> None:
    # A trailing backslash at end of line keeps the backslash but not the break,
    # so the redaction stops at the line boundary instead of consuming the rest
    # of the document.
    out = _redacted("'password' => '" + SECRET + "\\\nnext line")
    assert SECRET not in out
    assert "next line" in out


def test_truncated_value_does_not_run_to_a_later_quote() -> None:
    # A later line's quote must not close a truncated hash-rocket value.
    out = _redacted("'password' => '" + SECRET + "\\\nnext line, 'name' => 'Bob'")
    assert SECRET not in out
    assert "next line" in out
    assert "Bob" in out
