"""Schema validation for gptodo task frontmatter.

Validates the structural contract of the gptodo task format — field types,
enum values, timestamp encoding, and YAML syntax invariants. Designed for
use in precommit hooks and via ``gptodo lint``.

Agent-policy heuristics (peer-ownership waiting rules, PR-queue gates,
terminal-state cleanup) live in the consuming agent's local precommit hook
and are NOT part of this module.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]
from yaml.constructor import ConstructorError  # type: ignore[import-untyped]

from gptodo.gate import parse_gate

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Regex that matches a YAML frontmatter block at the top of a file.
_FRONTMATTER_BLOCK_RE = re.compile(r"(?ms)^---\s*$\n(.*?)^---\s*$")

# Matches timestamp field lines in raw YAML text.
_TIMESTAMP_FIELD_RE = re.compile(
    r"^\s*(created|created_at|modified|waiting_since|wait|completed)\s*:\s*(.+?)\s*$"
)

# Detects space-separated datetime (e.g. ``2026-07-02 20:00:00``) before YAML
# silently coerces them to a datetime object.
_SPACE_DATETIME_RE = re.compile(r"^['\"]?\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}")

# Top-level scalar: ``field: value``.  Leading whitespace = continuation.
_SCALAR_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.+?)\s*$")

# Basic ``agentid[@host[:display]]`` shape for ``assigned_to`` values.
# The agent id and host are ``[A-Za-z0-9_-]+``; the display part after the
# optional second ``:`` is free-form.  An ``@host``-leading value (no agent)
# must be YAML-quoted — the raw ``@`` at the start of a YAML value is
# unambiguously valid but we flag it for clarity.
_ASSIGNED_TO_RE = re.compile(
    r"^(?P<agent>[A-Za-z0-9_-]+)(?:@(?P<host>[A-Za-z0-9_.-]+)(?::(?P<display>.+))?)?$"
)


# ---------------------------------------------------------------------------
# Internal YAML helpers
# ---------------------------------------------------------------------------


class _UniqueKeyLoader(yaml.SafeLoader):
    """YAML loader that raises on duplicate mapping keys."""


def _construct_no_duplicates(
    loader: _UniqueKeyLoader,
    node: yaml.nodes.MappingNode,
    deep: bool = False,
) -> dict[object, object]:
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key ({key!r})",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_no_duplicates,
)


# ---------------------------------------------------------------------------
# Raw-text checks (must run on the unparsed YAML string)
# ---------------------------------------------------------------------------


def validate_unique_frontmatter_keys(raw_yaml: str) -> list[str]:
    """Return errors for duplicate frontmatter keys.

    YAML silently uses the last value when keys are duplicated; this check
    makes the collision visible before data is lost.
    """
    try:
        yaml.load(raw_yaml, Loader=_UniqueKeyLoader)
    except ConstructorError as exc:
        return [f"Duplicate frontmatter key: {exc.problem}"]
    except (yaml.YAMLError, ValueError, TypeError):
        # ValueError: PyYAML raises it for impossible dates (e.g. 2026-02-30).
        # TypeError: _construct_no_duplicates raises it for unhashable keys (e.g. lists/dicts).
        # Other parse errors are surfaced elsewhere; don't double-report.
        return []
    return []


def validate_timestamp_syntax(raw_yaml: str) -> list[str]:
    """Return errors for space-separated datetime values.

    YAML's implicit datetime coercion converts ``2026-07-02 20:00:00`` to a
    Python ``datetime`` (no T separator), stripping the literal value.  Force
    ISO-8601 T-format so the raw string is preserved and round-trips cleanly.
    """
    errors: list[str] = []
    for line in raw_yaml.splitlines():
        stripped = line.strip()
        # Skip comment lines, blank lines, and continuation lines.
        if not stripped or stripped.startswith("#") or line[:1] in (" ", "\t"):
            continue
        m = _TIMESTAMP_FIELD_RE.match(line)
        if not m:
            continue
        field, raw_value = m.groups()
        # Strip trailing inline comments before checking.
        value = raw_value.split("#", maxsplit=1)[0].strip()
        if _SPACE_DATETIME_RE.match(value):
            errors.append(
                f"Field '{field}': use 'T' between date and time "
                f"(got {value!r}; ISO-8601 requires 'YYYY-MM-DDTHH:MM')"
            )
    return errors


def validate_unquoted_hash_scalars(raw_yaml: str) -> list[str]:
    """Return errors for unquoted scalars whose value *begins* with ``#``.

    When a YAML scalar starts with ``#``, the entire value is treated as a
    comment and becomes ``null`` — always a data-loss error.

    An inline ``#`` *after* whitespace (e.g. ``state: active  # note``) is
    intentional YAML comment syntax with no data loss and is NOT flagged here.
    See :func:`warn_inline_hash` for an optional softer warning on those cases.
    """
    errors: list[str] = []
    for line in raw_yaml.splitlines():
        stripped = line.strip()
        # Skip comment lines, blank lines, and continuation lines.
        if not stripped or stripped.startswith("#") or line[:1] in (" ", "\t"):
            continue
        m = _SCALAR_LINE_RE.match(line)
        if not m:
            continue
        field, raw_value = m.groups()
        value = raw_value.lstrip()
        # Already quoted or a block/flow indicator.
        if value[:1] in ("'", '"', "[", "{", "|", ">"):
            continue
        if value.startswith("#"):
            errors.append(
                f"Field '{field}': unquoted '#' at start — YAML treats "
                "it as a comment and the value becomes null. "
                "Quote the entire value."
            )
    return errors


def warn_inline_hash(raw_yaml: str) -> list[str]:
    """Return warnings for scalar values containing an unquoted inline ``' #'``.

    A bare `` #`` in the middle of a scalar value causes YAML to silently
    truncate everything after it.  This is often a mistake when referencing
    GitHub issues (e.g. ``waiting_for: PR #815 fix`` → parsed as ``PR``).
    However, it is also used intentionally as a trailing YAML comment
    (``state: active  # note``), so this check produces **warnings** rather
    than hard errors.  Use ``--strict`` to promote these to failures.
    """
    warnings_out: list[str] = []
    for line in raw_yaml.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[:1] in (" ", "\t"):
            continue
        m = _SCALAR_LINE_RE.match(line)
        if not m:
            continue
        field, raw_value = m.groups()
        value = raw_value.lstrip()
        if value[:1] in ("'", '"', "[", "{", "|", ">"):
            continue
        # Start-of-value '#' is a hard error handled by validate_unquoted_hash_scalars.
        if not value.startswith("#") and " #" in value:
            warnings_out.append(
                f"Field '{field}': unquoted ' #' may silently truncate the "
                "value — YAML treats everything after ' #' as a comment. "
                "If '#' is part of the value (e.g. a PR reference), "
                "quote the entire value."
            )
    return warnings_out


# ---------------------------------------------------------------------------
# Parsed-metadata checks
# ---------------------------------------------------------------------------


def validate_assigned_to_format(value: Any) -> list[str]:
    """Return errors when ``assigned_to`` does not match the expected shape.

    Valid forms:
    - ``agentid``                    e.g. ``bob``, ``alice``
    - ``agentid@host``               e.g. ``bob@cluster1``
    - ``agentid@host:display``       e.g. ``bob@cluster1:DISPLAY=:1``
    - ``<session-token>@host``       e.g. ``a3f9@bob`` (opaque lock id)

    A value beginning with ``@`` (no agent prefix) is technically valid YAML
    when quoted but is flagged here because leading-``@`` values must be
    YAML-quoted — authors often omit the quotes and silently produce a
    parse error.
    """
    if not isinstance(value, str):
        return ["assigned_to must be a string"]
    if not value.strip():
        return ["assigned_to cannot be empty"]
    v = value.strip()
    if v.startswith("@"):
        return [
            f"assigned_to '{v}' starts with '@' — YAML requires this value "
            "to be quoted (leading '@' is a YAML indicator character in "
            "some contexts). Use 'agent@host' form or quote the value."
        ]
    if not _ASSIGNED_TO_RE.fullmatch(v):
        return [
            f"assigned_to '{v}' does not match the expected shape "
            "'agentid[@host[:display]]'. "
            "Characters must be alphanumeric, dash, or underscore "
            "(plus '@' and ':' as separators)."
        ]
    return []


# Checks formerly owned by scripts/precommit/validate_task_frontmatter.py.
# Keep them here so the compatibility hook and `gptodo lint` share one schema.
VALID_TASK_TYPES = ["project", "action"]
TASK_TYPE_SYNONYMS = {
    "research": "action",
    "investigation": "action",
    "chore": "action",
    "bug": "action",
    "decision": "action",
    "task": "action",
    "epic": "project",
}


def validate_timestamp(ts: Any) -> str | None:
    """Accept ISO timestamps and YAML's date/datetime objects."""
    if isinstance(ts, date):
        return None
    if isinstance(ts, str):
        try:
            datetime.fromisoformat(ts)
            return None
        except ValueError:
            return f"Invalid timestamp format: {ts}"
    return f"Invalid timestamp type: {type(ts)}"


def validate_optional_fields(metadata: dict[str, Any], *, type_name: str = "tasks") -> list[str]:
    """Validate the legacy hook's optional fields for tasks and tweets."""
    errors: list[str] = []
    for field in ("modified", "waiting_since"):
        if field in metadata:
            if error := validate_timestamp(metadata[field]):
                errors.append(f"Field '{field}': {error}")

    if "task_type" in metadata and metadata["task_type"] not in VALID_TASK_TYPES:
        task_type = metadata["task_type"]
        lower = str(task_type).lower()
        canonical = TASK_TYPE_SYNONYMS.get(lower, lower if lower in VALID_TASK_TYPES else None)
        suggestion = f" — did you mean `task_type: {canonical}`?" if canonical else ""
        hint = " See tasks/templates/default.md for examples." if type_name == "tasks" else ""
        errors.append(
            f"Invalid task_type: {task_type}. Must be one of: {', '.join(VALID_TASK_TYPES)}{suggestion}.{hint}"
        )

    if "waiting_for" in metadata:
        value = metadata["waiting_for"]
        # Match waiting.parse_waiting_for: prose, one condition, or a list
        # of prose/conditions are all supported by check-waiting and watch.
        if not isinstance(value, (str, dict, list)):
            errors.append("waiting_for must be a string, mapping, or list")
        elif not value or (isinstance(value, str) and not value.strip()):
            errors.append("waiting_for cannot be empty")
    # A recurring task between cycles is gated by recur: + wait: alone: the
    # done -> waiting reset writes waiting_since but deliberately no
    # waiting_for that would restate the date (lifecycle.py). Only a waiting
    # task with a real release date qualifies for this exemption.
    recur = metadata.get("recur")
    recurrence_gate = (
        metadata.get("state") == "waiting"
        and isinstance(recur, str)
        and bool(recur.strip())
        and validate_timestamp(metadata.get("wait")) is None
    )
    # A waiting task with a valid gate: says what it waits on there.
    gated = metadata.get("state") == "waiting" and parse_gate(metadata) is not None
    if (
        "waiting_since" in metadata
        and "waiting_for" not in metadata
        and not (recurrence_gate or gated)
    ):
        errors.append("waiting_since requires waiting_for field to be set")
    return errors


# ---------------------------------------------------------------------------
# High-level entry point
# ---------------------------------------------------------------------------


def validate_schema(file: Path, *, collect_warnings: list[str] | None = None) -> list[str]:
    """Run structural schema checks on a task file and return a list of errors.

    Covers YAML-level invariants (duplicate keys, leading-``#`` null values,
    space-separated timestamps) and parsed-metadata invariants (required fields,
    valid enum values, assigned_to format).

    Does NOT flag deprecated or unknown field names — those are style warnings
    handled by ``lint_frontmatter_fields()`` and surfaced by ``gptodo lint``.

    If *collect_warnings* is a list, ambiguous inline-``#`` cases (potential
    value truncation vs intentional trailing comment) are appended to it as
    non-fatal warnings instead of hard errors.

    Returns an empty list when the file has no structural errors.
    """
    # Defer imports to avoid circular dependencies on gptodo internals.
    from gptodo.utils import validate_task_file  # noqa: PLC0415
    from gptodo.frontmatter_compat import frontmatter  # noqa: PLC0415

    try:
        # The loader drops a leading BOM, so the text checks must see past it too.
        text = file.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return [f"Cannot read file: {exc}"]
    except UnicodeDecodeError as exc:
        line = exc.object.count(b"\n", 0, exc.start) + 1
        return [
            f"Not UTF-8 text (byte 0x{exc.object[exc.start]:02x} in line {line}); save it as UTF-8"
        ]

    errors: list[str] = []

    # Extract the raw frontmatter block for text-level checks.
    fm_match = _FRONTMATTER_BLOCK_RE.search(text)
    if fm_match:
        raw_yaml = fm_match.group(1)
        errors.extend(validate_timestamp_syntax(raw_yaml))
        errors.extend(validate_unique_frontmatter_keys(raw_yaml))
        errors.extend(validate_unquoted_hash_scalars(raw_yaml))
        if collect_warnings is not None:
            collect_warnings.extend(warn_inline_hash(raw_yaml))

    # Parse the frontmatter.
    try:
        post = frontmatter.load(file)
    except Exception as exc:
        errors.append(f"Failed to parse frontmatter: {exc}")
        return errors

    metadata: dict[str, Any] = post.metadata

    # Delegate core field checks (required fields, enum values) to validate_task_file.
    errors.extend(validate_task_file(file, post))
    errors.extend(validate_optional_fields(metadata))

    # assigned_to shape check.
    if "assigned_to" in metadata:
        errors.extend(validate_assigned_to_format(metadata["assigned_to"]))

    return errors
