"""What one ``build_index`` run did."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class BuildStats:
    discovered: int = 0
    indexed: int = 0
    unchanged: int = 0
    failed: int = 0
    removed: int = 0
    archived: int = 0
    unverified: int = 0  # gone and sealed, but the bundle did not verify; rows kept
    reparsed: int = 0
    launches: int = 0  # launch rows loaded from the ledgers
    launches_skipped: int = 0  # ledger rows and launches dropped as invalid or contradictory
    seconds: float = 0.0
