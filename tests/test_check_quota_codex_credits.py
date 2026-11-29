"""Credits-aware ChatGPT pool gating in check-quota.py / check-codex-usage.sh.

The ChatGPT Codex pool is shared by ``codex:*`` and gptme's
``openai-subscription`` models. A spent *weekly plan allowance* is not a hard
stop: ``/status`` also reports a purchased credit balance (``Credits: N
credits``) that Codex keeps serving against. Treating the weekly gauge alone as
exhaustion blocked both backends for days while the account still had credits
(observed 2026-11-25 at weekly 100% with ~25.7k credits).

These tests pin both sides of the seam:

1. the scraper parses ``credits`` into the cache (``None`` when absent, so a
   credit-less cache is unknown, not zero), and
2. the quota row stays *available* when credits remain and stays *blocked* when
   they are zero or unknown.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
SCRAPER = SCRIPTS / "check-codex-usage.sh"
QUOTA = SCRIPTS / "check-quota.py"


@pytest.fixture(scope="module")
def quota_mod():
    """Load scripts/check-quota.py as a module (dashed filename)."""
    spec = importlib.util.spec_from_file_location("contrib_check_quota", QUOTA)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # dataclasses resolve annotations via sys.modules[cls.__module__]
    previous = sys.modules.get(spec.name)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        yield mod
    finally:
        if previous is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous


def _patch_pool(
    quota_mod,
    monkeypatch,
    tmp_path: Path,
    extra: dict,
    five_hour: float | None = None,
) -> Path:
    """Write a weekly-exhausted cache in the scraper's shape.

    ``five_hour`` defaults to None because current /status output has no 5h line.
    """
    cache = {
        "main": {
            "five_hour": None
            if five_hour is None
            else {"utilization": five_hour, "resets_in_seconds": 1000},
            "weekly": {"utilization": 1.0, "resets_in_seconds": 50_000},
        },
        **extra,
    }
    cache_file = tmp_path / "codex-usage-cache.json"
    cache_file.write_text(json.dumps(cache))
    monkeypatch.setattr(quota_mod, "CODEX_USAGE_CACHE_FILE", cache_file)
    return cache_file


def test_weekly_exhausted_pool_with_credits_stays_available(
    quota_mod, monkeypatch, tmp_path
):
    """A spent weekly allowance with a credit balance is not a hard stop."""
    _patch_pool(quota_mod, monkeypatch, tmp_path, {"credits": 25_706})

    rows = [
        quota_mod._shared_codex_pool_quota(backend, "gpt-5.6-sol")
        for backend in ("gptme", "codex")
    ]

    for row in rows:
        assert row is not None
        assert row.available is True
        assert row.source == "codex-usage-cache"
        assert "on credits: 25,706 remaining" in row.reason
        assert row.metadata["on_credits"] is True
        assert row.metadata["credits"] == 25_706
        # Still deprioritized even though usable: no headroom, no plan allowance.
        assert row.headroom == 0.0
        assert row.pacing_status != "blocked"


@pytest.mark.parametrize("credits", [0, -1])
def test_weekly_exhausted_pool_with_zero_credits_stays_blocked(
    quota_mod, monkeypatch, tmp_path, credits
):
    """Zero or negative credits cannot lift the hard stop."""
    _patch_pool(quota_mod, monkeypatch, tmp_path, {"credits": credits})

    row = quota_mod._shared_codex_pool_quota("gptme", "gpt-5.6-sol")

    assert row is not None
    assert row.available is False
    assert "BLOCKED" in row.reason
    assert "no credits remaining" in row.reason
    assert row.metadata["on_credits"] is False


def test_weekly_exhausted_pool_without_credits_field_stays_blocked(
    quota_mod, monkeypatch, tmp_path
):
    """An absent field is unknown, not zero — keep the pre-existing hard block."""
    _patch_pool(quota_mod, monkeypatch, tmp_path, {})

    row = quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol")

    assert row is not None
    assert row.available is False
    assert "no credits remaining" not in row.reason
    assert row.metadata["credits"] is None


def test_stale_cache_credits_are_unknown_not_zero(quota_mod, monkeypatch, tmp_path):
    """A stale cache cannot vouch for a balance; do not lift the block on it."""
    _patch_pool(quota_mod, monkeypatch, tmp_path, {"credits": 25_706})
    stale = time.time() - (quota_mod.CODEX_USAGE_MAX_AGE_SECONDS + 60)
    os.utime(quota_mod.CODEX_USAGE_CACHE_FILE, (stale, stale))

    assert quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol") is None


@pytest.mark.parametrize(
    "five_hour, blocked", [(0.97, False), (0.98, True), (1.0, True)]
)
def test_exhausted_five_hour_window_blocks_despite_credits(
    quota_mod, monkeypatch, tmp_path, five_hour, blocked
):
    """Credits lift the weekly cap only; the inherited 98% cutoff stays intact."""
    _patch_pool(
        quota_mod, monkeypatch, tmp_path, {"credits": 25_706}, five_hour=five_hour
    )

    row = quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol")

    assert row is not None
    assert row.available is not blocked
    assert row.metadata["on_credits"] is not blocked


def test_cache_rewrite_mid_row_cannot_drop_credits(quota_mod, monkeypatch, tmp_path):
    """The scraper truncates and rewrites the cache; one row must use one read."""
    cache_file = _patch_pool(quota_mod, monkeypatch, tmp_path, {"credits": 25_706})
    read_text = Path.read_text

    def read_then_truncate(self: Path, *args: Any, **kwargs: Any) -> str:
        text = read_text(self, *args, **kwargs)
        if self == cache_file:
            cache_file.write_text("")
        return text

    monkeypatch.setattr(Path, "read_text", read_then_truncate)

    row = quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol")

    assert row is not None
    assert row.available is True


# --- Scraper seam -----------------------------------------------------------
# The parser lives in a Python heredoc inside check-codex-usage.sh. Rather than
# grepping for the regex, run the same block the script runs against a
# representative /status screen so a rename or a broken pattern shows up here.

STATUS_SCREEN = """\
> /status

