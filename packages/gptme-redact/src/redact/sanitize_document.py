"""Document-conversion safety scanner for Markdown artifacts.

Validates firecrawl / anydoc-converted Markdown documents for attack vectors
that survive the Word / PDF / Excel -> Markdown pipeline before agents
consume them. Three classes of harm survive naive conversion to Markdown:

1. **Formula injection** -- spreadsheet cells like ``=cmd|'/c calc'!A0``
   render as plain text in Markdown but get interpreted as code if ever
   re-imported into a spreadsheet or processed by a formula-aware tool.
   The canonical CSV injection class (CWE-1236).
2. **HTML / script injection** -- ``<script>alert(1)</script>``,
   ``<img onerror=...>``, ``javascript:`` href attributes that survive a
   Markdown converter's ``passthrough`` mode or incomplete sanitization.
3. **Suspicious metadata comments** -- author names, file paths, revision
   comments, tracked changes embedded as Markdown text by the converter.

Detection is advisory (mirrors :func:`redact.scan_prompt_injection`); callers
decide whether to block, warn, or ignore based on the severity mix. Unlike
the secret-redaction pipeline, this scan does NOT modify the text -- it
returns a typed :class:`Finding` list and leaves content rewriting to a
downstream step.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser

from . import Finding, Severity, redact

# --- Formula injection (CSV injection / CWE-1236) ----------------------------
# The classic spreadsheet formula trigger set: the four characters that
# spreadsheets re-interpret on cell entry. Each match has to be either at
# the start of a line (after optional whitespace) OR right after a Markdown
# table pipe (``|``) followed by optional whitespace -- Markdown tables are
# the #1 surface firecrawl / anydoc produces from Excel/CSV exports.
#
# Formulas can begin with a string, sheet name, sign, implicit intersection,
# identifier or array, as well as a letter, digit or parenthesis. Leave ``=``
# out of the tail so Markdown headings and underlines stay out. Only ``=``
# may skip whitespace before its expression; signed Markdown list items stay
# out, and signed candidates still need the payload check below.
_FORMULA_TRIGGERS = ("=", "@", "+", "-")
# A leading bracket must name a workbook; ordinary Markdown links stay prose.
_UNQUOTED_WORKBOOK = r"\[[^\[\]|\n]+\][\w.]*![\w$#']"
_FORMULA_TAIL = r"""(?:[A-Za-z0-9($\\'"@+_{-]|""" + _UNQUOTED_WORKBOOK + ")"

# Build one regex that matches any of the four triggers at line-start OR
# after a table pipe. re.MULTILINE makes ``^`` match per line; we keep the
# ``|`` alternative for in-cell detection.
_FORMULA_REGEX = re.compile(
    r"(?:^|\|)[^\S\n]*(?P<trigger>"
    + "|".join(re.escape(t) for t in _FORMULA_TRIGGERS)
    + r")"
    + r"(?P<gap>(?:(?<==)[^\S\n]*)?)"
    # A cell made only of these operators is a decorative rule, not an expression.
    + r"(?![=+-]+[^\S\n]*(?:\||$))"
    + _FORMULA_TAIL,
    re.MULTILINE,
)

# ``=`` immediately followed by an expression is a formula. A spaced ``=``
# also occurs in prose, so it needs the same payload check as signed text.
# ``+``, ``-`` and ``@`` are also ordinary Markdown text: signed deltas
# (``| -5ms |``, ``| +12 |``) and
# ``@username`` mentions. A spreadsheet evaluates those to a number or a
# ``#NAME?`` error; neither executes anything. Those three triggers therefore
# only count when the cell also carries a payload: a function call
# (``+HYPERLINK(...)``, ``@SUM(...)``), a DDE reference
# (``-2+3+cmd|' /C calc'!A0``) or a reference to another workbook
# (``+0+'\\\\host\\share\\[b.xlsx]S'!A1``), which is fetched on open.
_PAYLOAD_REQUIRED_TRIGGERS = frozenset({"+", "-", "@"})
# Formula syntax puts ``(`` directly after the function name, and the first
# call in a formula follows the trigger, an operator or ``(``. That keeps prose
# like ``@user please check parse_args()`` and a unit suffix like ``5ms(``
# out. The call only counts inside the trigger's own cell: a call in a later
# cell of the row (``| -5ms | see git-log(1) |``) is prose, not part of the
# signed formula. The cell end is pipe-aware, so a pipe inside a string
# literal (``+0&"|"&WEBSERVICE(...)``) does not cut the cell short.
#
# A space before the bracket (``+HYPERLINK ("http://...","x")``) also counts,
# but only for a function that reaches outside the sheet, so prose like
# ``@user foo (bar)`` or ``-count (old)`` stays out. Those names also count as
# an argument, so a spaced harmless wrapper (``+IF (1,WEBSERVICE (A1))``) does
# not hide one, and without the space they count anywhere in the cell. Whether
# LibreOffice Calc and Google Sheets run the spaced form on import or paste was
# not tested; it is blocked as if they do.
_EXTERNAL_FUNCTIONS = (
    "DDE",
    "GOOGLEFINANCE",
    "GOOGLETRANSLATE",
    "HYPERLINK",
    "IMAGE",
    "IMPORTDATA",
    "IMPORTFEED",
    "IMPORTHTML",
    "IMPORTRANGE",
    "IMPORTXML",
    "INDIRECT",
    "REGISTER.ID",
    "RTD",
    "SQL.REQUEST",
    "STOCKHISTORY",
    "WEBSERVICE",
)
_EXTERNAL_NAMES = "|".join(re.escape(name) for name in _EXTERNAL_FUNCTIONS)
_FUNCTION_CALL_REGEX = re.compile(
    r"[-+*/^&=<>(@][^\S\n]*[A-Za-z_][\w.]*\("
    # ``_xlfn.`` is the prefix Excel stores newer functions under.
    rf"|[-+*/^&=<>(@,;:{{][^\S\n]*(?:_xl\w+\.)*(?i:{_EXTERNAL_NAMES})[^\S\n]*\("
    rf"|(?<![A-Za-z0-9])(?i:{_EXTERNAL_NAMES})\("
)
# DDE is ``app|topic!item``. In a Markdown table the ``|`` also ends the cell,
# so the app name is the last token before a pipe (optionally pipe-escaped,
# optionally padded by the table serializer) and the ``!item`` part sits later
# on the same line. Excel launches the app whatever the item is (``!A0``,
# ``!A``, ``!''``), so any ``!`` glued to a following character counts; only the
# prose shapes ``Warning!``, ``a != b`` and ``![image](...)`` are left out.
# Because the DDE pipe is also the cell separator, a signed word cell followed
# by such a ``!`` in a later cell of the same row still reads as DDE: fail
# closed.
_DDE_APP_PIPE_REGEX = re.compile(r"(?<![\w.])[A-Za-z][\w.]*[^\S\n]*\\?\|")
_DDE_ITEM_REGEX = re.compile(r"![^\s|=\[]")
# A quoted sheet name (``''`` is an apostrophe in it), followed by ``!`` or, in
# LibreOffice, ``#``. With a path or a ``[book]`` in it, it names another file.
_QUOTED_SHEET = r"(?<!')'(?:[^'\n]|'')*'[!#]"
_WORKBOOK_REGEX = re.compile(_QUOTED_SHEET + "|" + _UNQUOTED_WORKBOOK)
# What decides where a cell ends: pipes, string quotes, and quoted sheet names,
# whose own ``"`` or ``|`` (``'a"b'!A1``) is not a quote or a separator.
_CELL_TOKEN_REGEX = re.compile(r"\"|\||" + _QUOTED_SHEET)


def _cell_ends(
    text: str, line_start: int, line_end: int
) -> tuple[list[int], list[int]]:
    """Token positions on one line, and where a cell read from each token ends.

    A cell starting at ``pos`` ends at ``ends[bisect_right(positions, pos)]``.
    A ``|`` inside a string literal does not end the cell. Quotes pair up from
    the cell's own start, so a stray ``"`` in an earlier cell (``5" screen``)
    does not shift them; a quote with no partner on the line is prose. Filled
    from the right, so the line is read once however many cells it has.
    """
    tokens = list(_CELL_TOKEN_REGEX.finditer(text, line_start, line_end))
    ends = [line_end] * (len(tokens) + 1)
    next_quote = -1
    for i in range(len(tokens) - 1, -1, -1):
        token = tokens[i].group()
        if token == "|":
            ends[i] = tokens[i].start()
        elif token == '"':
            ends[i] = ends[i + 1] if next_quote == -1 else ends[next_quote + 1]
            next_quote = i
        else:
            ends[i] = ends[i + 1]
    return [t.start() for t in tokens], ends


def _formula_matches(text: str) -> list[re.Match[str]]:
    """Formula-trigger matches whose cell can execute when re-imported.

    Calls, workbook references and DDE parts are located by bisecting position
    lists computed once, and each line's cell ends are computed once, so the
    scan stays linear in ``len(text)``.
    """
    matches: list[re.Match[str]] = []
    candidates = list(_FORMULA_REGEX.finditer(text))
    if not any(
        m.group("trigger") in _PAYLOAD_REQUIRED_TRIGGERS or m.group("gap")
        for m in candidates
    ):
        return candidates
    # Calls and references to another workbook: both count by where they start.
    payloads = sorted(
        [m.start() for m in _FUNCTION_CALL_REGEX.finditer(text)]
        + [
            m.start()
            for m in _WORKBOOK_REGEX.finditer(text)
            if any(c in m.group() for c in "\\/[")
        ]
    )
    dde_apps = list(_DDE_APP_PIPE_REGEX.finditer(text))
    dde_app_starts = [m.start() for m in dde_apps]
    dde_items = [m.start() for m in _DDE_ITEM_REGEX.finditer(text)]
    line_end = -1
    positions: list[int] = []
    ends: list[int] = []
    for match in candidates:
        if not (
            match.group("trigger") in _PAYLOAD_REQUIRED_TRIGGERS or match.group("gap")
        ):
            matches.append(match)
            continue
        start = match.start("trigger")
        # Matches arrive in order: find each line's cells once, not per cell.
        if start > line_end:
            line_start = text.rfind("\n", 0, start) + 1
            line_end = text.find("\n", start)
            if line_end == -1:
                line_end = len(text)
            positions, ends = _cell_ends(text, line_start, line_end)
        cell_end = ends[bisect_right(positions, start)]
        i = bisect_left(payloads, start)
        if i < len(payloads) and payloads[i] < cell_end:
            matches.append(match)
            continue
        # Any pipe up to the cell end can be the DDE one, quoted or not.
        i = bisect_right(dde_app_starts, start)
        if i == len(dde_apps) or dde_apps[i].end() - 1 > cell_end:
            continue
        i = bisect_left(dde_items, dde_apps[i].end())
        if i < len(dde_items) and dde_items[i] < line_end:
            matches.append(match)
    return matches


# --- HTML / script injection --------------------------------------------------
# Markdown converters vary in their ``passthrough`` strictness -- common
# config lets raw HTML through. We group into a single category per
# document (HTML script) but match several distinct sub-patterns so the
# count reflects actual occurrences across the file.
_HTML_SCRIPT_REGEX = re.compile(
    r"(?:"
    # Script / iframe / object / embed -- executable semantics even if
    # converter stripped their contents. Listed first for category
    # dominance.
    r"<\s*(?:script|iframe|object|embed|form|svg|math)\b"
    r"|"
    # URI destinations and event attributes are scanned separately using the
    # HTML parser, not by matching attribute-shaped text in prose.
    # Dangerous HTML tags that stage payloads (CSS exfil, meta refresh,
    # base href hijack).
    r"<\s*/?\s*(?:base|link|meta|style|applet|frame|frameset)\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)


# Inline and reference-definition destinations. The bounded definition indent
# and link opener avoid interpreting entity-escaped HTML/prose as a destination.
_MARKDOWN_URI_REGEX = re.compile(
    r"(?:\]\(\s*|^[ ]{0,3}\[(?:\\.|[^\]\\\r\n])+\]:"
    r"[ \t]*(?:\r?\n[ \t]*)?)"
    r"(?:<(?P<angle>[^<>\r\n]*)>|(?P<bare>[^\s)<>]+))"
    # Autolink (``<scheme:...>``).
    r"|<(?P<autolink>[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*)>",
    re.MULTILINE,
)

_URI_ATTRIBUTES = frozenset({"href", "src", "action", "formaction", "xlink:href"})
_DANGEROUS_SCHEME_REGEX = re.compile(
    r"^(?:javascript|vbscript|data)\s*:", re.IGNORECASE
)
# CommonMark backslash escapes apply only to ASCII punctuation. Process these
# and character references together so an escaped ampersand is not decoded twice.
_MARKDOWN_ESCAPE_REGEX = re.compile(
    r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\]\\^_`{|}~])"
    r"|&(?:\#[xX][0-9a-fA-F]{1,6}|\#[0-9]{1,7}|[A-Za-z][A-Za-z0-9]+);"
)
_URL_EDGE_CONTROLS = "".join(chr(c) for c in range(33))
_URL_IGNORED_WHITESPACE = str.maketrans("", "", "\t\n\r")


class _HtmlUriScanner(HTMLParser):
    """Check actual HTML URI and event attributes, not entity-escaped prose.

    HTMLParser decodes character references in attribute values exactly once.
    Never unescape the document: escaped tags and payload examples are text,
    and decoding them globally would create spurious findings.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.matches: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            # Event handlers form an extensible browser attribute family. Treat
            # on* attributes conservatively rather than maintaining a stale list.
            if re.fullmatch(r"on[a-z]+", name) and value is not None:
                self.matches.append(self.get_starttag_text() or tag)
                continue
            if name not in _URI_ATTRIBUTES or value is None:
                continue
            # URL parsing removes tabs/newlines anywhere and leading C0
            # controls/spaces before interpreting the scheme.
            normalized = value.translate(_URL_IGNORED_WHITESPACE).lstrip(
                _URL_EDGE_CONTROLS
            )
            if _DANGEROUS_SCHEME_REGEX.match(normalized):
                self.matches.append(self.get_starttag_text() or tag)


# --- Suspicious metadata ------------------------------------------------------
# Office-suite converters frequently leave HTML-comment metadata in the
# Markdown body. We flag any HTML comment that mentions any of the leak
# keywords below; a clean Markdown document has no HTML comments at all,
# so the false-positive cost is low.
_METADATA_KEYWORDS = (
    "author",
    "revision",
    "track",
    "version",
    "modified",
    "created",
    "lastedit",
    "filename",
    "filepath",
    "owner",
    "company",
    "template",
    "lastmodifiedby",
)


def _html_comment_bodies(text: str) -> list[str]:
    """Bodies of `<!-- ... -->` comments, in linear time.

    A lazy `<!--(.*?)-->` regex rescans to the end of the input from every
    unclosed opener. Nothing after an unclosed opener can close a comment.
    """
    bodies: list[str] = []
    start = text.find("<!--")
    while start != -1:
        end = text.find("-->", start + 4)
        if end == -1:
            break
        bodies.append(text[start + 4 : end])
        start = text.find("<!--", end + 3)
    return bodies


_METADATA_KEYWORD_REGEX = re.compile(
    r"\b(?:" + "|".join(_METADATA_KEYWORDS) + r")\b",
    re.IGNORECASE,
)


# --- Result envelope ----------------------------------------------------------
# Distinct from :class:`redact.Result`: this scan does not produce a
# redacted string, so re-using ``Result`` would force callers to deal
# with a fake ``redacted`` field. The lighter envelope carries just what
# consumers need: ordered findings + a flag that any finding at-or-above
# the threshold should block publication.
@dataclass
class DocumentScanResult:
    """Outcome of a single :func:`scan_document` invocation.

    Attributes:
        input_chars: Length of the input Markdown text.
        findings: Findings ordered by severity descending then category.
        blocked: True when at least one finding is at or above
            ``block_severity``. Default threshold is HIGH; callers can
            override by checking ``findings`` directly.
    """

    input_chars: int
    findings: list[Finding]
    blocked: bool = False

    def to_dict(self) -> dict:
        return {
            "input_chars": self.input_chars,
            "blocked": self.blocked,
            "findings": [f.to_dict() for f in self.findings],
        }


# --- Helpers ------------------------------------------------------------------
def _preview(category: str, sample: str) -> str:
    """Build a safe preview string for a finding.

    Redacts secrets before truncating so partial credentials cannot escape
    detection. Keeps a short, single-line sample for report-mode diagnostics.
    """
    sample = redact(sample).redacted.strip().replace("\n", " ")
    if len(sample) > 60:
        sample = sample[:57] + "..."
    return f"{category}: {sample!r}" if sample else category


# --- Public API ---------------------------------------------------------------
def scan_document(
    text: str,
    *,
    block_severity: Severity = Severity.HIGH,
) -> DocumentScanResult:
    """Scan a Markdown document for formula / HTML / metadata injection.

    Detection-only -- does not modify ``text``. Returns a
    :class:`DocumentScanResult` with findings ordered by severity
    descending.

    Args:
        text: Markdown content to scan.
        block_severity: Minimum severity that flips ``result.blocked``
            to True. Default ``HIGH`` matches the common "anything
            serious blocks" preflight posture; callers can pass
            ``CRITICAL`` to block only on formula injection (the most
            reliable class) or ``LOW`` to treat any suspicious surface
            as a blocker.

    Returns:
        :class:`DocumentScanResult` with findings and a ``blocked`` flag.
    """
    findings: dict[str, Finding] = {}
    input_chars = len(text)
    # A lone CR ends a line in Markdown and in spreadsheets; ``^`` needs LF.
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    # 1. Formula injection -- CRITICAL because re-importing the cell into
    # a spreadsheet (the canonical agent follow-up path) executes the
    # payload.
    formula_matches = _formula_matches(text)
    if formula_matches:
        findings["formula_injection"] = Finding(
            category="formula_injection",
            severity=Severity.CRITICAL,
            count=len(formula_matches),
            preview=_preview("formula_injection", formula_matches[0].group(0)),
        )

    # 2. HTML / script injection -- HIGH because browser-rendered
    # Markdown (GitHub, GitLab, VS Code, MkDocs) honors raw HTML.
    uri_scanner = _HtmlUriScanner()
    uri_scanner.feed(text)
    uri_scanner.close()
    html_matches = [m.group(0) for m in _HTML_SCRIPT_REGEX.finditer(text)]
    html_matches.extend(uri_scanner.matches)
    for match in _MARKDOWN_URI_REGEX.finditer(text):
        destination = (
            match.group("angle") or match.group("bare") or match.group("autolink") or ""
        )
        decoded = _MARKDOWN_ESCAPE_REGEX.sub(
            lambda m: m.group(1) if m.group(1) is not None else unescape(m.group(0)),
            destination,
        )
        normalized = decoded.translate(_URL_IGNORED_WHITESPACE).lstrip(
            _URL_EDGE_CONTROLS
        )
        if _DANGEROUS_SCHEME_REGEX.match(normalized):
            html_matches.append(match.group(0))
    if html_matches:
        findings["html_script"] = Finding(
            category="html_script",
            severity=Severity.HIGH,
            count=len(html_matches),
            preview=_preview("html_script", html_matches[0]),
        )

    # 3. Suspicious metadata -- MEDIUM. Information leak rather than
    # code execution, but author / revision / file-path comments are
    # the most common carry-over from Word/Excel converters and worth
    # flagging.
    metadata_comments: list[str] = []
    for body in _html_comment_bodies(text):
        if _METADATA_KEYWORD_REGEX.search(body):
            metadata_comments.append(body)
    if metadata_comments:
        findings["metadata_leak"] = Finding(
            category="metadata_leak",
            severity=Severity.MEDIUM,
            count=len(metadata_comments),
            preview=_preview("metadata_leak", metadata_comments[0]),
        )

    ordered = sorted(findings.values(), key=lambda f: (-int(f.severity), f.category))
    blocked = any(int(f.severity) >= int(block_severity) for f in ordered)

    return DocumentScanResult(
        input_chars=input_chars,
        findings=ordered,
        blocked=blocked,
    )


__all__ = [
    "DocumentScanResult",
    "scan_document",
]
