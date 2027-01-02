"""Literal shell substitution syntax with harmless, unexecuted commands."""

import importlib.util
from pathlib import Path

import pytest

_PATH = (
    Path(__file__).parents[1]
    / "scripts/claude-code-hooks/credential-value-read-guard.py"
)
_SPEC = importlib.util.spec_from_file_location("substitution_syntax", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)


@pytest.mark.parametrize(
    ("text", "bodies"),
    [
        ("echo $(printf marker)", ["printf marker"]),
        ('echo "$(printf marker)"', ["printf marker"]),
        ("echo '$(printf marker)'", []),
        (r"echo \$(printf marker)", []),
        ("printf '%s' `printf marker`", ["printf marker"]),
        ("echo \"$(printf 'text with )')\"", ["printf 'text with )'"]),
        ('echo "$(printf "$(printf marker)")"', ['printf "$(printf marker)"']),
        ("echo $(printf marker", []),
    ],
)
def test_extracts_only_executed_substitution_syntax(text, bodies):
    assert guard._substitution_bodies(text) == bodies


def test_output_context_and_capture_are_distinct(monkeypatch, tmp_path):
    calls = []

    def inspect(command, cwd):
        calls.append(command)
        return command == "printf marker"

    monkeypatch.setattr(guard, "_prints_credential_values", inspect)
    assert guard._printed_substitution_values("echo $(printf marker)", str(tmp_path))
    assert calls == ["printf marker"]
    calls.clear()
    assert guard.evaluate("echo $(printf marker)", str(tmp_path)) == guard.READ_REASON
    assert guard.evaluate("result=$(printf marker)", str(tmp_path)) is None
    assert guard.evaluate("echo '$(printf marker)'", str(tmp_path)) is None
    calls.clear()
    assert not guard._printed_substitution_values(
        "result=$(printf marker)", str(tmp_path)
    )
    assert calls == []


@pytest.mark.parametrize("quote,inspected", [("", True), ("'", False), ('"', False)])
def test_heredoc_delimiter_controls_expansion(monkeypatch, tmp_path, quote, inspected):
    calls = []

    def inspect(text, cwd, heredocs=()):
        calls.extend(heredocs)
        return False

    monkeypatch.setattr(guard, "_printed_substitution_values", inspect)
    guard.evaluate(f"cat <<{quote}EOF{quote}\n$(printf marker)\nEOF", str(tmp_path))
    assert calls == (["$(printf marker)"] if inspected else [])
