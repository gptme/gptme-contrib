"""Regression tests for PASS suffix and plural secret assignment names (#3422)."""

import pytest
from redact import _SECRET_ENV_RE, redact

SECRET = "abcdefghijklmnop"


@pytest.mark.parametrize(
    "text",
    [
        f"DB_PASS={SECRET}",
        f"db_pass: {SECRET}",
        f"MYSQL_ROOT_PASS={SECRET}",
        f"GITHUB_TOKENS={SECRET}",
        f"ACCESS_TOKENS={SECRET}",
        f"AUTH_TOKENS={SECRET}",
        f"REFRESH_TOKENS={SECRET}",
        f"BOT_TOKENS={SECRET}",
        f"OPENAI_API_KEYS={SECRET}",
        f"SECRET_KEYS={SECRET}",
        f"API_SECRETS={SECRET}",
        f"USER_PASSWORDS={SECRET}",
        f"AWS_CREDENTIALS={SECRET}",
        f"DB_PASS='first'{SECRET}",
        f"GITHUB_TOKENS='first'{SECRET}",
        f"db_pass: |\n  {SECRET}",
        f'{{\\"db_pass\\": \\"{SECRET}\\"}}',
        f"'db_pass' => '{SECRET}'",
        f":api_keys => '{SECRET}'",
    ],
)
def test_pass_suffix_and_plural_assignments_blocked(text):
    result = redact(text, literals=[])
    assert result.blocked
    assert SECRET not in result.redacted
    assert any(f.category == "secret_assignment" for f in result.findings)


@pytest.mark.parametrize(
    "text",
    [
        f"PASS: {SECRET}",
        f"BYPASS={SECRET}",
        f"FIRST_PASS={SECRET}",
        "render_pass = main_pass_node",
        "max_tokens=self.max_tokens",
        "MAX_TOKENS=100000000",
        '"max_tokens": 16384000,',
        "input_tokens = response.usage.input_tokens",
        "num_tokens = len(items)",
        "primary_keys = [1, 2, 3]",
        "cache_keys = object_keys",
        "credentials: same-origin",
        "secrets: SecretsManager",
        f"'keys' => '{SECRET}'",
        f":keys => '{SECRET}'",
        f"'max_tokens' => '{SECRET}'",
        f":primary_keys => '{SECRET}'",
        f"'secrets' => '{SECRET}'",
        f":credentials => '{SECRET}'",
        f"'first_pass' => '{SECRET}'",
    ],
)
def test_non_secret_plurals_and_pass_not_blocked(text):
    result = redact(text, literals=[])
    assert not result.blocked
    assert result.redacted == text


@pytest.mark.parametrize(
    "env_name", ["DB_PASS", "MYSQL_PASS", "DB_PASS_PRIMARY", "SMTP_PASS"]
)
def test_secret_env_re_matches_pass_segment(env_name):
    assert _SECRET_ENV_RE.search(env_name) is not None


@pytest.mark.parametrize(
    "env_name",
    ["BYPASS_HOST", "PASSTHROUGH_URL", "COMPASS_DIR", "FIRST_PASS", "RENDER_PASS"],
)
def test_secret_env_re_ignores_non_secret_pass(env_name):
    assert _SECRET_ENV_RE.search(env_name) is None
