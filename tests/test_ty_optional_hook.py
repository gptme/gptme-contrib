"""ty 1.0 is wired as opt-in feedback, never as the blocking type gate."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _hook_block(hook_id: str) -> str:
    text = (ROOT / ".pre-commit-config.yaml").read_text()
    marker = f"  - id: {hook_id}\n"
    start = text.index(marker)
    rest = text[start + len(marker) :]
    nxt = rest.find("\n  - id: ")
    return marker + (rest if nxt == -1 else rest[:nxt])


def test_ty_hook_is_manual_stage_only() -> None:
    block = _hook_block("ty-typecheck-fast")
    assert "stages: [manual]" in block
    assert "entry: make typecheck-fast" in block


def test_mypy_package_hook_stays_on_the_commit_path() -> None:
    block = _hook_block("typecheck-packages")
    assert "stages: [manual]" not in block


def test_make_typecheck_does_not_run_ty() -> None:
    makefile = (ROOT / "Makefile").read_text()
    blocking = next(
        line for line in makefile.splitlines() if line.startswith("typecheck:")
    )
    recipe = blocking.split("##")[0]
    assert "typecheck-packages" in recipe
    assert "typecheck-fast" not in recipe
    assert "\ntypecheck-fast:" in makefile
