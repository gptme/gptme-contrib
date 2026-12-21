"""gptme/gptme-contrib#3559: a numbered or environment-tagged secret name still leaks."""

import pytest
from redact import redact

V = "Zq8xK2mP9vLw4RtY7nBc"


@pytest.mark.parametrize(
    "name",
    [
        "SECRET_KEY_BASE",
        "OPENAI_API_KEY_2",
        "GITHUB_TOKEN_2",
        "STRIPE_KEY_LIVE",
        "DB_PASSWORD_PROD",
        "AWS_SECRET_ACCESS_KEY_STAGING_2",
    ],
)
def test_suffixed_secret_name_is_redacted(name):
    result = redact(f"{name}={V}")
    assert result.blocked, result
    assert V not in result.redacted


@pytest.mark.parametrize(
    "name",
    ["AWS_ACCESS_KEY_ID", "OAUTH_TOKEN_URL", "DB_PASSWORD_FILE", "SECRET_NAME"],
)
def test_suffix_outside_the_closed_set_is_not_a_secret_name(name):
    assert redact(f"{name}=some-plain-value").redacted == f"{name}=some-plain-value"
