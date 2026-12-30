"""Lesson matching for gptme-rag: keyword/wildcard, session_categories, BM25.

Ported from the ``match-lessons.py`` Claude Code hook (Phase 2.4 of
the upstream-retrieval task). This module provides the *library* layer for
lesson matching — it scans, filters, and scores lessons without any
workspace-discovery or agent-specific configuration. The caller (a hook, CLI,
or harness adapter) supplies lesson directories and the query text.

**Scoring model** (additive):

- Keyword / wildcard match: +1.0 per keyword matched at the start of a word (supports ``*`` as
  ``\\w*`` wildcard, same logic as gptme's ``LessonMatcher``).
- Pattern match (full regex in ``match.patterns``): +1.0 per pattern.
- Skill-name exact / near-match: +1.5.
- Skill descriptor token overlap (name × description × tags): 0–3.3.
- BM25 semantic overlap: ``_BM25_WEIGHT × z-score`` (z-score relative to the
  per-query score distribution, not an absolute floor).

Thompson-sampling re-ranking is intentionally excluded from this module — it
belongs in the agent harnesses that accumulate per-lesson reward signal.

Public API::

    from gptme_rag.lesson_matcher import scan_lessons, score_lessons
    from gptme_rag.lesson_matcher import filter_by_session_category, filter_by_repo
    from gptme_rag.lesson_matcher import normalize_repo_slug

    lessons = scan_lessons([Path("lessons")])
    lessons = filter_by_session_category(lessons, "code")
    lessons = filter_by_repo(lessons, os.environ.get("GPTME_CURRENT_REPO"))
    results = score_lessons(lessons, user_prompt, max_results=5)
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
from functools import lru_cache
from pathlib import Path
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from typing import Any


# ---------------------------------------------------------------------------
# BM25 constants (calibrated on 9,025 real injections, 2026-08-05)
# ---------------------------------------------------------------------------

#: BM25 term-frequency saturation factor.
BM25_K1: float = 1.2
#: BM25 length-normalisation factor.
BM25_B: float = 0.75
#: Additive weight for the normalised BM25 z-score contribution.
BM25_WEIGHT: float = 0.4

#: Minimum z-score over the per-query score distribution to admit a BM25 hit.
#: Raw BM25 scores scale with query length so an absolute floor would never
#: filter anything on long prompts.  A z-score gate is scale-free.
BM25_MIN_Z: float = 4.0

#: Absolute raw-score floor (≈ P30 on the 2026-08-05 calibration corpus).
#: Guards against spurious weak-overlap hits in degenerate tiny corpora.
BM25_MIN_RAW: float = 40.0

#: Fraction of the maximum-attainable z-score to use as the adaptive floor.
#: When fewer than 17 lessons score nonzero the theoretical z ceiling drops
#: below 4.0; this fraction keeps the gate reachable for small corpora.
BM25_STANDOUT_FRACTION: float = 0.8

#: Maximum wall-clock time for one user-supplied ``match.patterns`` search.
PATTERN_TIMEOUT_SECONDS: float = 0.01

#: Opening and closing frontmatter fences, each anchored to its own line so a
#: ``---`` inside a YAML scalar does not end the block. Accepts CRLF line endings.
#: The interior is lazily optional so an empty block (``---`` immediately followed
#: by ``---``) matches without running on to a later ``---`` rule in the body.
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(?:(.*?)\r?\n)??---[ \t]*(?:\r?\n|\Z)", re.DOTALL)

# ---------------------------------------------------------------------------
# Internal helpers for frontmatter parsing
# ---------------------------------------------------------------------------

_SKIP_DIR_PARTS: frozenset[str] = frozenset(
    {"__pycache__", ".git", "node_modules", ".venv", "venv", "env"}
)

#: Pattern for a valid two-segment GitHub slug (owner/repo).
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
#: SSH remote form: git@github.com:owner/repo.git
_REPO_SSH_RE = re.compile(r"git@[^:]+:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$")
#: URL-scheme remote form: ssh://[user@]host[:port]/owner/repo(.git), also
#: git+ssh:// and git://. The path must be exactly owner/repo.
_REPO_SCHEME_RE = re.compile(
    r"(?:ssh|git\+ssh|git)://(?:[^@/]+@)?[^/]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
#: HTTPS remote form: https://github.com/owner/repo(.git)
_REPO_HTTPS_RE = re.compile(r"https?://[^/]+/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:/.*)?$")


# Skill names shorter than this are usually common words ("end", "ship",
# "spec", "plan", "auth") that appear in unrelated prose even on word
# boundaries, so they only match an explicit invocation form.
_SHORT_SKILL_NAME_LEN = 5


@lru_cache(maxsize=1024)
def _skill_name_pattern(name: str) -> re.Pattern[str]:
    """Regex detecting a mention of skill ``name`` in a lowercased message.

    Names match on word boundaries, never as a plain substring: ``end``
    must not fire on "send" or "backend" (gptme/gptme#4869). Hyphenated
    names also match with spaces or no separator. Short single-word names
    match only an explicit invocation: ``/end``, ``skill:end`` (including
    ``/skill:end``) or "end skill". Mirrors ``gptme.lessons.matcher``.
    """
    name_lower = name.lower()
    if len(name_lower) < _SHORT_SKILL_NAME_LEN and "-" not in name_lower:
        n = re.escape(name_lower)
        return re.compile(rf"(?<![\w/])/{n}(?![\w-])|\bskill:{n}(?![\w-])|\b{n} skill\b")
    variants = dict.fromkeys(
        [name_lower, name_lower.replace("-", " "), name_lower.replace("-", "")]
    )
    alternation = "|".join(re.escape(v) for v in variants)
    return re.compile(rf"(?<![\w-])(?:{alternation})(?![\w-])")


def normalize_repo_slug(value: str) -> str | None:
    """Normalise *value* to a lowercase ``owner/repo`` slug or return ``None``.

    Accepts bare slugs (``gptme/gptme``), HTTPS GitHub URLs, SSH remote
    strings, and ``ssh://``/``git://`` URLs.  Anything that does not resolve to exactly two non-empty path
    segments is returned as ``None`` — callers treat ``None`` as *unknown*.

    Examples::

        normalize_repo_slug("gptme/gptme")              -> "gptme/gptme"
        normalize_repo_slug("ErikBjare/bob")             -> "erikbjare/bob"
        normalize_repo_slug("gptme/gptme.git")           -> "gptme/gptme"
        normalize_repo_slug("https://github.com/A/B")   -> "a/b"
        normalize_repo_slug("git@github.com:A/B.git")   -> "a/b"
        normalize_repo_slug("ssh://git@github.com/A/B") -> "a/b"
        normalize_repo_slug("./local")                   -> None
        normalize_repo_slug("gptme")                     -> None  (one segment)
    """
    if not value or not isinstance(value, str):
        return None
    value = value.strip()

    # SSH form
    m = _REPO_SSH_RE.match(value)
    if m:
        return m.group(1).lower()

    # ssh://, git+ssh:// and git:// URL forms
    m = _REPO_SCHEME_RE.match(value)
    if m:
        return m.group(1).lower()

    # HTTPS form
    m = _REPO_HTTPS_RE.match(value)
    if m:
        return m.group(1).rstrip("/").lower()

    # Bare slug — reject anything that looks like a local path first
    if value.startswith((".", "/")):
        return None
    # Strip optional .git suffix then validate two segments
    bare = value.removesuffix(".git")
    if _REPO_SLUG_RE.match(bare):
        return bare.lower()

    return None


def _repo_gate(raw: object) -> tuple[list[str], bool]:
    """Return ``(normalized slugs, is_restricted)`` for a ``match.repos`` value.

    ``is_restricted`` is True when the author supplied any repo entries.
    If every entry is malformed, slugs is empty but the gate stays restricted
    so :func:`filter_by_repo` fail-closes instead of treating the lesson as
    unrestricted.
    """
    raw_list = _string_list(raw)
    slugs = [s for s in (normalize_repo_slug(r) for r in raw_list) if s]
    return slugs, bool(raw_list)


def _dedupe_strings(values: Sequence[object]) -> list[str]:
    """Strip and deduplicate strings while preserving first-seen order."""
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        cleaned = value.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        deduped.append(cleaned)
    return deduped


def _string_list(value: object) -> list[str]:
    """Normalise YAML string-or-list fields to a clean list of strings."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _match_terms(value: object, *, split_commas: bool) -> list[str]:
    """Normalise a ``keywords``/``patterns`` field to a list of strings.

    Accepts a string or a list. Numeric and date YAML scalars are kept as
    source text; booleans, mappings and nulls are dropped. A bare string is split on
    commas only when ``split_commas`` is set: keyword lists use that
    shorthand, but a comma inside a regex (``x{1,3}``) is part of the pattern.
    """
    items = value if isinstance(value, list) else [value]
    terms: list[str] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, str | int | float):
            continue
        if split_commas and isinstance(item, str) and not isinstance(value, list):
            terms.extend(item.split(","))
        else:
            terms.append(str(item))
    return [term.strip() for term in terms if term.strip()]


