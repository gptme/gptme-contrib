"""Tests for gptodo.validate_frontmatter schema checks."""

from pathlib import Path

import pytest


from gptodo.utils import lint_frontmatter_fields
from gptodo.validate_frontmatter import (
    validate_assigned_to_format,
    validate_schema,
    validate_timestamp_syntax,
    validate_unique_frontmatter_keys,
    validate_unquoted_hash_scalars,
    warn_inline_hash,
)


# ---------------------------------------------------------------------------
# validate_unique_frontmatter_keys
# ---------------------------------------------------------------------------


def test_unique_keys_ok():
    assert validate_unique_frontmatter_keys("state: active\ncreated: 2026-01-01\n") == []


def test_duplicate_key_detected():
    raw = "state: active\nstate: waiting\n"
    errors = validate_unique_frontmatter_keys(raw)
    assert any("duplicate" in e.lower() for e in errors)


# ---------------------------------------------------------------------------
# validate_timestamp_syntax
# ---------------------------------------------------------------------------


def test_space_datetime_rejected():
    raw = "created: 2026-07-02 20:00:00\n"
    errors = validate_timestamp_syntax(raw)
    assert len(errors) == 1
    assert "created" in errors[0]
    assert "T" in errors[0]


def test_completed_space_datetime_rejected():
    raw = "completed: 2026-07-10 12:00:00\n"
    errors = validate_timestamp_syntax(raw)
    assert len(errors) == 1
    assert "completed" in errors[0]
    assert "T" in errors[0]


def test_iso_datetime_ok():
    raw = "created: 2026-07-02T20:00:00+00:00\n"
    assert validate_timestamp_syntax(raw) == []


def test_date_only_ok():
    raw = "created: 2026-07-02\n"
    assert validate_timestamp_syntax(raw) == []


def test_quoted_space_datetime_rejected():
    # Even a quoted space-datetime is wrong — it's not ISO-8601.
    raw = "waiting_since: '2026-07-02 10:00'\n"
    errors = validate_timestamp_syntax(raw)
    assert len(errors) == 1


def test_space_datetime_inside_block_scalar_ignored():
    raw = "next_action: |\n  created: 2026-07-02 10:00:00\n"
    assert validate_timestamp_syntax(raw) == []


# ---------------------------------------------------------------------------
# validate_unquoted_hash_scalars
# ---------------------------------------------------------------------------


def test_unquoted_hash_at_start():
    # Value begins with '#' → YAML makes it null → always a hard error.
    raw = "next_action: #377 fix something\n"
    errors = validate_unquoted_hash_scalars(raw)
    assert len(errors) == 1
    assert "next_action" in errors[0]


def test_unquoted_inline_hash_is_warning_not_error():
    # Inline ' #' is ambiguous (possible truncation vs intentional comment)
    # → warning via warn_inline_hash(), NOT a hard error.
    raw = "waiting_for: PR #815 review\n"
    assert validate_unquoted_hash_scalars(raw) == [], "inline ' #' must not be a hard schema error"
    warnings = warn_inline_hash(raw)
    assert len(warnings) == 1
    assert "waiting_for" in warnings[0]


def test_quoted_hash_ok():
    raw = "waiting_for: 'PR #815 review'\n"
    assert validate_unquoted_hash_scalars(raw) == []
    assert warn_inline_hash(raw) == []


def test_hash_in_trailing_comment_not_an_error():
    # 'state: active  # current' is valid YAML — YAML parses the value as
    # 'active'; the '# current' is an intentional trailing comment, no data
    # loss.  Must NOT be a hard schema error.  warn_inline_hash() may still
    # emit a softer warning about the ambiguity.
    raw = "state: active  # current\n"
    assert (
        validate_unquoted_hash_scalars(raw) == []
    ), "trailing comment on a complete scalar value must not be a hard error"
    # warn_inline_hash CAN surface this as a warning (intentionally softer).
    warnings = warn_inline_hash(raw)
    assert len(warnings) == 1
    assert "state" in warnings[0]


