"""Read the arguments of a ``gh api`` call the way gh does.

``shell_parse`` finds the call in a command and re-exports these helpers.
"""

from __future__ import annotations

from typing import NamedTuple


class _GhApiArgs(NamedTuple):
    options: list[tuple[str, str | None]]  # (long name, value)
    positionals: list[str]
    value_indices: set[int]  # args indices consumed as a separate option value
    invalid: bool  # gh would reject the flags (unknown shorthand) and send nothing


# Short flags of ``gh api`` (see ``gh api --help``), mapped to long names.
_GH_API_SHORT_VALUE = {
    "F": "--field",
    "H": "--header",
    "q": "--jq",
    "X": "--method",
    "p": "--preview",
    "f": "--raw-field",
    "t": "--template",
}
_GH_API_SHORT_BOOL = {"i": "--include"}
_GH_API_LONG_VALUE = frozenset({"--cache", "--hostname", "--input", *_GH_API_SHORT_VALUE.values()})


def _gh_api_parse(args: list[str]) -> _GhApiArgs:
    """Parse ``gh api`` arguments the way gh's flag parser (pflag) does.

    Long options take ``--opt value`` or ``--opt=value``. Short boolean flags
    cluster with a trailing value flag (``-if body=x``, ``-iXPOST``,
    ``-X=POST``); the value of an option is never read as a flag
    (``--template '-f'``). An unknown shorthand (``-sf``) makes gh exit before
    sending anything, so the invocation is marked invalid. ``--`` ends options.
    """
    options: list[tuple[str, str | None]] = []
    positionals: list[str] = []
    value_indices: set[int] = set()
    invalid = False
    i, n = 0, len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            positionals.extend(args[i + 1 :])
            break
        if tok.startswith("--"):
            name, eq, val = tok.partition("=")
            if eq:
                options.append((name, val))
            elif name in _GH_API_LONG_VALUE and i + 1 < n:
                options.append((name, args[i + 1]))
                value_indices.add(i + 1)
                i += 1
            else:
                options.append((name, None))
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            for j, ch in enumerate(tok[1:], start=1):
                if ch in _GH_API_SHORT_VALUE:
                    name = _GH_API_SHORT_VALUE[ch]
                    rest = tok[j + 1 :]
                    if rest:
                        options.append((name, rest.removeprefix("=")))
                    elif i + 1 < n:
                        options.append((name, args[i + 1]))
                        value_indices.add(i + 1)
                        i += 1
                    else:
                        options.append((name, None))
                    break
                if ch in _GH_API_SHORT_BOOL:
                    rest = tok[j + 1 :]
                    if rest.startswith("="):
                        value = rest[1:]
                        invalid |= value not in (
                            "1",
                            "t",
                            "T",
                            "TRUE",
                            "true",
                            "True",
                            "0",
                            "f",
                            "F",
                            "FALSE",
                            "false",
                            "False",
                        )
                        options.append((_GH_API_SHORT_BOOL[ch], value))
                        break
                    options.append((_GH_API_SHORT_BOOL[ch], None))
                else:
                    invalid = True
            i += 1
            continue
        positionals.append(tok)
        i += 1
    return _GhApiArgs(options, positionals, value_indices, invalid)


def _gh_api_endpoint(args: list[str]) -> str | None:
    """The endpoint (first positional argument) of a ``gh api`` invocation."""
    positionals = _gh_api_parse(args).positionals
    return positionals[0] if positionals else None


def _gh_api_writes(args: list[str]) -> bool:
    """True if ``gh api`` arguments describe a write (non-GET) request.

    Flags are read from shell tokens, not raw text, so a quoted argument value
    such as ``-f body='Use -X GET'`` is not mistaken for a method flag, and the
    value of an option like ``--jq``/``--template`` is never read as a flag.
    gh switches to POST when any field or ``--input`` is given.
    """
    parsed = _gh_api_parse(args)
    if parsed.invalid:
        return False
    method: str | None = None
    has_field = False
    for name, value in parsed.options:
        if name == "--method":
            method = value
        elif name in ("--field", "--raw-field", "--input"):
            has_field = True
    if method is not None:
        return method.upper() not in ("GET", "HEAD")
    return has_field
