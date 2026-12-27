"""Optional fail-closed secret gate for outbound communication.

The agent workspace may provide the ``redact`` package. When it does, critical
findings block delivery and are recorded in the workspace state ledger. A
standalone gptme-contrib install does not require that package, so its absence is
reported and the gate is skipped unless the caller requires scanning.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


class SecretScannerUnavailable(RuntimeError):
    """The caller requires scanning, but the ``redact`` package is not importable.

    Distinct from a policy block: nothing was scanned and no secret was found. A
    caller that receives this must report a missing dependency, not a secret.
    """


def guard_outbound(
    text: str, channel: str, workspace: Path, *, require_scanner: bool = False
) -> bool:
    """Return whether ``text`` may be sent through ``channel``.

    Missing redaction support raises :class:`SecretScannerUnavailable` when
    ``require_scanner`` is set, so callers report a missing dependency rather
    than a secret; otherwise it warns and allows delivery for standalone
    compatibility. A detected critical secret blocks delivery and writes only
    finding metadata, never the outbound text, to
    ``state/outbound-redact-blocks.jsonl``.
    """
    try:
        from redact import collect_secret_literals
        from redact import redact as scan
    except ImportError as exc:
        # Also covers a same-named distribution that is not this scanner: PyPI
        # `redact` is an unrelated template renderer, so the import raises
        # ImportError rather than ModuleNotFoundError. Either way no scan ran.
        if getattr(exc, "name", None) != "redact":
            raise
        if require_scanner:
            logger.error("Required secret scanner unavailable: redact is not installed")
            raise SecretScannerUnavailable(
                "required secret scanner unavailable: the 'redact' package is not installed"
            ) from None
        logger.warning("redact package not available — skipping outbound secret scan")
        return True

    result = scan(text, literals=collect_secret_literals())
    if not result.blocked:
        return True

    ledger = workspace / "state" / "outbound-redact-blocks.jsonl"
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "channel": channel,
        "blocked": True,
        "reasons": result.block_reasons,
    }
    try:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as exc:
        logger.error("Could not record outbound security block: %s", exc)

    reasons = "; ".join(result.block_reasons)
    logger.error("Outbound content blocked on channel=%s: %s", channel, reasons)
    return False