def test_standalone_comment_line_ignored():
    # A line whose first non-space character is '#' is a comment line, not a scalar.
    raw = "# This is a comment\nstate: active\n"
    assert validate_unquoted_hash_scalars(raw) == []
    assert warn_inline_hash(raw) == []


# ---------------------------------------------------------------------------
# validate_assigned_to_format
# ---------------------------------------------------------------------------


def test_plain_agent_id():
    assert validate_assigned_to_format("bob") == []


def test_agent_at_host():
    assert validate_assigned_to_format("bob@cluster1") == []


def test_agent_at_host_with_display():
    assert validate_assigned_to_format("bob@cluster1:DISPLAY=:1") == []


def test_opaque_session_lock_at_bob():
    """Placement form: opaque lock id at a Bob host.  Must pass schema check."""
    assert validate_assigned_to_format("a3f9@bob") == []


def test_leading_at_rejected():
    errors = validate_assigned_to_format("@alice-vm")
    assert len(errors) == 1
    assert "@" in errors[0]


def test_non_string_rejected():
    errors = validate_assigned_to_format(42)  # type: ignore[arg-type]
    assert len(errors) == 1
    assert "string" in errors[0]


def test_empty_string_rejected():
    errors = validate_assigned_to_format("")
    assert len(errors) == 1


# ---------------------------------------------------------------------------
# validate_schema (integration)
# ---------------------------------------------------------------------------


def _write_task(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "task.md"
    p.write_text(content, encoding="utf-8")
    return p


def test_valid_minimal_task(tmp_path):
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\n---\n# My task\n",
    )
    assert validate_schema(p) == []


@pytest.mark.parametrize(
    "field,value,expected",
    [
        ("task_type", "research", "did you mean `task_type: action`"),
        ("task_type", "bogus", "Invalid task_type"),
        ("task_type", "Action", "did you mean `task_type: action`"),
        ("waiting_for", "''", "waiting_for cannot be empty"),
        ("waiting_for", "[]", "waiting_for cannot be empty"),
        ("waiting_for", "{}", "waiting_for cannot be empty"),
        ("waiting_for", "42", "waiting_for must be a string"),
        ("waiting_since", "not-a-date", "Invalid timestamp format"),
        ("modified", "42", "Invalid timestamp type"),
    ],
)
def test_shared_schema_keeps_legacy_hook_checks(tmp_path, field, value, expected):
    p = _write_task(
        tmp_path,
        f"---\nstate: active\ncreated: 2026-07-01\n{field}: {value}\n---\n# task\n",
    )
    assert any(expected in error for error in validate_schema(p))


def test_waiting_since_requires_waiting_for(tmp_path):
    p = _write_task(
        tmp_path,
        "---\nstate: waiting\ncreated: 2026-07-01\nwaiting_since: 2026-07-01\n---\n",
    )
    assert "waiting_since requires waiting_for field to be set" in validate_schema(p)


@pytest.mark.parametrize(
    "state,gate,accepted",
    [
        ("waiting", "{kind: pr, ref: 'o/r#1'}", True),
        ("waiting", "{kind: nonsense}", False),  # says nothing about the wait
        ("waiting", "{kind: pr}", False),  # names no pull request
        ("Waiting", "{kind: pr, ref: 'o/r#1'}", False),  # not a state gptodo knows
        ("todo", "{kind: pr, ref: 'o/r#1'}", False),
    ],
)
def test_a_valid_gate_says_what_the_task_waits_on(tmp_path, state, gate, accepted):
    p = _write_task(
        tmp_path,
        f"---\nstate: {state}\ncreated: 2026-07-01\ngate: {gate}\n"
        "waiting_since: 2026-07-01\n---\n",
    )
    refused = "waiting_since requires waiting_for field to be set" in validate_schema(p)
    assert refused != accepted


