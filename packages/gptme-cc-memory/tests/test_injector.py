"""Tests for gptme_cc_memory.injector — memory injection logic."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any


from gptme_cc_memory.injector import (
    clear_file,
    inject_memories,
    prune_stale_pending_updates,
    read_if_exists,
)

VALID_FEEDBACK_MD = """\
---
name: never-skip-precommit
description: Never bypass pre-commit hooks with --no-verify
metadata:
  type: feedback
---

Never use --no-verify to bypass pre-commit hooks.
"""


class TestReadIfExists:
    def test_reads_file(self, tmp_path: Path):
        f = tmp_path / "test.txt"
        f.write_text("hello world")
        assert read_if_exists(f) == "hello world"

    def test_nonexistent_file(self, tmp_path: Path):
        assert read_if_exists(tmp_path / "nonexistent.txt") == ""

    def test_empty_file(self, tmp_path: Path):
        f = tmp_path / "empty.txt"
        f.write_text("")
        assert read_if_exists(f) == ""


class TestClearFile:
    def test_clears_file(self, tmp_path: Path):
        f = tmp_path / "test.txt"
        f.write_text("some content")
        clear_file(f)
        assert f.read_text() == ""

    def test_nonexistent_file(self, tmp_path: Path):
        clear_file(tmp_path / "nonexistent.txt")  # Should not raise


class TestPruneStalePendingUpdates:
    def test_keeps_recent_date(self):
        today = date(2026, 6, 22)
        content = "## Pending — 2026-06-22 10:00 (session: abc)\nSome update here."
        result = prune_stale_pending_updates(content, today)
        assert "2026-06-22" in result

    def test_prunes_old_date(self):
        today = date(2026, 6, 22)
        content = "## Pending — 2026-06-10 10:00 (session: abc)\nStale update here."
        result = prune_stale_pending_updates(content, today)
        assert result == ""

    def test_mixed_dates(self):
        today = date(2026, 6, 22)
        content = """\
## Pending — 2026-06-10 10:00
Stale update.

## Pending — 2026-06-22 14:00
Fresh update.
"""
        result = prune_stale_pending_updates(content, today)
        assert "Fresh" in result
        assert "Stale" not in result

    def test_keeps_undated_content(self):
        today = date(2026, 6, 22)
        content = "## Some section\nUndated content here."
        result = prune_stale_pending_updates(content, today)
        assert "Undated" in result

    def test_empty_content(self):
        today = date(2026, 6, 22)
        assert prune_stale_pending_updates("", today) == ""

    def test_prunes_confirmations_and_guidance_with_expired_block(self):
        today = date(2026, 12, 6)
        content = """\
## Pending — 2026-01-01 10:00 (corrections)
- **negative_feedback**: "don't"
  > because Y

### Confirmations
- **positive_confirmation**: "Great"

### Guidance
- Use X
"""
        assert prune_stale_pending_updates(content, today) == ""

    def test_keeps_subsections_of_fresh_block_and_prunes_only_stale(self):
        today = date(2026, 6, 22)
        content = """\
## Pending — 2026-06-10 10:00 (corrections)
- stale

### Confirmations
- stale confirm

## Pending — 2026-06-22 10:00
### Confirmations
- fresh confirm
"""
        result = prune_stale_pending_updates(content, today)
        assert "stale" not in result
        assert "fresh confirm" in result
        assert "### Confirmations" in result

    def test_undated_section_after_expired_block_is_kept(self):
        today = date(2026, 6, 22)
        content = """\
## Pending — 2026-06-10 10:00
- stale

