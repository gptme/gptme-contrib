"""Space-separated command-line secrets (gptme/gptme-contrib#3561)."""

import time

import pytest
from redact import Severity, redact

V = "Zq8xK2mP9vLw4RtY7nBc"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"mysql -u root --password {V}",
            "mysql -u root --password [REDACTED:cli_flag_secret]",
        ),
        (
            f"docker login -u me -p {V}",
            "docker login -u me -p [REDACTED:cli_flag_secret]",
        ),
        (
            f"gh auth login --token {V}",
            "gh auth login --token [REDACTED:cli_flag_secret]",
        ),
        (
            "curl -u admin:SuperSecretPw1 https://x.example.com/api",
            "curl -u admin:[REDACTED:cli_flag_secret] https://x.example.com/api",
        ),
        (
            'curl -s --user "admin:Pass word1" https://x',
            'curl -s --user "admin:[REDACTED:cli_flag_secret]" https://x',
        ),
        (
            "sshpass -p SuperSecretPw1 ssh host",
            "sshpass -p [REDACTED:cli_flag_secret] ssh host",
        ),
        (
            f"redis-cli -h h -a {V} ping",
            "redis-cli -h h -a [REDACTED:cli_flag_secret] ping",
        ),
        # Single quotes do not expand, so the value is a literal.
        ("app --password '$PASSWORD'", "app --password '[REDACTED:cli_flag_secret]'"),
        # A literal inside a GitHub Actions expression is a credential, not a
        # reference to the secret store.
        (
            "app --password ${{ 'Zq8xK2mP9vLw4RtY7nBc' }}",
            "app --password [REDACTED:cli_flag_secret]",
        ),
        (f"mysql -uroot -p{V} db", "mysql -uroot -p[REDACTED:cli_flag_secret] db"),
        # An attached password may start with a literal ``\t``; the JSON
        # tab-indent guard must only reject a tab after a continuation
        # (gptme/gptme-contrib#3711).
        (
            f"mysql -u root -p\\t{V} db",
            "mysql -u root -p[REDACTED:cli_flag_secret] db",
        ),
        (
            "app --db-password 'my secret pw' --verbose",
            "app --db-password '[REDACTED:cli_flag_secret]' --verbose",
        ),
        (
            'curl "https://api.example.com/x?a=1&b=2" -u admin:SuperSecretPw1',
            'curl "https://api.example.com/x?a=1&b=2" -u admin:[REDACTED:cli_flag_secret]',
        ),
        (
            "curl -H 'Content-Type: text/html; charset=utf-8' -u admin:SuperSecretPw1 x",
            "curl -H 'Content-Type: text/html; charset=utf-8' -u admin:[REDACTED:cli_flag_secret] x",
        ),
        (
            'curl -d \'{"q": "' + "x" * 500 + "\"}' -u admin:SuperSecretPw1 x",
            'curl -d \'{"q": "'
            + "x" * 500
            + "\"}' -u admin:[REDACTED:cli_flag_secret] x",
        ),
        (
            "sshpass -v -f pw.txt -p SuperSecretPw1 ssh -p 22 h",
            "sshpass -v -f pw.txt -p [REDACTED:cli_flag_secret] ssh -p 22 h",
        ),
        (
            "app --password \"$PREFIX\"'Zq8xK2mP9vLw4' --x",
            "app --password [REDACTED:cli_flag_secret] --x",
        ),
        (
            f"python train.py --wandb_api_key {V}",
            "python train.py --wandb_api_key [REDACTED:cli_flag_secret]",
        ),
        (f"app --db_password {V}", "app --db_password [REDACTED:cli_flag_secret]"),
        # A ``${VAR:-default}`` word is a real literal default, not a fetch.
        (
            'gh auth login --token "${GH_TOKEN:-Hunter2024x}"',
            'gh auth login --token "[REDACTED:cli_flag_secret]"',
        ),
        ('app --password Zq8x"K2mP9vLw4"', "app --password [REDACTED:cli_flag_secret]"),
        ('curl -u admin:pa"ss"word1 x', "curl -u admin:[REDACTED:cli_flag_secret] x"),
        (
            "curl https://api.example.com/x?ids=1,2 -u admin:SuperSecretPw1",
            "curl https://api.example.com/x?ids=1,2 -u admin:[REDACTED:cli_flag_secret]",
        ),
        (
            "curl -H Accept:application/json,text/plain -u admin:SuperSecretPw1 x",
            "curl -H Accept:application/json,text/plain -u admin:[REDACTED:cli_flag_secret] x",
        ),
        (
            "docker login --foo a,b -p SuperSecretPw1 ghcr.io",
            "docker login --foo a,b -p [REDACTED:cli_flag_secret] ghcr.io",
        ),
        (
            "curl -A 'curl/8' -u admin:SuperSecretPw1 x",
            "curl -A 'curl/8' -u admin:[REDACTED:cli_flag_secret] x",
        ),
        (
            "curl x | curl -u admin:SuperSecretPw1 y",
            "curl x | curl -u admin:[REDACTED:cli_flag_secret] y",
        ),
        (
            f"tool --client-secret {V} --api-key {V}",
            "tool --client-secret [REDACTED:cli_flag_secret] --api-key [REDACTED:cli_flag_secret]",
        ),
        # Credential shapes that the prose check used to swallow: a digit-free
        # bounded metavar/lowercase word is prose, anything else is a secret.
        (
            "app --token J5K8Q2W9R4T7Y1U3X6",
            "app --token [REDACTED:cli_flag_secret]",
        ),
        (
            "app --password correcthorsebatterystaple",
            "app --password [REDACTED:cli_flag_secret]",
        ),
        # Tokenizer exclusion is the whole segment (``sep-token``), not a
        # prefix of a later word: ``--separator-token`` is a credential flag.
        (
            "train.py --separator-token abcDEF123",
            "train.py --separator-token [REDACTED:cli_flag_secret]",
        ),
        (
            "train.py --boson-token abcDEF123",
            "train.py --boson-token [REDACTED:cli_flag_secret]",
        ),
        # A substitution prefix plus a literal suffix is not a pure fetch.
        (
            'app --password "$(gh auth token)correcthorsebatterystaple"',
            'app --password "[REDACTED:cli_flag_secret]"',
        ),
        # Backslash-escaped space is one shell word.
        (
            r"app --password FirstHalf9\ SecondHalf7",
            "app --password [REDACTED:cli_flag_secret]",
        ),
        # curl --next starts another transfer; its -u is a second credential.
        (
            "curl -u a:FirstPassword9 --next -u b:SecondPassword8 https://x",
            "curl -u a:[REDACTED:cli_flag_secret] --next -u b:[REDACTED:cli_flag_secret] https://x",
        ),
        # Substitution plus a quoted suffix is one shell word.
        (
            "app --password $(gh auth token)'LiteralSuffix9'",
            "app --password [REDACTED:cli_flag_secret]",
        ),
        # Quoted curl user:pass plus an adjacent fragment.
        (
            """curl -u "admin:FirstHalf9"'SecondHalf7' https://x""",
            'curl -u "admin:[REDACTED:cli_flag_secret] https://x',
        ),
    ],
)
def test_cli_flag_secret_is_masked_and_blocks(text: str, expected: str) -> None:
    result = redact(text)
    assert result.redacted == expected
    assert result.blocked
    assert V not in result.redacted
    assert "SuperSecretPw1" not in result.redacted


