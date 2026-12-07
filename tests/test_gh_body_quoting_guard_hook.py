"""Tests for the Claude Code gh body quoting guard."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "scripts" / "claude-code-hooks" / "gh-body-quoting-guard.py"
_spec = importlib.util.spec_from_file_location("gh_body_quoting_guard", HOOK_PATH)
assert _spec and _spec.loader
hook = importlib.util.module_from_spec(_spec)
sys.modules["gh_body_quoting_guard"] = hook
_spec.loader.exec_module(hook)


def _payload(command: str) -> dict[str, object]:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


@pytest.mark.parametrize(
    "command",
    [
        # The gptme/gptme#4264 incident, verbatim shape.
        'gh issue close 4264 --repo gptme/gptme --comment "Fixed by #4265 (merged `a8a9feeac`) — done." 2>&1',
        'gh pr comment 1 --body "Root cause: `build-tauri` failed"',
        'gh pr create --title "fix(x): handle `None`" --body-file /tmp/b.md',
        'gh pr review 5 --approve -b "LGTM, `foo` is fine"',
        'gh api repos/o/r/pulls/1/comments/2/replies -f body="Fixed in `abc123`"',
        'gh issue comment 3 --body "Costs $5/month now"',
        'gh release create v1 --notes "See `CHANGELOG`"',
        'gh issue comment 1 --body "Count: $(printf 1) uses `date`"',
        'gh issue comment 1 --body "$(printf 1) costs $5"',
    ],
)
def test_denies_unsafe_double_quoted_text(command: str) -> None:
    result = hook.check(_payload(command))
    assert result is not None
    out = result["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert "--body-file" in out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "gh issue comment 1 --body 'Fixed in `abc123`'",
        'gh issue comment 1 --body "Fixed in \\`abc123\\`"',
        "gh pr comment 1 --body \"$(cat <<'EOF'\nUses `foo` and $5\nEOF\n)\"",
        "gh pr comment 1 --body-file /tmp/body.md",
        'c() { gh issue close $1 --repo $R --reason "$2" --comment "$3"; }',
        'gh issue comment 1 --body "Count: $(wc -l < f) lines"',
        'echo "`date`" && gh pr list',
        'gh issue comment 1 --body "plain text with #12 and $HOME"',
        'gh pr view 1 --json title --jq ".title"',
    ],
)
def test_allows_safe_forms(command: str) -> None:
    assert hook.check(_payload(command)) is None


@pytest.mark.parametrize(
    "command",
    [
        "gh pr comment 1 --body 'Example: --title \"use `foo`\"'",
        "gh pr comment 1 --body 'Example: --body \"Costs $5\"'",
        "gh pr comment 1 --body 'Example: -f body=\"use `foo`\"'",
        'gh pr comment 1 --body "Example: --title \\"plain\\""',
    ],
)
def test_flags_inside_quoted_prose_are_not_arguments(command: str) -> None:
    assert hook.check(_payload(command)) is None


def test_real_flag_after_quoted_prose_is_checked() -> None:
    command = 'gh pr create --body \'Example: --title "safe"\' --title "use `foo`"'
    assert hook.check(_payload(command)) is not None


def test_ignores_non_bash_tools() -> None:
    assert (
        hook.check(
            {
                "tool_name": "Read",
                "tool_input": {"command": 'gh pr comment --body "`x`"'},
            }
        )
        is None
    )


@pytest.mark.parametrize(
    "argument",
    ['"Fixed ""using `date`"', '"Fixed "\'literal\'" costs $5"', '"""$3"'],
)
def test_adjacent_body_fragments_are_checked(argument: str) -> None:
    assert hook.check(_payload(f"gh pr comment 1 --body {argument}")) is not None


@pytest.mark.parametrize("argument", ["\"Fixed \"'`date`'", '"safe ""text"', '"$3"'])
def test_safe_adjacent_body_fragments(argument: str) -> None:
    assert hook.check(_payload(f"gh pr comment 1 --body {argument}")) is None


@pytest.mark.parametrize(
    "options", ["-R owner/repo", "--repo owner/repo", "--repo=owner/repo"]
)
def test_global_repo_option_does_not_hide_unsafe_body(options: str) -> None:
    assert (
        hook.check(_payload(f'gh {options} pr comment 1 --body "Uses `date`"'))
        is not None
    )
    assert (
        hook.check(_payload(f"gh {options} pr comment 1 --body 'Uses `date`'")) is None
    )
