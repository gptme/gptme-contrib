#!/usr/bin/env python3
"""Parse CC /usage TUI output from stdin and emit JSON or human-readable format.

Called by check-claude-usage.sh with --json or --human flags.
Reads raw tmux-captured TUI output from stdin and extracts utilization data.
"""

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone


def parse_reset_time(reset_str: str) -> datetime | None:
    """Parse CC's reset time string into a datetime."""
    now = datetime.now(timezone.utc)
    try:
        s = reset_str.replace("(UTC)", "").strip()

        # Format: '9pm' or '9:30pm' (today or tomorrow)
        m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)$", s, re.IGNORECASE)
        if m:
            hour = int(m.group(1))
            minute = int(m.group(2) or 0)
            ampm = m.group(3).lower()
            if ampm == "pm" and hour != 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
            reset_dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if reset_dt <= now:
                reset_dt += timedelta(days=1)
            return reset_dt

        # Format: 'Jun 23, 4pm' or 'Jun 23, 7:59am'; near New Year also
        # 'Jan 2, 2027, 4pm'
        m = re.match(
            r"^([A-Za-z]+)\s+(\d{1,2}),?\s+(?:(\d{4}),?\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)$",
            s,
            re.IGNORECASE,
        )
        if m:
            months = {
                "jan": 1,
                "feb": 2,
                "mar": 3,
                "apr": 4,
                "may": 5,
                "jun": 6,
                "jul": 7,
                "aug": 8,
                "sep": 9,
                "oct": 10,
                "nov": 11,
                "dec": 12,
            }
            month = months.get(m.group(1).lower()[:3], now.month)
            day = int(m.group(2))
            year = int(m.group(3)) if m.group(3) else None
            hour = int(m.group(4))
            minute = int(m.group(5) or 0)
            ampm = m.group(6).lower()
            if ampm == "pm" and hour != 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
            reset_dt = datetime(
                year or now.year, month, day, hour, minute, tzinfo=timezone.utc
            )
            if year is None and reset_dt < now:
                reset_dt = reset_dt.replace(year=now.year + 1)
            return reset_dt

    except Exception:
        pass
    return None


def format_time_left(reset_dt: datetime) -> str:
    """Format a human-readable time-left string."""
    if not reset_dt:
        return ""
    delta = reset_dt - datetime.now(timezone.utc)
    total_sec = delta.total_seconds()
    if total_sec <= 0:
        return "(resetting now)"
    hours = total_sec / 3600
    if hours >= 48:
        return f"{hours / 24:.1f}d left"
    elif hours >= 1:
        return f"{int(hours)}h{int((hours - int(hours)) * 60):02d}m left"
    else:
        return f"{int(total_sec / 60)}m left"


def parse_section_headers(lines: list[str]) -> dict:
    """Parse CC v2.1.183+ section-header format.

    Looks for:
      Current session
      █  N% used
      Resets ...

      Current week (all models)
         N% used
      Resets ...

    Returns dict with five_hour, seven_day, seven_day_sonnet, seven_day_fable
    keys (whichever windows the pane actually emits), or empty.

    CC >= 2.1.318 dropped the ``Current session`` (5h) block from the TUI and
    renamed ``Current week (Sonnet only)`` to ``Current week (Fable)``, so a
    weekly-only pane is a valid result: the weekly window alone anchors it.
    """
    section_headers = [
        ("Current session", "five_hour"),
        ("Current week (all models)", "seven_day"),
        ("Current week (Sonnet only)", "seven_day_sonnet"),
        ("Current week (Fable)", "seven_day_fable"),
    ]
    result = {}
    for header, key in section_headers:
        for i, line in enumerate(lines):
            if header in line:
                for j in range(i + 1, min(i + 10, len(lines))):
                    if any(h in lines[j] for h, _ in section_headers):
                        break
                    pct_m = re.search(r"(\d+)%\s*used", lines[j])
                    if pct_m:
                        pct = int(pct_m.group(1)) / 100.0
                        reset_str = None
                        for k in range(j + 1, min(j + 5, len(lines))):
                            if any(h in lines[k] for h, _ in section_headers):
                                break
                            reset_m = re.search(r"Resets\s+(.+)", lines[k])
                            if reset_m:
                                # CC >= 2.1.353 annotates the line:
                                # "Resets Dec 22, 4pm (UTC) · day 6 of 7".
                                # Keep only the time, or parse_reset_time
                                # fails and _pacing disappears.
                                reset_str = reset_m.group(1).split("·")[0].strip()
                                break
                        result[key] = {
                            "utilization": pct,
                            "resets": reset_str if reset_str else "unknown",
                        }
                        break
    # The weekly window anchors a valid pane. Without it, keep requiring two
    # matches so a single stray header line is not mistaken for usage data.
    if "seven_day" in result or len(result) >= 2:
        return result
    return {}