@pytest.mark.parametrize(
    "text",
    [
        "mysql -u root -p db",  # -p with a space prompts; "db" is the database
        "curl -u admin https://x.example.com",  # no colon: curl prompts
        "curl -u https://example.com",  # a URL argument, not user:pass
        "curl --user https://example.com",
        "docker login --password-stdin",
        "gh auth login --with-token < token.txt",
        "app --token-file /run/secrets/t",
        "llm --max-tokens 4096",
        "app --token --verbose",
        "app --no-password x",
        "app --no_password x",
        "llm --max_tokens 4096",
        "docker run -p 8080:80 img",
        "ssh -p 2222 host",
        "sshpass -e ssh -p 2222 user@host",  # -p belongs to ssh
        "sshpass -f pw.txt ssh -p 2222 host",
        "docker buildx build --secret id=npmrc,src=.npmrc .",  # a reference
        "docker service create --secret my_db_password_ref img",
        # Tokenizer knobs, not credentials: masking these blocked benign
        # training commands.
        'train.py --pad-token "<pad>"',
        'train.py --eos_token "</s>"',
        'train.py --bos-token "<s>"',
        'train.py --unk_token "<unk>"',
        'train.py --sep-token "<sep>"',
        # Pagination / idempotency cursors are opaque values, not credentials.
        "aws s3api list-objects-v2 --bucket b --starting-token eyJNYXJrZXIiOiBudWxs",
        "aws ec2 run-instances --client-token abc123def456 --image-id ami-1",
        "aws dynamodb scan --table-name t --next-token abc123def456ghi",
        "gcloud compute instances list --page-token abc123def456ghi",
        # A command name earlier in prose must not anchor to a later,
        # unrelated command's flag (-u is a UID, -p a port).
        "Install curl, then run `docker run -u 1000:1000 app`",
        "After docker login ghcr.io, start it with docker run -p 8080:80 img",
        "curl is installed; docker run -u 1000:1000 app",
        "curl it and then docker run -u 1000:1000 app",
    ],
)
def test_non_secret_flags_are_untouched(text: str) -> None:
    result = redact(text)
    assert result.redacted == text
    assert not result.findings