def _clean_plain_scalar(raw: str) -> str:
    """Strip surrounding quotes, then any YAML inline ``#`` comment.

    YAML only begins a comment at a ``#`` that starts the value or is preceded
    by whitespace, so ``a#b`` survives while ``a  # b`` becomes ``a``. Quoted
    scalars keep their contents verbatim (a ``#`` inside quotes is data).

    Single-quoted YAML scalars use ``''`` (doubled single quote) as the only
    escape sequence for a literal single quote (e.g. ``'it''s'`` → ``it's``).
    """
    value = raw.strip()
    if value[:1] in {"'", '"'}:
        quote = value[0]
        if quote == "'":
            # YAML single-quoted: '' is the only escape sequence for a literal '
            result: list[str] = []
            i = 1
            while i < len(value):
                ch = value[i]
                if ch == "'" and i + 1 < len(value) and value[i + 1] == "'":
                    result.append("'")
                    i += 2
                elif ch == "'":
                    return "".join(result)
                else:
                    result.append(ch)
                    i += 1
            return "".join(result).strip()
        # Double-quoted: process standard YAML backslash escape sequences.
        # 684bff52 accidentally restored the old "skip backslash, return
        # value[1:index]" scan, which left literal backslashes in the result
        # (`"He said \"hello\""` → `He said \"hello\"` instead of `He said "hello"`).
        _DQUOTE_ESCAPES: dict[str, str] = {
            '"': '"',
            "\\": "\\",
            "n": "\n",
            "t": "\t",
            "r": "\r",
            "a": "\a",
            "b": "\b",
            "f": "\f",
            "v": "\v",
        }
        chars: list[str] = []
        i = 1
        while i < len(value):
            ch = value[i]
            if ch == "\\":
                if i + 1 < len(value):
                    chars.append(_DQUOTE_ESCAPES.get(value[i + 1], value[i + 1]))
                    i += 2
                else:
                    chars.append("\\")
                    i += 1
            elif ch == '"':
                return "".join(chars)
            else:
                chars.append(ch)
                i += 1
        return "".join(chars).strip()
    if value.startswith("#"):
        return ""
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def effective_status(fm: dict) -> str:
    """Resolve a lesson/skill lifecycle status from top-level or nested metadata.

    The Agent Skills schema has no top-level ``status`` key, so a deprecated
    ``SKILL.md`` can only record its lifecycle as ``metadata.status``. Treat
    both locations as authoritative and let any non-active value win, so a
    deprecation is never silently dropped because of where it was written.
    """
    candidates = [fm.get("status")]
    metadata = fm.get("metadata")
    if isinstance(metadata, dict):
        candidates.append(metadata.get("status"))
    for value in candidates:
        if value is None:
            continue
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and stripped != "active":
                return stripped
            continue
        # Malformed non-string status (bool, list, int).  Fail closed: only the
        # exact string "active" enables injection, so a `status: false` or
        # `status: [deprecated]` typo cannot silently re-enable a deprecation.
        return str(value)
    return "active"


def _extract_scalar_frontmatter_field(
    fm_str: str, field: str, *, allow_indented: bool = False
) -> str | None:
    """Extract a simple YAML scalar without PyYAML (regex fallback)."""
    lines = fm_str.splitlines()
    indent = r"[ \t]*" if allow_indented else ""
    field_pattern = re.compile(rf"^{indent}{re.escape(field)}:\s*(.*)$")
    # Detects any mapping key whose value is a block scalar indicator (| or >).
    # Used to skip the body so a "field:" appearing inside a block value (e.g.
    # "status: deprecated" in a "description: |" body) is not hoisted.
    _block_key = re.compile(r"^([ \t]*)\S+:\s*[|>][ \t]*(?:#.*)?$")

    skip_until_indent: int | None = None  # column of the active block scalar key

    for index, line in enumerate(lines):
        # Skip lines inside another field's block scalar body.
        if skip_until_indent is not None:
            stripped = line.lstrip()
            if not stripped:
                continue  # blank lines may appear inside a block scalar
            cur_indent = len(line) - len(stripped)
            if cur_indent > skip_until_indent:
                continue  # still inside block scalar content
            skip_until_indent = None  # dedented — end of block scalar body

        match = field_pattern.match(line)
        if not match:
            # Track block scalars introduced by other keys so their bodies are
            # skipped on subsequent iterations.
            bs_match = _block_key.match(line)
            if bs_match:
                skip_until_indent = len(bs_match.group(1))
            continue
        raw_value = match.group(1).strip()
        if raw_value and raw_value[0] in "|>":
            block_lines: list[str] = []
            for next_line in lines[index + 1 :]:
                if next_line and not next_line.startswith((" ", "\t")):
                    break
                block_lines.append(next_line)
            if not block_lines:
                return ""
            indents = [len(bl) - len(bl.lstrip(" ")) for bl in block_lines if bl.strip()]
            trim = min(indents) if indents else 0
            normalized = [bl[trim:] if trim else bl for bl in block_lines]
            text = "\n".join(normalized).strip()
            if raw_value[0] == ">":
                return " ".join(part.strip() for part in text.splitlines() if part.strip())
            return text
        return _clean_plain_scalar(raw_value)

    return None


def _extract_list_frontmatter_field(
    fm_str: str, field: str, *, allow_indented: bool = True
) -> list[str]:
    """Extract a YAML list field from frontmatter using regex (no PyYAML).

    Handles both inline ``[val1, val2]`` / ``["val1", "val2"]`` and block
    (``- val`` / ``- "val"``) forms.  Values may be quoted or unquoted.
    Returns an empty list if the field is absent.

    When *allow_indented* is ``False`` the key must begin at column zero.
    Use this when searching ``top_level_without_match`` so that a same-named
    field nested inside another mapping (e.g. ``metadata.keywords``) is not
    accidentally hoisted to the top-level match keywords.
    """
    indent = r"[ \t]*" if allow_indented else ""
    # Inline: field: [val1, val2] or field: ["val1", "val2"].  Match the
    # closing bracket only outside quoted values so a keyword such as "a]b"
    # does not truncate the list.
    # Quoted items must allow YAML escapes: \" inside double quotes and
    # '' (doubled single quote) inside single quotes.  A naive '[^']*'
    # splits `'it''s'` into `it` + `s`.
    _quoted_item = r'"(?:[^"\\]|\\.)*"|\'(?:[^\']|\'\')*\''
    inline = re.search(
        rf"^{indent}{re.escape(field)}:\s*\[((?:[^\]\"']|{_quoted_item})*)\]",
        fm_str,
        re.MULTILINE | re.DOTALL,
    )
    if inline:
        items: list[str] = []
        # Tokenize respecting quotes: commas inside "..." or '...' are not
        # separators.  Unquoted items run until the next comma or end-of-string.
        # Quoted tokens keep their quotes so _clean_plain_scalar can unescape.
        for m in re.finditer(
            rf"{_quoted_item}|([^,\'\"]+?)(?=\s*,|\s*$)",
            inline.group(1),
        ):
            raw = m.group(0)
            val = _clean_plain_scalar(raw)
            if val:
                items.append(val)
        return items

    # Block: "field:" on its own line, then more-indented "- val" lines.
    block_start = re.search(
        rf"^(?P<indent>{indent}){re.escape(field)}:\s*$",
        fm_str,
        re.MULTILINE,
    )
    if block_start:
        field_indent = len(block_start.group("indent").expandtabs())
        items = []
        for line in fm_str[block_start.end() :].splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            item_m = re.match(r"^\s*-\s+(.+?)\s*$", line)
            if item_m is None:
                # Any non-item line ends the sequence: a sibling mapping key
                # (``keywords:`` after ``session_categories:``) is indented just
                # like its parent's other keys, so indentation alone cannot tell
                # them apart.
                break
            line_indent = len(line.expandtabs()) - len(line.expandtabs().lstrip())
            if line_indent < field_indent:
                # A dedented item belongs to an enclosing sequence, not this one.
                break
            val = _clean_plain_scalar(item_m.group(1))
            if val:
                items.append(val)
        return items

    return []