@pytest.mark.parametrize(
    "wait",
    ["'2026-07-02'", "2026-07-02", "'2026-07-02T10:00:00+00:00'", "2026-07-02T10:00:00+00:00"],
)
def test_recurrence_gate_needs_no_waiting_for(tmp_path, wait):
    # The done -> waiting recurrence reset writes waiting_since + wait but no
    # waiting_for; its own output must pass the schema.
    p = _write_task(
        tmp_path,
        f"---\nstate: waiting\ncreated: 2026-07-01\nrecur: 1d\nwait: {wait}\n"
        "wait_kind: machine\nwaiting_since: '2026-07-01T00:00:00+00:00'\n---\n",
    )
    assert "waiting_since requires waiting_for field to be set" not in validate_schema(p)


@pytest.mark.parametrize(
    "state,recur,wait",
    [
        ("waiting", "1d", "'later'"),
        ("waiting", "1d", "'   '"),
        ("waiting", "1d", "42"),
        ("waiting", "1d", "true"),
        ("waiting", "1d", "[2026-07-02]"),
        ("waiting", "'   '", "2026-07-02"),
        ("waiting", "true", "2026-07-02"),
        ("active", "1d", "2026-07-02"),
        ("todo", "1d", "2026-07-02"),
        ("done", "1d", "2026-07-02"),
    ],
)
def test_invalid_recurrence_gate_still_requires_waiting_for(tmp_path, state, recur, wait):
    p = _write_task(
        tmp_path,
        f"---\nstate: {state}\ncreated: 2026-07-01\nrecur: {recur}\nwait: {wait}\n"
        "waiting_since: '2026-07-01T00:00:00+00:00'\n---\n",
    )
    assert "waiting_since requires waiting_for field to be set" in validate_schema(p)


def test_recur_without_wait_still_requires_waiting_for(tmp_path):
    p = _write_task(
        tmp_path,
        "---\nstate: waiting\ncreated: 2026-07-01\nrecur: 1d\n"
        "waiting_since: '2026-07-01T00:00:00+00:00'\n---\n",
    )
    assert "waiting_since requires waiting_for field to be set" in validate_schema(p)


def test_missing_state(tmp_path):
    p = _write_task(tmp_path, "---\ncreated: 2026-07-01\n---\n# task\n")
    errors = validate_schema(p)
    assert any("state" in e for e in errors)


def test_missing_created(tmp_path):
    p = _write_task(tmp_path, "---\nstate: backlog\n---\n# task\n")
    errors = validate_schema(p)
    assert any("created" in e for e in errors)


def test_invalid_state(tmp_path):
    p = _write_task(
        tmp_path,
        "---\nstate: invalid_state\ncreated: 2026-07-01\n---\n# task\n",
    )
    errors = validate_schema(p)
    assert any("state" in e for e in errors)


def test_owner_field_rejected(tmp_path):
    """The `owner` field must trigger a deprecation warning pointing at assigned_to.

    `owner` is handled by lint_frontmatter_fields() (a style warning), not by
    validate_schema() (which covers structural errors only).
    """
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\nowner: bob\n---\n# task\n",
    )
    # validate_schema covers structural errors — `owner` passes structural checks.
    schema_errors = validate_schema(p)
    assert not any(
        "owner" in e for e in schema_errors
    ), "owner should not be a structural schema error"
    # lint_frontmatter_fields() catches it as a deprecation warning.
    findings = lint_frontmatter_fields({"state": "backlog", "owner": "bob"})
    assert any("owner" in f[1] for f in findings), "owner should be flagged as deprecated"


def test_leading_bom_does_not_hide_text_level_errors(tmp_path):
    """The loader strips a BOM, so lint must not skip its raw-text checks (#3772)."""
    text = "---\nstate: todo\nstate: done\ncreated: 2026-07-02 20:00:00\n---\n# B\n"
    plain, bom = tmp_path / "plain.md", tmp_path / "bom.md"
    plain.write_text(text, encoding="utf-8")
    bom.write_text(text, encoding="utf-8-sig")
    errors = validate_schema(plain)
    assert any("duplicate" in e.lower() for e in errors)
    assert validate_schema(bom) == errors


