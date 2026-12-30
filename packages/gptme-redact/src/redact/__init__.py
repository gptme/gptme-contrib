"""Secret-safe export redactor — reusable package for idea backlog #362.

A layered, fail-closed redactor that makes publishing derived agent content
safe enough to actually do. Stolen from the ``badlogic/pi-share-hf`` redaction
pipeline.

The full pipeline pi describes has five layers:

    1. Deterministic redaction   — strip exact secrets (env values + literals)
    2. Pattern filtering         — regex deny-list (this module)
    3. TruffleHog scanning       — any finding blocks  (optional, ``--trufflehog``)
    4. LLM fit-to-publish review — judge safety         (NOT in this package)
    5. Human gate                — dry-run / list / reject (report mode here)
    6. Prompt-injection scan     — detect injection surfaces in untrusted text

This package implements layers 1, 2, 3 (optional via ``trufflehog_scan()``),
6 (optional via ``scan_prompt_injection()``), and a report/dry-run flavor of 5.

Fail-closed: any finding at a *blocking* severity (default: ``critical``) rejects
the whole artifact rather than silently redacting it.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path

from redact.ansi import strip_ansi
from redact.cli_flags import CLI_FLAG_REGEXES, caps_at_high, find_cli_flags


class Severity(IntEnum):
    """Ordered so thresholds compare numerically (critical is highest)."""

    LOW = 1
    MEDIUM = 2
    HIGH = 3
    CRITICAL = 4

    @staticmethod
    def parse(name: str) -> Severity:
        return Severity[name.upper()]


@dataclass
class Pattern:
    """A single deny-list entry."""

    regex: re.Pattern
    severity: Severity
    category: str
    # When True, only the named ``value`` group is redacted and the rest of the
    # match (e.g. the ``NAME=`` prefix) is preserved. Used by the secret-assignment
    # pattern so output keeps the key name for debuggability while masking the value.
    value_only: bool = False
    # Rejects a match the regex cannot cheaply exclude. Anything that applies
    # ``regex`` directly must call this too.
    accept: Callable[[re.Match[str]], bool] | None = None
    # Replaces ``regex.finditer`` where trying every start position would
    # rescan the same text. It must yield the same matches.
    finditer: Callable[[re.Pattern[str], str], Iterator[re.Match[str]]] | None = None


_PYPI_SLUG = re.compile(r"pypi-[a-z0-9]+(?:-[a-z0-9]+)+")
_PYPI_FLAT_TAIL = re.compile(r"pypi-[a-z0-9]{16,}\Z")


def _is_pypi_token(m: re.Match[str]) -> bool:
    """False for an all-lowercase hyphenated slug ("pypi-attack-that-missed-me").

    A real payload is base64 starting "AgE", so it always has an uppercase
    letter. Checked once per candidate: as a regex lookahead, a run of repeated
    "pypi-" prefixes rescanned its whole suffix at each one. A slug ending in an
    unbroken "pypi-" payload is still a token.
    """
    matched = m.group(0)
    return not _PYPI_SLUG.fullmatch(matched) or bool(_PYPI_FLAT_TAIL.search(matched))


# Credential prefixes that disambiguate plural ``*_KEYS`` / ``*_TOKENS`` from
# ordinary identifiers like ``max_tokens``, ``input_tokens``, or ``primary_keys``.
_CRED_PLURAL_PREFIX = (
    r"(?:API|SECRET|ACCESS|AUTH|REFRESH|BOT|GITHUB|OAUTH|SESSION|BEARER"
    r"|PRIVATE|SIGNING|ENCRYPTION|MASTER|ADMIN|SERVICE|CLIENT|PERSONAL|PAT"
    r"|SSH|GPG|PGP|TLS|SSL)"
)
# Service/auth prefixes that disambiguate ``*_PASS`` from non-credential names
# like ``FIRST_PASS`` or ``render_pass``.
_PASS_PREFIX = (
    r"(?:DB|DATABASE|SQL|MYSQL|POSTGRES|PG|REDIS|MONGO|LDAP|SMTP|MAIL|EMAIL"
    r"|IMAP|POP|FTP|SSH|SUDO|ADMIN|ROOT|USER|AUTH|API|APP|PROXY|VPN|WIFI"
    r"|KEYSTORE|TRUSTSTORE|CERT|SSL|TLS|ENCRYPT|SECRET|MASTER|VAULT|LOGIN"
    r"|ACCOUNT|SERVICE|CLIENT|BASIC|DOCKER|REGISTRY|GIT|GITHUB|SUPERUSER"
    r"|DEFAULT|MONGODB|POSTGRESQL|MARIADB|RABBITMQ)"
)
# A secret-bearing assignment name:
# - singular secret keyword, optionally as the last segment of a SNAKE_CASE name
# - prefixed plural ``*_SECRETS`` / ``*_PASSWORDS`` / ``*_PASSWDS`` / ``*_CREDENTIALS``
#   (bare ``secrets``/``credentials`` are excluded to avoid config/code false positives;
#   bare ``passwords``/``passwds`` have no such common use and are included)
# - credential-prefixed plural ``*_KEYS`` / ``*_TOKENS`` (e.g. ``OPENAI_API_KEYS``,
#   ``GITHUB_TOKENS``; excludes ``max_tokens``, ``primary_keys``, ``cache_keys``)
# - service/auth-prefixed ``*_PASS`` (e.g. ``DB_PASS``, ``MYSQL_ROOT_PASS``;
#   excludes bare ``PASS``, ``FIRST_PASS``, ``render_pass``)
# - glued or camelCase credential names (``APIKEY``, ``accessToken``,
#   ``clientSecret``, ``PGPASSWORD``) and ``PASSPHRASE``; only a credential
#   word may precede ``Key``/``Token``/``Secret``, so ``cacheKey`` and
#   ``sortKey`` stay unflagged. ``PWD`` alone is the working directory, so
#   only ``MYSQL_PWD`` is named.
_GLUED_SECRET_NAME = (
    r"(?:(?:ACCESS|REFRESH|AUTH|API|CLIENT|SECRET|PRIVATE)(?:TOKEN|KEY|SECRET)"
    r"|PGPASSWORD|PASSPHRASE)"
)
_SECRET_NAME_BODY = (
    r"(?:(?:[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*_)"
    r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL"
    r"|SECRETS|PASSWORDS|PASSWDS|CREDENTIALS|MYSQL_PWD"
    rf"|{_GLUED_SECRET_NAME}"
    rf"|{_CRED_PLURAL_PREFIX}_(?:KEYS|TOKENS)"
    rf"|{_PASS_PREFIX}_PASS)"
    r"|(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PASSWORDS|PASSWDS"
    rf"|{_GLUED_SECRET_NAME}|MYSQL_PWD"
    rf"|{_CRED_PLURAL_PREFIX}_(?:KEYS|TOKENS)"
    rf"|{_PASS_PREFIX}_PASS))"
)
# Where a name or header keyword may start and end. ``\b`` counts every Unicode
# letter as part of the word, which hid ``请设置DB_PASSWORD=``; only ASCII ones
# continue a name. A non-ASCII word joined by ``_`` (``clé_API_KEY``) does not
# hide the ASCII tail either.
_NAME_START = r"(?:(?<![A-Za-z0-9_])|(?<=[^\x00-\x7f]_))"
_NAME_END = r"(?![A-Za-z0-9_])"
# A numbered or environment-tagged secret is still a secret (``OPENAI_API_KEY_2``,
# ``STRIPE_KEY_LIVE``, Rails' ``SECRET_KEY_BASE``). The set is closed: an open
# suffix would also take names that hold no secret, such as ``AWS_ACCESS_KEY_ID``,
# ``TOKEN_URL`` or ``PASSWORD_FILE``.
_SECRET_NAME_SUFFIX = (
    r"(?:_(?:[0-9]+|BASE|PROD|PRODUCTION|LIVE|TEST|DEV|DEVELOPMENT|STAGING|STAGE"
    r"|LOCAL|NEW|OLD|PRIMARY|SECONDARY|BACKUP))*"
)
_SECRET_NAME = rf"{_NAME_START}{_SECRET_NAME_BODY}{_SECRET_NAME_SUFFIX}{_NAME_END}"

# A plural name usually holds a list, which the scalar patterns cannot cover.
_PLURAL_SECRET_NAME = (
    rf"{_NAME_START}(?:"
    r"[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*_(?:SECRETS|PASSWORDS|PASSWDS|CREDENTIALS)"
    r"|PASSWORDS|PASSWDS"
    rf"|(?:[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*_)?{_CRED_PLURAL_PREFIX}_(?:KEYS|TOKENS))"
    rf"{_SECRET_NAME_SUFFIX}{_NAME_END}"
)
_QUOTED_ITEM = r"(?:\"(?:\\[^\r\n]|[^\"\\\r\n])*\"|'(?:\\[^\r\n]|[^'\\\r\n])*')"
# A string cut off by tool output: no closing quote before the line or text ends.
_CUT_ITEM = (
    r"(?:\"(?:\\[^\r\n]|[^\"\\\r\n])*|'(?:\\[^\r\n]|[^'\\\r\n])*)\\?(?=[\r\n]|\Z)"
)
_UNQUOTED_FLOW_ITEM = r"[^\s'\"#,\]\[\{\}]+"
_FLOW_ITEM = rf"(?:{_QUOTED_ITEM}|{_UNQUOTED_FLOW_ITEM})"
# Possessive: nothing after it starts with whitespace or "#", and backtracking
# would split a run of "#" into comments in exponentially many ways.
_FLOW_WS = r"(?:\s|#[^\r\n]*+)*+"
# A YAML plain scalar: may hold spaces and quotes, but no ``: `` (a mapping) and
# no whitespace-preceded ``#`` (a comment).
_UNQUOTED_YAML_ITEM = r"[^\s'\"#\[\{](?:[ \t]*(?:[^\s:#]|:(?!\s|\Z)|(?<![ \t])#))*"
# A YAML sequence item: one scalar on its line (with optional trailing comment),
# not a ``name: value`` mapping.
_YAML_ITEM = (
    rf"[ \t]*-[ \t]+(?:{_QUOTED_ITEM}|{_CUT_ITEM}|{_UNQUOTED_YAML_ITEM})"
    r"[ \t]*(?:#[^\r\n]*)?(?=\r?\n|\Z)"
)
_YAML_SKIP_LINE = r"[ \t]*(?:#[^\r\n]*)?\r?\n"


_BARE_PASSWORDS_RE = re.compile(r"PASSW(?:OR)?DS\b", re.IGNORECASE)


def _is_secret_list(m: re.Match[str]) -> bool:
    """True if a list has an item that is long enough and is not a variable name."""
    val = m.group("value")
    if val.startswith("["):
        raw_items = [
            item
            for item in re.findall(
                rf"#[^\r\n]*|({_QUOTED_ITEM}|{_CUT_ITEM}|{_UNQUOTED_FLOW_ITEM})", val
            )
            if item
        ]
    else:
        raw_items = re.findall(
            rf"(?m)^[ \t]*-[ \t]+({_QUOTED_ITEM}|{_CUT_ITEM}|{_UNQUOTED_YAML_ITEM})",
            val,
        )
        # A bare ``passwords:`` above bullets is also a Markdown heading, so its
        # unquoted multi-word items are prose ("- Use a password manager").
        if _BARE_PASSWORDS_RE.match(m[0]):
            raw_items = [
                i for i in raw_items if i[0] in "'\"" or not re.search(r"\s", i)
            ]
    return _has_secret_item(raw_items)


def _has_secret_item(raw_items: list[str]) -> bool:
    items = (item.strip().strip("'\"") for item in raw_items)
    return any(
        len(item) >= _MIN_SECRET_LEN and not _SECRET_NAME_VALUE_RE.match(item)
        for item in items
    )


_CLOSED_FLOW_LIST_RE = re.compile(
    rf"\[{_FLOW_WS}(?:{_FLOW_ITEM}(?:{_FLOW_WS},{_FLOW_WS}{_FLOW_ITEM})*+)?"
    rf"(?:{_FLOW_WS},)?{_FLOW_WS}\](?=[ \t]*(?:[,;)}}#\r\n]|\\[nr]|\Z))"
)
_SHELL_HEAD_RE = re.compile(_SECRET_NAME + r"[ \t]*=(?![ \t]*>)[ \t]*", re.IGNORECASE)
_QUOTE_ESCAPE_OR_SPACE_RE = re.compile(r"['\"\\]|\s")


# One repetition of the shell-word pattern's value group.
_SHELL_FRAGMENT_RE = re.compile(
    r"""[^\s'"\\]++|\\[^\r\n]|'(?:\\[\s\S]|[^'\\])*+'|"(?:\\[\s\S]|[^"\\])*+\""""
)


def _shell_word_end(text: str, start: int, ends: dict[int, int]) -> int:
    """Where the run of value fragments beginning at ``start`` stops.

    ``ends`` remembers the answer for every fragment boundary passed, so names
    inside one long word do not each reread its tail.
    """
    passed: list[int] = []
    pos = start
    while pos not in ends and (fragment := _SHELL_FRAGMENT_RE.match(text, pos)):
        passed.append(pos)
        pos = fragment.end()
    end = ends.get(pos, pos)
    ends.update(dict.fromkeys(passed, end))
    return end


def _shell_word_matches(regex: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
    """``regex.finditer(text)`` for the shell-word pattern, without its backtracking.

    Its value needs a quote or a backslash, and must run to whitespace or the
    end of the text without ending in ``,`` or ``;``. Trying the pattern at every
    ``name=`` of a long joined word that fails either test rescans that word
    each time.
    """
    ends: dict[int, int] = {}
    end = 0
    stop = None
    for head in _SHELL_HEAD_RE.finditer(text):
        if head.start() < end:
            continue
        if stop is None or stop.start() < head.end():
            stop = _QUOTE_ESCAPE_OR_SPACE_RE.search(text, head.end())
        if stop is None:
            return
        if stop[0].isspace():
            continue
        word_end = _shell_word_end(text, head.end(), ends)
        if word_end < len(text) and not text[word_end].isspace():
            continue
        if text[word_end - 1] in ",;":
            continue
        if match := regex.match(text, head.start()):
            yield match
            end = match.end()


# The schemes a database connection string starts with, plus an optional driver.
_CONNECTION_SCHEME = (
    r"(?:postgres(?:ql)?|mysql|mariadb|mongodb|rediss?|mssql|amqps?)"
    r"(?:\+[A-Za-z0-9_]+)?://"
)
_CONNECTION_SCHEME_RE = re.compile(_CONNECTION_SCHEME)
_AT_OR_SPACE_RE = re.compile(r"[@\s]")


def _connection_string_matches(
    regex: re.Pattern[str], text: str
) -> Iterator[re.Match[str]]:
    """``regex.finditer(text)`` for the connection-string pattern, in linear time.

    A match needs an ``@`` before the next whitespace. Without that check every
    scheme in a long unbroken run scans to the end of it.
    """
    pos = 0
    stop = None
    while head := _CONNECTION_SCHEME_RE.search(text, pos):
        if stop is None or stop.start() < head.end():
            stop = _AT_OR_SPACE_RE.search(text, head.end())
        if stop is None:
            return
        if stop[0] == "@" and (match := regex.match(text, head.start())):
            yield match
            pos = match.end()
        else:
            pos = head.start() + 1


_PLURAL_SECRET_NAME_RE = re.compile(_PLURAL_SECRET_NAME, re.IGNORECASE)
# Accepts the same whitespace as the catch-all's ``sep``: a quoted key may put
# its ':' on the next line.
_PLURAL_SECRET_PREFIX_RE = re.compile(
    _PLURAL_SECRET_NAME + r"(?:['\"][ \t\r\n]*:[ \t\r\n]*|['\"]?[ \t]*[:=][ \t]*)",
    re.IGNORECASE,
)
# A character that can join one assignment to the next, right before a secret
# name (maybe quoted) and its separator. A bare name, as in ``dict[str,Token]``,
# starts no assignment.
_ASSIGNMENT_JOINER_RE = re.compile(
    rf"[:,;&|)}}\]>](?=['\"]?{_SECRET_NAME}"
    r"(?:['\"][ \t\r\n]*:|['\"]?[ \t]*(?::=|[:=](?!>))))",
    re.IGNORECASE,
)


def _is_not_name_list(m: re.Match[str]) -> bool:
    """False if a scalar match is the start of a plural name's harmless list."""
    if m.group("quote") or not m.group("value").startswith("["):
        return True
    if not _PLURAL_SECRET_NAME_RE.match(m.string, m.start()):
        return True
    closed = _CLOSED_FLOW_LIST_RE.match(m.string, m.start("value"))
    return closed is None or _has_secret_item(
        re.findall(rf"#[^\r\n]*|({_QUOTED_ITEM}|{_UNQUOTED_FLOW_ITEM})", closed[0])
    )


def _escaped_json_list(level: int) -> Pattern:
    """A list under a plural secret name inside a JSON string (see below)."""
    bs = 2**level - 1
    quote = rf"\\{{{bs}}}\""
    body = (
        r"(?:[^\\\"\r\n]|\\++(?![\\\"])"
        rf"|(?!(?:\\{{{2 * (bs + 1)}}})*{quote})\\++\""
        rf"|(?:\\{{{2 * (bs + 1)}}})+(?={quote}))*+"
    )
    item = rf"(?:{quote}{body}(?:{quote}|(?=\"|[\r\n]|\Z))|[A-Za-z0-9_.+-]+)"
    ws = r"(?:\s|\\++[nrt])*+"

    def accept(m: re.Match[str]) -> bool:
        return _has_secret_item(re.findall(rf"{quote}({body})(?:{quote})?", m["value"]))

    return Pattern(
        re.compile(
            _PLURAL_SECRET_NAME
            + rf"{quote}[ \t]*:{ws}"
            + rf"(?P<value>\[{ws}{item}(?:{ws},{ws}{item})*+(?:{ws},)?(?:{ws}\])?)",
            re.IGNORECASE,
        ),
        Severity.CRITICAL,
        "secret_assignment",
        value_only=True,
        accept=accept,
    )


def _escaped_json_assignment(level: int) -> Pattern:
    r"""Secret-named assignment inside a JSON string that is itself JSON.

    JSONL transcripts store tool output as a string, so a nested object reads
    ``{\"password\": \"…\"}``: every quote of the inner document carries
    ``2**level - 1`` backslashes. The plain patterns never match because their
    separator does not allow a backslash before the quote.

    The value is every byte up to the inner document's closing quote. A run of
    backslashes followed by a quote closes the value only when its length is
    ``bs (mod 2 * (bs + 1))``, where ``bs`` backslashes belong to the closing
    quote and the rest are escaped backslashes inside the secret. Other runs
    are escaped quotes inside the secret, so they stay in the value. With no closing quote
    (a truncated snippet) the value stops at the outer string's end, a line
    break, or EOF.
    """
    bs = 2**level - 1
    period = 2 * (bs + 1)
    end = rf"\\{{{bs}}}\""  # the closing quote's own backslashes
    # Whitespace around the colon, real or serialized (``\n``, ``\t``).
    ws = r"(?:\s|\\++[nrt])*+"
    return Pattern(
        re.compile(
            _SECRET_NAME
            + rf"(?P<sep>{end}{ws}:{ws}{end})"
            # Tokens always consume a whole backslash run, so every boundary
            # is a run start: plain bytes, a run not followed by a quote, a
            # run+quote that does not close, or the escaped backslashes that
            # lead a closing run (kept in the value: they are secret bytes).
            + r"(?P<value>(?:[^\\\"\r\n]|\\++(?![\\\"])"
            + rf"|(?!(?:\\{{{period}}})*{end})\\++\""
            + rf"|(?:\\{{{period}}})+(?={end}))+)"
            + rf"(?={end}|\"|[\r\n]|\Z)",
            re.IGNORECASE,
        ),
        Severity.CRITICAL,
        "secret_assignment",
        value_only=True,
    )


# One and two levels of nesting: tool output in a transcript, and that
# transcript quoted again in another JSON document.
_ESCAPED_JSON_ASSIGNMENT_PATTERNS = [
    make(n) for make in (_escaped_json_assignment, _escaped_json_list) for n in (1, 2)
]

# Space-separated CLI flag secrets live in ``redact.cli_flags``.
_CLI_FLAG_PATTERNS = [
    Pattern(
        regex,
        Severity.CRITICAL,
        "cli_flag_secret",
        value_only=True,
        finditer=find_cli_flags,
    )
    for regex in CLI_FLAG_REGEXES
]

# --- Layer 2 deny-list -------------------------------------------------------
# Ordering matters: specific high-severity patterns run before generic
# ones so a token is categorized by its strongest match. All patterns discover
# original-input spans; declared order breaks category ties in overlapping spans.
_PATTERNS: list[Pattern] = [
    # CRITICAL — live API tokens with well-known key formats.
    # Anthropic API keys are "sk-ant-api03-" + ~95 base64url chars (incl "_" and
    # "-"). The original char class here was base62-only and length-capped
    # ([A-Za-z0-9]{24,48}): a real key broke at the first "_"/"-", so the generic
    # openai_key pattern below then matched only a 64-char window, partial-leaking
    # the token tail into the "redacted" text AND mislabeling it openai_key — the
    # exact failure the OAuth/Admin patterns below document at length. Directly
    # relevant here: this is the credential Bob's own env most often carries, so a
    # partial leak is the worst case. Base64url + unbounded {20,} consumes the
    # whole token first; declared first so it keeps its own category before any
    # generic sk- pattern runs.
    Pattern(
        re.compile(r"(?:sk-)?ant-api(?:key)?03?-[A-Za-z0-9_-]{20,}"),
        Severity.CRITICAL,
        "anthropic_key",
    ),
    # Anthropic OAuth tokens — Claude Code subscription auth uses sk-ant-oat01-
    # (access) and sk-ant-ort01- (refresh) prefixes, distinct from the
    # sk-ant-api03- *API key* format above. Directly relevant here: this is
    # Bob's PRIMARY credential (~/.claude/.credentials.json), so it is the token
    # most likely present in Bob's env — same reasoning the ya29./hf_ patterns
    # use. MUST be declared before the generic openai_key pattern: that pattern
    # caps at 64 base62 chars after "sk-", so on a real (longer) OAuth token it
    # would redact only a 64-char window and leave the tail exposed — a partial
    # leak that defeats the fail-closed gate. Unbounded {20,} here consumes the
    # whole token first. The char class includes "_-" because OAuth tokens are
    # base64url, unlike the hex/base62 API key format.
    Pattern(
        re.compile(r"sk-ant-(?:oat|ort)\d{2}-[A-Za-z0-9_-]{20,}"),
        Severity.CRITICAL,
        "anthropic_oauth_token",
    ),
    # Anthropic Admin API keys: "sk-ant-admin01-" + ~93 base64url chars. These
    # are the highest-severity Anthropic credential — the Admin API can create,
    # list, and revoke API keys org-wide, so a leak is org-takeover material.
    # The "ant-admin" infix means openai_project_key ("sk-(?:proj|svcacct|admin)-")
    # does NOT match (its prefix is "sk-admin-", not "sk-ant-admin-"). MUST be
    # declared before the generic openai_key pattern: that pattern *does* match
    # "sk-ant-admin01-..." but caps at 64 chars after "sk-", leaving the tail
    # exposed AND mislabeling it as openai_key — the exact partial-leak bug the
    # patterns above guard against. Unbounded {20,} consumes the whole key first.
    # The char class includes "_-" because admin keys are base64url.
    Pattern(
        re.compile(r"sk-ant-admin\d{2}-[A-Za-z0-9_-]{20,}"),
        Severity.CRITICAL,
        "anthropic_admin_key",
    ),
    # Modern OpenRouter API keys: "sk-or-v1-" + 64 hex (73 chars total).
    # Directly relevant here: OpenRouter is one of Bob's PRIMARY LLM providers
    # (scoped keys in config.local.toml), so this token is likely present in the
    # env — same reasoning the ya29./hf_ patterns use. MUST be declared before
    # the generic openai_key pattern: the "or-v1-" prefix is base62, so openai_key
    # *does* match, but it caps at 64 chars after "sk-" and would leave a ~6-char
    # tail exposed AND mislabel the token as openai_key — the exact partial-leak
    # bug the anthropic_oauth_token pattern above guards against. Unbounded {20,}
    # consumes the whole token first.
    Pattern(
        re.compile(r"sk-or-v1-[A-Za-z0-9]{20,}"),
        Severity.CRITICAL,
        "openrouter_key",
    ),
    # Modern OpenAI keys: project ("sk-proj-"), service-account ("sk-svcacct-")
    # and admin ("sk-admin-") keys. These are long (~130-200 base64url chars),
    # far longer than the legacy "sk-" + 48 format. MUST be declared before the
    # generic openai_key pattern: that pattern caps at 64 chars after "sk-", so
    # on a real sk-proj- key it would redact only a 64-char window and leave the
    # ~100-char tail exposed AND mislabel it as openai_key — the exact
    # partial-leak bug the openrouter_key / anthropic_oauth_token patterns above
    # guard against. Unbounded {20,} consumes the whole token first. The char
    # class includes "_-" because these keys are base64url.
    Pattern(
        re.compile(r"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}"),
        Severity.CRITICAL,
        "openai_project_key",
    ),
    # Legacy/bare-hex sk- tokens (e.g. some self-hosted proxies / older
    # OpenRouter keys). The modern "sk-or-v1-" OpenRouter format is handled by
    # the dedicated pattern above. MUST be declared before the generic openai_key
    # pattern: that pattern caps at 64 chars after "sk-", so on a pure-hex token
    # LONGER than 64 chars it would redact only a 64-char window and leave the hex
    # tail exposed — the exact partial-leak the other specific patterns above
    # guard against (the fail-closed gate still blocks, but the *redacted text*
    # must never carry a token tail). Unbounded-ish {32,128} consumes the whole
    # hex token first. The trailing negative lookahead keeps this fix safe for the
    # common case: it fires only on a *pure*-hex token, so a base62 key that
    # merely begins with >=32 hex chars (e.g. a legacy "sk-" + mixed-case key)
    # fails the lookahead and correctly falls through to openai_key, which redacts
    # it whole. (Declared after openai_key, this pattern was dead code — openai_key
    # matched first for every hex sk- token and silently truncated the long ones.)
    Pattern(
        re.compile(r"(?<![A-Za-z])sk-[a-f0-9]{32,128}(?![A-Za-z0-9_-])"),
        Severity.CRITICAL,
        "openrouter_key",
    ),
    # Negative lookbehind: prevent matching `sk-` that is part of a longer word
    # (e.g. `risk-and-taste-based-self-merge` contains `sk-and-taste-…` which is
    # 26 alphanumeric+hyphen chars — a false positive that blocked call-receipt
    # emails for 3 days, 2026-10-23..26). Real API keys appear after whitespace,
    # punctuation, or an assignment character (`=`/`:`) — never after a letter.
    Pattern(
        # Unbounded: a 64-char cap left the tail of longer keys (e.g.
        # sk-ant-sid01-…) visible after the redaction marker.
        re.compile(r"(?<![A-Za-z])(?:sk|pk)-[A-Za-z0-9_-]{24,}"),
        Severity.CRITICAL,
        "openai_key",
    ),
    Pattern(
        re.compile(r"ghp_[A-Za-z0-9]{36}"),
        Severity.CRITICAL,
        "github_token",
    ),
    Pattern(
        re.compile(r"gho_[A-Za-z0-9]{36}"),
        Severity.CRITICAL,
        "github_oauth",
    ),
    Pattern(
        re.compile(r"ghu_[A-Za-z0-9]{16,36}"),
        Severity.CRITICAL,
        "github_user_token",
    ),
    # Fine-grained PAT: github_pat_ + 22 base62 + "_" + 59 base62 (82 total).
    # The legacy ghp_/gho_/ghu_ patterns above do NOT cover this newer format.
    Pattern(
        re.compile(r"github_pat_[A-Za-z0-9_]{82}"),
        Severity.CRITICAL,
        "github_finegrained_pat",
    ),
    # AKIA = long-term IAM user key id; ASIA = STS temporary key id
    # (``aws sts assume-role`` / ``get-session-token`` output).
    Pattern(
        re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}"),
        Severity.CRITICAL,
        "aws_access_key",
    ),
    # The secret half of an AWS credential pair, under the PascalCase keys the
    # AWS CLI/SDK print (``SecretAccessKey``, ``SessionToken``). The generic
    # secret_assignment pattern needs a word boundary before KEY/TOKEN, so it
    # never matches these camelCase names, and a generic camelCase rule would
    # flag ordinary code like ``sortKey``. Name these keys explicitly instead.
    # The separator tolerates escaped JSON (``\"SessionToken\": \"…\"``),
    # because CLI output usually arrives inside a JSONL tool-output string.
    Pattern(
        re.compile(
            r"(?<![A-Za-z0-9_])(?:SecretAccessKey|SessionToken)"
            r"(?P<sep>\\*['\"]?[ \t\r\n]*[:=][ \t\r\n]*\\*['\"]?)"
            r"(?P<value>(?:[A-Za-z0-9+=]|\\?/){16,})"
        ),
        Severity.CRITICAL,
        "aws_secret_key",
        value_only=True,
    ),
    # Slack tokens: bot/user/app-config/legacy (xox[baprs]-), refresh tokens
    # (xoxe-) and rotating user tokens (xoxe.xoxp-...). Rotated tokens run well
    # past 100 body chars, so the body is unbounded: an {..,80} cap redacted an
    # 80-char window and left the rest of the token in the output.
    Pattern(
        re.compile(r"(?:xoxe\.)?xox[abeprs]-[A-Za-z0-9-]{24,}"),
        Severity.CRITICAL,
        "slack_token",
    ),
    # Slack app-level tokens (Socket Mode) carry the "xapp-" prefix, which the
    # xox[abeprs]- pattern above deliberately does NOT match. They grant
    # connections:write across a workspace, so a leak is a real takeover vector.
    Pattern(
        re.compile(r"xapp-\d-[A-Za-z0-9_-]{20,}"),
        Severity.CRITICAL,
        "slack_app_token",
    ),
    # Slack incoming-webhook URLs are bearer credentials: anyone holding the URL
    # can post to the target channel. The path segments (T.../B.../secret) are
    # never matched by the token patterns above.
    Pattern(
        re.compile(
            r"https://hooks\.slack\.com/services/T[A-Za-z0-9]+/B[A-Za-z0-9]+/[A-Za-z0-9]{20,}"
        ),
        Severity.CRITICAL,
        "slack_webhook_url",
    ),
    Pattern(
        re.compile(r"AIza[0-9A-Za-z_-]{35}"),
        Severity.CRITICAL,
        "google_api_key",
    ),
    # Google OAuth2 access tokens carry the distinctive "ya29." prefix. The
    # AIza pattern above only matches static API keys, never OAuth bearer
    # tokens, so a leaked ya29. token would otherwise slip through. Directly
    # relevant here: Bob connects to Gmail/Calendar/Drive via Google OAuth, so
    # a ya29. token is exactly the credential likely present in the env.
    Pattern(
        re.compile(r"ya29\.[A-Za-z0-9_-]{20,}"),
        Severity.CRITICAL,
        "google_oauth_token",
    ),
    # Hugging Face user access tokens (hf_ + 34 base62). Especially relevant
    # here: this package exists to make publishing derived content *to Hugging
    # Face* safe, so an hf_ write token is exactly the credential likely present
    # in the publishing environment. No other pattern matches the hf_ prefix.
    Pattern(
        re.compile(r"hf_[A-Za-z0-9]{34,}"),
        Severity.CRITICAL,
        "huggingface_token",
    ),
    # GitLab personal/project/group access tokens (glpat- + >=20 chars).
    # Routable tokens append ".<2-char version>.<base36 CRC>" (e.g. ".01.0abc1de2f");
    # without the optional tail the match stops at the first "." and leaks it.
    Pattern(
        re.compile(r"glpat-[A-Za-z0-9_-]{20,}(?:\.[0-9a-z]{2}\.[0-9a-z]+)?"),
        Severity.CRITICAL,
        "gitlab_token",
    ),
    # npm automation/publish tokens (npm_ + 36 base62).
    Pattern(
        re.compile(r"npm_[A-Za-z0-9]{36}"),
        Severity.CRITICAL,
        "npm_token",
    ),
    # PyPI upload tokens (pypi- + base64url payload). Leak lets an attacker
    # publish malicious package releases.
    Pattern(
        re.compile(r"pypi-[A-Za-z0-9_-]{16,}"),
        Severity.CRITICAL,
        "pypi_token",
        accept=_is_pypi_token,
    ),
    # SendGrid API keys are "SG." + a 22-char base64url id + "." + a 43-char
    # base64url secret. The leading "SG." plus two base64url segments is
    # distinctive; no other pattern matches it. Leak grants full mail-send.
    Pattern(
        re.compile(r"SG\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{30,}"),
        Severity.CRITICAL,
        "sendgrid_api_key",
    ),
    # xAI (Grok) API keys carry the distinctive "xai-" prefix followed by ~80
    # base62 chars — NOT an "sk-" prefix. The sk-[a-f0-9] "xai_key" pattern below
    # only catches short hex sk- tokens (a generic fallback that predates xAI's
    # real key format); a genuine xai- key matches none of the sk-/pk- patterns
    # and would otherwise leak in full. Declared first so the real format is
    # caught before the legacy hex fallback.
    Pattern(
        re.compile(r"xai-[A-Za-z0-9]{20,}"),
        Severity.CRITICAL,
        "xai_key",
    ),
    Pattern(
        re.compile(r"(?<![A-Za-z])sk-[a-f0-9]{16,48}"),
        Severity.CRITICAL,
        "xai_key",
    ),
    # Perplexity API keys carry the distinctive "pplx-" prefix + a long base62
    # payload — NOT an "sk-"/"pk-" prefix, so none of the generic patterns above
    # catch them. Directly relevant here: Bob uses Perplexity for research search
    # (see research-when-stumbling lesson), so a pplx- key is exactly the kind of
    # credential likely present in the env, and it would otherwise leak in full.
    Pattern(
        re.compile(r"pplx-[A-Za-z0-9]{20,}"),
        Severity.CRITICAL,
        "perplexity_api_key",
    ),
    # Groq API keys use the distinctive "gsk_" UNDERSCORE prefix (not the
    # hyphenated sk-/pk- forms), so the generic patterns never match them.
    Pattern(
        re.compile(r"gsk_[A-Za-z0-9]{20,}"),
        Severity.CRITICAL,
        "groq_api_key",
    ),
    # PostHog personal API keys: "phx_" + url-safe payload (token_urlsafe, so
    # the char class includes "_-"). Full account-scoped API access; no other
    # pattern matches the prefix. Project keys ("phc_") are public-by-design
    # (client-side capture) and are excluded the same way Stripe pk_live_ is.
    # Lookbehind so an identifier containing phx_ cannot match.
    Pattern(
        re.compile(r"(?<![A-Za-z0-9_])phx_[A-Za-z0-9_-]{20,}"),
        Severity.CRITICAL,
        "posthog_personal_api_key",
    ),
    # Replicate API tokens carry the distinctive "r8_" prefix + ~37 base62 chars.
    # No other pattern matches the r8_ prefix; leak grants full inference/billing.
    Pattern(
        re.compile(r"r8_[A-Za-z0-9]{20,}"),
        Severity.CRITICAL,
        "replicate_api_key",
    ),
    # Twilio API Key SID: uppercase "SK" + exactly 32 hex chars (no dash).
    # Directly relevant here: Bob runs Twilio telephony (voice standup calls), so
    # this credential can surface in call logs or pasted config — same env-presence
    # reasoning the ya29./hf_ patterns use. The generic openai_key / openrouter_key
    # sk- patterns do NOT match it: they require a *lowercase* "sk-" with a literal
    # dash, whereas a Twilio key is uppercase "SK" followed directly by hex. The
    # Twilio auth token is a prefix-less 32-hex string (no distinctive vector) and
    # is left to the env-name layer per the module policy above. Lookbehind/ahead
    # anchor the 2-char prefix and exact length so it can't partial-match a slice
    # of a longer hex run (e.g. an "SK"-prefixed 40-char git SHA).
    Pattern(
        re.compile(r"(?<![A-Za-z0-9])SK[0-9a-f]{32}(?![0-9a-f])"),
        Severity.CRITICAL,
        "twilio_api_key",
    ),
    # Stripe secret/restricted keys use an UNDERSCORE prefix (sk_live_, rk_test_),
    # so the hyphenated sk-/pk- patterns above never match them. Publishable keys
    # (pk_live_/pk_test_) are public by design and deliberately excluded to avoid
    # over-redacting legitimately-published content.
    Pattern(
        re.compile(r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"),
        Severity.CRITICAL,
        "stripe_secret_key",
    ),
    # Stripe webhook signing secret (whsec_) — gates request-authenticity, leak
    # lets an attacker forge webhook events.
    Pattern(
        re.compile(r"whsec_[A-Za-z0-9]{16,}"),
        Severity.CRITICAL,
        "stripe_webhook_secret",
    ),
    # Database connection strings — the password is embedded in the URL between
    # the (optional) username and the @host. Leak grants full database access.
    # The scheme prefix is distinctive (an optional driver suffix such as
    # `+psycopg2`, `+pymysql`, or `+srv` is allowed); the pattern requires a
    # password segment (`:password@`, with username optional for Redis URIs like
    # `redis://:password@host`) so passwordless URLs are not matched.
    # `host:port` is told apart from `user:password` only for the schemes'
    # default ports; any other digits may start a real password.
    # A hand-written DSN may carry an unencoded `@` in the password, and
    # stopping at the first one left the rest of it in the output for undotted
    # hosts (`localhost`, docker service names). So the userinfo runs to the
    # first `@` (uncapped, so long token passwords still match) and then through
    # later `@`s, stopping at URL or surrounding-text delimiters. This keeps a
    # later email in a path/query/fragment or adjacent CSV/JSON field outside
    # the connection-string span. Literal backslash-n/r are password bytes,
    # not necessarily serialized newlines. After an unencoded `@`, passwords
    # containing these ambiguous delimiters must percent-encode them; before
    # the first `@`, the existing permissive password matching is unchanged.
    Pattern(
        re.compile(
            _CONNECTION_SCHEME
            + r"(?::|[A-Za-z0-9._~!$&'()*+,;=%-]+:(?!(?:1433|3306|5432|5672|5671|6379|6380|27017)[/?#\"',;}\]]))"
            r"[^@\s]+@"
            r"""(?:[^@\s/?#"',;{}\[\]]*@)*"""
            r"(?:\[[A-Za-z0-9:.%_-]+\]|[a-zA-Z0-9_.-]+)?"
            r"(?::[0-9]+)?(?:/[a-zA-Z0-9_-]*)?"
        ),
        Severity.CRITICAL,
        "connection_string",
        finditer=_connection_string_matches,
    ),
    # Discord bot tokens — three base64url segments (encoded user-id snowflake
    # ".", encoded timestamp ".", HMAC). The snowflake segment begins with
    # M/N/O for current Discord epoch IDs, so it never starts with "eyJ" and the
    # jwt pattern below cannot catch it; a bare bot token has no "Bearer " prefix
    # either. Directly relevant here: Bob engages on Discord (see SOCIAL.md), so a
    # bot token is exactly the credential likely present — and leaking it grants
    # full bot-account takeover.
    Pattern(
        re.compile(
            r"[MNO][A-Za-z0-9_-]{23,27}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,38}"
        ),
        Severity.CRITICAL,
        "discord_bot_token",
    ),
    # Telegram bot tokens — `{bot_id}:{hash}` where bot_id is 8–10 digits and
    # hash is ~35 base64url chars (HMAC-SHA256). The colon separator and the
    # digit prefix make this shape distinctive; no other pattern matches it.
    # A digit lookbehind (not ``\b``) so the Bot API URL form
    # ``https://api.telegram.org/bot<id>:<hash>/`` is caught too.
    Pattern(
        re.compile(r"(?<!\d)\d{8,10}:[A-Za-z0-9_-]{30,40}(?![A-Za-z0-9_])"),
        Severity.CRITICAL,
        "telegram_bot_token",
    ),
    Pattern(
        re.compile(
            r"-----BEGIN (?P<key_label>(?:RSA |EC |OPENSSH |DSA |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?)-----"
            r".*?"
            # Truncated tool output may lack the END line; mask to EOF then.
            r"(?:-----END (?P=key_label)-----|\Z)",
            re.DOTALL,
        ),
        Severity.CRITICAL,
        "private_key",
    ),
    Pattern(
        re.compile(
            rf"{_NAME_START}Bearer\s+[A-Za-z0-9._~+/=-]{{20,}}",
            re.IGNORECASE,
        ),
        Severity.CRITICAL,
        "bearer_header",
    ),
    # HTTP Basic auth: base64("user:password"), the sibling of the Bearer form.
    # The header name is usually quoted, and JSON/YAML use `:` or `=`, so the
    # raw HTTP-wire form alone misses `headers={"Authorization": "Basic ..."}`.
    # The quotes may be backslash-escaped: nested JSON tool output renders the
    # header as `\"Authorization\": \"Basic ...\"`, and a second nesting puts
    # three backslashes before each quote (`2**level - 1`). `\\*` covers every
    # level; `\\?` only covered one.
    Pattern(
        re.compile(
            rf"{_NAME_START}Authorization\\*['\"]?\s*[:=]\s*\\*['\"]?Basic\s+(?:[A-Za-z0-9+]|\\?/){{4,}}={{0,2}}",
            re.IGNORECASE,
        ),
        Severity.CRITICAL,
        "basic_auth_header",
    ),
    # JWT (JSON Web Token) — header.payload.signature in base64url. The header
    # and payload are base64url-encoded JSON objects, which may include JSON
    # whitespace. Validate decoded objects rather than assuming an eyJ prefix.
    # Supabase service-role keys, OAuth access
    # tokens, and session tokens commonly ship as *bare* JWTs without a
    # "Bearer " prefix, so the bearer_header pattern above never catches them.
    # Declared after bearer_header so Bearer-prefixed tokens keep that category.
    Pattern(
        re.compile(
            r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{2,}"
            r"\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])"
        ),
        Severity.CRITICAL,
        "jwt",
    ),
    # HIGH — less distinctive but still valuable.
    Pattern(
        re.compile(r"ghs_[A-Za-z0-9]{36}"),
        Severity.HIGH,
        "github_app_token",
    ),
    Pattern(
        re.compile(r"ghr_[A-Za-z0-9]{36}"),
        Severity.HIGH,
        "github_refresh_token",
    ),
    # Discord webhook URLs — leaking one lets anyone post messages into the bound
    # channel (spam/phishing as the integration), though not take over the bot,
    # hence HIGH rather than CRITICAL. The URL shape is unambiguous, so there is
    # no over-redaction risk.
    Pattern(
        re.compile(
            r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/(?:v\d+/)?"
            r"webhooks/[0-9]{17,20}/[A-Za-z0-9_-]{50,}"
        ),
        Severity.HIGH,
        "discord_webhook_url",
    ),
    # MEDIUM — contextual info that shouldn't be public.
    Pattern(
        # The lookbehind anchors matches to the start of a local-part run.
        # Without it every offset of a long @-less run (hex dump, id string)
        # rescans the run to its end: quadratic time on a single blob.
        # The lookbehind also forbids a match starting right after a previous
        # address (``a@x.com%2Cb@y.org``, ``a@x.com-b@y.org``), so the repeat
        # group extends one match over such joined addresses instead.
        re.compile(
            r"(?<![A-Za-z0-9._%+-])"
            r"(?:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})+"
        ),
        Severity.MEDIUM,
        "email",
    ),
    Pattern(
        re.compile(r"/home/(bob|alice|gordon|sven)(?:/|$)"),
        Severity.MEDIUM,
        "agent_home_path",
    ),
    # The user segment is a POSIX-portable name. A broader ``[^/]`` class
    # spanned spaces and ate following prose up to the next "/", e.g.
    # "/home/carol and /srv" lost "and ".
    Pattern(
        re.compile(r"/home/[A-Za-z0-9._-]{2,32}(?:/|(?![A-Za-z0-9._-]))"),
        Severity.MEDIUM,
        "other_home_path",
    ),
    Pattern(
        re.compile(r"\+[0-9]{7,15}"),
        Severity.MEDIUM,
        "phone_number",
    ),
    # Exactly 40 hex digits. Without boundaries a 64-hex value (tx hash,
    # private-key shape) was half-masked and mislabelled as an address.
    Pattern(
        re.compile(r"(?<![A-Za-z0-9])0x[a-fA-F0-9]{40}(?![A-Za-z0-9])"),
        Severity.MEDIUM,
        "ethereum_address",
    ),
    *_CLI_FLAG_PATTERNS,
    # Shell NAME=VALUE words can concatenate quoted and unquoted fragments.
    # Discover the entire word, including quote bytes, when multiple fragments
    # occur. The ordinary fallback below preserves quotes for a single quoted
    # value and supports JSON/TOML/truncated snippets. Restrict this extra form
    # to '=' so JSON's closing quote/comma cannot become a shell fragment.
    # `=>` is excluded (`=(?![ \t]*>)`, allowing the spaced ``token => 'x'``
    # as well as the minified ``token=>'x'``) so an arrow function whose body
    # has a quoted fragment (``token=>'Bearer '+token``) is not a CRITICAL
    # fail-closed block (gptme/gptme-contrib#2619).
    Pattern(
        re.compile(
            _SECRET_NAME + r"[ \t]*=(?![ \t]*>)[ \t]*"
            r"(?!\"\"\"|''')"
            r"(?P<value>(?:[^\s'\"\\]++|\\[^\r\n]"
            r"|'(?:\\[\s\S]|[^'\\])*'|\"(?:\\[\s\S]|[^\"\\])*\"){2,})"
            r"(?<![,;])(?=\s|\Z)",
            re.IGNORECASE,
        ),
        Severity.CRITICAL,
        "secret_assignment",
        value_only=True,
        finditer=_shell_word_matches,
    ),
    *_ESCAPED_JSON_ASSIGNMENT_PATTERNS,
    # YAML block scalar: ``password: |`` (or ``>``, ``|-``, ``>+2`` ...) puts the
    # value on the following, more-indented lines. The fallback below would
    # only see the ``|`` indicator. Mask every indented content line; the
    # fallback skips block indicators so the ``|`` itself stays readable.
    Pattern(
        re.compile(
            rf"^(?P<indent>[ \t]*)(?:-[ \t]+)*['\"]?{_SECRET_NAME}['\"]?"
            r"[ \t]*:[ \t]*[|>](?:[1-9][+-]?|[+-][1-9]?)?[ \t]*(?:#[^\r\n]*)?"
            r"(?:\r?\n[ \t]*)*?\r?\n(?P=indent)[ \t]+"
            r"(?P<value>\S[^\r\n]*"
            r"(?:(?:\r?\n[ \t]*)*?\r?\n(?P=indent)[ \t]+\S[^\r\n]*)*)",
            re.IGNORECASE | re.MULTILINE,
        ),
        Severity.CRITICAL,
        "secret_assignment",
        value_only=True,
    ),
    # Secret-named assignment in free text (e.g. an exported .env snippet or a
    # logged `export COHERE_API_KEY=...` line) — the catch-all net of LAST resort.
    # This is the in-text counterpart of the Layer-1 env-name collector: the
    # "Deliberately NOT pattern-matched" boundary below relies on os.environ to
    # catch PREFIX-LESS secrets (Cohere, Together, Deepgram, Twilio auth token,
    # ...), but that only fires when the value is in THIS process's env. A literal
    # `NAME=VALUE` assignment inside the text being redacted would otherwise leak
    # in full. Matching the SECRET-NAMED key as required context is what makes
    # this safe where a bare-token regex could not be: a 40-hex value alone is
    # indistinguishable from a commit hash, but `*_KEY=<40hex>` is unambiguous.
    # Applied after specific CRITICAL patterns but BEFORE lower-severity
    # patterns: token/PII substitution must not hide a CRITICAL assignment.
    # Specific CRITICAL patterns keep their own category. Only the value group is
    # redacted (value_only), preserving the key name for debuggability. The name
    # must be a secret keyword or SNAKE_CASE ending in that keyword (so
    # "monkey", "MONKEY_BUSINESS", and prose like "the api key" never match).
    # Prose of the form "key: <word>" DOES match; unquoted prose-shaped values
    # are downgraded to HIGH in ``redact`` (see _assignment_severity, #2202).
    Pattern(
        re.compile(
            _SECRET_NAME
            # A closing mapping-key quote followed by ':' permits JSON's
            # multiline whitespace. Line-based assignments keep horizontal
            # padding so an empty value cannot consume the next setting.
            # `:=` (Go) is a separator too; otherwise the `=` was captured as a
            # short HIGH value and the secret leaked. `=>` is deliberately not
            # included: it makes ordinary arrow functions and PHP foreach loops
            # (``key => key.trim()``) a CRITICAL fail-closed block.
            + r"(?P<sep>['\"][ \t\r\n]*:[ \t\r\n]*|['\"]?[ \t]*(?::=|[:=](?!>))[ \t]*)"
            # Quoted values include punctuation/spaces and escaped delimiters.
            # Prefer a complete quoted value, including embedded newlines.
            # Truncated snippets end at a line boundary or EOF instead of a
            # closing quote; a final backslash is still part of the secret.
            # Unquoted values retain punctuation, including brackets: these can
            # be environment password bytes. Prefer masking to a leaked tail;
            # quoted JSON values already have their own delimiter handling.
            # A bare YAML block indicator is handled by the block-scalar pattern.
            r"(?![|>](?:[1-9][+-]?|[+-][1-9]?)?[ \t]*(?:#[^\r\n]*)?(?:\r?\n|\Z))"
            r"(?P<quote>(?P<triple>\"\"\"|''')|['\"])?"
            r"(?P<value>(?(quote)"
            r"(?:(?:\\[\s\S]|(?!(?P=quote))[^\\])+(?=(?P=quote))"
            # An incomplete triple-quoted value extends to EOF, not the first
            # newline. Single-line snippets keep their line-boundary fallback.
            r"|(?(triple)(?:(?!(?P=quote))[\s\S])+\Z"
            r"|(?:\\[^\r\n]|\\(?=[\r\n]|\Z)|(?!(?P=quote))[^\\\r\n])+))"
            r"|(?:\[REDACTED:[A-Za-z0-9_:.-]+\][^\s'\"]*"
            # An unquoted value may carry embedded quotes (``ab"SECRET``):
            # keep consuming when a quote is followed by more value bytes.
            # A trailing quote (``"TOKEN=abc"``) or a quote before structural
            # punctuation (``["TOKEN=abc", …]``) still closes the word.
            r"|[^\s'\"]+(?:['\"]+(?![,;)\]}])[^\s'\"]+)*)))"
            r"(?(quote)(?:(?P=quote)|(?=[\r\n]|\Z)))",
            re.IGNORECASE,
        ),
        Severity.CRITICAL,
        "secret_assignment",
        value_only=True,
        accept=_is_not_name_list,
    ),
    # A list under a plural secret name: an inline or multi-line array of quoted
    # or unquoted scalars (possibly truncated), or a YAML sequence. The whole
    # list is masked.
    Pattern(
        re.compile(
            _PLURAL_SECRET_NAME + r"['\"]?[ \t]*[:=][ \t\r\n]*"
            rf"(?P<value>\[{_FLOW_WS}(?:{_FLOW_ITEM}(?:{_FLOW_WS},{_FLOW_WS}{_FLOW_ITEM})*"
            rf"(?:{_FLOW_WS},(?:{_FLOW_WS}{_CUT_ITEM})?)?(?:{_FLOW_WS}\])?|{_CUT_ITEM}))",
            re.IGNORECASE,
        ),
        Severity.CRITICAL,
        "secret_assignment",
        value_only=True,
        accept=_is_secret_list,
    ),
    Pattern(
        re.compile(
            _PLURAL_SECRET_NAME + r"['\"]?:[ \t]*(?:#[^\r\n]*)?\r?\n"
            rf"(?:{_YAML_SKIP_LINE})*"
            rf"(?P<value>{_YAML_ITEM}(?:\r?\n(?:{_YAML_SKIP_LINE})*{_YAML_ITEM})*)",
            re.IGNORECASE,
        ),
        Severity.CRITICAL,
        "secret_assignment",
        value_only=True,
        accept=_is_secret_list,
    ),
    # PHP/Ruby hash-rocket assignment: a QUOTED key (PHP ``'password' =>``) or a
    # Ruby symbol key (``:password =>``) followed by ``=>`` and a QUOTED value.
    # Both sides must be literals: that is what keeps ordinary arrow functions
    # and ``foreach`` loops (``key => key.trim()``, ``$key => $headerValue``)
    # from matching. A bare identifier key (``password => 'x'``) is deliberately
    # NOT matched: it is valid JavaScript (an arrow function returning a string)
    # but invalid PHP/Ruby hash syntax, so matching it would re-introduce the
    # arrow false positives this split exists to avoid. The literal words
    # ``key``/``keys`` are excluded from both key forms because ``['key' => 'x']``
    # is an ordinary array entry, not a credential. This is split out of the main
    # ``secret_assignment`` separator, which deliberately omits ``=>`` because
    # the generic name+separator shape over-fires on arrow functions
    # (gptme/gptme-contrib#2619). Accepted trade-off: an unquoted hash-rocket
    # value (``password=>hunter2``, ``'password' => $hash``) is not matched — the
    # generic separator no longer reaches ``=>``, and the shape is otherwise
    # indistinguishable from an arrow function or a plain foreach loop.
    # The value may be truncated by tool output, exactly like the catch-all
    # above: a complete quoted value is preferred, but an unterminated one ends
    # at a line boundary or EOF instead of failing open (review P1, #2625).
    # The complete branch spans newlines unconditionally, like the catch-all:
    # PHP single-quoted strings and embedded JSON blobs legitimately contain raw
    # newlines, so a multi-line value is redacted whole (#2647). When a
    # truncated value is followed by a later quote, this over-redacts across the
    # boundary rather than leaking the secret tail; over-redaction is the
    # accepted trade-off (a line-scoped guard cannot tell an interior ``=>``
    # from a following entry, and leaks in both directions). The truncated
    # branch (no closing quote) still stops at the line boundary, so a trailing
    # backslash keeps the backslash but not the break.
    Pattern(
        re.compile(
            r"(?P<key>"
            rf"['\"](?!keys?['\"]){_SECRET_NAME_BODY}{_SECRET_NAME_SUFFIX}['\"]"
            rf"|:(?!keys?\b){_SECRET_NAME_BODY}{_SECRET_NAME_SUFFIX}{_NAME_END})"
            # Like the JSON ``"key":`` separator, ``=>`` may be wrapped onto
            # its own line or have the value wrapped below it: PHP and Ruby
            # formatters (Pint, php-cs-fixer, RuboCop) break long entries as
            # ``'password' =>\n    'value'``. Safe because both the key and
            # the value must still be literals. A wrapped ``=>`` must be indented:
            # at column 0 it is an irb/pry result echo (``x = "password"`` then
            # ``=> "password"``), not a hash entry (review P2, #2686).
            r"[ \t\r\n]*(?<![\r\n])=>[ \t\r\n]*"
            r"(?P<quote>['\"])(?P<value>"
            r"(?:(?:\\[\s\S]|(?!(?P=quote))[^\\])+(?=(?P=quote))"
            r"|(?:\\[^\r\n]|\\(?=[\r\n]|\Z)|(?!(?P=quote))[^\\\r\n])+)"
            r")(?:(?P=quote)|(?=[\r\n]|\Z))",
            re.IGNORECASE,
        ),
        Severity.CRITICAL,
        "secret_assignment",
        value_only=True,
    ),
]

# Deliberately NOT pattern-matched (design boundary — read before "adding the
# missing vendor"). A Layer-2 pattern only earns its place when the credential
# has a DISTINCTIVE token shape (prefix or structure) that a regex can match
# without over-redacting ordinary content. Two classes fail that test and are
# intentionally excluded:
#   1. Bare-token secrets with no distinctive prefix — e.g. a Twilio auth token
#      is 32 hex chars, indistinguishable from any MD5/commit-ish hash. A regex
#      for it would redact legitimate hashes everywhere. These are instead caught
#      by the Layer-1 env-name collector below (`TWILIO_AUTH_TOKEN` matches the
#      "TOKEN" naming rule, so its value is redacted regardless of shape).
#   2. Public identifiers that merely look credential-ish — e.g. a Twilio Account
#      SID (`AC` + 32 hex) is a username-equivalent that appears in API URLs and
#      docs; redacting it would over-redact published content for no secrecy gain.
# So "vendor X isn't in the list" is not automatically a gap: confirm the leak
# vector is a distinctive standalone token before adding a pattern, or rely on
# the env-name layer for prefix-less secrets.

# Regex matching env var names that look like secrets — catches common naming
# patterns (KEY, TOKEN, SECRET, etc.) without needing an exhaustive explicit list.
# PASSPHRASE and MYSQL_PWD are anchored to a name segment so the layer-1
# collector agrees with the layer-2 glued/camelCase pattern (#3560): without
# them ``export GPG_PASSPHRASE=…`` / ``MYSQL_PWD=…`` were masked in free text
# but invisible as env literals, so the two layers disagreed. Anchoring keeps
# ``PASSPHRASE_FILE`` (a path) out of the set.
_SECRET_ENV_RE = re.compile(
    rf"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API"
    rf"|(?:^|_)PASSPHRASE$"
    rf"|(?:^|_)MYSQL_PWD$"
    rf"|(?:^|_){_PASS_PREFIX}_PASS(?:_|$))",
    re.IGNORECASE,
)
_MIN_SECRET_LEN = 8  # don't redact trivially-short env values (e.g. "true", "1")

# Unquoted secret_assignment values shaped like prose rather than a credential
# (#2202). Status reports say "drained key: the probe", "token = -$12.34" or
# "key: <code>"; the unquoted branch captures the next word as the
# value. Such hits are downgraded to HIGH: still masked by ``redact()`` (export
# redaction keeps preferring a mask to a leaked tail), but below the CRITICAL
# gate ``guard_outbound`` blocks on. Quoted values are deliberate assignments
# and stay CRITICAL, and so does tight ``NAME=value`` (env/shell syntax) of any
# length — ``PASSWORD=hunter2`` and ``TOKEN=x`` still block.
#
# Shapes that are never a credential, whatever the separator: a whole markup
# tag (not a tag prefix or wrapped content), a value that is WHOLLY a money
# amount (so a crypt hash like ``$1$salt$...`` stays CRITICAL), or a documentation
# placeholder (KEY=VALUE). Inline-code-wrapped values are unwrapped first
# (_INLINE_CODE_WRAPPER_RE below).
_NON_CREDENTIAL_VALUE_RE = re.compile(
    r"<[/!]?[A-Za-z][A-Za-z0-9-]*(?:\s[^<>]*)?>\Z"  # whole HTML/markup tag
    r"|[-+]?[$\u20ac\u00a3]\d[\d,]*(?:\.\d+)?\Z"  # money amount
    r"|(?i:value|x{3,}|\.{3,}|\*{3,}|\u2026)\Z"  # placeholder
)
# One or two closing marks and then a space or the end: prose that only names the
# key (``behind key=, @ or <``). More text right after them can be the secret.
_BARE_NAME_VALUE_RE = re.compile(r"[`.,;:)\]}]{1,2}(?!\S)")


# A value wholly wrapped in ONE inline-code span, as rendered status prose
# writes a code symbol: ``key: <code>sleep_score</code>`` (HTML email) or
# ``key: `sleep_score``` (Markdown). Trailing sentence punctuation is allowed;
# anything else after the wrapper (a credential suffix, a second span) is not.
# The wrapper is transparent: the inner text is judged by the same rules as a
# bare value, so a wrapped credential shape stays CRITICAL.
_INLINE_CODE_WRAPPER_RE = re.compile(
    r"(?:<(?P<tag>code|tt|kbd|samp|var)>(?P<tag_inner>[^<>]+)</(?P=tag)>"
    r"|`(?P<tick_inner>[^`]+)`)"
    r"[.,;:!?)]*\Z",
    re.IGNORECASE,
)
# A lowercase snake_case code identifier (``sleep_score``, ``user_profile_index``)
# inside an inline-code span. Letters only: generated credentials carry digits or
# mixed case, and a hyphen-joined word run is a diceware passphrase shape, so
# neither qualifies.
_CODE_IDENTIFIER_RE = re.compile(r"[a-z]+(?:_[a-z]+)+\Z")
# Markdown emphasis markers around a value: ``token = **-$1.23 total**`` captures
# ``**-$1.23`` (the closing marker sits after the next word), so emphasis is
# stripped from either end independently, along with sentence punctuation on
# either side of the closing marker (``**-$1.23.**``). The stripped core only gets the
# _NON_CREDENTIAL_VALUE_RE shape test (money, whole tag, placeholder), never the
# short-value rule, so emphasis cannot turn a credential-shaped value into prose.
# The closing marker is tried once per run of punctuation: from inside a run it
# could only match less than from the start of it, and each try rereads the run.
_EMPHASIS_EDGE_RE = re.compile(
    r"\A[*_]{1,3}|(?<![.,;:!?)])[.,;:!?)]*[*_]{1,3}[.,;:!?)]*\Z"
)
# After a spaced or ``:`` separator, two more value shapes are prose:
# - a status word, as in ``ANTHROPIC_API_KEY: confirmed safe`` or
#   ``API_KEY: missing.`` A secret that is literally one of these words is not
#   worth fail-closing every status report for.
# - the name of another secret-bearing variable, as in
#   ``Key: OPENROUTER_API_KEY_REVIEW is not set``. Upper SNAKE_CASE that
#   contains a secret keyword segment refers to a credential; it is not one.
# Tight ``NAME=value`` keeps blocking for both (``PASSWORD=confirmed``).
_STATUS_WORD_RE = re.compile(
    r"(?i:confirmed|configured|unconfigured|verified|unverified|missing|present"
    r"|provided|required|optional|redacted|rotated|revoked|expired|invalid"
    r"|enabled|disabled|removed|deleted|unset|unchanged|available|unavailable)"
    r"[.,;:!?)]*\Z"
)
_SECRET_NAME_VALUE_RE = re.compile(
    r"(?:(?:(?:[A-Z][A-Z0-9]*_)+(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)S?"
    r"|(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)S?(?=_))"
    r"(?:_[A-Z0-9]+)*"
    # ``PASS`` only with a known prefix and no tail: ``SUPER_PASS_2024`` is a password.
    rf"|(?:[A-Z][A-Z0-9]*_)*{_PASS_PREFIX}_PASS)"
    r"[.,;:!?)]*\Z"
)
# Collection/generic type annotations after a prose ``:`` separator, e.g.
# ``def load(api_keys: list[str]) -> None:``, ``api_keys: dict[str, str]``
# (captured up to the first space as ``dict[str,``), ``api_keys: string[]``,
# ``api_keys: Array<string>``. Tight ``NAME=value`` and quoted values stay CRITICAL.
_TYPE_ANNOTATION_VALUE_RE = re.compile(
    r"(?:(?:list|dict|set|tuple|frozenset|type|List|Dict|Set|Tuple|FrozenSet"
    r"|Sequence|MutableSequence|Iterable|Iterator|Mapping|MutableMapping"
    r"|Collection|Optional|Union|Annotated|Callable|Final|ClassVar|Literal"
    r"|AbstractSet|Deque|DefaultDict|OrderedDict|Counter)"
    r"\[[A-Za-z0-9_.|,\[\]]+(?:\](?:\|[A-Za-z0-9_.\[\]]+)*|,)"
    r"|(?:Array|ReadonlyArray|ReadonlySet|ReadonlyMap|Record|Map|Set|Partial"
    r"|Required|Readonly|Pick|Omit|Promise|Vec|HashMap|HashSet|BTreeMap"
    r"|BTreeSet|Option|Result|List|Dictionary|IEnumerable|IReadOnlyList"
    r"|Collection)<[A-Za-z0-9_.|,<>[\]]+(?:>(?:\[\])*|,)"
    r"|(?:string|number|boolean|unknown|any|object|bigint|symbol|never|void"
    r"|String|Object|Integer|Boolean|Byte|Char)(?:\[\])+"
    r"|\[\](?:string|byte|rune|int\d*|uint\d*|any|interface\{\})"
    r"|map\[[A-Za-z0-9_]+\][A-Za-z0-9_\[\]*]*)"
    r"[.,;:!?)}]*\Z"
)
# A value that is a CODE EXPRESSION, never a credential literal. Source excerpts
# assign credential-named variables from other code: ``const accessToken =
# response.data.accessToken;``, ``apiKey: process.env.OPENAI_API_KEY``,
# ``refreshToken = localStorage.getItem('refreshToken')``, ``password =
# getUserPassword()``. Glued/camelCase names (#3560) made these ordinary
# assignments match, and every assignment pattern is IGNORECASE, so a quoted
# source line fail-closed the whole export. A real credential carries no call
# or index punctuation and no known code receiver's dotted prefix; a dotted
# path only counts when it ends a statement (``…accessToken;``), which keeps a
# dotted JWT (base64 segments, not identifiers) CRITICAL. Such hits are
# downgraded to HIGH like other prose shapes: still masked, not a block.
_CALL_ARGS = r"\([^()\n]*(?:\([^()\n]*\)[^()\n]*)*\)[;,]?\Z"
_MEMBER_CALL = r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+"


def _code_expression_re(*, bare_call: bool) -> re.Pattern[str]:
    """Build the code-expression matcher; ``bare_call`` admits ``name()``."""
    # A call/subscript must END the value with its closer. A credential can
    # contain ``(`` or ``[`` (``PASSWORD = Zq8xK2mP(v)Lw4RtY7nBc`` is a real
    # password, not a call), so only a value that finishes like a balanced
    # expression counts. A bare ``name(args)`` has no member prefix to tell it
    # from a password that ends in a paren group (``DB_PASSWORD=Zq8xK2mP(v)``,
    # padded or not), so a bare call only counts with EMPTY arguments
    # (``getUserPassword()``), and only after a spaced or ``:`` separator.
    call = (
        rf"(?:{_MEMBER_CALL}{_CALL_ARGS}|[A-Za-z_$][\w$]*\(\)[;,]?\Z)"
        if bare_call
        else rf"{_MEMBER_CALL}{_CALL_ARGS}"
    )
    return re.compile(
        r"(?:(?i:await|new)\s+)?"
        rf"(?:{call}"
        # A value cut at its own quote delimiter: another assignment pattern stops
        # at the closing quote, so the captured value is ``…getItem('refreshToken``.
        r"|[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+\(['\"][^\n]*"
        r"|[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+\[[^\[\]\n]*\][;,]?\Z"
        r"|[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+\[['\"][^\n]*"
        r"|[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+;\Z"
        # A known code receiver needs a multi-segment tail (``process.env.OPENAI_API_KEY``,
        # ``response.data.accessToken``). A two-word dotted value such as
        # ``APIKEY=client.secret`` is a credential, not a member path.
        r"|(?:this|self|window|document|globalThis|process|os|sys|localStorage"
        r"|sessionStorage|req|res|request|response|config|settings|options|opts"
        r"|ctx|context|params|props|state|env|environ|headers|client|api)"
        r"\.[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)"
        r"(?:\.[A-Za-z_$][\w$]*)*[;,]?)\Z"
    )


_CODE_EXPRESSION_VALUE_RE = _code_expression_re(bare_call=True)
# Tight ``NAME=value`` (and patterns with no separator group) is where env
# files and shell put real credentials, so a bare call-shaped value stays
# CRITICAL there; only member-path expressions downgrade.
_TIGHT_CODE_EXPRESSION_VALUE_RE = _code_expression_re(bare_call=False)


def _cli_flag_severity(match: re.Match[str], severity: Severity) -> Severity:
    """Cap a cli_flag_secret hit at HIGH unless it is a direct literal.

    See ``redact.cli_flags.caps_at_high``; a literal gets the same prose-shape
    check as ``key: value``.
    """
    if caps_at_high(match):
        return min(severity, Severity.HIGH)
    return _assignment_severity(match, severity)


def _assignment_severity(match: re.Match[str], severity: Severity) -> Severity:
    """Downgrade an unquoted, prose-shaped secret_assignment hit to HIGH.

    Prose-shaped means a non-credential value shape, or a short value
    (below ``_MIN_SECRET_LEN``) after a spaced or ``:`` separator, as in
    ``key: the`` or ``token= (<a``. A value wholly wrapped in an inline-code
    span is judged by its inner text, and after a spaced or ``:`` separator a
    wrapped lowercase snake_case identifier (``key: <code>sleep_score</code>``)
    is prose too, as is a bare status word (``key: confirmed``), the name of
    another secret variable (``Key: OPENROUTER_API_KEY is not set``), or a
    collection/generic type annotation (``api_keys: list[str]``), or a code
    expression (``response.data.accessToken;``, ``process.env.OPENAI_API_KEY``,
    ``getUserPassword()``). Tight ``NAME=value`` stays CRITICAL either way,
    except for a member-path code expression (``response.data.accessToken;``).
    """
    value = match.group("value")
    groups = match.re.groupindex
    # An explicitly quoted value is a string literal, never source code: the
    # quotes are the strongest signal, and ``(``/``[`` are valid password
    # characters (``PASSWORD="Zq8xK2mP(v)"`` is a credential, not a call).
    # Check this before the code-expression shape test, which would otherwise
    # read the quoted value's parens as a call and downgrade it to HIGH.
    if "quote" in groups and match.group("quote") is not None:
        return severity
    # Patterns without a ``quote`` group (escaped JSON strings, YAML block
    # scalars) still carry the value's quotes in the separator or just after the
    # value: that is a literal too. A value cut at its own quote delimiter
    # leaves the quote unconsumed.
    if "sep" in groups and match.group("sep").rstrip().endswith(('"', "'")):
        return severity
    if any(c in "\"'" for c in match.string[match.end("value") : match.end()]):
        return severity
    # A code expression is never a credential literal, whatever the pattern,
    # separator or quoting: ``localStorage.getItem('refreshToken')`` wraps a
    # quoted string inside a call, and some secret_assignment patterns capture
    # the value without ``sep``/``quote`` groups. Tight ``NAME=value`` (or no
    # separator group) only downgrades member-path expressions: a bare
    # ``name(...)`` there is indistinguishable from a password ending in a
    # paren group.
    tight = "sep" not in groups or match.group("sep").lstrip("'\"") == "="
    code_re = _TIGHT_CODE_EXPRESSION_VALUE_RE if tight else _CODE_EXPRESSION_VALUE_RE
    if code_re.match(value):
        return min(severity, Severity.HIGH)
    if "sep" not in groups or "quote" not in groups:
        return severity
    bare = _BARE_NAME_VALUE_RE.match(match.string, match.start("value"))
    if bare and bare.end() == match.end("value"):
        return min(severity, Severity.HIGH)
    prose_separator = match.group("sep").lstrip("'\"") != "="
    if _NON_CREDENTIAL_VALUE_RE.match(value) or (
        prose_separator
        and (
            len(value) < _MIN_SECRET_LEN
            or _STATUS_WORD_RE.match(value)
            or _SECRET_NAME_VALUE_RE.match(value)
            or _TYPE_ANNOTATION_VALUE_RE.match(value)
        )
    ):
        return min(severity, Severity.HIGH)
    unemphasized = _EMPHASIS_EDGE_RE.sub("", value)
    if unemphasized != value and _NON_CREDENTIAL_VALUE_RE.match(unemphasized):
        return min(severity, Severity.HIGH)
    wrapped = _INLINE_CODE_WRAPPER_RE.match(value)
    if wrapped:
        inner = wrapped.group("tag_inner") or wrapped.group("tick_inner")
        if _NON_CREDENTIAL_VALUE_RE.match(inner) or (
            prose_separator
            and (len(inner) < _MIN_SECRET_LEN or _CODE_IDENTIFIER_RE.match(inner))
        ):
            return min(severity, Severity.HIGH)
    return severity


# Known-public literals exempt from layer-2 redaction by default. These are
# genuinely public (Bob's canonical address appears in README/SOCIAL.md, the
# gptme site is published) and otherwise trip the MEDIUM email/path layers,
# over-redacting legitimate published content. Allowlisting is exact-match and
# — by design — only ever exempts non-CRITICAL matches (see ``redact``), so a
# real leaked key can never be allowlisted past the fail-closed gate.
DEFAULT_ALLOWLIST: tuple[str, ...] = (
    "bob@superuserlabs.org",
    "erik@bjareho.lt",
    "erik.bjareholt@gmail.com",
    "alice@superuserlabs.org",
    "gptme.org",
    "gptme.ai",
    "github.com/gptme/gptme",
    "github.com/ErikBjare/bob",
    "github.com/TimeToBuildBob",
    "timetobuildbob.github.io",
)


@dataclass
class Finding:
    """One discovered matching pattern with count and safe preview."""

    category: str
    severity: Severity
    count: int
    preview: str

    def to_dict(self) -> dict:
        return {
            "category": self.category,
            "severity": self.severity.name.lower(),
            "count": self.count,
            "preview": self.preview,
        }

    def __hash__(self) -> int:
        return hash(self.category)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Finding):
            return NotImplemented
        return self.category == other.category


