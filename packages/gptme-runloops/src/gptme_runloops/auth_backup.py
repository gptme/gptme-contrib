"""Plan one restricted attempt after a confirmed pre-work auth failure.

Reuse normal lane selection, including pool pressure, registry blocks and
installed binaries. Unlike regular work, never fail open to a default arm.
Selection does not authorize spending or grant access to any profile.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from gptme_block_registry import BlockRegistry

from .select_lane import select_lane


def select_auth_backup(
    lane: str,
    *,
    config_path: Path,
    state_dir: Path,
    backend: str,
    pool: str | None = None,
    openrouter_context: str | None = None,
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
    ):
        return None
    if pool is None:
        if backend != "gptme" or d["pool"] is not None:
            return None
    elif not d["pool"] or d["pool"]["name"] != pool or not d["width"] or d["width"] < 1:
        return None
    # Recheck the selected route with the registry. Ordinary dispatch can
    # continue on a garbled deadline. An optional backup can wait for repair.
    registry = BlockRegistry(state_dir)
    checks = [
        registry.backend_check(backend),
        *registry.arm_checks(backend, d["model"]),
    ]
    if pool:
        checks.append(registry.pool_check(pool))
    if backend == "gptme" and "/" not in d["model"]:
        return None  # Unqualified aliases do not identify their spend provider.
    if d["model"].lower().startswith("openrouter/"):
        if not openrouter_context or not openrouter_context.strip():
            return None
        context = openrouter_context.strip().lower()
        if context == "account_credits":
            return None
        try:
            checks.append(
                registry.openrouter_check(None if context == "shared" else context)
            )
        except ValueError:
            return None
        checks.append(registry.openrouter_check("account_credits"))
    elif openrouter_context is not None:
        return None
    verdict = registry.check(checks)
    return None if verdict.blocked or verdict.warnings else d