def _extract_mapping_block(fm_str: str, field: str) -> str:
    """Return a nested mapping's text, or ``""`` if it is absent."""
    start = re.search(
        rf"^(?P<indent>[ \t]*){re.escape(field)}:[ \t]*$",
        fm_str,
        re.MULTILINE,
    )
    if not start:
        return ""
    parent_indent = len(start.group("indent").expandtabs())
    block: list[str] = []
    for line in fm_str[start.end() :].splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            block.append(line)
            continue
        indent = len(line.expandtabs()) - len(line.expandtabs().lstrip())
        if indent <= parent_indent:
            break
        block.append(line)
    return "\n".join(block)


def extract_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Extract YAML frontmatter and body from a markdown string.

    Tries ``yaml.safe_load`` first; falls back to a regex parser that handles
    every field consumed by :func:`scan_lessons` without requiring PyYAML.

    Returns ``(frontmatter_dict, body_string)``.
    """
    content = content.removeprefix("\ufeff")  # UTF-8 BOM from Windows editors
    # Newline-anchored fence, like ``task_retrieval._FRONTMATTER_RE``. Splitting
    # on any ``---`` ended the block at the first occurrence inside a quoted
    # YAML scalar, and the truncated block then lost every later field
    # (gptme/gptme-contrib#3416).
    m = _FRONTMATTER_RE.match(content)
    if not m:
        return {}, content

    # The regex fallback below anchors on ``$``, which only matches before ``\n``.
    # An empty block yields ``None`` for the interior group.
    fm_str = (m.group(1) or "").replace("\r\n", "\n")
    body = content[m.end() :].strip()

    try:
        import yaml

        class MatchTermLoader(yaml.SafeLoader):
            """Keep numeric and date match terms as written.

            YAML 1.1 reads ``3.10`` as the float 3.1. Only the root and
            ``match`` mappings, where match terms are read from, are adjusted;
            every other field keeps SafeLoader semantics.
            """

            def construct_document(self, node):
                document = super().construct_document(node)
                if isinstance(document, dict):
                    self._keep_term_text(node, document)
                    if isinstance(document.get("match"), dict):
                        written = {key.value: value for key, value in node.value}
                        # A plain alias (``match: *base``) shares the anchor's dict.
                        document["match"] = match = dict(document["match"])
                        self._keep_term_text(written["match"], match)
                return document

            @staticmethod
            def _keep_term_text(node, mapping):
                source_tags = {
                    "tag:yaml.org,2002:int",
                    "tag:yaml.org,2002:float",
                    "tag:yaml.org,2002:timestamp",
                }
                # Construction has already flattened merge keys into
                # ``node.value``; as in the mapping, the last duplicate wins.
                written = {key.value: value for key, value in node.value}
                for field in ("keywords", "patterns"):
                    value = written.get(field)
                    if isinstance(value, yaml.SequenceNode):
                        mapping[field] = [
                            item.value if item.tag in source_tags else parsed
                            for item, parsed in zip(value.value, mapping[field])
                        ]
                    elif value is not None and value.tag in source_tags:
                        mapping[field] = value.value

        fm_yaml = yaml.load(fm_str, Loader=MatchTermLoader)
        return (fm_yaml if isinstance(fm_yaml, dict) else {}), body
    except ImportError:
        pass
    except Exception:
        pass

    # Regex fallback
    fm: dict[str, Any] = {}
    match_block = _extract_mapping_block(fm_str, "match")
    top_level_without_match = fm_str.replace(match_block, "", 1) if match_block else fm_str

    # Build the match dict with all fields scan_lessons reads from it.  Combine
    # legacy top-level and documented nested match fields like the PyYAML path.
    match_dict: dict[str, Any] = {}
    top_level_keywords = _extract_list_frontmatter_field(
        top_level_without_match, "keywords", allow_indented=False
    )
    nested_keywords = _extract_list_frontmatter_field(match_block, "keywords")
    keywords = _dedupe_strings(
        top_level_keywords
        + (
            []
            if top_level_keywords
            else _string_list(
                _extract_scalar_frontmatter_field(top_level_without_match, "keywords")
            )
        )
        + nested_keywords
        + (
            []
            if nested_keywords
            else _string_list(
                _extract_scalar_frontmatter_field(match_block, "keywords", allow_indented=True)
            )
        )
    )
    if keywords:
        match_dict["keywords"] = keywords

    # Only the nested ``match:`` form is the documented schema; a top-level
    # ``session_categories`` key must stay ignored here so the regex fallback
    # agrees with the PyYAML path and with filter_by_session_category.  This
    # field is exclusionary — wrongly honouring it silently drops lessons.
    session_categories = _extract_list_frontmatter_field(match_block, "session_categories")
    if not session_categories:
        # Also handle scalar form: session_categories: code, infrastructure
        # (may be indented under match:); _extract_scalar_frontmatter_field only
        # handles top-level unindented fields so we use a direct regex here.
        sc_m = re.search(
            r"^\s*session_categories:\s*([^\[{\n][^\n]*)",
            match_block,
            re.MULTILINE,
        )
        if sc_m:
            val = _clean_plain_scalar(sc_m.group(1))
            if val and not val.startswith("-"):
                session_categories = [s.strip() for s in val.split(",") if s.strip()]
    if session_categories:
        match_dict["session_categories"] = session_categories

    # ``match.repos`` — optional repository gate; nested form only (same rule
    # as session_categories).  Preserve raw entries so ``_parse_lesson_file``
    # can fail-close when every entry is invalid instead of collapsing the
    # gate to unrestricted.
    _raw_repos = _extract_list_frontmatter_field(match_block, "repos")
    if _raw_repos:
        match_dict["repos"] = _raw_repos

    top_level_patterns = _extract_list_frontmatter_field(
        top_level_without_match, "patterns", allow_indented=False
    )
    nested_patterns = _extract_list_frontmatter_field(match_block, "patterns")
    patterns = _dedupe_strings(
        top_level_patterns
        + (
            []
            if top_level_patterns
            else _match_terms(
                _extract_scalar_frontmatter_field(top_level_without_match, "patterns"),
                split_commas=False,
            )
        )
        + nested_patterns
        + (
            []
            if nested_patterns
            else _match_terms(
                _extract_scalar_frontmatter_field(match_block, "patterns", allow_indented=True),
                split_commas=False,
            )
        )
    )
    if patterns:
        match_dict["patterns"] = patterns

    if match_dict:
        fm["match"] = match_dict

    status = _extract_scalar_frontmatter_field(fm_str, "status")
    if status is not None:
        fm["status"] = status

    # Agent Skills store lifecycle under ``metadata.status``; scope the lookup to
    # the metadata block so an unrelated nested ``status:`` is not hoisted.
    metadata_status_block = _extract_mapping_block(fm_str, "metadata")
    if metadata_status_block:
        nested_status = _extract_scalar_frontmatter_field(
            metadata_status_block, "status", allow_indented=True
        )
        if nested_status is not None:
            fm.setdefault("metadata", {})["status"] = nested_status

    for field in ("id", "name", "description", "when_to_use"):
        scalar_value = _extract_scalar_frontmatter_field(fm_str, field)
        if scalar_value is not None:
            fm[field] = scalar_value

    # metadata.harness / metadata.tags — both are consumed by scan_lessons.
    # Scope extraction to metadata so top-level keys stay ignored, matching the
    # PyYAML path.
    metadata_block = _extract_mapping_block(fm_str, "metadata")
    for field in ("harness", "tags"):
        values = _extract_list_frontmatter_field(metadata_block, field)
        if not values:
            scalar_match = re.search(
                rf"^\s*{field}:\s*([^\[{{\n][^\n]*)",
                metadata_block,
                re.MULTILINE,
            )
            if scalar_match:
                scalar_value = _clean_plain_scalar(scalar_match.group(1))
                if scalar_value and not scalar_value.startswith("-"):
                    values = [item.strip() for item in scalar_value.split(",") if item.strip()]
        if values:
            fm.setdefault("metadata", {})[field] = values

    return fm, body


# ---------------------------------------------------------------------------
# Keyword / wildcard matching
# ---------------------------------------------------------------------------


# Cyclic scans over >512 keywords thrash stdlib's global ``re._cache`` (512 entries).
# Keep a dedicated bounded LRU for wildcard/non-ASCII regexes and direct callers.
_KEYWORD_CACHE_SIZE = 16384

# Every non-ASCII code point that Python's ``re.IGNORECASE`` matches against an
# ASCII letter (verified on Python 3.10-3.15 / Unicode 13.0-17.0):
# U+0130 (İ) -> i, U+0131 (ı) -> i, U+017F (ſ) -> s, U+212A (K) -> k.
_ASCII_FOLD_TABLE = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ\u0130\u0131\u017f\u212a",
    "abcdefghijklmnopqrstuvwxyziisk",
)


@lru_cache(maxsize=16)
def _ascii_folded(text: str) -> str:
    """Fold *text* so ASCII literal substring search matches ``re.IGNORECASE``."""
    return text.lower() if text.isascii() else text.translate(_ASCII_FOLD_TABLE)


# A letter or digit of a script that puts spaces between words (Latin, Greek,
# Cyrillic). Chinese, Japanese, Thai and others are written without spaces, so
# the character before a word says nothing about where the word starts there.
# (?-i:) keeps IGNORECASE from widening the ranges; U+212A is the Kelvin sign,
# which _ascii_folded turns into "k". Mirrors ``gptme.util.keyword_matching``.
# U+0300-U+036F are accents stored as their own character, as in macOS file names.
_WORD_CHAR = r"(?-i:(?=[\x00-\u052f\u1e00-\u1fff\u212a])[^\W_]|[\u0300-\u036f])"
_is_word_char = re.compile(_WORD_CHAR).match


def _find_word_start(needle: str, text: str) -> bool:
    """Whether *needle* occurs in *text*, not inside a word.

    A needle that does not start with a letter or digit matches anywhere.
    """
    start = text.find(needle)
    if start <= 0 or not _is_word_char(needle):
        return start != -1
    while start != -1:
        if start == 0 or _is_word_char(text, start - 1) is None:
            return True
        start = text.find(needle, start + 1)
    return False


@lru_cache(maxsize=_KEYWORD_CACHE_SIZE)
def _keyword_to_regex_cached(keyword: str) -> re.Pattern[str] | None:
    parts = keyword.split("*")
    escaped = r"\w*".join(re.escape(p) for p in parts)
    if _is_word_char(keyword):
        escaped = f"(?<!{_WORD_CHAR}){escaped}"
    try:
        return re.compile(escaped, re.IGNORECASE)
    except re.error:
        return None


def keyword_to_regex(keyword: str) -> re.Pattern[str] | None:
    """Convert a keyword (possibly with ``*`` wildcards) to a compiled regex.

    Mirrors gptme's internal ``_keyword_to_pattern``:

    * ``*`` → ``\\w*`` (zero or more word characters).
    * A keyword that starts with a letter or digit matches only at the start of a
      word. A leading ``*`` makes it match inside words too.
    * A keyword made only of ``*`` characters returns ``None`` (too broad to be useful).

    Examples::

        keyword_to_regex("git*")   # matches "git" and "github", not "legit"
        keyword_to_regex("*git*")  # matches "legit" too
        keyword_to_regex("*")      # → None
    """
    keyword = keyword.strip()
    if not keyword or not keyword.strip("*"):
        return None
    # Normalize ASCII keywords to lowercase for cache sharing; preserve case on
    # non-ASCII keywords so characters like U+0130 (İ) keep re.IGNORECASE parity.
    normalized = keyword.lower() if keyword.isascii() else keyword
    return _keyword_to_regex_cached(normalized)


def match_keyword(keyword: str, text_lower: str) -> bool:
    """Return ``True`` if *keyword* matches in *text_lower*.

    A keyword that starts with a letter or digit matches only at the start of a
    word: ``kill`` matches "killed", not "skill". ``*kill`` matches both.
    Keyword matching is case-insensitive (caller should pass ``text.lower()``).
    Wildcards (``*``) expand to ``\\w*`` as per :func:`keyword_to_regex`.
    """
    stripped = keyword.strip()
    if not stripped or not stripped.strip("*"):
        return False
    if "*" not in stripped and stripped.isascii():
        # Literal ASCII keyword in any Unicode text: substring search over
        # _ascii_folded(text_lower) matches keyword_to_regex(stripped)
        # identically without compiling a regex per keyword.
        return _find_word_start(stripped.lower(), _ascii_folded(text_lower))
    pattern = keyword_to_regex(stripped)
    if pattern is None:
        return False
    return bool(pattern.search(text_lower))


# ---------------------------------------------------------------------------
# Skill-descriptor scoring (soft routing for skill SKILL.md files)
# ---------------------------------------------------------------------------

_DESCRIPTOR_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SHORT_DESCRIPTOR_TOKENS: frozenset[str] = frozenset(
    {"ai", "ci", "cd", "pr", "vm", "ui", "ux", "db", "id", "io", "os"}
)
# Tokens excluded from skill-descriptor scoring.  Tuned for an *agent* corpus:
# nearly every skill is "about" agents, tasks, tools, code and projects, so
# those tokens carry no routing signal and would make the descriptor score
# degrade toward a constant.  Shrinking this set measurably regresses
# routing (brain parity run, 2026-08-20: +2.8 on one skill from generic-token
# overlap alone).  Do not shrink it to a generic-English list.
_DESCRIPTOR_STOPWORDS: frozenset[str] = frozenset(
    {
        "about",
        "after",
        "agent",
        "agents",
        "and",
        "any",
        "are",
        "before",
        "build",
        "can",
        "code",
        "debug",
        "does",
        "for",
        "from",
        "get",
        "how",
        "into",
        "just",
        "make",
        "need",
        "only",
        "other",
        "our",
        "out",
        "over",
        "process",
        "project",
        "run",
        "set",
        "should",
        "task",
        "than",
        "that",
        "the",
        "their",
        "them",
        "there",
        "these",
        "this",
        "those",
        "through",
        "tool",
        "tools",
        "use",
        "used",
        "using",
        "when",
        "where",
        "which",
        "with",
        "work",
        "your",
    }
)


def _descriptor_tokens(text: str) -> set[str]:
    """Tokenise routing-descriptor text into a set of normalised word tokens."""
    tokens: set[str] = set()
    for raw in _DESCRIPTOR_TOKEN_RE.findall(text.lower()):
        for part in re.split(r"[-_/]", raw):
            token = part.strip()
            if not token:
                continue
            if len(token) < 3 and token not in _SHORT_DESCRIPTOR_TOKENS:
                continue
            if token not in _DESCRIPTOR_STOPWORDS:
                tokens.add(token)
            # Strip trailing "s" for simple plurals (not "ss", "us", "is")
            if (
                token.endswith("s")
                and len(token) > 4
                and not token.endswith("ss")
                and not token.endswith("us")
                and not token.endswith("is")
            ):
                singular = token[:-1]
                if len(singular) >= 3 and singular not in _DESCRIPTOR_STOPWORDS:
                    tokens.add(singular)
    return tokens


def _score_skill_descriptor(lesson: dict[str, Any], prompt_lower: str) -> tuple[float, list[str]]:
    """Score a skill lesson's name/description/tags against the prompt.

    Returns ``(score, matched_by)`` where ``score > 0`` only for skill files
    (``is_skill=True``) with at least three matching descriptor tokens.

    The threshold of 3 (raised from 2) reduces ambient-token false positives:
    workspace tokens like ``bob``, ``gptme``, ``session``, ``autonomous``
    appear in nearly every agent prompt, so a skill sharing only one or two
    generic tokens no longer fires. This narrows but does not eliminate the
    problem — a skill whose description contains two ambient tokens plus one
    specific token will still fire (they are not in ``_DESCRIPTOR_STOPWORDS``). Skills with specific keywords should use
    ``match.keywords`` for routing; the descriptor path is a soft fallback for
    skills whose ``when_to_use`` or ``description`` is specific enough.
    """
    if not lesson.get("is_skill"):
        return 0.0, []

    prompt_tokens = _descriptor_tokens(prompt_lower)
    if not prompt_tokens:
        return 0.0, []

    skill_name = str(lesson.get("skill_name") or "")
    routing_text = str(lesson.get("when_to_use") or lesson.get("description") or "")
    tags = [str(t).strip() for t in (lesson.get("tags") or []) if str(t).strip()]

    name_overlap = prompt_tokens & _descriptor_tokens(skill_name)
    desc_overlap = prompt_tokens & _descriptor_tokens(routing_text)
    tag_overlap = prompt_tokens & _descriptor_tokens(" ".join(tags))
    total_overlap = name_overlap | desc_overlap | tag_overlap

    if len(total_overlap) < 3:
        return 0.0, []

    score = 0.0
    matched_by: list[str] = []
    if name_overlap:
        score += min(1.2, 0.6 * len(name_overlap))
        matched_by.append(f"name:{','.join(sorted(name_overlap)[:3])}")
    if desc_overlap:
        score += min(1.2, 0.35 * len(desc_overlap))
        matched_by.append(f"description:{','.join(sorted(desc_overlap)[:4])}")
    if tag_overlap:
        score += min(0.9, 0.45 * len(tag_overlap))
        matched_by.append(f"tags:{','.join(sorted(tag_overlap)[:3])}")
    return score, matched_by


# ---------------------------------------------------------------------------
# Lesson scanning
# ---------------------------------------------------------------------------

#: On-disk cache schema. Bump when the lesson dict shape or parsing semantics change.
_CACHE_VERSION = 7

#: A file whose mtime is this close to (or after) the moment we observed it is
#: "racily clean", as git calls it: a later write inside the same filesystem
#: timestamp tick could keep mtime_ns and size unchanged. Such entries are parsed
#: but never cached. 2 s covers the coarsest common granularity (FAT). This
#: assumes the filesystem and observer clocks agree: a filesystem clock behind
#: the observer can make a fresh file look old enough to cache.
_RACY_WINDOW_NS = 2_000_000_000

# resolved path -> (mtime_ns, size, lesson_or_None). None means parsed-but-skipped.
_parse_cache: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
_disk_loaded = False
_disk_dirty = False


def _xdg_cache_home() -> Path:
    raw = os.environ.get("XDG_CACHE_HOME")
    if raw:
        return Path(raw)
    return Path.home() / ".cache"


def _scan_cache_dir() -> Path | None:
    """Return the on-disk cache directory, or ``None`` if disk cache is disabled.

    ``GPTME_LESSON_SCAN_CACHE`` overrides the default
    ``$XDG_CACHE_HOME/gptme/lesson-scan``. Set it to ``off``/``0``/``false`` to
    keep only the in-memory cache (useful when the caller already isolates
    processes, or in tests that want a purely ephemeral cache).
    """
    raw = os.environ.get("GPTME_LESSON_SCAN_CACHE")
    if raw is not None:
        lowered = raw.strip().lower()
        if lowered in {"", "0", "off", "false", "none"}:
            return None
        return Path(raw)
    return _xdg_cache_home() / "gptme" / "lesson-scan"


def _scan_cache_file() -> Path | None:
    cache_dir = _scan_cache_dir()
    if cache_dir is None:
        return None
    return cache_dir / "scan-v1.json"


def clear_scan_cache() -> None:
    """Drop the in-memory parse cache so the next scan reloads from disk.

    Disk contents are left in place. Tests use this to simulate a fresh
    process without deleting the on-disk artifact.
    """
    global _disk_loaded, _disk_dirty
    _parse_cache.clear()
    _disk_loaded = False
    _disk_dirty = False


_LESSON_LIST_FIELDS = (
    "keywords",
    "patterns",
    "tags",
    "harness_restrict",
    "session_categories",
    "repos",
)
_LESSON_STRING_FIELDS = ("path", "title", "description", "when_to_use", "body")


def _valid_cached_lesson(lesson: object) -> bool:
    """Return whether a persisted lesson has the shape downstream consumers require."""
    return (
        isinstance(lesson, dict)
        and all(isinstance(lesson.get(field), list) for field in _LESSON_LIST_FIELDS)
        and all(isinstance(lesson.get(field), str) for field in _LESSON_STRING_FIELDS)
        and (lesson.get("id") is None or isinstance(lesson.get("id"), str))
        and (lesson.get("skill_name") is None or isinstance(lesson.get("skill_name"), str))
        and isinstance(lesson.get("is_skill"), bool)
        and isinstance(lesson.get("repos_restricted"), bool)
        and isinstance(lesson.get("n_keywords"), int)
    )


def _clone_lesson(lesson: dict[str, Any]) -> dict[str, Any]:
    """Shallow-copy a lesson dict so callers cannot mutate the cache."""
    return {
        **lesson,
        **{field: list(lesson[field]) for field in _LESSON_LIST_FIELDS},
    }


def _load_disk_cache() -> None:
    global _disk_loaded
    if _disk_loaded:
        return
    _disk_loaded = True
    cache_file = _scan_cache_file()
    if cache_file is None:
        return
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return
    if not isinstance(raw, dict) or raw.get("version") != _CACHE_VERSION:
        return
    files = raw.get("files")
    if not isinstance(files, dict):
        return
    for path, entry in files.items():
        if not isinstance(path, str) or not isinstance(entry, dict):
            continue
        mtime_ns = entry.get("mtime_ns")
        size = entry.get("size")
        lesson = entry.get("lesson")
        if not isinstance(mtime_ns, int) or not isinstance(size, int):
            continue
        if lesson is not None and not _valid_cached_lesson(lesson):
            continue
        _parse_cache[path] = (mtime_ns, size, lesson)


def _save_disk_cache() -> None:
    global _disk_dirty
    if not _disk_dirty:
        return
    cache_file = _scan_cache_file()
    if cache_file is None:
        _disk_dirty = False
        return
    payload = {
        "version": _CACHE_VERSION,
        "files": {
            path: {"mtime_ns": mtime_ns, "size": size, "lesson": lesson}
            for path, (mtime_ns, size, lesson) in _parse_cache.items()
        },
    }
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(cache_file.parent), prefix=".scan-v1.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp_name, cache_file)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        _disk_dirty = False
    except OSError:
        # Cache is a speed-up, never a correctness requirement.
        pass


def _stat_key(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _parse_lesson_file(path: Path) -> dict[str, Any] | None:
    """Parse one lesson file. Return the lesson dict, or ``None`` if skipped.

    ``None`` means the file was readable but inactive / has no match data.
    Unreadable files raise (caller treats that as "not seen").
    """
    content = path.read_text(encoding="utf-8")
    fm, body = extract_frontmatter(content)

    if effective_status(fm) != "active":
        return None

    match_data = fm.get("match", {})
    if isinstance(match_data, dict):
        raw_keywords = match_data.get("keywords", [])
        raw_patterns = match_data.get("patterns", [])
    else:
        raw_keywords = []
        raw_patterns = []

    keywords = _dedupe_strings(
        [
            *_match_terms(raw_keywords, split_commas=True),
            *_match_terms(fm.get("keywords"), split_commas=True),
        ]
    )
    patterns = _dedupe_strings(
        [
            *_match_terms(raw_patterns, split_commas=False),
            *_match_terms(fm.get("patterns"), split_commas=False),
        ]
    )

    skill_name = fm.get("name") if isinstance(fm.get("name"), str) else None
    lesson_id = fm.get("id") if isinstance(fm.get("id"), str) else None
    description = fm.get("description") if isinstance(fm.get("description"), str) else ""
    when_to_use = fm.get("when_to_use") if isinstance(fm.get("when_to_use"), str) else ""
    metadata_value = fm.get("metadata")
    metadata = metadata_value if isinstance(metadata_value, dict) else {}
    tags = _string_list(metadata.get("tags"))
    harness_restrict = _string_list(metadata.get("harness"))

    _raw_sc = match_data.get("session_categories") or [] if isinstance(match_data, dict) else []
    session_categories = _dedupe_strings(_string_list(_raw_sc))

    _raw_repos = match_data.get("repos") or [] if isinstance(match_data, dict) else []
    repos, repos_restricted = _repo_gate(_raw_repos)

    if not keywords and not patterns and not skill_name:
        return None

    title_match = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else path.stem

    return {
        "path": str(path),
        "title": title,
        "id": lesson_id,
        "keywords": keywords,
        "patterns": patterns,
        "skill_name": skill_name,
        "description": description,
        "when_to_use": when_to_use,
        "tags": tags,
        "harness_restrict": harness_restrict,
        "session_categories": session_categories,
        "repos": repos,
        "repos_restricted": repos_restricted,
        "is_skill": path.name == "SKILL.md" or skill_name is not None,
        "body": body,
        "n_keywords": len(keywords),
    }


class _DirRealpath:
    """Path.resolve() for many files: a non-symlink resolves to realpath(parent)/name.

    Per scan_lessons dir, so a re-pointed directory symlink is never stale.
    """

    def __init__(self) -> None:
        self._dirs: dict[str, str] = {}

    def __call__(self, path: Path) -> str:
        p = os.fspath(path)
        try:
            if os.path.islink(p):
                return str(path.resolve())
            head, tail = os.path.split(p)
            resolved = self._dirs.get(head)
            if resolved is None:
                resolved = self._dirs[head] = os.path.realpath(head)
            return os.path.join(resolved, tail)
        except OSError:
            return p


def _cached_parse_lesson_file(
    path: Path, resolved: str | None = None
) -> tuple[bool, dict[str, Any] | None]:
    """Return ``(readable, lesson_or_none)`` using the mtime+size cache.

    ``readable=False`` means the file could not be stat'd or read — the caller
    must not register the filename for first-dir-wins dedup, matching the
    previous uncached behaviour.
    """
    global _disk_dirty
    _load_disk_cache()
    if resolved is None:
        try:
            resolved = str(path.resolve())
        except OSError:
            return False, None
    observed_ns = time.time_ns()
    key = _stat_key(path)
    if key is None:
        return False, None
    mtime_ns, size = key
    cached = _parse_cache.get(resolved)
    if cached is not None and cached[0] == mtime_ns and cached[1] == size:
        if not os.access(path, os.R_OK):
            del _parse_cache[resolved]
            _disk_dirty = True
            return False, None
        lesson = cached[2]
        return True, _clone_lesson(lesson) if lesson is not None else None
    try:
        lesson = _parse_lesson_file(path)
    except Exception:
        return False, None
    stored = _clone_lesson(lesson) if lesson is not None else None
    if observed_ns - mtime_ns < _RACY_WINDOW_NS:
        # Racily clean: an edit in the same tick would be invisible to the key.
        if _parse_cache.pop(resolved, None) is not None:
            _disk_dirty = True
    else:
        _parse_cache[resolved] = (mtime_ns, size, stored)
        _disk_dirty = True
    return True, _clone_lesson(stored) if stored is not None else None


def _prune_missing_from_cache(seen_paths: set[str]) -> None:
    """Drop cache entries not present in the current scan corpus."""
    global _disk_dirty
    stale = [path for path in _parse_cache if path not in seen_paths]
    if not stale:
        return
    for path in stale:
        del _parse_cache[path]
    _disk_dirty = True


def scan_lessons(lesson_dirs: list[Path]) -> list[dict[str, Any]]:
    """Scan *lesson_dirs* and return a list of parsed lesson dicts.

    Each dict contains::

        {
            "path": str,               # absolute file path
            "title": str,              # H1 title or file stem
            "id": str | None,          # frontmatter ``id`` field
            "keywords": list[str],
            "patterns": list[str],     # full-regex patterns
            "skill_name": str | None,
            "description": str,
            "when_to_use": str,
            "tags": list[str],
            "harness_restrict": list[str],
            "session_categories": list[str],
            "is_skill": bool,
            "body": str,
            "n_keywords": int,
        }

    **Deduplication** (first-dir-wins, matching ``gptme#1594`` behaviour):

    1. By resolved path — handles symlinks to the same file.
    2. By filename — if ``lessons/X/foo.md`` exists, a later
       ``contrib/lessons/Y/foo.md`` is skipped, *whatever* its category dir.
       The name is registered when the file is first encountered, **before**
       the status/match-data filters, so a local lesson that has been retired
       (``status: archived|deprecated|automated``), moved under ``archived/``,
       or stripped of its keywords still silences the shared contrib copy.
       Otherwise archiving a lesson locally is undone by the next layer.
       An ``archive/`` copy registers its name only when the same dir has no
       active sibling of that name.

    ``SKILL.md`` files are never deduplicated by name.

    Lessons with a ``status`` other than ``"active"`` are skipped, whether the
    status is written top-level or as ``metadata.status`` (see
    :func:`effective_status`).
    Lessons with no keywords, patterns, or skill name are skipped.

    Parsed files are cached in memory and on disk, keyed by
    ``(resolved path, st_mtime_ns, st_size)``. The Claude Code
    ``match-lessons`` hook is a fresh process per tool call, so the on-disk
    layer is what actually avoids re-running ``yaml.safe_load`` across 800+
    unchanged lesson files. A lesson written mid-session still matches on the
    next call because its mtime/size miss the cache. A file modified within
    ``_RACY_WINDOW_NS`` of being observed is parsed but not cached, so an
    equal-size edit landing in the same timestamp tick is not served stale.
    This assumes filesystem mtimes and the local clock agree; it does not detect
    same-tick edits on a filesystem whose clock lags by the window or more, or
    edits that deliberately preserve an older mtime.
    """
    lessons: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    seen_names: set[str] = set()  # filename-based dedup: first dir wins

    for lesson_dir in lesson_dirs:
        if not lesson_dir.exists():
            continue
        files = sorted(lesson_dir.rglob("*.md"))
        # Path parts below lesson_dir, computed once per file: relative_to()
        # three times per file was ~55% of a warm scan over ~1,200 lessons.
        base = len(lesson_dir.parts)
        rel_parts = [f.parts[base:] for f in files]
        # Names with a non-archived copy anywhere in this dir. Built once per
        # dir from the same walk: re-walking the tree per archived file was
        # O(archived x tree) and dominated the scan on large corpora.
        active_names = {f.name for f, parts in zip(files, rel_parts) if "archive" not in parts}
        realpath = _DirRealpath()
        for f, parts in zip(files, rel_parts):
            if f.name == "README.md":
                continue
            # Skip tool/cache directories
            if _SKIP_DIR_PARTS.intersection(parts):
                continue

            resolved = realpath(f)
            if resolved in seen_paths:
                continue

            is_skill_file = f.name == "SKILL.md"
            if "archive" in parts:
                # Keep the archived target in path dedup so a differently named
                # symlink from a later root cannot resurrect it.
                seen_paths.add(resolved)
                # An archived copy shadows later dirs unless this dir also
                # carries an active (non-archived) lesson with the same name.
                # rglob sorts ``archive/foo.md`` before ``foo.md`` so the
                # active sibling has to be looked up explicitly.
                if not is_skill_file and f.name not in active_names:
                    seen_names.add(f.name)
                continue

            if not is_skill_file and f.name in seen_names:
                continue

            seen_paths.add(resolved)
            readable, lesson = _cached_parse_lesson_file(f, resolved)
            if not readable:
                continue

            if not is_skill_file:
                seen_names.add(f.name)

            if lesson is not None:
                lessons.append(lesson)

    _prune_missing_from_cache(seen_paths)
    _save_disk_cache()
    return lessons


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------


def filter_by_harness(lessons: list[dict[str, Any]], harness: str) -> list[dict[str, Any]]:
    """Return lessons that are unrestricted or explicitly allowed for *harness*.

    Recognised harness strings: ``"claude-code"``, ``"gptme"``, ``"codex"``.
    Lessons without a ``harness_restrict`` list pass unconditionally.
    """
    filtered = []
    for lesson in lessons:
        restrict = lesson.get("harness_restrict") or []
        if not restrict:
            filtered.append(lesson)
            continue
        allowed = {str(v).strip().lower() for v in restrict if str(v).strip()}
        if harness.lower() in allowed:
            filtered.append(lesson)
    return filtered


def filter_by_session_category(
    lessons: list[dict[str, Any]], category: str | None
) -> list[dict[str, Any]]:
    """Return lessons that are unrestricted or match *category*.

    Lessons with a non-empty ``match.session_categories`` list are excluded
    unless *category* appears in that list (case-insensitive). Only the nested
    ``match:`` form is read — a top-level ``session_categories`` key is not the
    documented schema and is ignored, matching the Claude Code hook this ports.
    When *category* is ``None`` only unrestricted lessons (no list) are kept —
    this prevents social/triage/research lessons from firing when the session
    category is unknown. An empty string is compared as a known category rather
    than treated as ``None``.

    Examples::

        # "code" category: lessons restricted to ["code", "infrastructure"] pass
        # Lessons with no session_categories always pass
        filter_by_session_category(lessons, "code")

        # Unknown category: only unrestricted lessons pass
        filter_by_session_category(lessons, None)
    """
    filtered = []
    cat_lower = category.lower() if category is not None else None
    for lesson in lessons:
        cats = lesson.get("session_categories") or []
        if not cats or (cat_lower is not None and cat_lower in {c.lower() for c in cats}):
            filtered.append(lesson)
    return filtered


def filter_by_repo(lessons: list[dict[str, Any]], current_repo: str | None) -> list[dict[str, Any]]:
    """Return lessons that are unrestricted or match *current_repo*.

    Lessons with a configured ``match.repos`` gate are excluded unless a
    normalised form of *current_repo* appears in that list.  The contract
    mirrors ``filter_by_session_category`` with one difference: unknown context
    is **fail-closed** (restricted lessons are excluded when *current_repo* is
    ``None``).

    A lesson is restricted when ``repos_restricted`` is True or ``repos`` is
    non-empty.  That distinction matters when every configured entry is
    invalid: normalisation yields an empty list, but the author still wrote a
    gate, so the lesson stays excluded instead of becoming unrestricted.

    Rationale: the purpose of the field is to prevent bleed.  If an unknown
    context — or a typo'd gate — failed open, repo-scoped lessons would inject
    into unrelated sessions.

    *current_repo* is normalised through :func:`normalize_repo_slug`; pass a
    raw ``GPTME_CURRENT_REPO`` value or an already-normalised slug.

    | ``match.repos``        | *current_repo* | Result   |
    |------------------------|----------------|----------|
    | absent / empty         | anything       | pass     |
    | ``[gptme/gptme]``      | ``gptme/gptme``| pass     |
    | ``[gptme/gptme]``      | ``erikbjare/bob``| exclude |
    | ``[gptme/gptme]``      | ``None``       | exclude  |
    | all entries invalid    | anything       | exclude  |

    Examples::

        filter_by_repo(lessons, "gptme/gptme")   # exact slug (lowercase)
        filter_by_repo(lessons, "ErikBjare/bob")  # normalised before compare
        filter_by_repo(lessons, None)             # unknown — restricted lessons excluded
    """
    normalised = normalize_repo_slug(current_repo) if current_repo else None
    filtered = []
    for lesson in lessons:
        repos = lesson.get("repos") or []
        restricted = bool(lesson.get("repos_restricted")) or bool(repos)
        if not restricted:
            # unrestricted — always pass
            filtered.append(lesson)
        elif normalised and normalised in repos:
            filtered.append(lesson)
        # else: restricted and context unknown, non-matching, or invalid gate → exclude
    return filtered


# ---------------------------------------------------------------------------
# Holdout filtering (A/B testing / LOO analysis)
# ---------------------------------------------------------------------------


def parse_holdout_set(value: str) -> set[str]:
    """Parse a comma-separated lesson-identifier string into a holdout set.

    Accepts file stem, filename, full or partial path, or frontmatter ``id``::

        parse_holdout_set("browser-verification,strategic/scope-discipline.md")
    """
    return {token.strip().lower().replace("\\", "/") for token in value.split(",") if token.strip()}


def is_held_out(lesson: dict[str, Any], holdout: set[str]) -> bool:
    """Return ``True`` if *lesson* matches any identifier in *holdout*."""
    if not holdout:
        return False
    path = Path(str(lesson["path"]))
    path_str = str(path).lower().replace("\\", "/")
    identifiers = {
        path_str,
        path.name.lower(),
        (path.parent.name if path.name.lower() == "skill.md" else path.stem).lower(),
    }
    lesson_id = lesson.get("id")
    if isinstance(lesson_id, str) and lesson_id.strip():
        identifiers.add(lesson_id.strip().lower())

    for token in holdout:
        if token in identifiers:
            return True
        if "/" in token or token.endswith(".md"):
            normalized = token.lstrip("./")
            # The docstring advertises "full or partial path", so a path-shaped
            # token may omit the ``.md`` suffix ("workflow/foo").  Try both.
            candidates = {normalized}
            if not normalized.endswith(".md"):
                candidates.add(f"{normalized}.md")
            for candidate in candidates:
                if path_str == candidate or path_str.endswith(f"/{candidate}"):
                    return True
    return False


def filter_held_out(lessons: list[dict[str, Any]], holdout: set[str]) -> list[dict[str, Any]]:
    """Remove lessons in *holdout* from the list."""
    if not holdout:
        return lessons
    return [lesson for lesson in lessons if not is_held_out(lesson, holdout)]


# ---------------------------------------------------------------------------
# BM25 index
# ---------------------------------------------------------------------------


def _build_bm25_index(lessons: list[dict[str, Any]]) -> dict[str, Any]:
    """Build an in-memory BM25 index over lesson description/title/keywords.

    Returns a dict with ``corpus``, ``df``, ``N``, and ``avg_dl`` keys.
    """
    corpus: list[list[str]] = []
    for lesson in lessons:
        doc = " ".join(
            [
                lesson.get("description") or "",
                lesson.get("title") or "",
                " ".join(lesson.get("keywords") or []),
                lesson.get("when_to_use") or "",
            ]
        )
        corpus.append(re.findall(r"[a-z0-9]+", doc.lower()))

    N = len(corpus)
    avg_dl = sum(len(d) for d in corpus) / max(N, 1)
    df: dict[str, int] = {}
    for doc_tokens in corpus:
        for term in set(doc_tokens):
            df[term] = df.get(term, 0) + 1

    return {"corpus": corpus, "df": df, "N": N, "avg_dl": avg_dl}


def _bm25_score(
    query_terms: Sequence[str] | Mapping[str, int], doc_terms: list[str], index: dict[str, Any]
) -> float:
    """Compute BM25 score for *query_terms* against a document.

    *query_terms* may be a token list or a precomputed Counter of it.  Each
    term's contribution is weighted by its query frequency, which equals the
    per-occurrence sum but iterates only the (small) document vocabulary, so
    cost no longer scales with prompt length.
    """
    k1, b = BM25_K1, BM25_B
    N, avg_dl = index["N"], index["avg_dl"]
    dl = len(doc_terms)
    if not dl or not query_terms:
        return 0.0
    query_counts = query_terms if isinstance(query_terms, Mapping) else Counter(query_terms)

    df = index["df"]
    norm = k1 * (1 - b + b * dl / max(avg_dl, 1))
    parts: list[float] = []
    for term, tf_td in Counter(doc_terms).items():
        qtf = query_counts.get(term)
        if not qtf:
            continue
        df_t = df.get(term, 0)
        idf = math.log((N - df_t + 0.5) / (df_t + 0.5) + 1)
        parts.append(qtf * (idf * ((tf_td * (k1 + 1)) / (tf_td + norm))))
    # fsum is order-independent, so lessons with the same terms in another order tie exactly.
    return math.fsum(parts)


def _bm25_min_z(n_nonzero: int, ceiling: float = BM25_MIN_Z) -> float:
    """Adaptive minimum z-score gate.

    When very few lessons overlap the query (``n_nonzero < 3``) the query is
    already highly discriminative and we admit matches on the raw floor alone.
    For larger corpora the z-score gate is the primary filter; this function
    caps it at what is actually attainable given the corpus size.
    """
    if n_nonzero < 3:
        return -math.inf
    max_attainable = (n_nonzero - 1) / math.sqrt(n_nonzero)
    return min(ceiling, BM25_STANDOUT_FRACTION * max_attainable)


def _bm25_zscores(scores: list[float]) -> list[float]:
    """Standardise raw BM25 scores against the nonzero score distribution.

    Lessons scoring 0 (no term overlap) receive ``0.0``.  If fewer than two
    lessons score nonzero the spread is degenerate and every z is ``0.0`` —
    nothing can "stand out" from a background of one.

    When all nonzero scores are identical (zero variance, e.g. two lessons with
    equal BM25 overlap) returning ``0.0`` would cause the z-gate to reject every
    lesson (since 0 < ``_bm25_min_z(n)`` for n≥2).  Instead, tied lessons receive
    a nominal z of ``1.0`` so the gate can still admit them.
    """
    nonzero = [s for s in scores if s > 0]
    if len(nonzero) < 2:
        return [0.0] * len(scores)
    mean = sum(nonzero) / len(nonzero)
    var = sum((s - mean) ** 2 for s in nonzero) / len(nonzero)
    sd = math.sqrt(var)
    if sd <= 0:
        # All nonzero scores are identical (zero variance).  Assign the maximum
        # attainable z for a corpus of this size so that _bm25_min_z(n) is
        # always satisfied.  A flat nominal of 1.0 fails the gate for n≥4
        # (where _bm25_min_z(4)≈1.2) and drops all tied lessons silently.
        # sqrt(n-1) is the theoretical max-z for a single standout in n items,
        # and it always exceeds 0.8*(n-1)/sqrt(n) (the gate formula).
        n_nonzero = len(nonzero)
        nominal_z = math.sqrt(n_nonzero - 1) if n_nonzero > 1 else 0.0
        return [nominal_z if s > 0 else 0.0 for s in scores]
    return [(s - mean) / sd if s > 0 else 0.0 for s in scores]


# ---------------------------------------------------------------------------
# Main scoring entry point
# ---------------------------------------------------------------------------


def _regex() -> Any:
    """The third-party regex module (supports match timeouts), imported on first use.

    Most lesson corpora have no regex patterns; importing it eagerly cost ~6 ms in
    every fresh hook process.
    """
    import regex

    return regex


def score_lessons(
    lessons: list[dict[str, Any]],
    prompt: str,
    max_results: int = 5,
    *,
    use_bm25: bool = True,
    bm25_min_z: float | None = None,
    skill_bm25_min_z: float | None = None,
    skill_bm25_exempt_paths: Collection[str] = (),
) -> list[dict[str, Any]]:
    """Match *lessons* against *prompt* and return the top ``max_results`` hits.

    Each returned dict is a copy of the input lesson dict augmented with:

    * ``"score"``: float — combined score (keyword + BM25 contributions).
    * ``"matched_by"``: list[str] — human-readable match reasons.

    Scoring model (additive):

    1. +1.0 per matched keyword (wildcard-aware).
    2. +1.0 per matched pattern (full regex).
    3. +1.5 for skill-name exact/near match.
    4. +0–3.3 for skill-descriptor token overlap.
    5. ``BM25_WEIGHT × z-score`` for semantic BM25 overlap (when ``use_bm25``
       is True and the lesson passes the z-score + raw-floor gate).

    Thompson-sampling re-ranking is deliberately excluded here — callers with
    TS state should add ``TS_WEIGHT × posterior_mean`` to each returned score
    before final sorting.

    Args:
        lessons: Parsed lessons as returned by :func:`scan_lessons`.
        prompt: The query text (not pre-lowercased; handled internally).
        max_results: Maximum number of results to return.
        use_bm25: Enable BM25 semantic scoring (True by default).
        bm25_min_z: Override the module-level ``BM25_MIN_Z`` gate for non-skill
            lessons.  Useful when the corpus has grown since calibration and
            the default 4.0 admits too many weak BM25-only matches.  Skill
            lessons keep the module default unless ``skill_bm25_min_z`` is
            also set and the skill is not exempt.  ``None`` keeps the module default.
        skill_bm25_min_z: Optional adaptive z-score ceiling for skills only.
            Keyword and descriptor matches are unaffected.
        skill_bm25_exempt_paths: Skill paths that retain the module-default
            ``BM25_MIN_Z`` gate, unaffected by either override.  Non-skill
            lessons are unaffected by this collection.  Policy classification
            belongs to the caller, not this library.

    Returns:
        List of matched lesson dicts, sorted descending by score, capped at
        ``max_results``.
    """
    prompt_lower = prompt.lower()
    query_terms = re.findall(r"[a-z0-9]+", prompt_lower) if use_bm25 else []

    # Compute BM25 scores up front (gated relative to THIS query's distribution)
    bm_scores: list[float] = []
    bm_zs: list[float] = []
    bm_min_z = math.inf
    bm_n_nonzero = 0
    if use_bm25 and query_terms:
        bm_index = _build_bm25_index(lessons)
        query_counts = Counter(query_terms)  # dedupe once per query, not per lesson
        bm_scores = [
            _bm25_score(query_counts, doc_terms, bm_index) for doc_terms in bm_index["corpus"]
        ]
        bm_zs = _bm25_zscores(bm_scores)
        bm_n_nonzero = sum(1 for s in bm_scores if s > 0)
        _effective_bm25_ceiling = bm25_min_z if bm25_min_z is not None else BM25_MIN_Z
        bm_min_z = _bm25_min_z(bm_n_nonzero, _effective_bm25_ceiling)

    # Skill lessons keep the module default unless explicitly overridden by
    # ``skill_bm25_min_z`` — ``bm25_min_z`` is a non-skill dial and must not
    # silently suppress skill matches.
    default_bm_min_z = _bm25_min_z(bm_n_nonzero, BM25_MIN_Z)
    skill_bm_min_z = _bm25_min_z(
        bm_n_nonzero, skill_bm25_min_z if skill_bm25_min_z is not None else BM25_MIN_Z
    )
    exempt_paths = set(skill_bm25_exempt_paths)
    results: list[dict[str, Any]] = []

    for i, lesson in enumerate(lessons):
        score = 0.0
        matched_by: list[str] = []

        # 1. Keyword matching (wildcard-aware)
        for kw in lesson["keywords"]:
            if match_keyword(kw, prompt_lower):
                score += 1.0
                matched_by.append(kw)

        # 2. Pattern matching (full regex, case-insensitive so patterns with
        #    uppercase chars like "GitHub" or "[A-Z].*" match prompt_lower).
        #    Lessons can come from shared repositories, so bound each search.
        for pat in lesson["patterns"]:
            regex = _regex()
            try:
                if regex.search(
                    pat,
                    prompt_lower,
                    regex.IGNORECASE,
                    timeout=PATTERN_TIMEOUT_SECONDS,
                ):
                    score += 1.0
                    matched_by.append(f"pattern:{pat[:30]}")
            except (regex.error, TimeoutError):
                pass

        # 3. Skill name exact / near-match
        if lesson.get("skill_name"):
            if _skill_name_pattern(lesson["skill_name"]).search(prompt_lower):
                score += 1.5
                matched_by.append(f"skill:{lesson['skill_name']}")

        # 4. Skill descriptor token overlap
        desc_score, desc_matches = _score_skill_descriptor(lesson, prompt_lower)
        if desc_score > 0:
            score += desc_score
            matched_by.extend(desc_matches)

        # 5. BM25 semantic scoring
        if bm_scores:
            bm_raw = bm_scores[i]
            bm_z = bm_zs[i]
            corpus_below_floor = max(bm_scores) < BM25_MIN_RAW
            passes_raw_gate = bm_raw >= BM25_MIN_RAW or (corpus_below_floor and bm_raw > 0)
            # With two overlaps, only the positive-z standout should contribute;
            # flooring the weaker negative-z hit would over-credit noise.
            if lesson.get("is_skill"):
                gate = default_bm_min_z if lesson.get("path") in exempt_paths else skill_bm_min_z
            else:
                gate = bm_min_z
            passes_z_gate = bm_z >= gate and not (bm_n_nonzero == 2 and bm_z <= 0)
            if passes_z_gate and passes_raw_gate:
                # Use z-score as the contribution so ranking is preserved.
                # Edge case: one nonzero score has a degenerate z-score of 0,
                # so give that sole overlap a neutral contribution of 1.0.
                bm_contribution = bm_z if bm_n_nonzero >= 2 else 1.0
                score += BM25_WEIGHT * bm_contribution
                matched_by.append(f"bm25:{bm_raw:.2f}")

        if score > 0:
            results.append({**lesson, "score": score, "matched_by": matched_by})

    results.sort(key=lambda x: -x["score"])
    return results[:max_results]
