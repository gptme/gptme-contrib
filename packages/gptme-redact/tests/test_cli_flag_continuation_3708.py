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
        # A tab-indented ``-p`` after an sshpass option value: the value must
        # not swallow the ``\\\n\t`` continuation (gptme/gptme-contrib#3711).
        f"sshpass -f pw\\\n\t-p {V} ssh h",
        f"sshpass -P prompt\\\n\t-p {V} ssh h",
        f"sshpass -d 3\\\n\t-p {V} ssh h",
        # A continuation that joins the option value (``pwK2mp``), no indent.
        f"sshpass -f pw\\\nK2mp -p {V} ssh h",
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
        # A gap that may end after an escaped ``t`` (``-p\\t``) retried the
        # value from every stop; a gap stop needs real whitespace.
        "mysql " + "-p\\t" * 30000,
        "curl " + "\\t-u" * 30000,
        "curl " + "\\\\\\n\\t-u" * 30000,
        "docker login " + "-p\\t" * 30000,
        # Single-quoted pairs that two gap arms could both match (exponential).
        "mysql" + " -p'\\" * 30000,
        "curl " + "'a' " * 30000,
    ],
)
def test_continuations_stay_linear(text: str) -> None:
    start = time.monotonic()
    redact(text)
    assert time.monotonic() - start < 5


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(
    "template",
    [
        # The shell deletes the backslash and the newline, so a break inside the
        # secret joins it into one word (gptme/gptme-contrib#3711).
        "docker login -p {head}\\{nl}{tail} ghcr.io",
        "curl -u admin:{head}\\{nl}{tail} https://x",
        "gh auth login --token {head}\\{nl}{tail}",
        "mysql -u root -p{head}\\{nl}{tail} db",
        "sshpass -p {head}\\{nl}{tail} ssh host",
        # A continuation between two options joins the value too.
        "sshpass -f pw\\{nl}  -p {V} ssh host",
    ],
)
def test_break_inside_the_secret_is_masked(template: str, newline: str) -> None:
    command = template.format(head=V[:4], tail=V[4:], nl=newline, V=V)
    result = redact(command)
    assert MASK in result.redacted
    assert V[4:] not in result.redacted
    assert V not in result.redacted


def test_single_quoted_multiline_argument_before_the_flag() -> None:
    # A single-quoted argument keeps literal newlines, so a multi-line JSON body
    # sits between the command and the flag (gptme/gptme-contrib#3711).
    text = "curl -d '{\n  \"a\": 1\n}' \\\n  -u admin:" + V + " https://x"
    result = redact(text)
    assert V not in result.redacted
    assert MASK in result.redacted


def test_unclosed_single_quote_still_ends_the_gap() -> None:
    text = "curl -d 'unclosed\nid -u admin:" + V
    result = redact(text)
    assert result.redacted == text
