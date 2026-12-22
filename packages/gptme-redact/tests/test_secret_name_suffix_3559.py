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


# The PHP hash-rocket and Ruby symbol key forms build their key from
# ``_SECRET_NAME_BODY``; without the suffix they leak a suffixed name (review P2).
@pytest.mark.parametrize(
    "text",
    [
        "'secret_key_base' => 'abc123def456ghi'",
        ':secret_key_base => "abc123def456ghi"',
        "'api_key_2' => 'abc123def456ghi'",
        ":stripe_key_live => 'abc123def456ghi'",
    ],
)
def test_suffixed_name_in_hash_rocket_is_redacted(text):
    result = redact(text)
    assert result.blocked, result
    assert "abc123def456ghi" not in result.redacted


# A suffixed plural name reaches the list patterns only if
# ``_PLURAL_SECRET_NAME`` carries the suffix too (review P2).
def test_suffixed_plural_yaml_sequence_is_redacted():
    result = redact("DB_PASSWORDS_PROD:\n  - aaaaaaaaaaaa\n  - bbbbbbbbbbbb")
    assert result.blocked, result
    assert "aaaaaaaaaaaa" not in result.redacted
    assert "bbbbbbbbbbbb" not in result.redacted


def test_suffixed_plural_flow_list_redacts_every_item():
    result = redact('API_KEYS_PROD = ["firstsecretAAAA", "secondsecretBBBB"]')
    assert result.blocked, result
    assert "firstsecretAAAA" not in result.redacted
    assert "secondsecretBBBB" not in result.redacted


def test_suffixed_plural_name_list_is_not_a_secret():
    text = 'API_KEYS_PROD = ["FIRST_KEY", "SECOND_KEY"]'
    assert redact(text).redacted == text
