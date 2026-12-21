"""Glued and camelCase credential names (gptme/gptme-contrib#3560).

``PGPASSWORD``, ``APIKEY`` and JSON keys like ``accessToken`` carry secrets
without the ``_`` separator the snake-case patterns need. Fixtures are synthetic;
``redact()`` is called with ``literals=[]`` so the env layer never participates.
"""

from __future__ import annotations

import pytest
from redact import redact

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