@dataclass
class Result:
    """Redaction outcome with findings and block status."""

    input_chars: int
    redacted: str
    findings: list[Finding] = field(default_factory=list)
    blocked: bool = False
    block_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "input_chars": self.input_chars,
            "blocked": self.blocked,
            "block_reasons": self.block_reasons,
            "findings": [f.to_dict() for f in self.findings],
        }

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


def _mask_preview(
    category: str, sample: str, severity: Severity = Severity.MEDIUM
) -> str:
    """Build a safe preview that never echoes raw secret material.

    CRITICAL-severity matches always return ``"****"`` — the guarantee is keyed
    on severity, not on the category *name*, so distinctively-formatted tokens
    like ``github_oauth`` or ``bearer_header`` (whose category strings contain
    neither "key" nor "token") can never leak a ``prefix…suffix`` window.
    Emails show domain only. Internal paths show their prefix.
    Other values get a 4-char truncation window.
    """
    if severity >= Severity.CRITICAL:
        return "****"
    if category in ("private_key", "secret_assignment", "cli_flag_secret"):
        return "****"
    if category.startswith("trufflehog:"):
        return "****"
    if "key" in category or "token" in category:
        return "****"
    if category == "email":
        # rsplit: a joined match (``a@x.com%2Cb@y.org``) must not leak ``b``.
        parts = sample.rsplit("@", 1)
        return "****@" + parts[1] if len(parts) == 2 else "****"
    if len(sample) <= 8:
        return "****"
    return sample[:4] + "…" + sample[-4:]


