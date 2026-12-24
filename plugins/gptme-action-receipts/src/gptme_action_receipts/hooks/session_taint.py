"""Per-session taint for ``GH_REPO``/``GIT_DIR`` set in an earlier shell call.

gptme's shell is one persistent bash, so an ``export GH_REPO=...`` in one tool
call still retargets a bare ``gh``/``git`` command in the next, and the scope
gate only sees one call's text. Rather than model which commands write the
variables (every such model has a bypass: ``declare``, ``printf -v``, ``read``,
``eval``, ``readonly``, pipelines, ...), taint the session: once an earlier
call that ran mentions one of them other than as a plain ``$VAR`` read, their
value is unknown, so a command that leans on them is judged ``<unresolved>``.
Only an explicit ``--repo``, PR URL or remote URL still resolves it.

The table is not bounded: an entry is one session id, and dropping one would
make the gate trust a checkout the live shell no longer matches (a fail-open).
"""

from __future__ import annotations

import os
import re
from collections.abc import Collection

from gptme_action_receipts.hooks.shell_text import _UNRESOLVED

# Variables the shell inherits from gptme's own environment that retarget
# ``gh``/``git`` without appearing in the command text. ``GIT_CONFIG`` stands for
# the family (``GIT_CONFIG_COUNT``/``_KEY_n``/``_VALUE_n``/``_PARAMETERS``): an
# ``insteadOf`` rewrite there redirects the remotes a bare command resolves from.
INHERITED_ENV = ("GH_REPO", "GIT_DIR", "GIT_CONFIG")
# What a write whose targets the call does not show (``source f``, ``eval
# "$(cmd)"``) taints. Not ``GIT_CONFIG``: its taint has no way out (it rewrites
# even an explicit URL), so ``source .venv/bin/activate`` would deny every later
# force push of the session. The other two still yield to an explicit target. ``GIT_DIR``
# gets its own name: a possible unseen write does not make an *unforced* push
# suspect, or a plain ``git push`` would be denied after activating a venv.
UNSEEN_GIT_DIR = "unseen GIT_DIR"
UNNAMED_WRITE_ENV = ("GH_REPO", UNSEEN_GIT_DIR)

# session id -> the variables an earlier call of that session mentioned
TAINTED_SESSIONS: dict[str, set[str]] = {}
TAINT_MARKER = "{} may be set by an earlier shell call or by unread text in this one"
# No word boundary: ``printf -vGH_REPO``, ``read -aGH_REPO`` attach the name to
# the flag. A longer name that contains one (``MY_GH_REPO``) taints too.
_MENTION_RE = re.compile("|".join(INHERITED_ENV))
# ``$NAME`` / ``${NAME}`` only read the variable (``${NAME:=x}`` still counts).
_READ_NAMES = "|".join(INHERITED_ENV) + r"|GIT_CONFIG_\w+"
_READ_RE = re.compile(rf"\$(?:(?:{_READ_NAMES})(?!\w)|\{{(?:{_READ_NAMES})\}})")
# Writes whose target names never appear in the call: ``set -a`` / ``set -o
# allexport`` makes a later ``source file`` export everything it sets;
# ``export``/``declare -x`` with a word that starts with an expansion
# (``export $(cat env)``, ``export -- $names``, ``export A=1 $(cmd)``) export
# whatever it yields; ``source``/``.`` run a file whose lines the call does not
# show, and ``eval`` with an expansion runs text it does not show. These taint
# ``UNNAMED_WRITE_ENV``, and only at the start of a command, so prose such as
# ``find . -name x`` does not.
_WORD = r"(?:\"[^\"]*\"|'[^']*'|[^\s;&|\"'])+"
# What runs a string as shell text: ``eval`` and ``trap`` (in this shell) and a
# shell's ``-c``. Any other quote is data (``jq '. | x'``, ``-m 'source x'``).
_RUNS_STRING = (
    r"\b(?:(?:eval|trap)(?:\s+--)?\s+\$?[\"']?"
    r"|(?:bash|sh|zsh|dash|ksh|su|script|SHELL\}?\"?)\b[^;&|\n]{0,200}?"
    r"\s-[A-Za-z]*c(?:\s+--)?\s+\$?[\"'])"
)
# ``DEBUG=1 source f``: a prefix assignment does not keep a builtin out of this
# shell. Each character has one way to match, so a long value cannot backtrack.
_PREFIX_ASSIGNMENT = (
    r"[A-Za-z_]\w*(?:\[[^\]\s]*\])?\+?="
    r"(?:\"[^\"]*\"|'[^']*'|`[^`]*`|\$\([^()]*\)|\$(?!\()|[^\s;&|\"'`$])*"
)
_CMD_START = (
    rf"(?:^|[;&|(\n{{]|{_RUNS_STRING})\s*"
    r"(?:(?:then|do|else|elif|if|while|until|time|builtin|command|!"
    rf"|{_PREFIX_ASSIGNMENT})\s+)*"
)
# What follows ``.`` in a jq program (``| . + {a: 1}``, ``select(. > 1)``,
# ``. as $x``) and cannot start the file name the ``.`` builtin takes.
_JQ_AFTER_DOT = r"(?:[|,;&)\]}]|(?:[-+*/%<>]|//|[<>=!]=|and|or)(?:\s|$)|as\s+[$\[{])"
_UNKNOWN_EXPORT_RE = re.compile(
    rf"{_CMD_START}(?:set\s+(?:-[a-zA-Z]*a[a-zA-Z]*|-o\s+allexport)"
    rf"|(?:export|declare|typeset)\s+(?:{_WORD}\s+)*?[\"']?(?:\$|`)"
    rf"|(?:source\s+|\.\s+(?!\s|{_JQ_AFTER_DOT}))\S|eval\s+[^;&|\n]*[$`])"
)


