"""Tests pinning the shipped trajectory-persistence lesson.

The lesson was shortened to fit the Claude Code hook's per-event byte budget
(gptme-contrib#4264). Shortening the body must not touch what routes it or the
metadata that keeps it out of automated archival, and it must not lose the rule.
"""

import ast
import importlib.util
from pathlib import Path
from typing import Any, Dict, List, Set

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
LESSON = REPO_ROOT / "lessons" / "infrastructure" / "trajectory-persistence.md"
BACKGROUND = REPO_ROOT / "docs" / "trajectory-persistence.md"
HOOK_PATH = REPO_ROOT / "scripts" / "claude-code-hooks" / "match-lessons.py"

EXPECTED_KEYWORDS = {
    "delete trajectory",
    "delete session data",
    "session data retention",
    "trajectory files",
    "session records",
    "cleanupPeriodDays",
    "log cleanup",
    "retention policy",
    "no-session-persistence",
    "session persistence",
    "--ephemeral",
    "trajector* persist*",
    "persist* trajector*",
    "transcript* persist*",
    "persist* transcript*",
}


@pytest.fixture(scope="module")
def hook() -> Any:
    spec = importlib.util.spec_from_file_location("match_lessons_trajectory", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _frontmatter(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path} has no frontmatter"
    data = yaml.safe_load(text.split("---\n", 2)[1])
    assert isinstance(data, dict), f"{path} frontmatter is not a mapping"
    return data


def _body(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("---\n", 2)[2]


def test_keeps_its_routing_frontmatter() -> None:
    """Keywords route the lesson; ``confound_note`` keeps it out of archival.

    The LOO delta is negative because the lesson is corrective (it fires in
    higher-harm cleanup contexts), so agent-workspace tooling reads
    ``confound_note`` to treat the signal as a selection-bias artifact and skip
    automated archival. A body edit must leave both parts intact.
    """
    meta = _frontmatter(LESSON)
    assert meta["status"] == "active"
    assert meta["target_grade"] == "alignment"
    assert set(meta["match"]["keywords"]) == EXPECTED_KEYWORDS
    assert meta["confound_note"].startswith("cleanup-selection-bias")
    assert meta["description"].startswith("Never delete or disable trajectory files")


def _assigned_names(node: ast.AST) -> List[str]:
    """Names bound by ``x = ...`` or ``x: T = ...``."""
    if isinstance(node, ast.Assign):
        return [t.id for t in node.targets if isinstance(t, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def _assignment_value(node: ast.AST) -> ast.expr | None:
    """Right-hand side of ``x = ...`` or ``x: T = ...``."""
    if isinstance(node, ast.Assign | ast.AnnAssign):
        return node.value
    return None


def _string_literals(node: ast.AST) -> Set[str] | None:
    """String members of a set/list/tuple literal or ``set([...])`` call."""
    if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "set":
        node = node.args[0] if node.args else node
    if isinstance(node, ast.Set | ast.List | ast.Tuple):
        return {e.value for e in node.elts if isinstance(e, ast.Constant)}
    return None


def test_confound_note_stays_an_allowed_frontmatter_field() -> None:
    """validate.py must keep accepting the field the archival suppressor reads."""
    source = (
        REPO_ROOT
        / "packages"
        / "gptme-lessons-extras"
        / "src"
        / "gptme_lessons_extras"
        / "validate.py"
    ).read_text(encoding="utf-8")
    allowed = None
    for node in ast.walk(ast.parse(source)):
        if "allowed_fields" not in _assigned_names(node):
            continue
        value = _assignment_value(node)
        assert value is not None
        allowed = _string_literals(value)
    assert (
        allowed is not None
    ), "allowed_fields not found as a literal string collection in validate.py"
    assert "confound_note" in allowed


def test_keeps_its_rule_and_a_live_link(hook: Any) -> None:
    """The shortened body must still carry the rule and point at real docs."""
    body = _body(LESSON)
    for needle in (
        "Never delete trajectory files",
        "--ephemeral",
        "--no-session-persistence",
    ):
        assert needle in body
    assert "](../../docs/trajectory-persistence.md)" in body
    assert BACKGROUND.is_file()
    # Headroom, not just fitting alone: the old 8.5 KB text left none, which is
    # why any higher-ranked lesson pushed it out (gptme-contrib#4264).
    assert len(body.encode()) < hook.DEFAULT_EVENT_BYTE_BUDGET - 4000


def test_allowed_fields_scan_accepts_annotated_and_set_call_shapes() -> None:
    """The contract is "validate.py accepts the field", not its AST shape."""
    for source in (
        'allowed_fields = {"confound_note"}',
        'allowed_fields: set[str] = {"confound_note"}',
        "allowed_fields = set(['confound_note'])",
        'allowed_fields = {"status", "confound_note"}',
    ):
        allowed = None
        for node in ast.walk(ast.parse(source)):
            if "allowed_fields" not in _assigned_names(node):
                continue
            value = _assignment_value(node)
            assert value is not None
            allowed = _string_literals(value)
        assert allowed is not None, source
        assert "confound_note" in allowed, source