def test_duplicate_key_caught_by_schema(tmp_path):
    raw = "---\nstate: backlog\nstate: active\ncreated: 2026-07-01\n---\n# task\n"
    p = _write_task(tmp_path, raw)
    errors = validate_schema(p)
    assert any("duplicate" in e.lower() for e in errors)


def test_space_datetime_caught_by_schema(tmp_path):
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01 10:00:00\n---\n# task\n",
    )
    errors = validate_schema(p)
    assert any("T" in e for e in errors)


def test_leading_hash_null_caught_by_schema(tmp_path):
    # A value that begins with '#' becomes null — always a hard schema error.
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\nnext_action: #377 fix\n---\n# task\n",
    )
    errors = validate_schema(p)
    assert any("next_action" in e for e in errors)


def test_inline_hash_surfaced_as_warning_by_schema(tmp_path):
    # Inline ' #' is ambiguous — collect_warnings surfaces it as a non-fatal warning.
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\nwaiting_for: PR #815 fix\n---\n# task\n",
    )
    warnings: list[str] = []
    errors = validate_schema(p, collect_warnings=warnings)
    assert not any(
        "#" in e or "hash" in e.lower() for e in errors
    ), "inline ' #' must not be a hard schema error"
    assert any(
        "waiting_for" in w for w in warnings
    ), "inline ' #' must surface as a warning via collect_warnings"


def test_placement_form_passes_schema(tmp_path):
    """assigned_to: bob@cluster1 must NOT trigger a schema error."""
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\nassigned_to: bob@cluster1\n---\n# task\n",
    )
    assert validate_schema(p) == []


def test_opaque_session_at_host_passes_schema(tmp_path):
    """assigned_to: a3f9@bob (opaque lock id) must NOT trigger a schema error."""
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\nassigned_to: a3f9@bob\n---\n# task\n",
    )
    assert validate_schema(p) == []


# ---------------------------------------------------------------------------
# pool field validation
# ---------------------------------------------------------------------------


def test_pool_general_passes_schema(tmp_path):
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\npool: general\n---\n# task\n",
    )
    assert validate_schema(p) == []


def test_pool_frontier_passes_schema(tmp_path):
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\npool: frontier\n---\n# task\n",
    )
    assert validate_schema(p) == []


def test_pool_null_passes_schema(tmp_path):
    """pool: null is accepted (treated as unset, defaults to general)."""
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\npool: null\n---\n# task\n",
    )
    assert validate_schema(p) == []


def test_pool_absent_passes_schema(tmp_path):
    """pool is optional; omitting it is valid (defaults to general)."""
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\n---\n# task\n",
    )
    assert validate_schema(p) == []


def test_pool_invalid_value_rejected(tmp_path):
    p = _write_task(
        tmp_path,
        "---\nstate: backlog\ncreated: 2026-07-01\npool: premium\n---\n# task\n",
    )
    errors = validate_schema(p)
    assert any("pool" in e for e in errors)


def test_impossible_date_reported_by_schema(tmp_path):
    p = _write_task(tmp_path, "---\nstate: backlog\ncreated: 2026-02-30\n---\n# task\n")
    errors = validate_schema(p)
    assert any("Failed to parse frontmatter" in e for e in errors)


def test_unhashable_key_reported_by_schema(tmp_path):
    for raw_yaml in ("? [a, b]\n: 1", "{x: 1}: y"):
        p = _write_task(tmp_path, f"---\n{raw_yaml}\n---\n# task\n")
        errors = validate_schema(p)
        assert any("Failed to parse frontmatter" in e for e in errors)
        assert not any("Duplicate frontmatter key" in e for e in errors)
