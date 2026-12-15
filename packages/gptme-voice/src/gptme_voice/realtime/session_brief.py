"""The ``session`` block of a call record: what the realtime session started with.

Each recorded leg names its provider, model and voice, the sha256 of the exact
instructions sent, and the context sources injected into them. The full text
is snapshotted once per hash under ``<state_dir>/briefs/<sha>.md``, so a record
links to it without carrying a copy (gptme-contrib#3221).
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from .receipt_directory import open_receipt_directory, write_snapshot

if TYPE_CHECKING:
    from .openai_client import SessionConfig

logger = logging.getLogger(__name__)

BRIEFS_DIRNAME = "briefs"


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _snapshot(fd: int | None, text: str) -> str | None:
    """Snapshot *text*; return its state-dir-relative path, or None on failure."""
    if fd is None or not text:
        return None
    sha = text_sha256(text)
    try:
        write_snapshot(fd, sha, text)
    except (OSError, ValueError) as exc:
        logger.warning("Failed to snapshot session brief %s: %s", sha, exc)
        return None
    return f"{BRIEFS_DIRNAME}/{sha}.md"


def record_session_brief(
    state_dir: Path, cfg: SessionConfig, *, provider: str
) -> dict[str, object]:
    """Build the ``session`` block and snapshot its instructions.

    Snapshot failures never block call archival: the block still carries the
    hashes, just without the ``brief`` path.
    """
    instructions = cfg.effective_instructions
    initial_instructions = cfg.effective_initial_response_instructions
    block: dict[str, object] = {
        "provider": provider,
        "model": cfg.model,
        "voice": cfg.voice,
        "instructions_sha256": text_sha256(instructions),
        "instructions_chars": len(instructions),
        "context_sources": list(dict.fromkeys(cfg.context_sources)),
    }
    tool_names = [str(tool.get("name")) for tool in cfg.extra_tools if tool.get("name")]
    if tool_names:
        block["extra_tools"] = tool_names
    fd: int | None = None
    try:
        # Resolve the state dir itself (macOS /tmp is a symlink); briefs/ is
        # still opened without following links.
        resolved_state_dir = Path(os.path.realpath(state_dir))
        # The server may have created this directory under a permissive umask.
        # Verify ownership and tighten it before it becomes briefs/' ancestor;
        # this also repairs state directories from earlier server versions.
        state_fd = open_receipt_directory(resolved_state_dir)
        os.close(state_fd)
        fd = open_receipt_directory(resolved_state_dir / BRIEFS_DIRNAME)
    except OSError as exc:
        logger.warning("Session brief directory unavailable: %s", exc)
    try:
        brief = _snapshot(fd, instructions)
        if brief:
            block["brief"] = brief
        if initial_instructions:
            block["initial_response_sha256"] = text_sha256(initial_instructions)
            initial = _snapshot(fd, initial_instructions)
            if initial:
                block["initial_response_brief"] = initial
    finally:
        if fd is not None:
            os.close(fd)
    return block
