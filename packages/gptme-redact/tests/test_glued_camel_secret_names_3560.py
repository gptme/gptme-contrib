"""Glued and camelCase credential names (gptme/gptme-contrib#3560).

``PGPASSWORD``, ``APIKEY`` and JSON keys like ``accessToken`` carry secrets
without the ``_`` separator the snake-case patterns need. Fixtures are synthetic;
``redact()`` is called with ``literals=[]`` so the env layer never participates.
"""

from __future__ import annotations

import pytest
from redact import _secret_env_items, redact

SECRET = "Zq8xK2mP9vLw4RtY7nBc"


@pytest.mark.parametrize(
    "text",
    [
        f"export PGPASSWORD={SECRET}",
        f"APIKEY={SECRET}",
        f"STRIPE_APIKEY={SECRET}",
        f"MYSQL_PWD={SECRET}",
        f"GPG_PASSPHRASE={SECRET}",
        f"passphrase: {SECRET}",
        f'"accessToken": "{SECRET}"',
        f'"refreshToken": "{SECRET}"',
        f'"clientSecret": "{SECRET}"',
        f'{{"authToken":"{SECRET}"}}',
        f"apiKey: {SECRET}",
        f"privateKey={SECRET}",
    ],
)
def test_glued_and_camelcase_credential_names_are_masked(text: str):
    r = redact(text, [])
    assert r.blocked, text
    assert SECRET not in r.redacted


@pytest.mark.parametrize(
    "text",
    [
        f'"cacheKey": "{SECRET}"',
        f'"sortKey": "{SECRET}"',
        f'"primaryKey": "{SECRET}"',
        f"authorKey={SECRET}",
        # PWD is the working directory, not a password.
        f"PWD={SECRET}",
        f"OLDPWD=/home/user/{SECRET}",
        f"PASSPHRASE_FILE=/run/secrets/{SECRET}",
    ],
)
def test_non_credential_names_stay_unflagged(text: str):
    r = redact(text, [])
    # No secret_assignment finding at all: a HIGH hit would also leave
    # ``blocked`` False, so asserting only ``not r.blocked`` could not tell the
    # two apart. Other layers (e.g. the home-path rule on OLDPWD) may still fire.
    assert not [f for f in r.findings if f.category == "secret_assignment"], r.findings


# Ordinary source excerpts assign credential-named variables from other code.
# Glued/camelCase names made these match the (IGNORECASE) assignment patterns,
# so a quoted source line fail-closed the whole export: still masked, but a
# HIGH finding, not a CRITICAL block (gptme/gptme-contrib#3627 review).
@pytest.mark.parametrize(
    "text",
    [
        "const accessToken = response.data.accessToken;",
        "const accessToken=response.data.accessToken;",
        "const clientSecret = config.clientSecret;",
        "apiKey: process.env.OPENAI_API_KEY",
        "apiKey: process.env.OPENAI_API_KEY,",
        "  apiKey: process.env.OPENAI_API_KEY,",
        "refreshToken = localStorage.getItem('refreshToken')",
        'PASSWORD = os.environ["PASSWORD"]',
        "password = getUserPassword()",
    ],
)
def test_code_expressions_are_masked_not_blocked(text: str):
    r = redact(text, [])
    assert not r.blocked, r.findings
    assert r.findings, text
    assert all(f.severity.name == "HIGH" for f in r.findings), r.findings


def test_glued_env_names_reach_the_env_layer():
    """Layer 1 must agree with the layer-2 glued pattern (#3560 review)."""
    env = {
        "GPG_PASSPHRASE": SECRET,
        "MYSQL_PWD": SECRET,
        "PASSPHRASE": SECRET,
        # A path, not a secret: must not join the literal set.
        "PASSPHRASE_FILE": "/run/secrets/passphrase",
    }
    names = {name for name, _ in _secret_env_items(env)}
    assert names == {"GPG_PASSPHRASE", "MYSQL_PWD", "PASSPHRASE"}, names


# A credential is not a code expression just because it contains a bracket or
# paren: these are real passwords and must stay fail-closed (P1 on the #3627
# in-band review).
@pytest.mark.parametrize(
    "text",
    [
        "PASSWORD = Zq8xK2mP(v)Lw4RtY7nBc",
        # An explicitly quoted value is a literal, not a code expression: the
        # parens are password characters (P1 on the #3627 in-band review).
        'PASSWORD="Zq8xK2mP(v)"',
        "PASSWORD='Zq8xK2mP(v)'",
        '"PASSWORD": "Zq8xK2mP(v)"',
        'apiKey: "Zq8xK2mP(v)"',
        "PASSWORD = a[b]c{d}",
        "PASSWORD = abc('def",
        "apiKey: Zq8xK2mP(v)Lw4RtY7nBc",
        # Tight env assignment stays CRITICAL: a two-word dotted value is not a
        # member path (in-band review P2).
        "APIKEY=client.secret",
        # A tight password that ends in a paren group is not a bare call
        # (P1 on the #3627 in-band review, afd5f7c5f).
        "DB_PASSWORD=Zq8xK2mP(v)",
        "API_KEY=s3cr3t(2024)",
        "export PGPASSWORD=Zq8xK2mP(v)",
        # Padding does not make a call: a bare call needs empty arguments.
        "DB_PASSWORD = Zq8xK2mP(v)",
        "PASSWORD = foo(bar);",
        # Escaped JSON has no ``quote`` group but is still a quoted literal.
        r"{\"PASSWORD\": \"Zq8xK2mP(v)\"}",
        r"{\"PASSWORD\": \"response.data.accessToken\"}",
        # Suffixed MYSQL_PWD agrees with the env layer (in-band review P2).
        f"FOO_MYSQL_PWD={SECRET}",
        f"export FOO_MYSQL_PWD={SECRET}",
    ],
)
def test_credentials_with_brackets_still_block(text: str):
    r = redact(text, [])
    assert r.blocked, r.findings
