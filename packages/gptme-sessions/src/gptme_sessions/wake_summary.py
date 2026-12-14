"""Wake-noise and hook re-injection signals from Claude Code transcripts.

A session-level score cannot see a productive session that also spent most of
its event-driven wakes doing nothing. This module scores the *wakes*:

* A **wake** is a user turn the agent did not type itself: a Monitor event or a
  background task / subagent completion delivered as ``<task-notification>``.
  Claude Code marks these with ``origin.kind == "task-notification"``; older
  transcripts are recognised by the content prefix. A notification that arrives
  while a turn is still running is attached to that turn as a
  ``queued_command`` attachment and costs no extra wake; it is counted
  separately as ``queued_notifications``.
* A **no-op wake** is a wake with no tool call before the next user turn.
  Its cache-read, new-input (uncached + cache-creation) and output tokens are
  totalled from the assistant usage, once per API message id.
* **Hook injections** are ``hook_additional_context`` attachments. A repeat is
  the same hook event injecting byte-identical text again in the same session.
  Token counts are estimated at four characters per token.

Codex, gptme and agy have no equivalent event-driven wake yet, so only Claude
Code is supported (ErikBjare/bob#2151).
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from statistics import median
from typing import Any

import click

# A session is wake-noisy when at least this many wakes happened and at least
# this share of them ended without a tool call.
WAKE_NOISE_MIN_WAKES = 5
WAKE_NOISE_MIN_RATIO = 0.4
# Hook re-injection is flagged when repeats cost at least this many tokens.
HOOK_REINJECTION_MIN_TOKENS = 2000

_NOTIF_OPEN = "<task-notification>"


def _estimate_tokens(text: str) -> int:
    return (len(text) + 3) // 4


def _user_text(content: Any) -> str | None:
    """Return prompt text for a turn-starting user record, or None.

    Records holding only ``tool_result`` blocks continue the current turn.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    texts = [
        str(item.get("text") or "")
        for item in content
        if isinstance(item, dict) and item.get("type") == "text"
    ]
    return "\n".join(texts) if texts else None


