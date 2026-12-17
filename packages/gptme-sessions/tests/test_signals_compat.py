"""Legacy signals imports remain valid after transcript-layer extraction."""

import importlib

import pytest


@pytest.mark.parametrize(
    ("module", "names"),
    [
        (
            "pi",
            (
                "PiSessionFormatError",
                "active_pi_records",
                "is_pi_session_header",
                "parse_finite_json_float",
                "pi_usage_sources",
                "reject_nonfinite_json",
                "_PI_STOP_REASONS",
                "_pi_message_usage",
                "_pi_cost_number",
                "extract_usage_pi",
            ),
        ),
        ("agy", ("is_agy_native", "is_agy_records", "restore_truncated_fields")),
        (
            "trajectory",
            (
                "parse_trajectory",
                "detect_format",
                "_detect_format",
                "_parse_timestamp",
                "_codex_output_text",
                "_codex_output_metadata",
                "_CODEX_SCRIPT_WRAPPER_HEADER_RE",
                "_CODEX_EXEC_COMMAND_HEADER_RE",
            ),
        ),
        ("shell_parse", ("_command_words",)),
        ("cc_usage", ("_served_model_fields", "_served_model_value")),
    ],
)
def test_legacy_signals_imports(module, names):
    """Exercise the old caller import syntax, not just the helpers' new homes."""
    namespace = {}
    exec(f"from gptme_sessions.signals import {', '.join(names)}", namespace)
    source = importlib.import_module(f"gptme_sessions.{module}")
    for name in names:
        assert namespace[name] is getattr(source, name)