def build_window_state(result: dict) -> dict:
    """Describe which windows the pane emitted, so absence is explicit.

    ``five_hour`` is ``absent_from_pane`` on CC >= 2.1.318, where the TUI no
    longer renders a session block. The 5h figure cannot be reconstructed from
    the pane, so consumers must treat it as unavailable rather than as 0%.
    """
    return {
        "five_hour": "present" if "five_hour" in result else "absent_from_pane",
        "weekly_windows": sorted(k for k in result if k.startswith("seven_day")),
    }


# Signals are matched as case-insensitive substrings, so they must be
# unambiguous phrases. Bare short tokens are deliberately excluded: as
# substrings they fire on unrelated text ("tls" in "results", "timeout" in a
# status line, "502" inside a larger number), and this detection runs only
# after the parser has already failed — a false positive there would
# misattribute a genuine parse/version problem to auth/network. Precision is
# preferred over recall: a miss just falls back to the version hint.
AUTH_FAILURE_SIGNALS = [
    # Auth / credential problems (the scrape itself failed to authenticate).
    "not signed in",
    "sign in to",
    "please sign in",
    "authentication failed",
    "unable to authenticate",
    "401 unauthorized",
    "403 forbidden",
    "invalid api key",
    "api key is invalid",
    "token expired",
    "token has expired",
    "re-login",
    "relogin",
    "login required",
    # Transport / HTTP failures (could not reach the usage endpoint).
    "network error",
    "connection error",
    "connection refused",
    "failed to connect",
    "could not reach",
    "request failed",
    "http error",
    "server error",
    "timed out",
    "tls handshake",
    "bad gateway",
    "gateway timeout",
    "econnreset",
]

_AUTH_FAILURE_MESSAGE = (
    "Error: Could not authenticate to Claude Code /usage "
    "(auth or network failure detected).\n"
    "This is not a version problem — check the credential slot "
    "(~/.claude/.credentials.json) and network connectivity."
)


def detect_auth_failure(text: str) -> str | None:
    """Return a specific error message if the raw TUI output shows an auth/HTTP
    failure rather than a parse/version problem.

    When CC cannot authenticate (e.g. an auth outage on the same credential the
    loop uses), the /usage TUI shows an error banner instead of usage bars. The
    parser then finds no bars and would otherwise blame the version — a red
    herring that sends debugging to upgrade an already-current binary. Detect
    the real cause so the error names it.
    """
    lowered = text.lower()
    for signal in AUTH_FAILURE_SIGNALS:
        if signal in lowered:
            return _AUTH_FAILURE_MESSAGE
    return None


def build_low_usage_result() -> dict:
    """Build a zero-utilization result for the 'Nothing over 10%' case."""
    now = datetime.now(timezone.utc)
    days_until_thu = (3 - now.weekday()) % 7
    if days_until_thu == 0:
        days_until_thu = 7
    weekly_reset = now + timedelta(days=days_until_thu)
    weekly_reset = weekly_reset.replace(hour=0, minute=0, second=0, microsecond=0)
    weekly_secs = max(0, int((weekly_reset - now).total_seconds()))
    weekly_reset_str = weekly_reset.strftime("%a, %-I%p")
    five_hour_reset = now + timedelta(hours=5)
    five_hour_secs = int((five_hour_reset - now).total_seconds())
    five_hour_reset_str = five_hour_reset.strftime("%-I:%M%p").lower()

    return {
        "five_hour": {
            "utilization": 0.0,
            "resets": five_hour_reset_str,
            "resets_in_seconds": five_hour_secs,
            "time_left": format_time_left(five_hour_reset),
        },
        "seven_day": {
            "utilization": 0.0,
            "resets": weekly_reset_str,
            "resets_in_seconds": weekly_secs,
            "time_left": format_time_left(weekly_reset),
        },
        "seven_day_sonnet": {
            "utilization": 0.0,
            "resets": weekly_reset_str,
            "resets_in_seconds": weekly_secs,
            "time_left": format_time_left(weekly_reset),
        },
    }


