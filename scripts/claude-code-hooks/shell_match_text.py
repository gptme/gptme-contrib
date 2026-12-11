"""Strip literal data from shell text before heuristic lesson matching.

This is not a full shell parser: nested command substitutions inside parameter
expansions are not modelled. It must not be used for authorization decisions.
"""

import re

_HEREDOC_RE = re.compile(
    r"(?P<head>(?<!<)<<-?(?!<)\s*(?P<q>['\"]?)(?P<word>[A-Za-z_]\w*)(?P=q)[^\n]*)\n"
    r"(?:.*?^[ \t]*(?P=word)[ \t]*$|.*\Z)",
    re.DOTALL | re.MULTILINE,
)


def strip_quoted_spans(text: str) -> str:
    """Remove single/double-quoted string literals and heredoc bodies from shell text.

    Quoted spans in bash commands are data (grep patterns, python strings, etc.),
    not intent. Stripping them prevents false lesson matches triggered by literals
    inside commands like ``grep 'SKILL\\|skill'`` or ``python -c "import foo"``.

    Heredoc bodies (``<< 'EOF' ... EOF``) are also stripped for the same reason.
    The unquoted command tokens (paths, subcommands) are preserved.
    """
    # Heredoc bodies: <<[-]['"]WORD['"] ... up to a line that is exactly WORD.
    # The operator line itself is kept (it holds the real command); only the body
    # and terminator go. An unterminated heredoc drops everything after its line.
    text = _HEREDOC_RE.sub(r"\g<head>", text)
    # Scan left-to-right: quotes inside a quoted span, an outside escape, or a
    # comment must not open a fake span that eats real command tokens.
    quoted = re.compile(r"'[^']*'" + "|" + r'"(?:[^"\\]|\\.)*"', re.DOTALL)
    parts = []
    i = 0
    word_start = True
    parameter_depth = 0
    while i < len(text):
        char = text[i]
        if char == "\\" and i + 1 < len(text):
            parts.append(text[i : i + 2])
            # A line continuation does not start or end a shell word.
            if text[i + 1] != "\n":
                word_start = False
            i += 2
            continue
        if text.startswith("${", i):
            parameter_depth += 1
            parts.append("${")
            word_start = False
            i += 2
            continue
        if char == "}" and parameter_depth:
            parameter_depth -= 1
        if char == "#" and word_start and not parameter_depth:
            end = text.find("\n", i)
            if end == -1:
                break
            i = end
            continue
        if char in "'\"" and (span := quoted.match(text, i)):
            parts.append(" ")
            word_start = False
            i = span.end()
            continue
        parts.append(char)
        word_start = char.isspace() or char in ";&|()<>"
        i += 1
    return "".join(parts)
