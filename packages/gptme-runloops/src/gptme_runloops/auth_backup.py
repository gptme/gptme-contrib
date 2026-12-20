"""Plan one restricted attempt after a confirmed pre-work auth failure.

Reuse normal lane selection, including pool pressure, registry blocks and
installed binaries. Unlike regular work, never fail open to a default arm.
Selection does not authorize spending or grant access to any profile.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .select import _is_block_active
from .select_lane import select_lane


def select_auth_backup(
    lane: str,
    *,
    config_path: Path,
    state_dir: Path,
    backend: str,
    pool: str | None = None,
) -> dict[str, Any] | None:
    """Only take the requested backup itself, never a fallback of a fallback.

    For a second subscription require an explicit account pool with positive
    pacing width (unknown usage closes it). The caller maps that pool to an
    independently authorized profile and reserves the actual session slot.
    """
    result = select_lane(
        lane, config_path=config_path, state_dir=state_dir, explicit_cache_only=True
    )
    d = result.decision
    if (
        result.exit_code
        or d["policy_expired"]
        or d["rule"] not in ("lane", "lane_pressure")
        or d["scope"] != "lights-on"
        or d["backend"] != backend
        or _is_block_active(state_dir, backend, d["model"])
    ):
        return None
    if pool is None:
        if backend != "gptme" or d["pool"] is not None:
            return None
    elif not d["pool"] or d["pool"]["name"] != pool or not d["width"] or d["width"] < 1:
        return None
    return d
