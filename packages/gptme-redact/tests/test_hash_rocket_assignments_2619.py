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
        # Spaced arrows with a quoted body used to match the shell-word pattern
        # via ``>`` + ``'x'`` as two fragments; the `[ \t]*` in the exclusion
        # covers the spaced form too.
        "token => 'x'",
        "token =>'x'",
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


def test_truncated_value_over_redacts_rather_than_leaking() -> None:
    # A truncated value followed by a later quote is redacted across the
    # boundary (over-redaction) instead of leaking the secret tail. A
    # line-scoped guard cannot tell an interior ``=>`` from a following entry
    # and leaks in both directions, so unconditional spanning is preferred
    # (#2647). The following entry's key survives; only the intervening line is
    # swallowed.
    out = _redacted("'password' => '" + SECRET + "\\\nnext line, 'name' => 'Bob'")
    assert SECRET not in out
    # The following entry's key survives: the value stops at its opening quote.
    assert "'name'" in out
    assert "Bob" in out


def test_complete_multiline_value_is_fully_redacted() -> None:
    # PHP single-quoted strings may contain raw newlines, so a complete value
    # that closes on a later line must be redacted whole, not truncated at the
    # first line and leaking the tail (gptme/gptme-contrib#2647).
    out = _redacted("'password' => 'line1\n" + SECRET + "'")
    assert "line1" not in out
    assert SECRET not in out
    assert "[REDACTED:secret_assignment]" in out


def test_complete_multiline_blob_is_fully_redacted() -> None:
    # An embedded multi-line credential blob (e.g. a service-account JSON) that
    # closes on its own line is redacted whole, while a following array entry
    # on the next line survives (gptme/gptme-contrib#2647).
    text = (
        "'credential' => '{\n"
        '  "type": "service_account",\n'
        '  "note": "' + SECRET + '"\n'
        "}'\n"
        "'name' => 'Bob'"
    )
    out = _redacted(text)
    assert SECRET not in out
    assert "service_account" not in out
    assert "Bob" in out


@pytest.mark.parametrize(
    "text",
    [
        # PHP/Ruby formatters (Pint, php-cs-fixer, RuboCop) wrap long entries
        # with the value on the line after ``=>``. Before the separator spanned
        # newlines these leaked in full, while the JSON form
        # ``"password":\n  "value"`` was already redacted.
        "'password' =>\n    '" + SECRET + "',",
        '"api_key" =>\r\n    "' + SECRET + '",',
        ":access_token =>\n  '" + SECRET + "'",
        "'db_password'\n    => '" + SECRET + "',",  # arrow-leading wrap
        "'password' =>\n\n    '" + SECRET + "'",  # blank line in between
        "$config = [\n    'secret_key' =>\n        '" + SECRET + "',\n];",
    ],
)
def test_wrapped_hash_rocket_secret_is_redacted(text: str) -> None:
    result = _result(text)
    assert SECRET not in result.redacted
    assert "[REDACTED:secret_assignment]" in result.redacted
    assert result.blocked
    findings = [f for f in result.findings if f.category == "secret_assignment"]
    assert findings and all(f.severity == Severity.CRITICAL for f in findings)


@pytest.mark.parametrize(
    "text",
    [
        # A wrapped non-literal value is still not statically a secret.
        "'token' =>\n    $request->bearerToken(),",
        "'password' =>\n    Hash::make($input),",
        ":password =>\n  params[:password]",
        # Wrapped arrow functions stay quiet: the key is not a literal.
        "items.map(token =>\n  token.trim())",
        "const f = token =>\n  'Bearer ' + token",
        "foreach ($tokens as $key =>\n    $token) {}",
    ],
)
def test_wrapped_non_literal_or_arrow_does_not_fire(text: str) -> None:
    result = _result(text)
    assert "[REDACTED:secret_assignment]" not in result.redacted
    assert not result.blocked, [(f.category, f.severity.name) for f in result.findings]


@pytest.mark.parametrize(
    "text",
    [
        'irb> name = "access_token"\n=> "access_token"',
        "[1] pry(main)> x = 'password'\n=> \"password\"",
        "irb> k = 'db_password'\r\n=> \"db_password\"",
        "irb> x = :password\n=> 'Bob'",
        "irb> h = 'password'\n\n=> \"password\"",
    ],
)
def test_repl_result_echo_does_not_fire(text: str) -> None:
    # irb/pry print each result on its own line starting with ``=> `` at
    # column 0. That is not a wrapped hash entry (review P2, #2686).
    result = _result(text)
    assert result.redacted == text
    assert not result.blocked


@pytest.mark.parametrize("indent", [" ", "\t", "        "])
def test_indented_arrow_leading_wrap_still_fires(indent: str) -> None:
    result = _result("'password'\n" + indent + "=> '" + SECRET + "',")
    assert SECRET not in result.redacted
    assert result.blocked


def test_wrapped_entry_keeps_following_entry_readable() -> None:
    out = _redacted(
        "[\n    'password' =>\n        '" + SECRET + "',\n    'name' => 'Bob',\n]"
    )
    assert SECRET not in out
    assert "'name' => 'Bob'" in out