def reset_session_state() -> None:
    """Forget which sessions mentioned the inherited variables (for tests)."""
    TAINTED_SESSIONS.clear()


def call_unnamed_writes(target: str) -> tuple[str, ...]:
    """The variables an unnamed write in *this* call may set (``source f``,
    ``set -a``): the call's own later commands lean on them, so they count as
    tainted for it, not only for the calls after it."""
    return UNNAMED_WRITE_ENV if _UNKNOWN_EXPORT_RE.search(target) else ()


def inherited_env_mentions(target: str) -> set[str]:
    """The variables ``target`` names other than as a plain read. Which one is
    named, not how it is written: that would be a model of every write syntax."""
    names = set(_MENTION_RE.findall(_READ_RE.sub(" ", target)))
    if _UNKNOWN_EXPORT_RE.search(target):
        names.update(UNNAMED_WRITE_ENV)
    return names


_URL_SETTING_RE = re.compile(
    r"\.(?:push)?insteadof\b|\bremote\.[^=\n]*\.(?:push)?url\b", re.IGNORECASE
)


def names_url_rewrite(target: str) -> bool:
    """Whether the text names a ``GIT_CONFIG*`` variable or a ``url.*.insteadOf``
    or ``remote.*.url`` setting. For a push the shell walk did not read (``script -c "..."``)."""
    return "GIT_CONFIG" in inherited_env_mentions(target) or bool(
        _URL_SETTING_RE.search(target)
    )


# ``GH_REPO`` retargets only ``gh``; these retarget what git (and so gh's
# checkout lookup) resolves.
GIT_RETARGET = frozenset({"GIT_DIR", UNSEEN_GIT_DIR, "GIT_CONFIG"})


def taint_pins(tainted: Collection[str]) -> dict[str, str]:
    """The unresolved environment values the taints stand for. A ``GIT_DIR`` a
    call named wins over one that unread text may have set."""
    names = {
        ("GIT_DIR" if n == UNSEEN_GIT_DIR else n): n for n in sorted(tainted)[::-1]
    }
    return {var: _UNRESOLVED.format(TAINT_MARKER.format(n)) for var, n in names.items()}


def apply_pins(env: dict[str, str], pins: dict[str, str]) -> None:
    """Put the pins over ``env``. A ``GIT_DIR`` this call sets itself did move the
    checkout, so an unseen one counts as named: the push fails closed. The one
    gptme was started with did not."""
    unseen = pins.get("GIT_DIR", "")
    not_moved = (unseen, os.environ.get("GIT_DIR", unseen))
    moved = UNSEEN_GIT_DIR in unseen and env.get("GIT_DIR", unseen) not in not_moved
    env.update(pins)
    if moved:
        env["GIT_DIR"] = _UNRESOLVED.format(TAINT_MARKER.format("GIT_DIR"))


_TAINT_HINT = (
    ". Pass --repo OWNER/REPO or a PR URL (an explicit target still resolves);"
    " GH_REPO/GIT_DIR/GIT_CONFIG set earlier in this session or by a file this call"
    " sources leave a bare command unresolved"
)
# A push is not resolved by ``--repo`` or a PR URL, and ``GIT_CONFIG`` rewrites
# even an explicit remote URL.
_PUSH_TAINT_HINT = (
    ". Push to an explicit remote URL (git@github.com:OWNER/REPO.git);"
    " GIT_DIR set earlier in this session or by a file this call sources leaves a"
    " bare push unresolved"
)
_PUSH_CONFIG_TAINT_HINT = (
    ". GIT_CONFIG named earlier in this session may rewrite any push URL"
    " (insteadOf), so a force push does not resolve; run it from a fresh session"
)


def taint_hint(scope_key: str, repo: str) -> str:
    if TAINT_MARKER.split("}", 1)[1] not in repo:
        return ""
    if scope_key != "force_push_repos":
        return _TAINT_HINT
    if "GIT_CONFIG" + TAINT_MARKER.split("}", 1)[1] in repo:
        return _PUSH_CONFIG_TAINT_HINT
    return _PUSH_TAINT_HINT
