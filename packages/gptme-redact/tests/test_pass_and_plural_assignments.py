"""Regression tests for PASS suffix and plural secret assignment names (#3422)."""

import json
import time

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
        f'{{"passwords": "{SECRET}"}}',
        f'{{\\"passwords\\": \\"{SECRET}\\"}}',
        f"PASSWORDS={SECRET}",
        f"passwds: {SECRET}",
        f"passwords: |\n  {SECRET}",
        f"'passwords' => '{SECRET}'",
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


@pytest.mark.parametrize(
    "text",
    [
        f'"api_keys": [\n  "{SECRET}"\n]',
        f'"api_keys": ["firstsecret", "{SECRET}"]',
        f"API_KEYS = ['{SECRET}', 'secondsecret']",
        f'"api_keys": [\n  "firstsecret",\n  "{SECRET}"',
        f"api_keys:\n  - {SECRET}\n",
        f'api_keys:\n- "firstsecret"\n- {SECRET}\n',
        f'"passwords": ["firstsecret", "{SECRET}"]',
        f"passwords:\n  - firstsecret\n  - {SECRET}\n",
        f"passwords:\n  - 'firstsecret with spaces'\n  - {SECRET}\n",
        f"RABBITMQ_DEFAULT_PASS={SECRET}",
        f"MONGODB_PASS={SECRET}",
        f"POSTGRESQL_PASS={SECRET}",
        "password: SUPER_PASS_2024",
        "password: DB_PASS_2024X",
    ],
)
def test_lists_and_more_pass_names_blocked(text):
    result = redact(text, literals=[])
    assert result.blocked
    for secret in (SECRET, "firstsecret", "secondsecret", "PASS_2024"):
        assert secret not in result.redacted


@pytest.mark.parametrize(
    "text",
    [
        '"api_keys": []',
        '"env_secrets": [\n  "OPENAI_API_KEY",\n  "GITHUB_TOKEN"\n]',
        '"primary_keys": ["user_identifier"]',
        "secrets:\n  - my-app-config\n",
        "api_keys:\n  - name: production\n",
        "api_keys: [\n  OPENAI_API_KEY,\n  GITHUB_TOKEN\n]",
        'api_keys:\n  # "a very long comment that looks like a secret"\n  - short\n',
        "Key: DB_PASS is not set",
        '"passwords": []',
        "passwords: list[str]",
        "passwords = []",
        "for passwords in groups:",
        "Passwords: never commit them",
        "Tips for passwords:\n- Use a password manager\n- Never reuse them\n",
        "## Passwords:\n\n- Rotate every password yearly  # policy\n- Hash them\n",
    ],
)
def test_non_secret_lists_not_blocked(text):
    # Short values may still be masked at HIGH; they must not block.
    assert not redact(text, literals=[]).blocked


@pytest.mark.parametrize(
    "text",
    [
        'api_keys:\n  - "my secret passphrase"\n',
        "api_keys:\n- 'my secret passphrase'\n",
        r'"api_keys": ["abc\"defghijkl", "secondsecret"]',
        'api_keys:\n  - "abc\\"defghijkl"\n',
        f'"api_keys": [\n  "{SECRET}',
        f'"api_keys": [\n  "firstsecret",\n  "{SECRET}',
        f'api_keys:\n  - "{SECRET}',
        f'"aws_s3_2_api_keys": [\n  "{SECRET}"\n]',
        f'"foo_2_secrets": [\n  "{SECRET}"\n]',
        f"api_keys:\n  - {SECRET}  # primary\n",
        f"api_keys:\n  # prod\n  - {SECRET}\n",
        f"api_keys:\n  - firstsecret\n\n  # backup\n  - {SECRET}  # secondary\n",
        f"api_keys:  # prod keys\n  - {SECRET}\n",
        f"api_keys: [{SECRET}, secondsecret]",
        f'api_keys: ["firstsecret", {SECRET}]',
        f'API_KEYS = [\n  # prod\n  "{SECRET}",\n]',
        'API_KEYS = [\n  "firstsecret",  # prod\n  "secondsecret",\n]',
        f'API_KEYS = [\n  "{SECRET}"  # prod\n]',
        "db_passwords:\n  - p@ss#word1234\n",
        "db_passwords:\n  - abcd]efghijkl\n",
        "db_passwords:\n  - p@ss#word1234  # prod\n",
    ],
)
def test_quoted_escaped_and_truncated_lists_blocked(text):
    result = redact(text, literals=[])
    assert result.blocked
    for secret in (
        SECRET,
        "secret passphrase",
        "defghijkl",
        "secondsecret",
        "p@ss#word1234",
        "abcd]efghijkl",
    ):
        assert secret not in result.redacted


def test_flow_list_comment_only_not_treated_as_secret():
    text = 'API_KEYS = [\n  # production_placeholder_comment\n  "abc",\n]'
    result = redact(text, literals=[])
    assert not result.blocked