@pytest.mark.parametrize(
    "text",
    [
        'gh auth login --token "$GH_TOKEN"',
        "app --password ${DB_PASSWORD}",
        'gh auth login --token "$(gh auth token)"',
        # The unquoted form is now masked too (it used to leak untouched).
        "gh auth login --token $(gh auth token)",
        # A substitution that only fetches a variable holds no literal, so the
        # unambiguous short flags do not block either.
        'sshpass -p "$(echo $PW)" ssh h',
        'docker login -p "$DOCKER_PASSWORD"',
        "use the --password flag",
        "the --password argument is required",
        "  --password PASSWORD   Database password",
        'gh auth login --token "$(cat ~/.config/gh/token)"',
        # Positional parameters and operator expansions with no literal word
        # (wrapper scripts, CI snippets).
        'mysql --password "$1"',
        'run.sh --token "$@"',
        'gh auth login --token "${GH_TOKEN:-}"',
        # A whole command substitution is masked but never blocks: the value's
        # shape cannot reliably separate a fetch from a literal, and the AWS
        # region/service words made canonical login commands fail closed.
        "app --password $(echo Zq8xK2mP9vLw4RtY7nBc)",
        "app --password `echo Zq8xK2mP9vLw4RtY7nBc`",
        'app --password "$(echo correcthorsebatterystaple)"',
        "app --password $(echo correcthorsebatterystaple)",
        'app --password "$(echo Zq8xK2mP9vLw4RtY7nBc)"',
        'sshpass -p "$(echo Pa55w0rd99)" ssh h',
        "app --password $(printf %s Hunter2024x)",
        'docker login -p "$(echo Pa55w0rd99)"',
        # Regression for the P1: a canonical ECR login fetches the password and
        # names the region; neither is a literal to block on.
        'docker login -u AWS -p "$(aws ecr get-login-password --region us-east-1)" 1234.dkr.ecr.us-east-1.amazonaws.com',
        # GitHub Actions expressions name a secret store entry, not a literal.
        "docker login -u x -p ${{ secrets.DOCKER_PASSWORD }}",
        'gh auth login --token "${{ secrets.GH_TOKEN }}"',
        "app --password ${{ secrets.DB_PASSWORD }}",
        # One level of nested parentheses in a substitution is still one word.
        "app --password $(cat $(echo Zq8xK2mP9vLw4RtY7nBc))",
        'app --password "$(cat $(echo Zq8xK2mP9vLw4RtY7nBc))"',
        # curl -u: a substitution or a double-quoted variable in the password.
        "curl -u admin:$(pass show api) https://x.example.com",
        'curl -u admin:"$TOKEN" https://x.example.com',
        'curl --user admin:"$(pass show api)" https://x.example.com',
        'app --password "$(aws secretsmanager get-secret-value --secret-id db --query SecretString --output text)"',
    ],
)
def test_variable_or_prose_value_is_masked_without_blocking(text: str) -> None:
    result = redact(text)
    assert "[REDACTED:cli_flag_secret]" in result.redacted
    assert not result.blocked
    assert {f.severity for f in result.findings} == {Severity.HIGH}


def test_curl_after_prose_mention_still_finds_its_own_flag() -> None:
    # The URL path ``/run`` and a comma inside quotes are not command breaks.
    result = redact("curl -s https://x.example.com/run -u admin:SuperSecretPw1 y")
    assert result.blocked
    assert "SuperSecretPw1" not in result.redacted
    result = redact("curl -H 'Accept: a, b' -u admin:SuperSecretPw1 y")
    assert result.blocked
    assert "SuperSecretPw1" not in result.redacted


