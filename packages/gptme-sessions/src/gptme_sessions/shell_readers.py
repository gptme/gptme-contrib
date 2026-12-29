"""Bounded data-reader recognition for transcript write-signal extraction."""

import re
from collections.abc import Collection


def is_syntax_only_shell(words: list[str], shells: Collection[str]) -> bool:
    """Recognize noexec options before the script operand, never its arguments."""
    if not words or words[0].rsplit("/", 1)[-1] not in shells:
        return False
    i = 1
    while i < len(words):
        opt = words[i]
        if opt == "--" or not opt.startswith(("-", "+")):
            break
        if opt in ("-o", "+o", "-O", "+O"):
            if opt == "-o" and words[i + 1 : i + 2] == ["noexec"]:
                return True
            i += 2
            continue
        if opt.startswith("-") and not opt.startswith("--") and "n" in opt[1:]:
            return True
        i += 1
    return False


def head_forwards_prefix(words: list[str]) -> bool:
    """Whether head forwards a non-empty prefix of stdin without file operands."""
    if not words or words[0].rsplit("/", 1)[-1] != "head":
        return False
    count = 10
    if words[1:]:
        match = re.fullmatch(r"-(?:n|c)\s*(\d+)", " ".join(words[1:]))
        if match is None:
            return False
        count = int(match.group(1))
    return count > 0


def cat_first_source(words: list[str]) -> str | None:
    """Return the first input file operand of a cat invocation, if any."""
    if not words or words[0].rsplit("/", 1)[-1] != "cat":
        return None
    skip_next = False
    after_double_dash = False
    for word in words[1:]:
        if skip_next:
            skip_next = False
            continue
        if not after_double_dash and word == "--":
            after_double_dash = True
            continue
        if word in (">", ">>", "<<", "<<-"):
            skip_next = True
            continue
        if word == "<":
            continue
        if not after_double_dash and word.startswith("-") and word != "-":
            continue
        return word
    return None


def tee_appends(words: list[str]) -> bool:
    """Whether a tee invocation uses -a/--append."""
    if not words or words[0].rsplit("/", 1)[-1] != "tee":
        return False
    for word in words[1:]:
        if word == "--":
            break
        if word == "--append":
            return True
        if word.startswith("-") and not word.startswith("--") and "a" in word[1:]:
            return True
    return False