5h limit:    100% left (resets 12:00)
Weekly limit: 0% left (resets 5:32 AM on 14 Oct)
Credits: 25,706 credits
"""


def _parser_block() -> str:
    text = SCRAPER.read_text()
    marker = "# --- Parse usage via Python ---"
    start = text.index(marker)
    start = text.index("<< 'PYEOF'", start)
    start = text.index("\n", start) + 1
    end = text.index("\nPYEOF\n", start)
    return text[start:end]


def _parse(screen: str) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-c", _parser_block()],
        env={**os.environ, "CODEX_ACCUM": screen, "REPO_ROOT": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    data: dict[str, Any] = json.loads(proc.stdout)
    return data


def test_scraper_output_without_five_hour_line_reaches_the_credit_gate(
    quota_mod, monkeypatch, tmp_path
):
    """Weekly-only /status output must produce an on-credits row end to end."""
    data = _parse(STATUS_SCREEN.replace("5h limit:    100% left (resets 12:00)\n", ""))
    assert data["main"]["five_hour"] is None
    cache_file = tmp_path / "codex-usage-cache.json"
    cache_file.write_text(json.dumps(data))
    monkeypatch.setattr(quota_mod, "CODEX_USAGE_CACHE_FILE", cache_file)

    row = quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol")

    assert row is not None
    assert row.available is True
    assert row.metadata["on_credits"] is True


def test_scraper_parses_credit_balance_into_cache():
    data = _parse(STATUS_SCREEN)

    assert data["credits"] == 25_706
    # The weekly gauge is still reported as exhausted; credits only decide
    # whether that exhaustion is a hard stop.
    assert data["main"]["weekly"]["utilization"] == 1.0


def test_scraper_omits_credits_as_none_when_absent():
    data = _parse(STATUS_SCREEN.replace("Credits: 25,706 credits\n", ""))

    assert data["credits"] is None


@pytest.mark.parametrize(
    "line, expected",
    [
        ("│ Credits: 25,706 credits │", 25_706),
        ("Credits: 25706 credits", 25_706),
        ("  Credits:             25706 credits", 25_706),
        ("Credits: 25,706 credits remaining", None),
        ("Credits: 25,706", None),
        ("Credits: 5", None),
        ("Credits:\n25706 credits", None),
        ("\nCredits: 25,706 credits", None),
        ("Note: Credits: 25,706 credits", None),
        ("Credits: 25,70 credits", None),
        ("Credits: 25,7061", None),
        ("Credits: -1 credits", None),
    ],
)
def test_scraper_credit_line_formats(line, expected):
    screen = STATUS_SCREEN.replace("Credits: 25,706 credits", line)

    assert _parse(screen)["credits"] == expected


# /status card as captured from codex 0.159.2 on 2026-11-25.
REAL_CARD = """\
  Model:               GPT-6.1-Sol (reasoning high, summaries auto)
  Collaboration mode:  Default

  Weekly limit:        [░░░░░░░░░░░░░░░░░░░░] 0% left (resets 2:05 PM on 26 Nov)
  Credits:             25706 credits