def _count(value: Any) -> int:
    """Token count from a transcript field; malformed values count as 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _wake_source(record: dict[str, Any], text: str) -> str | None:
    origin = record.get("origin")
    is_wake = isinstance(origin, dict) and origin.get("kind") == "task-notification"
    if not is_wake and not text.lstrip().startswith(_NOTIF_OPEN):
        return None
    if "<summary>Monitor event" in text:
        return "monitor"
    if "<summary>Agent " in text:
        return "agent"
    return "background"


def empty_wake_summary() -> dict[str, Any]:
    return {
        "user_turns": 0,
        "wake_turns": 0,
        "wake_sources": {},
        "wake_notifications": 0,
        "queued_notifications": 0,
        "noop_wakes": 0,
        "noop_wake_ratio": None,
        "noop_wake_cache_read_tokens": 0,
        "noop_wake_new_input_tokens": 0,
        "noop_wake_output_tokens": 0,
        "noop_wake_hook_tokens": 0,
        "wake_cache_read_tokens": 0,
        "api_requests": 0,
        "hook_injections": 0,
        "hook_injected_tokens": 0,
        "hook_tokens_per_request": None,
        "hook_tokens_by_event": {},
        "hook_repeated_injections": 0,
        "hook_repeated_tokens": 0,
        "wake_noise": False,
        "hook_reinjection": False,
    }


def summarize_wakes(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Wake, no-op-wake and hook-injection counts for one CC parent transcript."""
    out = empty_wake_summary()
    sources: Counter[str] = Counter()
    hook_by_event: Counter[str] = Counter()
    seen_hook: set[tuple[str, str]] = set()
    seen_msg: set[str] = set()
    turn: dict[str, Any] | None = None

    def close() -> None:
        if turn is None or turn["source"] is None:
            return
        out["wake_cache_read_tokens"] += turn["cache_read"]
        if turn["tool"]:
            return
        out["noop_wakes"] += 1
        out["noop_wake_cache_read_tokens"] += turn["cache_read"]
        out["noop_wake_new_input_tokens"] += turn["new_input"]
        out["noop_wake_output_tokens"] += turn["output"]
        out["noop_wake_hook_tokens"] += turn["hook"]

    for record in records:
        rec_type = record.get("type")
        if rec_type == "user" and not record.get("isMeta"):
            message = record.get("message")
            text = _user_text(message.get("content") if isinstance(message, dict) else None)
            if text is None:
                continue
            close()
            source = _wake_source(record, text)
            turn = {
                "source": source,
                "tool": False,
                "cache_read": 0,
                "new_input": 0,
                "output": 0,
                "hook": 0,
            }
            out["user_turns"] += 1
            if source is not None:
                out["wake_turns"] += 1
                out["wake_notifications"] += text.count(_NOTIF_OPEN)
                sources[source] += 1
        elif rec_type == "assistant":
            msg = record.get("message")
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if turn is not None and isinstance(content, list):
                if any(
                    isinstance(item, dict) and item.get("type") == "tool_use" for item in content
                ):
                    turn["tool"] = True
            mid = str(msg.get("id") or "")
            if not mid or mid in seen_msg:
                continue
            seen_msg.add(mid)
            out["api_requests"] += 1
            usage = msg.get("usage")
            if turn is not None and isinstance(usage, dict):
                turn["cache_read"] += _count(usage.get("cache_read_input_tokens"))
                turn["new_input"] += _count(usage.get("input_tokens")) + _count(
                    usage.get("cache_creation_input_tokens")
                )
                turn["output"] += _count(usage.get("output_tokens"))
        elif rec_type == "attachment":
            att = record.get("attachment")
            if not isinstance(att, dict):
                continue
            if att.get("type") == "queued_command":
                out["queued_notifications"] += str(att.get("prompt") or "").count(_NOTIF_OPEN)
                continue
            if att.get("type") != "hook_additional_context":
                continue
            event = str(att.get("hookEvent") or att.get("hookName") or "unknown")
            content = att.get("content")
            chunks = content if isinstance(content, list) else [content]
            for chunk in chunks:
                if not isinstance(chunk, str) or not chunk:
                    continue
                tokens = _estimate_tokens(chunk)
                out["hook_injections"] += 1
                out["hook_injected_tokens"] += tokens
                hook_by_event[event] += tokens
                if turn is not None:
                    turn["hook"] += tokens
                key = (event, hashlib.sha256(chunk.encode()).hexdigest())
                if key in seen_hook:
                    out["hook_repeated_injections"] += 1
                    out["hook_repeated_tokens"] += tokens
                seen_hook.add(key)
    close()

    out["wake_sources"] = dict(sources)
    out["hook_tokens_by_event"] = dict(hook_by_event)
    if out["wake_turns"]:
        out["noop_wake_ratio"] = round(out["noop_wakes"] / out["wake_turns"], 4)
    if out["api_requests"]:
        out["hook_tokens_per_request"] = round(out["hook_injected_tokens"] / out["api_requests"], 1)
    out["wake_noise"] = (
        out["wake_turns"] >= WAKE_NOISE_MIN_WAKES
        and (out["noop_wake_ratio"] or 0) >= WAKE_NOISE_MIN_RATIO
    )
    out["hook_reinjection"] = out["hook_repeated_tokens"] >= HOOK_REINJECTION_MIN_TOKENS
    return out


# A week regresses when a metric rises by at least this factor over the prior week.
REGRESSION_FACTOR = 1.25


def weekly_trend(rows: list[dict[str, Any]]) -> list[str]:
    """Per-ISO-week wake-noise and hook-cost lines, flagging week-over-week jumps.

    ``noop%`` pools no-op wakes over all wakes in the week, so one large
    session weighs by its wakes, not as one vote.
    """
    from datetime import datetime, timezone

    weeks: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        year, week, _ = datetime.fromtimestamp(row["mtime"], timezone.utc).isocalendar()
        weeks.setdefault(f"{year}-W{week:02d}", []).append(row)
    lines = ["week      sessions  wakes  noop%  noop-cache-read  hook-tok/req  flags"]
    prev: dict[str, float] | None = None
    for key in sorted(weeks):
        week_rows = weeks[key]
        wakes = sum(r["wake_turns"] for r in week_rows)
        per_req = [r["hook_tokens_per_request"] for r in week_rows if r["hook_tokens_per_request"]]
        cur = {
            "noop": sum(r["noop_wakes"] for r in week_rows) / wakes if wakes else 0.0,
            "hook": median(per_req) if per_req else 0.0,
        }
        flags = [
            f"{name}-regression"
            for name in ("noop", "hook")
            if prev and prev[name] > 0 and cur[name] >= prev[name] * REGRESSION_FACTOR
        ]
        lines.append(
            f"{key}  {len(week_rows):8d}  {wakes:5d}  {cur['noop']:5.0%}  "
            f"{sum(r['noop_wake_cache_read_tokens'] for r in week_rows):15,d}  "
            f"{cur['hook']:12.0f}  {' '.join(flags)}"
        )
        prev = cur
    return lines