def test_equals_form_keeps_assignment_category() -> None:
    assert (
        redact(f"--password={V}").redacted == "--password=[REDACTED:secret_assignment]"
    )


def test_high_cli_flag_preview_is_fully_masked() -> None:
    result = redact("app --password abracadabra")
    assert not result.blocked
    assert result.findings
    assert {f.category for f in result.findings} == {"cli_flag_secret"}
    assert all(f.preview == "****" for f in result.findings)
    assert "abra" not in str(result.to_dict())


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("curl '" * 40000, None),
        ('curl "' * 40000, None),
        ("curl " * 40000, None),
        # Many command names followed by a flag, so the quote-aware gap in
        # _same_command(_CURL) is actually driven by the repetition. The
        # secret must still be matched: a regex that fails open would be
        # trivially fast and used to pass this test.
        (("curl -s 'x' " * 20000) + "-u admin:SuperSecretPw1", "SuperSecretPw1"),
        ("sshpass -f " * 30000, None),
        ("--token " + "a'b'" * 50000 + "`", None),
        # An escaped space ends no flag gap for the multi-fragment word, which
        # fails on the long escaped run (gptme/gptme-contrib#3713).
        ("mysql" + " -p\\" * 30000, None),
        ("mysql" + " -p'\\" * 30000, None),
        ("mysql" + ' -p"\\' * 30000, None),
        ("mysql" + " -p${{\\" * 30000, None),
        # A backslash before a command name must not hide the name from the
        # gap: each ``\\mysql`` is its own attempt (review of gptme-contrib#3715).
        ("mysql" + " \\mysql" * 30000, None),
        ("mysqldump" + " \\mariadb" * 30000, None),
    ],
)
def test_many_command_names_stay_linear(text: str, secret: str | None) -> None:
    start = time.monotonic()
    result = redact(text)
    assert time.monotonic() - start < 5
    if secret is not None:
        assert secret not in result.redacted
        assert result.blocked
        assert "[REDACTED:cli_flag_secret]" in result.redacted


# JSON-escaped quotes (gptme/gptme-contrib#3709): a command inside a JSON string
# is the main transcript format, so ``\"`` must open and close a quoted value.
@pytest.mark.parametrize(
    ("text", "expected", "blocked"),
    [
        # A variable reference stays masked-but-not-blocked, as in plain shell.
        (
            '{"cmd": "gh auth login --token \\"$GH_TOKEN\\""}',
            '{"cmd": "gh auth login --token \\"[REDACTED:cli_flag_secret]\\""}',
            False,
        ),
        # A quoted multi-word value is masked whole, not just its first word.
        (
            '{"cmd": "x --password \\"my secret pw\\""}',
            '{"cmd": "x --password \\"[REDACTED:cli_flag_secret]\\""}',
            True,
        ),
        (
            f'{{"cmd": "docker login -u me -p \\"{V}\\" reg"}}',
            '{"cmd": "docker login -u me -p \\"[REDACTED:cli_flag_secret]\\" reg"}',
            True,
        ),
        # An escaped backslash inside the value does not end it.
        (
            '{"cmd": "x --password \\"a\\\\\\\\b c\\" y"}',
            '{"cmd": "x --password \\"[REDACTED:cli_flag_secret]\\" y"}',
            True,
        ),
    ],
)
def test_json_escaped_quoted_value(text: str, expected: str, blocked: bool) -> None:
    result = redact(text)
    assert result.redacted == expected
    assert result.blocked is blocked
    if not blocked:
        assert {f.severity for f in result.findings} == {Severity.HIGH}


@pytest.mark.parametrize("opener", ['\\"'])
def test_quoted_curl_user_stops_at_the_json_strings_end(opener: str) -> None:
    # A raw ``"`` ends the JSON string, so an unterminated quoted user cannot run
    # into the next field for its colon (gptme/gptme-contrib#3710 review).
    text = '{"cmd": "curl -u ' + opener + 'admin", "out": "Error: x"}'
    result = redact(text)
    assert result.redacted == text
    assert not result.blocked
    # A user that does close still masks its password.
    closer = opener
    real = redact('{"cmd": "curl -u ' + opener + "admin:" + V + closer + ' url"}')
    assert V not in real.redacted
    assert real.blocked


def test_single_quoted_curl_user_may_contain_a_double_quote() -> None:
    # ``'..'`` is a shell quote, so ``"`` is a legal user character; the password
    # must still be masked (review finding on gptme/gptme-contrib#3731).
    for text in (
        "curl -u 'a\"b:" + V + "' https://x",
        '{"cmd": "curl -u \'a\\"b:' + V + "' https://x\"}",
    ):
        result = redact(text)
        assert V not in result.redacted, text
        assert result.blocked, text


