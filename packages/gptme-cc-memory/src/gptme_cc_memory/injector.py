"""UserPromptSubmit hook — inject cross-session memory context into CC.

This module implements the ``prompt-inject`` pattern: it reads the memory
directory, scores each file against the current prompt, and renders the
top-N relevant memories as a context block for injection.

Design principles:
    - Zero API cost — pure file reads, no LLM calls
    - <100ms typical execution
    - Graceful degradation — any error => silent exit (no injection)
    - Auto-clears one-shot guidance after successful delivery
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from gptme_cc_memory.memory_retrieval import (
    record_memory_injections,
    render_relevant_memory_block,
    select_relevant_memories,
)

# Maximum injection size (characters) — keeps token budget reasonable
MAX_INJECT_CHARS = 4000

# How many days a dated pending-updates block keeps re-injecting before it is
# pruned. Blocks are written as "## Pending — YYYY-MM-DD HH:MM (session: ...)"
# by the stop-hook extractor. After this many days the signal is stale.
PENDING_UPDATES_MAX_AGE_DAYS = 3

_PENDING_BLOCK_HEADER_RE = re.compile(r"^## Pending — (\d{4}-\d{2}-\d{2})", re.MULTILINE)
# Level-1/level-2 headers start a new section; ``###`` and deeper stay in the block.
_BLOCK_BOUNDARY_RE = re.compile(r"^#{1,2}\s")


def read_if_exists(path: Path) -> str:
    """Read file content if it exists and is non-empty."""
    try:
        if path.exists():
            content = path.read_text(encoding="utf-8").strip()
            if content:
                return content
    except OSError:
        pass
    return ""


def clear_file(path: Path) -> None:
    """Clear a file's content (auto-clear after delivery)."""
    try:
        path.write_text("")
    except OSError:
        pass


def _rewrite_file(path: Path, content: str) -> None:
    """Replace a one-shot file's content with its undelivered remainder."""
    try:
        path.write_text(content + "\n", encoding="utf-8")
    except OSError:
        pass


def prune_stale_pending_updates(content: str, today: date) -> str:
    """Drop dated ``## Pending — YYYY-MM-DD ...`` blocks older than the max age.

    A block runs from its dated header up to the next level-1/level-2 header
    (``# ...`` / ``## ...``), so ``###`` subsections (Confirmations, Guidance)
    and the blank lines between them expire together with the block. Free-form
    (undated) content and blocks with unparseable dates are always kept
    (fail-open).
    """
    lines = content.splitlines(keepends=True)
    kept: list[str] = []
    skip_block = False

    for line in lines:
        match = _PENDING_BLOCK_HEADER_RE.match(line)
        if match:
            try:
                block_date = date.fromisoformat(match.group(1))
                age = (today - block_date).days
                skip_block = age > PENDING_UPDATES_MAX_AGE_DAYS
            except (ValueError, TypeError):
                skip_block = False
        elif _BLOCK_BOUNDARY_RE.match(line):
            skip_block = False  # a different top-level section ends the block

        if not skip_block:
            kept.append(line)

    return "".join(kept).strip()


def inject_memories(
    prompt: str,
    memory_dir: Path,
    metadata_file: Path,
    guidance_file: Path | None = None,
    pending_updates_file: Path | None = None,
    pending_session_context_file: Path | None = None,
    max_chars: int = MAX_INJECT_CHARS,
) -> str | None:
    """Build the memory injection block for a given prompt.

    Returns a string to inject into the session (or ``None`` if nothing is
    relevant / an error occurred).
    """
    try:
        # Whole-section budget admission: sections are admitted in priority
        # order while they fit in ``max_chars``.  One-shot files are only
        # cleared for what was actually delivered; an oversized one-shot file
        # is delivered line-by-line up to the budget (a single oversized line
        # by character prefix) and the undelivered tail is written back for
        # the next prompt.
        admitted: list[str] = []
        # (file, undelivered remainder) — remainder "" means fully delivered
        one_shot_outcomes: list[tuple[Path, str]] = []

        def fits(blocks: list[str]) -> bool:
            return len("\n".join(blocks).strip()) <= max_chars

        def admit_whole(block: str) -> bool:
            if fits([*admitted, block]):
                admitted.append(block)
                return True
            return False

        def admit_one_shot(path: Path, header: str, content: str) -> None:
            if admit_whole(f"{header}{content}\n\n"):
                one_shot_outcomes.append((path, ""))
                return
            # Too big: deliver as many whole lines as fit, keep the rest.
            lines = content.splitlines(keepends=True)
            for n in range(len(lines) - 1, 0, -1):
                candidate = f"{header}{''.join(lines[:n]).rstrip()}\n\n"
                if fits([*admitted, candidate]):
                    admitted.append(candidate)
                    one_shot_outcomes.append((path, "".join(lines[n:]).strip()))
                    return
            # A normal line waits for the next prompt's full budget rather
            # than being fragmented to fill space left by earlier sections.
            if fits([f"{header}{lines[0].rstrip()}\n\n"]):
                return
            # The first line exceeds even the full budget: deliver the longest
            # prefix that fits so it drains instead of blocking the file forever.
            lo, hi = 0, len(content) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fits([*admitted, f"{header}{content[:mid].rstrip()}\n\n"]):
                    lo = mid
                else:
                    hi = mid - 1
            if lo and content[:lo].strip():
                admitted.append(f"{header}{content[:lo].rstrip()}\n\n")
                one_shot_outcomes.append((path, content[lo:].strip()))

        # 1. Guidance (one-shot, cleared after delivery)
        if guidance_file:
            guidance = read_if_exists(guidance_file)
            if guidance:
                admit_one_shot(guidance_file, "## Guidance\n\n", guidance)

        # 2. Pending updates (content with stale-date pruning; not cleared)
        if pending_updates_file:
            updates = read_if_exists(pending_updates_file)
            if updates:
                pruned = prune_stale_pending_updates(updates, date.today())
                if pruned:
                    admit_whole(f"{pruned}\n\n")

        # 3. Pending session context (one-shot)
        if pending_session_context_file:
            ctx = read_if_exists(pending_session_context_file)
            if ctx:
                admit_one_shot(
                    pending_session_context_file,
                    "## Previous Session Context\n\n",
                    ctx,
                )

        # 4. Relevant memory entries (scored against prompt). Only recorded
        # as injected if the rendered block was actually admitted.
        relevant = select_relevant_memories(
            prompt,
            memory_dir=memory_dir,
            state_file=metadata_file,
            limit=2,
        )
        if relevant:
            rendered = render_relevant_memory_block(relevant)
            if admit_whole(rendered):
                record_memory_injections(
                    [e["key"] for e in relevant],
                    state_file=metadata_file,
                )

        if not admitted:
            return None

        result = "\n".join(admitted).strip()

        for one_shot_file, remainder in one_shot_outcomes:
            if remainder:
                _rewrite_file(one_shot_file, remainder)
            else:
                clear_file(one_shot_file)

        return result

    except Exception:
        return None


if __name__ == "__main__":
    # The canonical CLI entry point is gptme-cc-memory-prompt-submit
    # (registered in pyproject.toml [project.scripts]), which calls
    # gptme_cc_memory.hooks.prompt_submit.main(). This __main__ guard
    # is kept for direct invocation via `python3 -m gptme_cc_memory.injector`.
    from gptme_cc_memory.hooks.prompt_submit import main as _main

    _main()