def _read_records(path: Path) -> list[dict[str, Any]]:
    records = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


def _transcripts(paths: tuple[Path, ...]) -> list[Path]:
    """Top-level CC transcripts only: subagent files live in session subdirs.

    An archive directory may hold copies of live sessions; the most recently
    modified copy of a session id wins, whatever the order of ``paths``.
    """
    found: dict[str, tuple[float, Path]] = {}
    for path in paths:
        for candidate in [path] if path.is_file() else sorted(path.glob("*.jsonl")):
            try:
                mtime = candidate.stat().st_mtime
            except OSError:
                mtime = float("-inf")
            best = found.get(candidate.stem)
            if best is None or mtime > best[0]:
                found[candidate.stem] = (mtime, candidate)
    return [candidate for _, candidate in found.values()]


@click.command("wake-signals")
@click.option(
    "--path",
    "paths",
    type=click.Path(exists=True, path_type=Path),
    multiple=True,
    required=True,
    help="Transcript file or project directory (e.g. ~/.claude/projects/-home-me-repo).",
)
@click.option(
    "--harness",
    type=click.Choice(["claude-code"]),
    default="claude-code",
    show_default=True,
    help="Only Claude Code records event-driven wakes today.",
)
@click.option("--since-days", type=float, help="Only transcripts modified in the last N days.")
@click.option("--jsonl", "as_jsonl", is_flag=True, help="One JSON row per session.")
@click.option("--weekly", is_flag=True, help="Per-ISO-week trend with regression flags.")
def wake_signals_cmd(
    paths: tuple[Path, ...],
    harness: str,
    since_days: float | None,
    as_jsonl: bool,
    weekly: bool,
) -> None:
    """Report wake noise and hook re-injection per Claude Code session.

    Runs on local transcripts only and sends nothing anywhere, so a private
    workspace can run the same report on its own machine.
    """
    import time

    del harness  # single supported value; the option documents the contract
    cutoff = time.time() - since_days * 86400 if since_days is not None else None
    rows = []
    for path in _transcripts(paths):
        try:
            mtime = path.stat().st_mtime
            if cutoff is not None and mtime < cutoff:
                continue
            summary = summarize_wakes(_read_records(path))
        except OSError as exc:
            click.echo(f"skip {path}: {exc}", err=True)
            continue
        row = {"session_id": path.stem, "mtime": round(mtime), "path": str(path), **summary}
        rows.append(row)
        if as_jsonl:
            click.echo(json.dumps(row, sort_keys=True))
    if as_jsonl:
        return
    if weekly:
        for line in weekly_trend(rows):
            click.echo(line)
        return
    woken = [r for r in rows if r["wake_turns"]]
    noisy = [r for r in rows if r["wake_noise"]]
    eligible = [r["noop_wake_ratio"] for r in woken if r["wake_turns"] >= WAKE_NOISE_MIN_WAKES]
    click.echo(f"sessions: {len(rows)}  with wakes: {len(woken)}  wake-noisy: {len(noisy)}")
    click.echo(
        f"wakes: {sum(r['wake_turns'] for r in rows)}  no-op: {sum(r['noop_wakes'] for r in rows)}"
        f"  median no-op ratio (>= {WAKE_NOISE_MIN_WAKES} wakes): "
        f"{round(median(eligible), 3) if eligible else 'n/a'} (n={len(eligible)})"
    )
    click.echo(
        "no-op wake tokens: cache-read "
        f"{sum(r['noop_wake_cache_read_tokens'] for r in rows):,}  new input "
        f"{sum(r['noop_wake_new_input_tokens'] for r in rows):,}  of which hook "
        f"{sum(r['noop_wake_hook_tokens'] for r in rows):,}"
    )
    click.echo(
        f"hook tokens: {sum(r['hook_injected_tokens'] for r in rows):,}  repeated: "
        f"{sum(r['hook_repeated_tokens'] for r in rows):,} "
        f"({sum(1 for r in rows if r['hook_reinjection'])} sessions flagged)"
    )
    for r in sorted(noisy, key=lambda r: -r["noop_wake_cache_read_tokens"])[:10]:
        click.echo(
            f"  {r['session_id']}  wakes={r['wake_turns']} noop={r['noop_wakes']}"
            f" ({r['noop_wake_ratio']:.0%})  noop cache-read={r['noop_wake_cache_read_tokens']:,}"
        )