def main():
    text = sys.stdin.read()
    lines = text.split("\n")
    json_mode = "--json" in sys.argv

    # Cache args: --cache-file PATH --cred-fingerprint FP
    cache_file = None
    cred_fingerprint = ""
    argv = sys.argv[1:]
    for i, arg in enumerate(argv):
        if arg == "--cache-file" and i + 1 < len(argv):
            cache_file = argv[i + 1]
        elif arg == "--cred-fingerprint" and i + 1 < len(argv):
            cred_fingerprint = argv[i + 1]

    # Error checks
    if "Error:" in text and "scope" in text.lower():
        print(
            "Error: OAuth token missing required scope. Re-login with /login in CC.",
            file=sys.stderr,
        )
        sys.exit(1)

    if "Claude API" in text and "Max" not in text:
        print(
            "Warning: Running in API-key mode (not Max subscription). No quota data.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Try section-header parser first (CC v2.1.183+)
    result = parse_section_headers(lines)
    # Record observed windows before the legacy fallback adds synthetic estimates.
    window_state = build_window_state(result)

    # Fallback: low usage / empty result
    if not result:
        if "Nothing over 10%" in text:
            result = build_low_usage_result()
        else:
            # Distinguish an auth/HTTP failure (scrape couldn't authenticate)
            # from a genuine parse/version failure so the error names the cause.
            auth_msg = detect_auth_failure(text)
            if auth_msg:
                print(auth_msg, file=sys.stderr)
            else:
                print(
                    "Error: Could not parse usage data.\n"
                    "This script requires Claude Code v2.1.183 or later.\n"
                    "If you're on an older version, upgrade with: claude update",
                    file=sys.stderr,
                )
            print("Run with --raw to see raw output for debugging.", file=sys.stderr)
            sys.exit(1)

    # Add time_left and resets_in_seconds to all entries
    for info in result.values():
        if not isinstance(info, dict):
            continue
        reset_str = info.get("resets", "")
        if reset_str and reset_str not in ("unknown", "session_end"):
            reset_dt = parse_reset_time(reset_str)
            if reset_dt:
                delta = reset_dt - datetime.now(timezone.utc)
                info["resets_in_seconds"] = max(0, int(delta.total_seconds()))
                info["time_left"] = format_time_left(reset_dt)
        elif "resets_in_seconds" not in info:
            info["resets_in_seconds"] = 0
            info["time_left"] = ""

    # Compute _off_peak: peak = 8 AM-2 PM ET (12:00-18:00 UTC) weekdays.
    # Promo windows (CLAUDE_USAGE_PROMO_START / CLAUDE_USAGE_PROMO_END env vars)
    # can mark off-peak usage as discounted or non-counting against weekly limits.
    now_utc = datetime.now(timezone.utc)
    is_weekday = now_utc.weekday() < 5
    is_peak_hour = is_weekday and 12 <= now_utc.hour < 18
    promo_start_env = os.environ.get("CLAUDE_USAGE_PROMO_START", "")
    promo_end_env = os.environ.get("CLAUDE_USAGE_PROMO_END", "")
    if promo_start_env and promo_end_env:
        promo_start = datetime.fromisoformat(promo_start_env)
        promo_end = datetime.fromisoformat(promo_end_env)
        promo_active = promo_start <= now_utc <= promo_end
    else:
        promo_active = False
    result["_read_at"] = now_utc.isoformat()
    result["_window_state"] = window_state
    if window_state["five_hour"] == "absent_from_pane":
        detail = (
            "reporting weekly windows only."
            if window_state["weekly_windows"]
            else "reporting synthetic low-usage estimates, not observed windows."
        )
        print(
            f"Warning: five_hour window absent from /usage pane; {detail}",
            file=sys.stderr,
        )
    result["_off_peak"] = {
        "active": promo_active and not is_peak_hour,
        "promo_active": promo_active,
        "is_peak_hour": is_peak_hour,
        "peak_hours_utc": "12:00-18:00 weekdays",
    }

    # Compute _pacing: weekly utilization pace vs elapsed fraction of the window.
    seven_day = result.get("seven_day", {})
    if isinstance(seven_day, dict) and seven_day.get("resets_in_seconds") is not None:
        total_window = 7 * 24 * 3600
        remaining_secs = seven_day["resets_in_seconds"]
        elapsed_frac = max(0.0, 1.0 - remaining_secs / total_window)
        target = elapsed_frac * 0.9
        actual = seven_day.get("utilization", 0.0)
        gap = target - actual
        result["_pacing"] = {
            "elapsed_fraction": round(elapsed_frac, 3),
            "target_utilization": round(target, 3),
            "actual_utilization": round(actual, 3),
            # Deprecated compatibility field: positive means UNDERusing. Keep
            # it for older gates/caches; new readers use the explicit name,
            # matching gptme_subscription.routing (positive = overusing).
            "pace_gap": round(gap, 3),
            "pace_gap_used_minus_target": (
                round(-gap, 3) if remaining_secs > 0 else None
            ),
            "status": (
                "underusing"
                if gap > 0.05
                else ("overusing" if gap < -0.05 else "on_track")
            ),
        }

    # Write cache if requested (skip on error paths — those exit before reaching here)
    if cache_file:
        cache_result = dict(result)
        cache_result["_cred_fingerprint"] = cred_fingerprint
        try:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(cache_result, f, indent=2)
        except OSError:
            pass

    # Output
    if json_mode:
        print(json.dumps(result, indent=2))
    else:
        print("Claude Max Subscription Usage")
        print("=" * 60)
        for key, label in [
            ("five_hour", "Session (5h)"),
            ("seven_day", "Weekly (all)"),
            ("seven_day_sonnet", "Weekly (Sonnet)"),
            ("seven_day_fable", "Weekly (Fable)"),
        ]:
            info = result.get(key)
            if info and isinstance(info, dict):
                util = info["utilization"]
                remaining = 1 - util
                bar_width = 30
                filled = int(util * bar_width)
                bar = "█" * filled + "░" * (bar_width - filled)
                time_left = info.get("time_left", "")
                resets = info.get("resets", "unknown")
                print(
                    f"  {label:20s} [{bar}] {util*100:4.0f}% used ({remaining*100:.0f}% left)"
                )
                print(f"  {'':20s} resets {resets}  ({time_left})")
            else:
                print(f"  {label:20s} N/A")
        print()


if __name__ == "__main__":
    main()
