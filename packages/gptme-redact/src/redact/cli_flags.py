"""Credentials passed as space-separated command-line arguments.

``--password X``, ``docker login -p X``, ``curl -u user:pass``
(gptme/gptme-contrib#3561). ``redact`` wraps ``CLI_FLAG_REGEXES`` as
``cli_flag_secret`` patterns and asks ``caps_at_high`` whether a hit blocks.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

# A backslash before a line break continues the command on the next line
# (gptme/gptme-contrib#3708). The shell deletes the pair and joins both sides,
# so two arguments are only separate (``_SEP``) when real whitespace is there too.
# The second form is the same pair inside a JSON string (``\\\n``), as in a transcript,
# where a tab on the continued line is the two characters ``\t``.
_CONT_PLAIN = r"\\\r?\n"
_CONT_JSON = r"\\\\(?:\\r)?\\n"
_CONTINUATION = rf"(?:{_CONT_PLAIN}|{_CONT_JSON}(?:\\t)*)"
_BLANK = rf"(?:[ \t]|{_CONTINUATION})"
# Whitespace between words: a real space or tab, or the ``\t`` a continuation in
# a JSON string just consumed (``--token\\\n\tX`` has no space before the backslash).
_WS = r"(?:[ \t]|(?<=\\t))"
_SEP = rf"(?:{_CONTINUATION})*+{_WS}{_BLANK}*+"
# A credential passed as a space-separated command-line argument
# (gptme/gptme-contrib#3561): ``--password X``, ``docker login -p X``,
# ``curl -u user:pass``. The assignment patterns only accept ``=``/``:`` as a
# separator, and command lines are common transcript content.
# The value is one shell word, quoted or not. An unquoted value may not start
# with ``-`` so ``--token --verbose`` does not mask the next flag. An unquoted
# command substitution (``--password $(cat pw)``, ``--password `cat pw```) is a
# value too: masking it whole lets the severity check look inside the body, and
# skipping it entirely leaked a literal (``$(echo Zq8x...)``). A backslash
# escapes the next byte, including a space (``FirstHalf9\ SecondHalf7``).
# ``$(...)`` with one level of nested parentheses (``$(cat $(echo x))``).
_SUBST = r"\$\((?:[^()\r\n]|\([^()\r\n]*\))*\)"
# A continuation inside an unquoted word joins it (``-p Zq8x\`` + LF +
# ``K2mp`` is one password), so it is a value byte, not a word end
# (gptme/gptme-contrib#3711).
_CLI_UNQUOTED = rf"(?:{_CONTINUATION}|\\[^\r\n]|[^\s'\"`;|&<>()\\])"
# A JSON-escaped quote (``\"``, the transcript form of a command inside a JSON
# string) opens and closes a quoted value like a plain one
# (gptme/gptme-contrib#3709).
# The body of a JSON-escaped quoted value up to (not including) its closing
# ``\"``. A shell escape is a JSON backslash plus the next JSON token, so
# ``\\\"`` (shell ``\"``) stays inside the value and ``\\\\\"`` closes it. The
# arms are mutually exclusive, so a backslash run has one parse. A raw ``"``
# ends the JSON string and so ends the value too.
_JQ_BODY = (
    r"(?:(?!\\\")(?:\\\\(?:\\\\|\\\"|[^\r\n\\\"])|\\(?![\\\"])[^\r\n]|[^\\\r\n\"]))"
)
# An empty JSON-escaped argument (``\"\"``) that is the whole word is no value, as
# plain ``""`` is not. Without this the unquoted arm took the escaped quotes
# themselves for a secret (gptme/gptme-contrib#3901). The word ends at a shell
# delimiter, or at a raw ``"`` (the end of the JSON string) with nothing after it
# but JSON closers and whitespace up to the end of the text. A raw ``"`` followed
# by anything else may open a shell quote continuing the word (``\"\""Secret9"``),
# so the exemption does not apply and the flag is still flagged: with nothing
# after the quote no secret can be hidden, and every other spelling of it that
# looks like JSON structure is too ambiguous to tell from shell text, so it is
# not exempted (a JSON string with more text after it keeps the false positive).
# An escape such as ``\n`` does not end the word either: in plain shell text it
# is part of the word, so ``\"\"Secret9`` stays masked.
_EMPTY_JQ = r"\\\"\\\"(?=[\s;|&<>()]|\Z|\"[\s,}\]]*\Z)"
_CLI_VALUE = (
    r"(?P<quote>['\"]|(?P<jq>\\\"))?"
    r"(?P<value>(?(quote)(?(jq)" + _JQ_BODY + r"++"
    r"|(?:(?!(?P=quote))(?:\\[^\r\n]|[^\\\r\n]))+)"
    r"|(?:(?:\$\{\{[^{}\r\n]*\}\}|" + _SUBST + r"|`[^`\r\n]*`)" + _CLI_UNQUOTED + r"*"
    r"|(?!\$\()(?!"
    + _EMPTY_JQ
    + r")(?:"
    + _CONTINUATION
    + r"|\\[^\r\n]|[^\s'\"`;|&<>()\\\-])"
    + _CLI_UNQUOTED
    + r"*)))"
    r"(?(quote)(?:(?P=quote)|(?=[\r\n]|\Z)|(?(jq)(?=\")|(?!))))"
)
# Shell joins adjacent fragments into one word (``"$PREFIX"'tail'``,
# ``ab"cd"``). ``_CLI_VALUE`` would stop at the first fragment and leak the
# rest, so a word of two or more fragments is masked whole, quotes included.
_CLI_FRAGMENT = (
    r"(?:'[^'\r\n]*+'|\"(?:\\[^\r\n]|[^\"\\\r\n])*+\"" r"|" + _CLI_UNQUOTED + r"++)"
)
# A word of two or more fragments, including a leading substitution so
# ``$(cmd)'LiteralSuffix9'`` is masked whole instead of leaking the quoted tail.
_CLI_PIECE = (
    r"(?:\$\{\{[^{}\r\n]*\}\}|" + _SUBST + r"|`[^`\r\n]*`|'[^'\r\n]*+'"
    r"|\"(?:\\[^\r\n]|[^\"\\\r\n])*+\""
    r"|" + _CLI_UNQUOTED + r"++)"
)
# A word that opens with a JSON-escaped quote (``\"``) is a quoted value for
# ``_CLI_VALUE``: as a word its closing ``\"`` plus the string's own ``"`` would
# fragment-join into the next JSON field (gptme/gptme-contrib#3709).
_CLI_WORD = (
    r"(?P<value>(?=[^\s\-])(?!\\\")" + _CLI_PIECE + _CLI_PIECE + r"++)"
    r"(?=[\s;|&<>()]|\Z)"
)
# Adjacent fragments of a word that opens with ``\"`` (``\"pre\"\"Secret\"``,
# ``\"pre\"'Secret'``) are masked whole, like ``_CLI_WORD``. The raw ``"`` after
# a closing ``\"`` ends the JSON string, so it is never a fragment.
_CLI_PIECE_JQ = (
    r"(?:\\\"" + _JQ_BODY + r"*+\\\"|'[^'\r\n]*+'"
    r"|\$\{\{[^{}\r\n]*\}\}|" + _SUBST + r"|`[^`\r\n]*`"
    r"|[^\s'\"`;|&<>()\\]++)"
)
_CLI_WORD_JQ = (
    r"(?P<value>(?=\\\")" + _CLI_PIECE_JQ + _CLI_PIECE_JQ + r"++)"
    r"(?=[\"\\\s;|&<>()]|\Z)"
)


# Unquoted words that start another command in prose or a shell line, so a
# mention of ``curl`` or ``docker login`` does not anchor to a later
# ``docker run -u 1000:1000``. A backtick or a comma that ends a word (prose:
# ``Install curl, then``) ends the gap as well; a comma inside a word
# (``?ids=1,2``, ``Accept: a/b,c/d``) is an ordinary byte. The lookbehind
# keeps a URL path (``https://x/run``) from counting.
_GAP_STOP = (
    r"(?<![\w/.:=-])(?:docker|podman|nerdctl|run|exec|then|and|start)(?![\w/.:=-])"
)


def _same_command(name: str, *, escapes: bool = False) -> str:
    """The rest of a command after ``name``, up to a space before a flag.

    Quoted words may hold ``;``, ``&`` or ``|`` (a URL query, a header). A
    quote that never closes on the line (truncated output) is a plain byte.
    The gap never crosses another ``name``, not even inside quotes, so each
    attempt scans its own stretch and a line with many command names stays
    linear. A ``-u`` after a quoted ``curl/8`` is still found: that inner
    ``curl`` starts its own attempt.

    With ``escapes``, a backslash and the byte after it are one unit, so the
    gap cannot end at an escaped space (``-p\\ -p\\ ...``). The multi-fragment
    word pattern needs this: it fails on a long escaped run, and retrying it
    from every ``\\ -p`` was quadratic (gptme/gptme-contrib#3713). The
    single-fragment pattern always matches at the first stop, so it keeps the
    looser gap and still masks a ``-p`` after an escaped space. The escaped
    byte is not a ``name`` start (``\\mysql``), or the gap would step over
    every later command name.

    The escape-aware gap cannot end at an escaped space, so ``mysql foo\\
    -pAb'Cd'`` (one shell word, not a ``-p`` flag) masks only ``Ab``; the
    quoted tail needs the multi-fragment pattern.

    The gap crosses a line break only when an unescaped backslash continues
    the line: an even run (``\\\\``) is literal backslashes and ends the command.
    A double-quoted word may be continued too, over at most 50 lines so an
    unclosed quote on every line stays linear.
    """
    body = rf"(?:(?!{name})(?:\\[^\r\n]|[^\"\\\r\n]))*+"
    double_quoted = rf"\"{body}(?:{_CONTINUATION}{body}){{0,50}}+\""
    escape = rf"|\\(?!{name})[^\r\n]" if escapes else ""
    plain = r"[^\r\n|;&'\"`\\]" if escapes else r"[^\r\n|;&'\"`]"
    # With escapes, an even run of backslashes is consumed as pairs above, so a
    # backslash reaching the line break is unescaped; JSON continuations
    # (``\\\n\t``) are already consumed as escaped pairs by ``escape``, so only
    # ``_CONT_PLAIN`` is needed (overlapping with ``_CONT_JSON`` backtracks).
    continuation = _CONT_PLAIN if escapes else rf"(?<!\\)(?:\\\\)*+{_CONTINUATION}"
    return (
        rf"(?:(?!{name})(?:'(?:(?!{name})[^'\r\n])*'"
        # A single-quoted argument may hold literal newlines (a multi-line
        # JSON body between the command and its flag). Bounded so an
        # unclosed quote cannot scan the rest of the transcript
        # (gptme/gptme-contrib#3711).
        # It holds a line break (otherwise the arm above is the same match, and
        # two ways to match each quoted pair backtrack exponentially).
        rf"|'(?:(?!{name})[^'\r\n])*+[\r\n](?:(?!{name})[^']){{0,200}}+'"
        rf"|{double_quoted}"
        rf"|(?!{double_quoted})['\"](?![^'\"\r\n]*['\"])"
        rf"{escape}|{continuation}"
        rf"|(?!{_GAP_STOP})(?!,(?:[ \t]|$)){plain}))*?[ \t](?:{_CONTINUATION})*+"
    )


_CURL = r"(?<![\w-])curl(?![\w-])"
_NEXT = r"(?<![\w-])--next(?![\w-])"
_LOGIN = rf"(?<![\w-])(?:docker|podman|nerdctl){_SEP}login(?![\w-])"
_REDIS_CLI = r"(?<![\w-])redis-cli(?![\w-])"
_SSHPASS = r"(?<![\w-])sshpass"
_MYSQL = r"(?<![\w-])(?:mysql|mysqldump|mysqladmin|mariadb)(?![\w-])"
# Long flags whose name ends in a secret word: ``--password``, ``--token``,
# ``--db-password``, ``--api-key``, ``--client-secret``. ``(?![\w-])`` keeps
# ``--password-stdin``, ``--token-file`` and ``--max-tokens`` out, and
# ``no-`` flags are booleans. ``_`` separates segments too (``--db_password``).
# Bare ``--secret`` is a reference in
# Docker/BuildKit (``--secret id=npmrc,src=.npmrc``), so ``secret`` needs a
# prefix. A space separator is prose-like, so short or placeholder values
# are downgraded to HIGH as for ``key: value``.
# ``token`` is also a tokenizer knob (``--pad-token``, ``--eos_token``,
# ``--bos-token``, ``--unk-token``, ``--sep-token``, ``--cls-token``,
# ``--mask-token``) and a pagination or idempotency cursor (``--next-token``,
# ``--starting-token``, ``--page-token``, ``--client-token``), so those
# segments are not a secret prefix.
_LONG_FLAG = (
    r"(?<![\w-])--(?!no[-_])"
    r"(?:(?:[a-z0-9]+[-_])*(?:password|passwd|api[-_]?key|secret[-_]key"
    r"|secret[-_]access[-_]key)"
    r"|(?:[a-z0-9]+[-_])+secret"
    r"|(?:(?!(?:pad|eos|bos|unk|sep|cls|mask|next|starting|page|client|continuation)[-_])[a-z0-9]+[-_])*token)"
    rf"(?![\w-])(?P<sep>{_SEP})"
)


# Short flags are ambiguous (``-p 8080``), so only for commands where they
# mean a password: ``docker login -p``, ``sshpass -p``, ``redis-cli -a``,
# and the attached ``mysql -pSECRET`` (``mysql -p X`` prompts; X is the
# database name). ``sshpass`` wraps another command, so only its own options
# may precede ``-p``: ``sshpass -e ssh -p 2222 host`` is an SSH port. It
# has few options, so the bound keeps ``sshpass -f`` repeats linear.
# An escaped byte stays with its backslash, so ``pw\\`` does not continue the line.
# A JSON continuation (``\\\n``) is not a value byte: the escaped pair arm skips
# it so ``_SEP`` can consume it, and a tab-indented ``-p`` after ``sshpass -f pw``
# stays maskable (gptme/gptme-contrib#3711). Without this the value swallowed the
# ``\n``/``\t`` escapes and the ``-p`` that follows.
# A plain continuation joins the word (``-f pw\`` + LF + ``K2mp`` is one
# password), so it belongs to the value. The JSON form stays out, as above.
# A JSON continuation that joins the word (``pw\\\nK2mp``: a letter follows, no
# space or ``\t`` indent) is part of the value.
_OPTION_VALUE = (
    rf"(?!-)(?:{_CONT_PLAIN}|{_CONT_JSON}(?![ \t\\])"
    rf"|(?!{_CONT_JSON})\\[^\r\n]|[^\s\\])++"
)


def _short_flags(*, escapes: bool = False) -> list[tuple[str, str]]:
    """``(command name, the rest up to the password)`` for each short flag."""
    return [
        (_LOGIN, rf"{_same_command(_LOGIN, escapes=escapes)}-p{_SEP}"),
        (
            _SSHPASS,
            rf"(?:{_SEP}-(?:[fdP](?:{_BLANK}*+{_OPTION_VALUE})?|[evh])){{0,4}}"
            rf"{_SEP}-p{_BLANK}*+",
        ),
        (_REDIS_CLI, rf"{_same_command(_REDIS_CLI, escapes=escapes)}-a{_SEP}"),
        # A JSON tab after a continuation means the value is on the next line
        # (``mysql -p`` prompts). The tab is only rejected after a continuation,
        # so a plain attached password that starts with ``\t`` is still a value
        # (gptme/gptme-contrib#3711).
        (
            _MYSQL,
            rf"{_same_command(_MYSQL, escapes=escapes)}-p(?:"
            rf"(?:(?:{_CONT_PLAIN}|{_CONT_JSON})(?:{_CONT_PLAIN}|{_CONT_JSON})*+(?!\\t)"
            rf"|(?!(?:{_CONT_PLAIN}|{_CONT_JSON}))(?=\S)))",
        ),
    ]


_CURL_USER_FLAG = (
    rf"(?:-u{_BLANK}*+|--user(?:{_SEP}|=))"
    r"(?P<quote>['\"]|(?P<jq>\\\"))?"
    # A raw ``"`` ends a JSON string, so an unterminated JSON-escaped user must
    # not run past it into the next JSON field for its colon. A shell-quoted
    # ``'..'`` user may legally hold ``"`` (``-u 'a"b:pw'``), so only the ``\"``
    # opener stops there; excluding it everywhere would leave that password
    # unmasked. The unquoted user already stops at ``"``.
    r"(?(quote)(?(jq)(?:(?!(?P=quote))[^:\r\n\"])*"
    r"|(?:(?!(?P=quote))[^:\r\n])*)|[^\s:'\"]*):"
    # Quoted user:pass stops at the closing quote unless more fragments
    # follow (``"admin:FirstHalf9"'SecondHalf7'``); those join into value.
    r"(?P<value>(?(quote)(?(jq)" + _JQ_BODY + r"++"
    r"|(?:(?!(?P=quote))(?:\\[^\r\n]|[^\\\r\n]))+)"
    # A JSON-escaped value joins only shell fragments (``\"..\"``, ``'..'``, a
    # bare run): the raw ``"`` after its closing ``\"`` is the JSON string's own
    # end, not a fragment.
    r"(?(jq)(?:(?P=quote)(?:'[^'\r\n]*+'|\\\"" + _JQ_BODY + r"*+"
    r"|[^\s'\"`;|&<>()\\]++))*+"
    r"|(?:(?P=quote)" + _CLI_FRAGMENT + r"++)?)"
    r"|(?!//)(?:\$\{\{[^{}\r\n]*\}\}|"
    + _SUBST
    + r"|`[^`\r\n]*`|"
    + _CLI_FRAGMENT
    + r")++))"
)


# A value that only names a shell variable (``--token "$GH_TOKEN"``) or is a
# whole command substitution (``--token "$(gh auth token)"``) is masked but
# does not block: the value's shape cannot reliably tell a fetch from a literal.
_SHELL_VAR_REF_RE = re.compile(
    r"\$(?:[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?]"
    r"|\{(?:[A-Za-z_][A-Za-z0-9_]*|[0-9@*])(?::?[-=?+](?P<word>[^{}]*))?\})\Z"
)
# A GitHub Actions expression (``${{ secrets.DOCKER_PASSWORD }}``) names a
# secret store entry the same way a shell variable does.
_GHA_EXPR_RE = re.compile(r"\$\{\{[^{}'\"]*\}\}")
_COMMAND_SUBST_RE = re.compile(_SUBST + r"|`[^`]*`")
# A substitution body holds a literal when it contains a credential-shaped
# token: an 8+ char mixed letter+digit run (a direct value blocks at the same
# length), or a 13+ all-letter run. The
# all-letter arm matches the direct-value prose cap (``[a-z]{1,12}``), so
# ``$(echo correcthorsebatterystaple)`` blocks the same way the bare
# passphrase does. Command names and ``$(gh auth token)`` stay below both.
# A ``${VAR:-default}`` word is a literal when it carries a credential shape
# (mixed letter+digit, or a long all-letter run). Whole command substitutions
# do not use this: their arguments made benign fetch commands fail closed.
_LITERAL_IN_SUBST_RE = re.compile(
    r"(?:(?=[^\s'\"]*[A-Za-z])(?=[^\s'\"]*\d)[^\s'\"/]{8,}|[A-Za-z]{13,})"
)
# Prose and ``--help`` metavars after a long flag: ``--password PASSWORD``,
# ``the --password argument``. Metavars carry no digits and prose words are
# short: an unbounded match also swallowed credential shapes such as a base32
# ``J5K8Q2W9R4T7Y1U3X6`` or a lowercase passphrase, downgrading them to HIGH so
# they did not block.
_CLI_PROSE_VALUE_RE = re.compile(r"[A-Z][A-Z_]{0,19}|[a-z]{1,12}[.,;:!?)]*")


# For each command pattern: ``(name, the same command continued)`` pairs. A
# command may repeat its flag (``-u a:x -u b:y``) and uses the last one, but only
# the first has the command name in front of it.
_CONTINUED: dict[re.Pattern[str], list[tuple[re.Pattern[str], re.Pattern[str]]]] = {}


def _command_flag(
    flags: list[tuple[str, str]], value: str, options: int = 0
) -> re.Pattern[str]:
    regex = re.compile(
        "(?:" + "|".join(name + rest for name, rest in flags) + ")" + value, options
    )
    _CONTINUED[regex] = [
        (re.compile(name, options), re.compile(rest + value, options))
        for name, rest in flags
    ]
    return regex


CLI_FLAG_REGEXES = [
    re.compile(_LONG_FLAG + _CLI_WORD, re.IGNORECASE),
    re.compile(_LONG_FLAG + _CLI_WORD_JQ, re.IGNORECASE),
    re.compile(_LONG_FLAG + _CLI_VALUE, re.IGNORECASE),
    # ``curl -u user:pass`` / ``--user user:pass``: only the password part.
    # Without a colon curl prompts, so nothing is masked. An unquoted
    # password may carry quoted fragments (``pa"ss"``). ``(?!//)`` keeps the
    # scheme colon out: ``curl -u https://example.com`` is a URL argument, not
    # a credential, and masking ``//example.com`` failed closed on public URLs.
    # ``--next`` starts another transfer on the same curl line.
    _command_flag([(_CURL, _same_command(_CURL))], _CURL_USER_FLAG, re.IGNORECASE),
    _command_flag([(_NEXT, _same_command(_NEXT))], _CURL_USER_FLAG, re.IGNORECASE),
    _command_flag(_short_flags(escapes=True), _CLI_WORD),
    _command_flag(_short_flags(escapes=True), _CLI_WORD_JQ),
    _command_flag(_short_flags(), _CLI_VALUE),
]


def find_cli_flags(regex: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
    """``regex.finditer(text)``, plus repeats of the flag in the same command.

    A repeat may stand behind another command (``-p a -u "$(mysql -pb)" -p c``),
    so the search goes on after the first match, not after the last repeat.
    """
    seen: set[int] = set()
    for match in regex.finditer(text):
        if match.start("value") in seen:
            continue
        yield match
        for name, continued in _CONTINUED.get(regex, ()):
            if not name.match(text, match.start()):
                continue
            while True:
                pos = match.end()
                # curl's pattern stops before the closing quote, which must not
                # be read as the start of the next quoted word.
                quote = match.groupdict().get("quote")
                if quote and pos == match.end("value") and text.startswith(quote, pos):
                    pos += len(quote)
                repeat = continued.match(text, pos)
                if repeat is None or repeat.start("value") in seen:
                    break
                match = repeat
                seen.add(match.start("value"))
                yield match
            break


def caps_at_high(match: re.Match[str]) -> bool:
    """True when a cli_flag_secret hit is masked but must not block.

    A bare shell variable (``--token "$GH_TOKEN"``) names a secret without
    holding it, and a whole command substitution (``sshpass -p "$(echo $PW)"``)
    is the usual way to fetch one: both are masked but do not block. A
    substitution with a suffix (``$(cmd)literal``) is not a whole value, so it
    stays CRITICAL. This applies to every flag form — the command-specific
    short flags included — because the value, not the flag, is what decides.
    A direct literal keeps its CRITICAL severity for the unambiguous short
    flags and ``curl -u user:pass``; a long flag's space separator additionally
    reads like prose, so its value gets the same prose-shape check as
    ``key: value``.
    """
    value = match.group("value")
    # Single quotes do not expand: ``'$PASSWORD'`` is the literal ``$PASSWORD``.
    if match.re.groupindex.get("quote") and match.group("quote") == "'":
        return False
    # ``curl -u admin:"$TOKEN"`` has no quote group (the quote is inside the
    # password); a double-quoted word expands, so judge the inside.
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    subst = _COMMAND_SUBST_RE.fullmatch(value)
    var_ref = _SHELL_VAR_REF_RE.match(value)
    # A whole command substitution is masked but never blocks. Judging whether
    # the command inside holds a literal (``$(echo Zq8x...)``) or a benign
    # argument (``$(aws ecr get-login-password --region us-east-1)``) from the
    # value's shape is not reliable: the letter/digit arms also match region
    # names and service words, so canonical AWS login commands failed closed.
    # Masking already prevents the leak. A ``${VAR:-default}`` word is a real
    # default literal, so it keeps the shape check.
    if subst or _GHA_EXPR_RE.fullmatch(value):
        return True
    if var_ref and not _LITERAL_IN_SUBST_RE.search(var_ref["word"] or ""):
        return True
    if (
        {"sep", "quote"} <= match.re.groupindex.keys()
        and not match.group("quote")
        and _CLI_PROSE_VALUE_RE.fullmatch(value)
    ):
        return True
    return False
