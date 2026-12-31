"""Find the shell commands in the JavaScript source of a Codex ``exec`` call.

Codex code mode wraps its shell commands in JavaScript::

    const r = await tools.exec_command({cmd: "git status", workdir: "/repo"});

Only the lexical structure is read, not the program: a call written inside a
string, comment or regular expression runs nothing, so it is not a command.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator

_CALL = re.compile(r"\btools\.exec_command\s*\(\s*")
_INTERESTING = re.compile(r"""["'`/{}]""")
_QUOTED = {
    # A quoted string can't hold a bare newline: stop there, so one stray quote
    # does not hide the rest of the source.
    '"': re.compile(r'"(?:[^"\\\n]|\\.)*"?', re.DOTALL),
    "'": re.compile(r"'(?:[^'\\\n]|\\.)*'?", re.DOTALL),
}
_TEMPLATE_TEXT = re.compile(r"(?:[^`\\$]|\\.|\$(?!\{))*", re.DOTALL)
_COMMENT = re.compile(r"//[^\n]*|/\*.*?(?:\*/|\Z)", re.DOTALL)
_REGEX = re.compile(r"/(?:[^/\\\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/")
# A slash after one of these starts a regular expression; elsewhere it divides.
# So does one after ``i++`` or ``i--``.
_BEFORE_REGEX = re.compile(
    r"(?:\A|[(,=:\[!&|?{};+\-*%<>~^]"
    r"|(?<![.\w$])(?:return|typeof|case|in|of|await|yield|void|delete|throw|new|instanceof|do|else))"
    r"(?<!\+\+)(?<!--)\Z"
)
_BRACKET = re.compile(r"[{}()\[\],]")
_KEY = re.compile(r"""(["']?)([A-Za-z_$][\w$]*)\1\s*:\s*""")
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')


def _blank(text: str) -> str:
    return " " * len(text)


def mask_js(source: str) -> str:
    """*source* with strings, comments and regular expressions blanked out.

    The length is unchanged, so an offset in the result is an offset in
    *source*. Code inside a template's ``${...}`` does run, and stays.
    """
    out: list[str] = []
    # One entry per open template ``${``: the braces still open inside it.
    templates: list[int] = []
    # The end of the code read so far, to tell a division from a regex. A string
    # counts as one quote: a slash after it divides.
    before = ""
    position = 0

    def template_text(start: int) -> int:
        """Blank template text from *start*; return where the code resumes."""
        match = _TEMPLATE_TEXT.match(source, start)
        end = match.end() if match else start
        out.append(_blank(source[start:end]))
        if source.startswith("${", end):
            templates.append(0)
            out.append("  ")
            return end + 2
        out.append(_blank(source[end : end + 1]))
        return end + 1

    while (found := _INTERESTING.search(source, position)) is not None:
        start = found.start()
        code = source[position:start]
        out.append(code)
        if code.strip():
            before = (before + code).rstrip()[-16:]
        char = source[start]
        position = start + 1
        if char in _QUOTED:
            match = _QUOTED[char].match(source, start)
            position = match.end() if match else position
            out.append(_blank(source[start:position]))
            before = '"'
        elif char == "`":
            out.append(" ")
            before = '"'
            position = template_text(position)
        elif char == "/":
            match = _COMMENT.match(source, start)
            if match is None and _BEFORE_REGEX.search(before):
                match = _REGEX.match(source, start)
            if match is None:
                out.append(char)
                before = char
            else:
                position = match.end()
                out.append(_blank(match.group()))
                if match.re is _REGEX:
                    before = '"'
        elif char == "}" and templates and templates[-1] == 0:
            templates.pop()
            out.append(" ")
            before = '"'
            position = template_text(position)
        else:
            if templates:
                templates[-1] += 1 if char == "{" else -1
            out.append(char)
            before = char
    out.append(source[position:])
    return "".join(out)


def _properties(source: str, masked: str, start: int) -> dict[str, str | None] | None:
    """The properties of the object literal opening at *start*.

    A property is None if its value can't be read, and missing only if it is not
    set. The whole result is None if the object never closes. This is a lexical reader, not JavaScript syntax
    validation; it does not reject every malformed program.
    """
    values: dict[str, str | None] = {}
    depth = 0
    entry = start + 1
    for bracket in _BRACKET.finditer(masked, start):
        char = bracket.group()
        if char in "{([":
            depth += 1
            continue
        if char in "})]":
            depth -= 1
        if depth > 1 or (char != "," and depth == 1):
            continue
        # An entry ends here. Comments before its key are blank in the mask, but
        # so is a quoted key: step over the whitespace and comments only.
        while entry < bracket.start():
            if source[entry].isspace():
                entry += 1
            elif comment := _COMMENT.match(source, entry):
                entry = comment.end()
            else:
                break
        if key := _KEY.match(source, entry, bracket.start()):
            values[key[2]] = None  # as in JavaScript, the last one counts
            literal = _JSON_STRING.match(source, key.end(), bracket.start())
            # ``"tee /tmp/" + name`` is not the whole value.
            if literal and not masked[literal.end() : bracket.start()].strip():
                try:
                    values[key[2]] = json.loads(literal.group())
                except ValueError:
                    pass
        elif unknown := masked[entry : bracket.start()].strip():
            if re.fullmatch(r"[A-Za-z_$][\w$]*", unknown):
                values[unknown] = None  # shorthand sets only its own key
            else:
                # A spread or computed key can set any argument, also one not
                # named here. Don't guess; later explicit keys count.
                values = dict.fromkeys([*values, "cmd", "workdir"])
        entry = bracket.end()
        if depth <= 0:
            return values
    return None


def exec_command_calls(source: str) -> Iterator[dict[str, str | None]]:
    """The arguments of each ``tools.exec_command`` call.

    One dict per call, in source order. An argument whose value is not a
    double-quoted literal is None: it is set, but not known.
    """
    masked = mask_js(source)
    for call in _CALL.finditer(masked):
        start = call.end()
        if not masked.startswith("{", start):
            yield {}
        elif (properties := _properties(source, masked, start)) is not None:
            yield properties
        else:
            return
