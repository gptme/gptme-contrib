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
    assert not r.blocked, r.findings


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