@pytest.mark.parametrize(
    "text",
    [
        "db_passwords:\n  - correct horse battery staple\n",
        "db_passwords:\n  - hunter2's-long-pass\n",
        "db_passwords:\n  - firstsecret\n  - correct horse battery staple  # prod\n",
        json.dumps({"o": json.dumps({"api_keys": [SECRET, "secondsecret"]})}),
        json.dumps({"o": json.dumps({"api_keys": [SECRET]}, indent=2)}),
        json.dumps({"p": json.dumps({"o": json.dumps({"api_keys": [SECRET]})})}),
        json.dumps({"o": json.dumps({"api_keys": [SECRET]})})[:-8],
        f"api_keys: [ab]{SECRET}",
    ],
)
def test_spaced_yaml_and_escaped_json_lists_blocked(text):
    result = redact(text, literals=[])
    assert result.blocked
    for secret in (SECRET[:10], "secondsecret", "battery staple", "long-pass"):
        assert secret not in result.redacted


@pytest.mark.parametrize(
    "text",
    [
        '"env_secrets": ["OPENAI_API_KEY", "GITHUB_TOKEN"]',
        "api_keys: [OPENAI_API_KEY, GITHUB_TOKEN]\n",
        '{"env_secrets": ["OPENAI_API_KEY"], "a": 1}',
        json.dumps({"o": json.dumps({"env_secrets": ["OPENAI_API_KEY"]})}),
    ],
)
def test_one_line_variable_name_lists_not_blocked(text):
    result = redact(text, literals=[])
    assert not result.blocked
    assert result.redacted == text


def test_comment_divider_in_flow_list_does_not_backtrack():
    # Exponential before: each extra "#" doubled the running time.
    text = "API_KEYS = [\n" + "#" * 5000 + "\n{}]"
    start = time.monotonic()
    redact(text, literals=[])
    assert time.monotonic() - start < 5


@pytest.mark.parametrize(
    "text",
    [
        "def load(api_keys: list[str]) -> None:",
        "def load(access_tokens: List[str]) -> None:",
        "api_keys: dict[str, str]",
        "access_tokens: Optional[list[str]]",
        "function load(api_keys: string[]) {",
        "interface Cfg { api_keys: string[]; }",
        "api_keys: Array<string>;",
        "api_keys: Record<string, string>",
        "api_keys: list[str]|None",
        "def load(api_keys: dict[str,Token]) -> None:",
        "api_keys: Record<string,Token>",
        "def f(api_keys: list[str]):\n    token: Union[str,Token] = None",
    ],
)
def test_plural_type_annotations_not_blocked(text):
    result = redact(text, literals=[])
    assert not result.blocked


@pytest.mark.parametrize(
    "text",
    [
        "API_KEYS=list[str]",
        'api_keys: "list[str]"',
        f"api_keys: list[str]{SECRET}",
    ],
)
def test_type_like_tight_or_quoted_or_suffixed_values_still_blocked(text):
    result = redact(text, literals=[])
    assert result.blocked


@pytest.mark.parametrize(
    "text",
    [
        "API_KEYS=[],AUTH_TOKEN=abcdefghijklmnop",
        "api_keys=[],token=abcdefghijklmnop",
        "--set db_passwords=[],admin_password=abcdefghijklmnop",
        "GITHUB_TOKENS=[],SECRET=abcdefghijklmnop",
        "API_KEYS=[x],AUTH_TOKEN=abcdefghijklmnop",
        "api_keys=[];token=abcdefghijklmnop",
        "api_keys=[],db_passwords=[],token=abcdefghijklmnop",
        "api_keys: list[str],password: abcdefghijklmnop",
        "db_passwords: [a,b]&admin_password: abcdefghijklmnop",
        '{"api_keys":[],"db_passwords":"abcdefghijklmnop"}',
        "{'api_keys':[],'db_passwords':'abcdefghijklmnop'}",
        '{"api_keys": [], "db_passwords": "abcdefghijklmnop"}',
        "api_keys=[],token=abcdefghijklmnop,password=qrstuvwxyzabcdef",
        "api_keys=[a,b],token=abcdefghijklmnop",
        # A quoted key may put its ':' on the next line.
        '"api_keys"\n: []-token: abcdefghijklmnop',
        '"api_keys"\n: []#token=abcdefghijklmnop',
        '"api_keys"\r\n  : []-"token": "abcdefghijklmnop"',
        "'api_keys' \n:\n[x]#AUTH_TOKEN=abcdefghijklmnop",
    ],
)
def test_assignment_joined_to_harmless_list_is_masked(text: str) -> None:
    result = redact(text, literals=[])
    assert "abcdefghijklmnop" not in result.redacted
    assert "qrstuvwxyzabcdef" not in result.redacted
    assert result.blocked


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize("whitespace", ["\n", "\r\n  ", " \t\r"])
@pytest.mark.parametrize("name", ["db_passwords", "auth_token"])
@pytest.mark.parametrize("joiner", [",", ";"])
def test_multiline_quoted_assignment_after_harmless_list_is_masked(
    quote: str, whitespace: str, name: str, joiner: str
) -> None:
    # Includes the review's exact input: {"api_keys":[],"db_passwords"\n:...}.
    text = (
        '{"api_keys":[]'
        f"{joiner}{quote}{name}{quote}{whitespace}:{quote}{SECRET}{quote}"
        "}"
    )
    result = redact(text, literals=[])
    assert SECRET not in result.redacted
    assert result.blocked
    assert any(f.category == "secret_assignment" for f in result.findings)


@pytest.mark.parametrize(
    "unit", ["api_keys=[]", "api_keys=[],", "api_keys=[],token=a,"]
)
def test_long_joined_plural_run_is_not_quadratic(unit: str) -> None:
    start = time.perf_counter()
    redact(unit * 5000, literals=[])
    assert time.perf_counter() - start < 1.0