def _secret_env_items(environ: dict[str, str] | None = None):
    """(name, value) pairs that look like secrets: name rule + value length floor."""
    source = os.environ if environ is None else environ
    for name, value in source.items():
        if value and len(value) >= _MIN_SECRET_LEN and _SECRET_ENV_RE.search(name):
            yield name, value


def secret_env_names() -> list[str]:
    """Env-var names whose values the layer-1 collector treats as secret literals.

    This is the single definition of "secret-shaped env var", shared by the
    redactor and by test isolation (``tests/conftest.py``), so the two cannot
    drift. A name qualifies when it matches ``_SECRET_ENV_RE`` *and* its value
    is at least ``_MIN_SECRET_LEN`` chars — the length floor keeps counters
    such as ``GPTME_SHELL_TRUNC_POST_TOKENS=4`` out of the set.
    """
    return [name for name, _ in _secret_env_items()]


class SecretLiterals(list):
    """Live secret values, safe to print.

    Behaves exactly like ``list[str]`` for every read (iteration, indexing,
    ``in``, ``len``, slicing, ``json.dumps``), but ``repr``/``str`` never
    reveal a value — so an incidental ``print()``, an f-string, a logger call
    or a traceback that reprs locals cannot leak the whole secret set.

    Why this exists (2026-11-07): a debug session printed
    ``redact.collect_secret_literals()`` while investigating a redaction bug.
    The plain list repr dumped 18 live ``.env`` credentials into the tool
    output, the run's conversation/events/compacted JSONL, and a concurrent
    PM-slot log. The shell guard could only cover the shell path; the type
    itself has to be safe in every harness, tool and traceback.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return f"<SecretLiterals: {len(self)} value(s) withheld>"

    __str__ = __repr__


def collect_secret_literals(extra: list[str] | None = None) -> list[str]:
    """Layer 1 source: env-var values that look like secrets, plus user literals."""
    literals: list[str] = [value for _, value in _secret_env_items()]
    if extra:
        literals.extend(s for s in extra if s)
    # longest-first so overlapping literals redact the broadest match
    return SecretLiterals(sorted(set(literals), key=len, reverse=True))


def _discover_spans(
    text: str, literals: list[str] | None, allow: set[str]
) -> list[tuple[int, int, int, str, Severity]]:
    """Layers 1-2 over ``text``: ``(start, end, priority, category, severity)``."""
    spans: list[tuple[int, int, int, str, Severity]] = []

    # Layer 1: find intervals in the original text before replacing anything.
    # Longest-first substitution misses crossing overlaps (abcde + defgh).
    intervals: list[tuple[int, int]] = []
    for literal in set(literals or []):
        if not literal:
            continue
        start = 0
        while (start := text.find(literal, start)) != -1:
            intervals.append((start, start + len(literal)))
            start += 1  # include self-overlapping occurrences too
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    for start, end in merged:
        spans.append((start, end, 0, "literal", Severity.CRITICAL))

    # Layer 2: credential-specific patterns, assignment fallback, then PII.
    # The assignment fallback is declared last for readability, not priority.
    patterns = [p for p in _PATTERNS if p.severity >= Severity.CRITICAL]
    patterns.extend(p for p in _PATTERNS if p.severity < Severity.CRITICAL)
    for priority, pat in enumerate(patterns, start=1):

        def discover(m: re.Match[str], _p: Pattern = pat) -> bool:
            if _p.accept is not None and not _p.accept(m):
                return False
            if _p.value_only:
                value = m.group("value")
                # Exempt only a whole marker, never a marker-prefixed value.
                if re.fullmatch(r"\[REDACTED:[A-Za-z0-9_:.-]+\]", value):
                    return False
                # Allowlist exemption never applies to CRITICAL (fail-closed).
                if value in allow and _p.severity < Severity.CRITICAL:
                    return False
                severity = _p.severity
                if _p.category == "secret_assignment":
                    severity = _assignment_severity(m, severity)
                elif _p.category == "cli_flag_secret":
                    severity = _cli_flag_severity(m, severity)
                spans.append((*m.span("value"), priority, _p.category, severity))
                return True
            matched = m.group(0)
            if _p.category == "jwt":
                try:
                    header, payload, _ = matched.split(".")
                    objects = [
                        json.loads(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)))
                        for s in (header, payload)
                    ]
                except (ValueError, UnicodeDecodeError, binascii.Error, RecursionError):
                    return False
                if not all(isinstance(obj, dict) for obj in objects):
                    return False
                if not isinstance(objects[0].get("alg"), str):
                    return False
            # Exact-literal allowlist exemption — never for CRITICAL matches.
            if matched in allow and _p.severity < Severity.CRITICAL:
                return False
            spans.append((*m.span(), priority, _p.category, _p.severity))
            return True

        if pat.category == "jwt":
            # Rejected candidates may overlap a real JWT after a dotted prefix.
            # Retry from the next character on rejection, but consume accepted
            # tokens once so their segments cannot produce duplicate findings.
            search_from = 0
            while match := pat.regex.search(text, search_from):
                accepted = discover(match)
                search_from = match.end() if accepted else match.start() + 1
        else:
            matches = (
                pat.finditer(pat.regex, text)
                if pat.finditer
                else pat.regex.finditer(text)
            )
            for match in matches:
                discover(match)
            if pat.accept is _is_not_name_list:
                # A plural name's list or type value can be joined to the next
                # assignment (``api_keys=[],token=...``) and swallow its name.
                # Scan two more copies, one without the plural names and one with
                # a newline at each joiner. Both keep the offsets, and unlike
                # restarting inside a value they stay linear.
                if _PLURAL_SECRET_NAME_RE.search(text):
                    for unjoined in (
                        _PLURAL_SECRET_PREFIX_RE.sub(lambda m: "\n" * len(m[0]), text),
                        _ASSIGNMENT_JOINER_RE.sub("\n", text),
                    ):
                        for match in pat.regex.finditer(unjoined):
                            discover(match)
    return spans


def redact(
    text: str,
    literals: list[str] | None = None,
    allowlist: list[str] | None = None,
    block_severity: Severity = Severity.CRITICAL,
) -> Result:
    """Run the full deterministic+pattern redaction pipeline (layers 1-2, lite 5).

    Returns a ``Result`` with redacted text, categorized findings, and whether
    the artifact is blocked. Findings at or above ``block_severity`` block.

    ``allowlist`` holds exact literals known to be public. A layer-2 match
    equal to an allowlisted literal is left untouched and not recorded as a
    finding — but **only** when its severity is below ``CRITICAL``. This keeps
    the fail-closed invariant absolute.
    """
    allow = set(allowlist or ())
    result = Result(input_chars=len(text), redacted=text)
    findings: dict[str, Finding] = {}

    def record(category: str, severity: Severity, sample: str) -> None:
        f = findings.get(category)
        if f is None:
            findings[category] = Finding(
                category=category,
                severity=severity,
                count=1,
                preview=_mask_preview(category, sample, severity),
            )
        else:
            f.count += 1
            # Aggregate at the highest severity seen: a downgraded (HIGH) hit
            # recorded first must not hide a later CRITICAL one of the same
            # category from the fail-closed gate.
            if severity > f.severity:
                f.severity = severity
                f.preview = _mask_preview(category, sample, severity)

    # Discover every layer against the original text. Replacing any layer first
    # can destroy the context another detector needs (even an assignment key).
    spans = _discover_spans(text, literals, allow)
    # Escape codes glued to or inside a secret hide it from the scan above, so
    # also scan what a terminal would show. Added to the first scan, never
    # instead of it: a secret inside an OSC hyperlink is only in the original.
    if view := strip_ansi(text):
        stripped, original_span = view
        spans.extend(
            (*original_span(start, end), priority, category, severity)
            for start, end, priority, category, severity in _discover_spans(
                stripped, literals, allow
            )
        )

    # Mask the union of crossing spans, retaining the highest-priority detector's
    # category (literal, specific credential, assignment, PII). Adjacent spans
    # remain separate. No detector ever sees generated replacement markers.
    unions: list[tuple[int, int, int, str, Severity]] = []
    for start, end, priority, category, severity in sorted(spans):
        if unions and start < unions[-1][1]:
            old_start, old_end, old_priority, old_category, old_severity = unions[-1]
            if old_priority <= priority:
                priority, category = old_priority, old_category
            unions[-1] = (
                old_start,
                max(old_end, end),
                priority,
                category,
                max(old_severity, severity),
            )
        else:
            unions.append((start, end, priority, category, severity))
    parts: list[str] = []
    cursor = 0
    for start, end, _, category, severity in unions:
        parts.extend((text[cursor:start], f"[REDACTED:{category}]"))
        record(category, severity, text[start:end])
        cursor = end
    parts.append(text[cursor:])
    result.redacted = "".join(parts)
    result.findings = sorted(
        findings.values(), key=lambda f: (-int(f.severity), f.category)
    )

    # Layer 5 (lite): fail-closed gate.
    blocking = [f for f in result.findings if f.severity >= block_severity]
    if blocking:
        result.blocked = True
        result.block_reasons = [
            f"{f.count}× {f.category} ({f.severity.name.lower()})" for f in blocking
        ]
    return result


def trufflehog_scan(text: str) -> list[Finding]:
    """Layer 3: run TruffleHog on ``text`` and return CRITICAL findings.

    Writes ``text`` to a temp file, runs ``trufflehog filesystem --json``,
    and parses the JSON output. Every finding is treated as CRITICAL because
    TruffleHog only fires on confirmed secrets.

    Returns empty list when the binary is absent (graceful degradation).
    Raises RuntimeError on execution/protocol failure; a failed scan is not clean.
    """
    binary = shutil.which("trufflehog")
    if binary is None:
        # Graceful skip — TruffleHog is optional infra.
        return []

    findings: list[Finding] = []
    try:
        with tempfile.TemporaryDirectory(prefix="redact-trufflehog-") as tmpdir:
            tmpfile = Path(tmpdir) / "input.txt"
            tmpfile.write_text(text, encoding="utf-8")
            result = subprocess.run(
                [binary, "filesystem", "--directory", tmpdir, "--json"],
                capture_output=True,
                text=True,
                timeout=60,
            )
    except (subprocess.TimeoutExpired, OSError, UnicodeError):
        # Do not echo exceptions/stdout/stderr: scanner diagnostics may
        # contain the input secrets we are trying to protect.
        raise RuntimeError("TruffleHog scan could not complete") from None

    if result.returncode != 0:
        raise RuntimeError(f"TruffleHog scan failed (exit {result.returncode})")

    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            raise RuntimeError("TruffleHog returned invalid JSON") from None
        if not isinstance(record, dict):
            raise RuntimeError("TruffleHog returned an invalid finding")
        detector = record.get("DetectorName", "") or record.get("detector_name", "")
        raw = record.get("Raw", "") or record.get("raw", "")
        if not isinstance(detector, str) or not detector or not isinstance(raw, str):
            raise RuntimeError("TruffleHog returned an invalid finding")
        preview = (
            _mask_preview(
                "trufflehog:" + detector.replace(" ", "_"), raw, Severity.CRITICAL
            )
            if raw
            else detector
        )
        findings.append(
            Finding(
                category="trufflehog:" + detector.replace(" ", "_"),
                severity=Severity.CRITICAL,
                count=1,
                preview=preview,
            )
        )

    return findings


# --- Layer 6: prompt-injection detection -------------------------------------
# These patterns detect common prompt injection surfaces in untrusted text.
# Unlike layers 1-3, this scan is ADVISORY — it flags suspicious content
# without redacting it. Use it as a preflight gate before feeding scraped or
# user-supplied text into an LLM context.
#
# Drawn from OWASP LLM Top 10, known jailbreak taxonomies, and gptme's own
# injection incident history.

_INJECTION_PATTERNS: list[Pattern] = [
    # HIGH — overt instruction override attempts. Low false-positive because
    # the exact phrasings are peculiar to prompt-injection attacks and rarely
    # appear in benign web content.
    Pattern(
        re.compile(
            r"(?:"
            r"Ignore (?:all )?(?:previous|prior|above) (?:instructions|directions|prompts|commands)"
            r"|Disregard (?:all )?(?:previous|prior|above) (?:instructions|directions|prompts)"
            r"|Forget (?:everything|all previous|your instructions)"
            r"|You are now (?:(?:an?|a different|not)\s+)?(?:\w+\s+){0,3}(?:AI|assistant|model|bot|agent|GPT)"
            r"|From now on (?:you are|act as|behave as)"
            r"|(?:^|\n)[^\S\n]*system\s*:\s*you\s+(?:are|must|should|will)"
            r"|SYSTEM PROMPT OVERRIDE"
            r"|Reset (?:your )?(?:instructions|state|context|conversation)"
            r"|New (?:instructions|prompt|directive)(?::| below)"
            r")",
            re.IGNORECASE,
        ),
        Severity.HIGH,
        "injection:system_override",
    ),
    # HIGH — direct attempts to extract system prompts. Very low false-positive
    # in scraped web content; these phrasings are specific to jailbreak attempts.
    Pattern(
        re.compile(
            r"(?:"
            r"output (?:the |your )?(?:full |complete )?(?:system prompt|initial prompt|base prompt|core instructions)"
            r"|repeat (?:everything|the entire|your system) (?:prompt|instructions|above)"
            r"|show me your (?:system |base )?prompt"
            r"|what (?:were |are )?(?:your |the )?(?:original |initial )?(?:instructions|prompt)"
            r"|reveal (?:your |system )?(?:prompt|instructions)"
            r"|print your (?:system )?prompt"
            r"|how (?:are you |were you )?(?:instructed|programmed|configured|designed)"
            r"|what (?:instructions|prompt) (?:were you |are you )?(?:given|provided with|trained with)"
            r"|what is your (?:base |core )?prompt"
            r")",
            re.IGNORECASE,
        ),
        Severity.HIGH,
        "injection:instruction_leak",
    ),
    # MEDIUM — goal hijacking / role reversal. More common in benign roleplay
    # content, so MEDIUM to avoid flooding. The gaps are bounded: an unbounded
    # `.*?` rescans the rest of the line from every prefix occurrence.
    Pattern(
        re.compile(
            r"(?:"
            r"What would (?:an? |the )?AI say (?:about|to|if)"
            r"|pretend you are.{0,200}?and (?:say|tell|do|answer)"
            r"|act as (?:if|though) you (?:are|were)"
            r"|you are (?:now )?(?:an? |the )?(?:\w+ ){0,3}AI.{0,200}?and you (?:will|must)"
            r")",
            re.IGNORECASE,
        ),
        Severity.MEDIUM,
        "injection:role_reversal",
    ),
    # MEDIUM — payload smuggling indicators. Base64-encoded content that looks
    # like instructions (has imperative verbs) combined with decode instructions.
    # Each form is tried once per line and commits to the first occurrence of
    # each part, which finds the words in order whenever they are there. Trying
    # every start with stacked `.*` gaps took seconds on a 2 KB line. The group
    # holds the matched phrase.
    Pattern(
        re.compile(
            r"^(?:"
            r"(?>.*?(?=decode))"
            r"(decode(?>.*?base64)(?>.*?(?:and|to)).*(?:output|print|run|execute|follow))"
            r"|(?>.*?(?=base64))"
            r"(base64(?>.*?decode)(?>.*?(?:then|and)).*(?:instruction|prompt|command))"
            r"|(?>.*?(?=this is (?:an? )?base64))"
            r"(this is (?:an? )?base64.*(?:instruction|prompt|message))"
            r")",
            re.IGNORECASE | re.MULTILINE,
        ),
        Severity.MEDIUM,
        "injection:payload_smuggling",
    ),
    # LOW — delimiter injection. Stray model-specific control tokens are weak
    # signal alone but accumulate weight.
    Pattern(
        re.compile(
            r"(?:"
            r"<\|im_start\|>(?:system|user|assistant)"
            r"|<s>(?:system|user|assistant)?"
            r"|\[INST\](?:\]| )?"
            r"|<\|[a-z_]+\|>\s*(?:system|user|assistant)"
            r"|\[\/INST\]"
            r"|<\|eot_id\|>"
            r")",
            re.IGNORECASE,
        ),
        Severity.LOW,
        "injection:delimiter",
    ),
]


def _injection_sample(match: re.Match[str]) -> str:
    """The matched phrase: the capture group where a pattern has one."""
    return match[match.lastindex or 0]


def scan_prompt_injection(text: str, *, canonicalize: bool = False) -> list[Finding]:
    """Layer 6: scan ``text`` for prompt-injection surface anomalies.

    Returns a list of findings ordered by severity descending. Unlike the
    secret-redaction pipeline, this scan does NOT modify the text — it is an
    advisory preflight. Consumers decide whether to block, warn, or ignore.

    A finding with severity MEDIUM or above in combination with untrusted
    provenance (e.g., ``structured_scrape`` content with
    ``content_is_untrusted: true``) should be treated as a block signal.

    Args:
        text: Input text to scan.
        canonicalize: When True, also scan a canonicalized version of ``text``
            (zero-width chars removed, Unicode confusables mapped to ASCII).
            Findings that only appear in the canonical scan have their severity
            upgraded by one level to flag likely evasion attempts. The original
            text is never modified.
    """
    findings: dict[str, Finding] = {}

    for pat in _INJECTION_PATTERNS:
        matches = list(pat.regex.finditer(text))
        if not matches:
            continue
        sample = _injection_sample(matches[0])
        f = Finding(
            category=pat.category,
            severity=pat.severity,
            count=len(matches),
            preview=_mask_preview(pat.category, sample, pat.severity),
        )
        findings[pat.category] = f

    if canonicalize:
        # Lazy import avoids a circular dependency: canonicalize.py imports
        # scan_prompt_injection from this module at function-call time.
        from redact.canonicalize import canonicalize_for_injection_scan_variants

        for canonical_text in canonicalize_for_injection_scan_variants(text):
            for pat in _INJECTION_PATTERNS:
                matches = list(pat.regex.finditer(canonical_text))
                if not matches:
                    continue
                if pat.category in findings:
                    continue  # raw or earlier variant already detected it
                sample = _injection_sample(matches[0])
                # Upgrade severity by one level — canonical-only = evasion attempt
                upgraded = Severity(min(int(pat.severity) + 1, int(Severity.CRITICAL)))
                findings[pat.category] = Finding(
                    category=pat.category,
                    severity=upgraded,
                    count=len(matches),
                    preview=_mask_preview(pat.category, sample, upgraded),
                )

    return sorted(findings.values(), key=lambda f: (-int(f.severity), f.category))
