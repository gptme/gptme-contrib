"""CLI-flag secrets after a backslash line continuation (gptme/gptme-contrib#3708)."""

import json
import time

import pytest
from redact import redact

V = "Zq8xK2mP9vLw4RtY7nBc"
MASK = "[REDACTED:cli_flag_secret]"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(
    "command",
    [
        # The two inputs from the issue.
        f"curl -X POST \\\n  -u admin:{V} https://x",
        f"docker login \\\n  -u me \\\n  -p {V} ghcr.io",
        # No indentation: the space before the backslash ends the argument.
        f"curl -X POST \\\n-u admin:{V} https://x",
        # The break sits between the flag and its value.
        f"curl -u \\\n  admin:{V} https://x",
        f"docker login -p \\\n  {V} ghcr.io",
        f"gh auth login --token \\\n  {V}",
        # The other command-bound patterns.
        f"docker \\\n  login -p {V} ghcr.io",
        f"curl https://a \\\n  --next \\\n  --user admin:{V} https://b",
        f"redis-cli -h h \\\n  -a {V} ping",
        f"mysql -u root \\\n  -p{V} db",
        f"sshpass \\\n  -p {V} ssh host",
        f"sshpass -P prompt\\\n  -p {V} ssh host",
        # Whitespace on either side of the break is enough to split the words.
        f"gh auth login --token\\\n  {V}",
        f"gh auth login --token \\\n{V}",
        # curl takes the value attached, so a joined ``-uuser:pass`` counts.
        f"curl https://x -u\\\nadmin:{V}",
        # So does mysql, where only the attached form is a password.
        f"mysql -u root -p\\\n{V} db",
        # Quoted arguments and a blank continued line inside the gap.
        f"curl -H 'A: b; c' \\\n  \\\n  -d \"x&y\" \\\n  -u admin:{V} https://x",
        # A double-quoted argument continued over several lines.
        f'curl -d "user=x&\\\n  pass=y" \\\n  -u admin:{V} https://x',
        f"curl -d \"a;\\\n b\" -H 'Accept: c' \\\n  -u admin:{V} https://x",
        # Three backslashes: a literal one, then a continuation.
        f"curl a\\\\\\\n  -u admin:{V} https://x",
    ],
)
def test_secret_after_continuation_is_masked(command: str, newline: str) -> None:
    text = command.replace("\n", newline)
    result = redact(text)
    assert result.redacted == text.replace(V, MASK)
    assert result.blocked


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(
    "command",
    [
        f"curl -X POST \\\n-u admin:{V} https://x",
        f"curl -u \\\n  admin:{V} https://x",
        f"docker login \\\n  -u me \\\n  -p \\\n  {V} ghcr.io",
        f"gh auth login --token \\\n  {V}",
        # Tab-indented continued lines (Makefile recipes) are ``\\t`` in JSON.
        f"docker login \\\n\t-u me \\\n\t-p {V}",
        f"curl -X POST \\\n\t-u admin:{V} https://x",
        f"curl -u \\\n\t\tadmin:{V} https://x",
        # No space before the backslash: the tab alone separates the words.
        f"gh auth login --token\\\n\t{V}",
        f"docker login -p\\\n\t{V}",
        f"sshpass\\\n\t-p {V} ssh h",
        f"curl -X POST\\\n\t-u admin:{V} https://x",
        # A tab-indented ``-p`` after an sshpass option value: the value must
        # not swallow the ``\\\n\t`` continuation (gptme/gptme-contrib#3711).
        f"sshpass -f pw\\\n\t-p {V} ssh h",
        f"sshpass -P prompt\\\n\t-p {V} ssh h",
        f"sshpass -d 3\\\n\t-p {V} ssh h",
    ],
)
def test_continuation_inside_a_json_string(command: str, newline: str) -> None:
    text = json.dumps({"cmd": command.replace("\n", newline)})
    result = redact(text)
    assert result.redacted == text.replace(V, MASK)
    assert result.blocked


def test_json_tab_after_mysql_continuation_is_not_a_password() -> None:
    text = json.dumps({"cmd": "mysql -u root -p\\\n\tmydb"})
    result = redact(text)
    assert result.redacted == text
    assert not result.blocked


@pytest.mark.parametrize(
    "text",
    [
        # A plain line break ends the command.
        "curl https://x\nid -u admin:SuperSecretPw1",
        # An even run of backslashes is literal, so the line is not continued.
        "curl a\\\\\n  -u admin:SuperSecretPw1",
        "curl a\\\\\\\\\n  -u admin:SuperSecretPw1",
        # A backslash followed by a space does not continue the line.
        "curl a \\ \n  -u admin:SuperSecretPw1",
        # Another command after the continuation still ends the gap.
        "docker login ghcr.io && \\\n  docker run -p 8080:80 img",
        "curl https://x | \\\n  docker run -u 1000:1000 img",
        # Escaped backslashes end an sshpass option value and the command.
        "sshpass -f pw\\\\\n  -p SuperSecretPw1",
        # Without whitespace the shell joins both sides into one word.
        "docker\\\nlogin -p SuperSecretPw1",
        "app --password\\\nSuperSecretPw1",
        # ``mysql -p`` prompts; the next word is the database name.
        "mysql -u root -p \\\n  SuperSecretPw1",
        "mysql -u root -p\\\n  SuperSecretPw1",
        # The next flag is not a value.
        "app --token \\\n  --verbose",
    ],
)
def test_no_match_outside_the_command(text: str) -> None:
    result = redact(text)
    assert result.redacted == text
    assert not result.blocked


@pytest.mark.parametrize(
    "text",
    [
        "curl " + "x \\\n" * 40000,
        "curl x \\\n" * 20000,
        "curl " + "\\" * 80000,
        'curl "' + '\\\n\\"' * 20000,
        "curl " + '"a \\\n b" ' * 20000,
        "curl " + '"a \\\n' * 20001,
        "curl " + "'\" \\\n" * 20000,
        "curl " + "\\\\\\n" * 30000,
        "curl -u " + "\\\\\\n\\t" * 30000,
        "docker login " + "\\\\\\n\\t" * 30000,
        "mysql -p" + "\\\\\\n\\t" * 30000,
        # A flag, then JSON-form continuations that a value could also match.
        "curl -u " + "\\\\\\n" * 30000,
        "curl --user " + "\\\\\\n" * 30000,
        "sshpass -p " + "\\\\\\n" * 30000,
        "sshpass -f " + "\\\\\\n" * 30000,
        "mysql -p" + "\\\\\\n" * 30000,
        "--token " + "\\\\\\n" * 30000,
        "curl " + "\\\n" * 40000,
        "curl " + " \\\n\\\n" * 20000,
        "docker " + "\\\n" * 40000,
        "docker \\\n" * 30000,
        "docker login \\\n" * 20000,
        "sshpass " + "-f \\\n" * 30000,
        "sshpass -f " + "\\\n" * 40000,
        "--token " + "\\\n" * 40000,
        "--token \\\n" * 30000,
    ],
)
def test_continuations_stay_linear(text: str) -> None:
    start = time.monotonic()
    redact(text)
    assert time.monotonic() - start < 5