"""

# Narrow-pane layout (codex 0.172.0, 46 columns): the reset clause wraps.
WRAPPED_WEEKLY = """\
  Weekly limit:        0% left
                       (resets 2:05 PM on
                       3 Dec)
"""


@pytest.mark.parametrize(
    "screen",
    [REAL_CARD, WRAPPED_WEEKLY + "  Credits:             25706 credits\n"],
)
def test_scraper_reads_the_status_card_credit_row(screen):
    assert _parse(screen)["credits"] == 25_706


@pytest.mark.parametrize(
    "unrelated",
    [
        "Credits: 5",
        "Credits: 5 credits",
        "  Credits:             5 credits",
        "Tip: you earned Credits: 5 credits",
    ],
)
@pytest.mark.parametrize("before", [True, False])
def test_unrelated_credits_text_does_not_lift_the_weekly_stop(
    quota_mod, monkeypatch, tmp_path, unrelated, before
):
    card = REAL_CARD.replace("  Credits:             25706 credits\n", "")
    parts = [unrelated + "\n", card] if before else [card + "\n", unrelated + "\n"]
    data = _parse("> /status\n\n" + "".join(parts))
    assert data["credits"] is None
    cache_file = tmp_path / "codex-usage-cache.json"
    cache_file.write_text(json.dumps(data))
    monkeypatch.setattr(quota_mod, "CODEX_USAGE_CACHE_FILE", cache_file)

    row = quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol")

    assert row is not None
    assert row.available is False


def test_unrelated_credits_text_does_not_hide_the_real_balance():
    data = _parse("Credits: 5 credits\n\n" + REAL_CARD + "\nCredits: 5\n")

    assert data["credits"] == 25_706


@pytest.mark.parametrize("credits", [None, 0, 25_706])
def test_unknown_reset_time_does_not_lift_the_weekly_stop(
    quota_mod, monkeypatch, tmp_path, credits
):
    cache_file = _patch_pool(quota_mod, monkeypatch, tmp_path, {"credits": credits})
    cache = json.loads(cache_file.read_text())
    cache["main"]["weekly"] = {"utilization": 1.0, "resets_in_seconds": None}
    cache_file.write_text(json.dumps(cache))

    row = quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol")

    if credits:
        # Credits lift the stop; pacing stays unavailable without a reset time.
        assert row is None
    else:
        assert row is not None
        assert row.available is False
        assert "reset time unknown" in row.reason


def test_scraper_conflicting_credit_balances_are_unknown():
    data = _parse(
        STATUS_SCREEN + "Codex-Spark\nWeekly limit: 50% left\nCredits: 100 credits\n"
    )

    assert data["credits"] is None


def test_scraper_account_credits_after_spark_are_preserved():
    screen = STATUS_SCREEN.replace("Credits: 25,706 credits\n", "")
    data = _parse(
        screen + "Codex-Spark\nWeekly limit: 50% left\nCredits: 25,706 credits\n"
    )

    assert data["credits"] == 25_706


def test_old_capture_cannot_lift_block_after_cache_copy(
    quota_mod, monkeypatch, tmp_path
):
    captured = datetime.fromtimestamp(
        time.time() - quota_mod.CODEX_USAGE_MAX_AGE_SECONDS - 60, timezone.utc
    ).isoformat()
    _patch_pool(
        quota_mod,
        monkeypatch,
        tmp_path,
        {"credits": 25_706, "_captured_at": captured},
    )

    row = quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol")

    # The capture time invalidates the whole snapshot, not just the balance:
    # pacing falls back to the crash heuristic instead of trusting the gauge.
    assert row is None


@pytest.mark.parametrize(
    "captured", ["invalid", "2026-11-27T20:00:00", 123, "2999-01-01T00:00:00+00:00"]
)
def test_invalid_capture_cannot_lift_block(quota_mod, monkeypatch, tmp_path, captured):
    _patch_pool(
        quota_mod,
        monkeypatch,
        tmp_path,
        {"credits": 25_706, "_captured_at": captured},
    )

    assert quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol") is None


def test_stale_capture_rejects_pacing_with_headroom(quota_mod, monkeypatch, tmp_path):
    """A copied snapshot at weekly 30% must not open the pool on a fresh mtime."""
    captured = datetime.fromtimestamp(
        time.time() - quota_mod.CODEX_USAGE_MAX_AGE_SECONDS - 60, timezone.utc
    ).isoformat()
    cache_file = _patch_pool(
        quota_mod, monkeypatch, tmp_path, {"credits": 25_706, "_captured_at": captured}
    )
    cache = json.loads(cache_file.read_text())
    cache["main"]["weekly"] = {"utilization": 0.3, "resets_in_seconds": 50_000}
    cache_file.write_text(json.dumps(cache))

    # Fresh mtime: the only thing that can reject it is the capture time.
    assert quota_mod._file_age_seconds(cache_file) is not None
    assert quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol") is None


@pytest.mark.parametrize("age, available", [(899, True), (900, True), (901, False)])
def test_credit_capture_freshness_boundary(
    quota_mod, monkeypatch, tmp_path, age, available
):
    now = datetime(2026, 11, 27, 20, 0, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(quota_mod, "datetime", Clock)
    monkeypatch.setattr(quota_mod, "_file_age_seconds", lambda path: 0)
    captured = datetime.fromtimestamp(now.timestamp() - age, timezone.utc).isoformat()
    _patch_pool(
        quota_mod,
        monkeypatch,
        tmp_path,
        {"credits": 25_706, "_captured_at": captured},
    )

    row = quota_mod._shared_codex_pool_quota("codex", "gpt-5.6-sol")

    if available:
        assert row is not None
        assert row.available is True
    else:
        # Just past the window the whole snapshot is stale, not only credits.
        assert row is None


@pytest.mark.parametrize("suffix", ["blocked", "rate-limited"])
def test_codex_block_file_blocks_gptme_row_despite_usage_cache(
    quota_mod, monkeypatch, tmp_path, suffix
):
    """The pool is shared: a codex 429 must block gptme even on a fresh gauge.

    /status no longer shows the 5h window, so the codex block file is the only
    way a hidden 5h limit (or spent credits) reaches the gptme rows.
    """
    _patch_pool(quota_mod, monkeypatch, tmp_path, {"credits": 25_706})
    monkeypatch.setattr(quota_mod, "BACKEND_QUOTA_DIR", tmp_path)
    monkeypatch.setattr(quota_mod, "openrouter_models", lambda *a, **kw: [])
    monkeypatch.setattr(quota_mod, "local_models", lambda *a, **kw: [])
    (tmp_path / f"codex-gpt-5.4-{suffix}-until.txt").write_text(
        datetime.fromtimestamp(time.time() + 3600, timezone.utc).isoformat()
    )

    report = quota_mod.check_all_quotas(["gptme"], fast=True)

    rows = {r.model: r for r in report.backends if r.backend == "gptme"}
    assert rows["gpt-5.4"].available is False
    assert rows["gpt-5.4"].source == "cross-ref:codex-block-file"
    assert rows["gpt-5.5"].available is True