## Notes
keep me
"""
        result = prune_stale_pending_updates(content, today)
        assert "stale" not in result
        assert "keep me" in result

    def test_format_output_roundtrip_prunes_correctionless_block(self):
        from datetime import timedelta

        from gptme_cc_memory.extractor import ExtractionResult, format_pending_updates

        r = ExtractionResult(
            confirmations=[{"type": "positive_confirmation", "full_text": "Great"}],
            guidance_blocks=["line one\n## Pending — 2026-01-01 injected"],
        )
        block = format_pending_updates(r)
        assert prune_stale_pending_updates(block, date.today()) == block
        assert prune_stale_pending_updates(block, date.today() + timedelta(days=30)) == ""


class TestInjectMemories:
    def test_empty_memory_dir(self, tmp_path: Path):
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()
        meta_file = tmp_path / "metadata.json"
        result = inject_memories(
            "test prompt",
            memory_dir=mem_dir,
            metadata_file=meta_file,
        )
        assert result is None  # Nothing to inject

    def test_malformed_memory_file_does_not_disable_injection(self, tmp_path: Path):
        """One wrong-shaped memory file must not suppress every other memory."""
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()
        (mem_dir / "good.md").write_text(
            "---\nname: good\ndescription: pytest fixtures\nmetadata:\n"
            "  type: feedback\n---\nAlways use pytest fixtures.\n"
        )
        (mem_dir / "bad.md").write_text("---\nname: bad\ndescription: d\nmetadata:\n---\nBody\n")
        result = inject_memories(
            "pytest fixtures",
            memory_dir=mem_dir,
            metadata_file=tmp_path / "metadata.json",
        )
        assert result is not None
        assert "Always use pytest fixtures" in result

    def test_with_guidance(self, tmp_path: Path):
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()
        meta_file = tmp_path / "metadata.json"
        guidance = mem_dir / "guidance.md"
        guidance.write_text("Remember to check tests first.")

        result = inject_memories(
            "test prompt",
            memory_dir=mem_dir,
            metadata_file=meta_file,
            guidance_file=guidance,
        )
        assert result is not None
        assert "Remember to check tests first" in result

        # Guidance should be cleared after injection
        assert not guidance.read_text()

    def test_leftover_pending_items_file_is_never_injected(self, tmp_path: Path):
        """The pending-items lane is retired.

        A file left behind by a pre-retirement install must not re-enter the
        prompt — neither as its own block nor as a discovered memory entry.
        The signature assertion pins the injection point itself: the retired
        branch cannot be re-wired without this failing.
        """
        import inspect

        assert "pending_items_file" not in inspect.signature(inject_memories).parameters

        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()
        meta_file = tmp_path / "metadata.json"
        (mem_dir / "pending-items.md").write_text("## Pending Items\n- Finish the migration")

        result = inject_memories(
            "test prompt",
            memory_dir=mem_dir,
            metadata_file=meta_file,
        )
        assert result is None or "Finish the migration" not in result

    def test_preserves_one_shot_files_when_recording_injections_fails(
        self, tmp_path: Path, monkeypatch: Any
    ):
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()
        meta_file = tmp_path / "metadata.json"
        guidance = mem_dir / "guidance.md"
        pending_context = mem_dir / "pending-session-context.md"
        guidance.write_text("Remember to check tests first.")
        pending_context.write_text("Continue the pre-commit hook review.")
        (mem_dir / "feedback-precommit.md").write_text(VALID_FEEDBACK_MD)

        def raise_recording_error(*args: object, **kwargs: object) -> None:
            raise OSError("metadata state unavailable")

        monkeypatch.setattr(
            "gptme_cc_memory.injector.record_memory_injections",
            raise_recording_error,
        )

        result = inject_memories(
            "Don't bypass pre-commit hooks with --no-verify",
            memory_dir=mem_dir,
            metadata_file=meta_file,
            guidance_file=guidance,
            pending_session_context_file=pending_context,
        )

        assert result is None
        assert guidance.read_text() == "Remember to check tests first."
        assert pending_context.read_text() == "Continue the pre-commit hook review."


class TestBudgetAdmission:
    """One-shot files must only be cleared for content actually delivered."""

    def _setup(self, tmp_path: Path) -> tuple[Path, Path, Path, Path]:
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()
        return (
            mem_dir,
            tmp_path / "metadata.json",
            mem_dir / "guidance.md",
            mem_dir / "pending-session-context.md",
        )

    def test_oversized_guidance_keeps_undelivered_tail_and_session_context(self, tmp_path: Path):
        mem_dir, meta, guidance, ctx = self._setup(tmp_path)
        lines = [f"RULE-{i:04d}" for i in range(600)]
        guidance.write_text("\n".join(lines))
        ctx.write_text("SESSION-CTX-MARKER previous goal")

        out = inject_memories(
            "hello world",
            mem_dir,
            meta,
            guidance_file=guidance,
            pending_session_context_file=ctx,
        )
        assert out is not None
        assert len(out) <= 4000
        delivered = [ln for ln in lines if ln in out]
        remaining = guidance.read_text().split()
        # Nothing lost, nothing duplicated: delivered + remaining == original
        assert delivered + remaining == lines
        assert delivered and remaining
        # Session context did not fit, so it must not be cleared
        assert "SESSION-CTX-MARKER" not in out
        assert ctx.read_text() == "SESSION-CTX-MARKER previous goal"

    def test_undelivered_remainder_is_delivered_on_next_prompt(self, tmp_path: Path):
        mem_dir, meta, guidance, _ = self._setup(tmp_path)
        lines = [f"RULE-{i:04d}" for i in range(600)]
        guidance.write_text("\n".join(lines))

        seen: list[str] = []
        for _ in range(10):
            out = inject_memories("hello", mem_dir, meta, guidance_file=guidance)
            if out is None:
                break
            seen.extend(ln for ln in lines if ln in out)
        assert seen == lines
        assert guidance.read_text() == ""

    def test_oversized_single_line_drains_across_prompts(self, tmp_path: Path):
        mem_dir, meta, guidance, _ = self._setup(tmp_path)
        long_line = "".join(f"W{i:05d}" for i in range(1500))  # 9000 chars, no newline
        guidance.write_text(f"{long_line}\nSHORT-TAIL-RULE")

        delivered = ""
        for _ in range(10):
            out = inject_memories("hello", mem_dir, meta, guidance_file=guidance)
            if out is None:
                break
            assert len(out) <= 4000
            delivered += out.removeprefix("## Guidance").strip() + "\n"
        assert guidance.read_text() == ""
        assert "".join(delivered.split()) == long_line + "SHORT-TAIL-RULE"

    def test_short_session_context_waits_for_full_budget(self, tmp_path: Path):
        mem_dir, meta, guidance, ctx = self._setup(tmp_path)
        guidance.write_text("G" * 3937)
        instruction = "Continue the pre-commit hook review."
        ctx.write_text(instruction)

        out = inject_memories(
            "hello",
            mem_dir,
            meta,
            guidance_file=guidance,
            pending_session_context_file=ctx,
        )
        assert out is not None and len(out) <= 4000
        assert "## Previous Session Context" not in out
        assert ctx.read_text() == instruction
        assert guidance.read_text() == ""

        next_out = inject_memories(
            "hello",
            mem_dir,
            meta,
            guidance_file=guidance,
            pending_session_context_file=ctx,
        )
        assert next_out == f"## Previous Session Context\n\n{instruction}"
        assert ctx.read_text() == ""

    def test_session_context_delivered_when_it_fits(self, tmp_path: Path):
        mem_dir, meta, guidance, ctx = self._setup(tmp_path)
        guidance.write_text("short rule")
        ctx.write_text("SESSION-CTX-MARKER")
        out = inject_memories(
            "hello",
            mem_dir,
            meta,
            guidance_file=guidance,
            pending_session_context_file=ctx,
        )
        assert out is not None and "SESSION-CTX-MARKER" in out
        assert guidance.read_text() == ""
        assert ctx.read_text() == ""

    def test_dropped_memory_block_is_not_recorded_as_injected(self, tmp_path: Path):
        mem_dir, meta, guidance, _ = self._setup(tmp_path)
        (mem_dir / "feedback-precommit.md").write_text(VALID_FEEDBACK_MD)
        guidance.write_text("\n".join(f"RULE-{i:04d}" for i in range(600)))

        out = inject_memories(
            "Don't bypass pre-commit hooks with --no-verify",
            mem_dir,
            meta,
            guidance_file=guidance,
        )
        assert out is not None
        assert "memory_relevant_entries" not in out
        assert not meta.exists() or "never-skip-precommit" not in meta.read_text()