def test_json_escaped_quote_unterminated_masks_to_end_of_line() -> None:
    result = redact('{"cmd": "x --password \\"my secret pw')
    assert result.redacted == '{"cmd": "x --password \\"[REDACTED:cli_flag_secret]'
    assert result.blocked


def test_json_escaped_quotes_stay_linear() -> None:
    start = time.monotonic()
    for text in (
        "--token " + '\\"a ' * 50000,
        '--token \\" ' + "\\\\" * 50000,
        # A run that fails to close forces the matcher to re-partition it.
        '--token \\" ' + "\\\\" * 50000 + "x\\",
    ):
        # Masking proves the jq branch matched; a fail-open regex is also fast.
        assert "[REDACTED:cli_flag_secret]" in redact(text).redacted
    assert time.monotonic() - start < 5


# Shell-escaped quotes inside a JSON-escaped quoted value: the JSON form of
# shell ``\"`` is ``\\\"`` and of shell ``\\`` is ``\\\\``.
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            '{"cmd": "x --password \\"pa\\\\\\"ss word\\" y"}',
            '{"cmd": "x --password \\"[REDACTED:cli_flag_secret]\\" y"}',
        ),
        (
            '{"cmd": "x --password \\"pa\\\\\\\\\\" y"}',
            '{"cmd": "x --password \\"[REDACTED:cli_flag_secret]\\" y"}',
        ),
    ],
)
def test_json_escaped_quote_with_shell_escapes(text: str, expected: str) -> None:
    result = redact(text)
    assert result.redacted == expected
    assert result.blocked


def test_json_escaped_quoted_curl_user() -> None:
    result = redact('{"cmd": "curl -u \\"admin:Pass word1\\" https://x"}')
    assert result.redacted == (
        '{"cmd": "curl -u \\"admin:[REDACTED:cli_flag_secret]\\" https://x"}'
    )
    assert result.blocked


def test_json_escaped_curl_user_does_not_swallow_next_json_field() -> None:
    result = redact('{"cmd": "curl -u \\"admin:$TOKEN\\"", "out": "ok"}')
    assert result.redacted == (
        '{"cmd": "curl -u \\"admin:[REDACTED:cli_flag_secret]\\"", "out": "ok"}'
    )
    assert not result.blocked


# The sibling ``_CLI_WORD`` patterns (``--flag`` and ``docker login -p``) used to
# match ``\\"$TOKEN\\"`` as an unquoted run and then fragment-join the JSON
# string's own closing quote into the next field.
@pytest.mark.parametrize(
    ("text", "expected", "blocked"),
    [
        (
            '{"cmd": "gh auth login --token \\"$GH_TOKEN\\"", "output": "Logged in as me"}',
            '{"cmd": "gh auth login --token \\"[REDACTED:cli_flag_secret]\\"", "output": "Logged in as me"}',
            False,
        ),
        (
            '{"cmd": "gh auth login --token \\"abcdefgh12345678\\"", "output": "Logged in as me"}',
            '{"cmd": "gh auth login --token \\"[REDACTED:cli_flag_secret]\\"", "output": "Logged in as me"}',
            True,
        ),
        (
            '{"cmd": "docker login -u me -p \\"$PW\\"", "output": "Login Succeeded ok"}',
            '{"cmd": "docker login -u me -p \\"[REDACTED:cli_flag_secret]\\"", "output": "Login Succeeded ok"}',
            False,
        ),
    ],
)
def test_json_escaped_word_does_not_swallow_next_json_field(
    text: str, expected: str, blocked: bool
) -> None:
    result = redact(text)
    assert result.redacted == expected
    assert result.blocked is blocked


# A shell word of adjacent fragments (``"pre""Secret"``, ``"pre"'Secret'``)
# keeps its tail when only the first JSON-escaped quoted fragment is masked.
@pytest.mark.parametrize(
    "text",
    [
        '{"cmd": "x --password \\"pre\\"\\"Zq8xK2mP9vLw4RtY7nBc\\"", "o": "ok"}',
        '{"cmd": "x --password \\"pre\\"\'Zq8xK2mP9vLw4RtY7nBc\'", "o": "ok"}',
        '{"cmd": "docker login -p \\"pre\\"\\"Zq8xK2mP9vLw4RtY7nBc\\"", "o": "ok"}',
        '{"cmd": "curl -u \\"admin:pre\\"\\"Zq8xK2mP9vLw4RtY7nBc\\"", "o": "ok"}',
        '{"cmd": "curl -u \\"admin:pre\\"\'Zq8xK2mP9vLw4RtY7nBc\'", "o": "ok"}',
        # A multi-line command: the JSON ``\n`` after the word is not a fragment.
        '{"cmd": "docker login -p \\"pre\\"\'Zq8xK2mP9vLw4RtY7nBc\'\\ndocker push x", "o": "ok"}',
    ],
)
def test_json_escaped_adjacent_fragments_are_masked_whole(text: str) -> None:
    result = redact(text)
    assert "Zq8xK2mP9vLw4RtY7nBc" not in result.redacted
    assert result.blocked
    assert result.redacted.endswith('", "o": "ok"}')


# A raw ``"`` ends the JSON string: an unterminated ``\"`` value is masked up to
# it and does not run on into later fields.
def test_json_escaped_quote_unterminated_stops_at_json_string_end() -> None:
    result = redact('{"cmd": "x --password \\"my secret pw", "note": "see \\"x\\""}')
    assert result.redacted == (
        '{"cmd": "x --password \\"[REDACTED:cli_flag_secret]", "note": "see \\"x\\""}'
    )
    assert result.blocked


def test_short_flag_after_escaped_space_is_still_masked() -> None:
    # The escape-aware gap only applies to the multi-fragment word pattern;
    # the single-fragment one still masks a ``-p`` after an escaped space.
    result = redact("mysql foo\\ -pSecretPw9x")
    assert result.blocked
    assert "SecretPw9x" not in result.redacted


@pytest.mark.parametrize(
    "text",
    [
        r'{"cmd": "mysql --password \"\" db"}',
        r'{"cmd": "app --token \"\""}',
        r'{"cmd": "app --token \"\"; ls"}',
        r'{"cmd": "docker login -u bob -p \"\" ghcr.io"}',
        r"app --token \"\"",
    ],
)
def test_empty_json_escaped_value_is_not_a_secret(text: str) -> None:
    # Same as plain ``--password "" db`` (gptme/gptme-contrib#3901).
    result = redact(text)
    assert result.redacted == text
    assert result.findings == []


@pytest.mark.parametrize(
    "text",
    [
        r'{"cmd": "app --token \"\"Zq8xK2mP9vLw db"}',
        r'{"cmd": "app --token \"\"\"Zq8xK2mP9vLw\" db"}',
        r"""{"cmd": "app --token \"\"'Zq8xK2mP9vLw' db"}""",
        # In plain shell text ``\n`` is an escaped ``n``, not the end of the word.
        r"app --token \"\"\nZq8xK2mP9vLw",
        r'{"cmd": "app --token \"\" --password \"Zq8xK2mP9vLw\""}',
    ],
)
def test_secret_next_to_an_empty_json_escaped_value_is_masked(text: str) -> None:
    result = redact(text)
    assert "Zq8xK2mP9vLw" not in result.redacted
    assert result.blocked


@pytest.mark.parametrize(
    "text",
    [
        r'app --token \"\""Zq8xK2mP9vLw"',
        r'app --token \"\""Zq8xK2mP9vLw" db',
        r'app --token \"\"" Zq8xK2mP9vLw"',
        r'app --token \"\"";Zq8xK2mP9vLw"',
        r'app --token \"\"",Zq8xK2mP9vLw"',
        r'app --token \"\""}Zq8xK2mP9vLw"',
        r'app --token \"\"":Zq8xK2mP9vLw"',
        r'app --token \"\"":tZq8xK2mP9vLw"',
        r'app --token \"\"", "Zq8xK2mP9vLw',
        r'app --token \"\""}]Zq8xK2mP9vLw"',
        r'app --token \"\"",{Zq8xK2mP9vLw"',
        r'app --token \"\"", "k":Zq8xK2mP9vLw"',
        r'{"cmd": "app --token \"\""}, {"x": "Zq8xK2mP9vLw"}',
    ],
)
def test_raw_quote_after_empty_escaped_quotes_still_flags_the_flag(text: str) -> None:
    # In plain shell text the raw ``"`` opens a quote that continues the word, so
    # the word is not empty. The flag is still flagged as before the exemption.
    assert redact(text).findings
