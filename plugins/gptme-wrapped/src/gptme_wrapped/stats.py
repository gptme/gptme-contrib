"""Count a year of gptme from the local conversation logs. Reads files, never the network."""

import json
import math
import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

# A longer pause between two messages is time away, not time with gptme.
MAX_PAUSE_SECONDS = 15 * 60

# Names shown on the page. Anything else is counted as "other": a malformed call can
# carry a file name in its tool name, and a plugin's name can be private.
_TOOLS = frozenset(
    "append browser chats choice clarify complete computer elicit feedback form gh "
    "hashline_edit ipython jobs lessons mcp memory morph patch patch_many progress rag "
    "read recall restart save screenshot shell subagent tmux todo vent vision watch "
    "yield youtube".split()
)
_BLOCK_ALIASES = {"py": "ipython"}

_FILE_WRITTEN = re.compile(
    r"Saved to (?P<saved>.+?)(?: \((?:overwritten|created missing folder)\))*$"
    r"|Appended to (?P<appended>.+)$"
    r"|(?:Patch successfully applied|Edit successfully applied with morph) to `(?P<patched>.+?)`"
)
_PATCH_MANY = re.compile(r"Applied \d+ hunk\(s\) atomically to \d+ file\(s\):$")


def default_year() -> int:
    """This year; in January the year that just ended."""
    now = datetime.now()
    return now.year - 1 if now.month == 1 else now.year


def _logs_dir() -> Path:
    from gptme.dirs import get_logs_dir

    return get_logs_dir()


def _num(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    try:
        return value if math.isfinite(value) else 0
    except OverflowError:  # a JSON int too large for a float
        return 0


def _local_time(value: Any) -> datetime | None:
    """Parse a timestamp to naive local time (gptme writes naive local or aware)."""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt
    except (AttributeError, ValueError, OverflowError, OSError):
        return None


def _is_test(name: str) -> bool:
    """The conversations `gptme-util chats stats` leaves out too."""
    return name.startswith(("tmp", "test-")) or "gptme-evals-" in name


def _rows(path: Path) -> Iterator[dict[str, Any]]:
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def _tool_names(content: str) -> list[str]:
    from gptme.codeblock import Codeblock
    from gptme.tools import ToolUse

    names: list[str] = []
    if "@" in content:
        uses = ToolUse.iter_from_content(content, tool_format_override="tool")
        names = [use.tool for use in uses]
    if not names and "<tool-use>" in content:
        uses = ToolUse.iter_from_content(content, tool_format_override="xml")
        names = [use.tool for use in uses]
    if not names and "```" in content:
        # ToolUse only knows markdown calls of loaded tools, and none are loaded here.
        langs = [
            (block.lang.split() or [""])[0]
            for block in Codeblock.iter_from_markdown(content)
        ]
        names = [_BLOCK_ALIASES.get(lang, lang) for lang in langs]
        return [name for name in names if name in _TOOLS]
    return [name if name in _TOOLS else "other" for name in names]


def _files_written(content: str) -> list[str]:
    """Paths in the result of a successful save, append, patch or morph."""
    lines = content.splitlines()
    if not lines:
        return []
    if _PATCH_MANY.match(lines[0]):
        return [line[4:] for line in lines[1:] if line.startswith("  - ")]
    match = _FILE_WRITTEN.match(lines[0])
    return [next(p for p in match.groups() if p)] if match else []


def _price(model: str) -> Any:
    """gptme's own entry for a listed model, else None.

    Only listed names are looked up: for others gptme would ask the provider, or
    borrow the price of a similar model.
    """
    from gptme.llm.models import MODELS, get_model

    provider, _, name = model.partition("/")
    listed: Any = MODELS.get(provider, {})  # type: ignore[call-overload]
    for candidate in (
        name,
        name.split("@")[0],
        name.rsplit(":", 1)[0],
        re.sub(r"-\d{8}$", "", name),
    ):
        if candidate in listed:
            return get_model(f"{provider}/{candidate}")
    return None


def _list_cost(
    meta: Any, fresh: float, output: float, read: float, written: float
) -> tuple[float, float]:
    """What a request costs by gptme's price list, with and without the cache."""
    prompt = fresh + read + written
    price_read = getattr(meta, "price_cache_read", None)
    if hasattr(meta, "effective_prices"):
        price_in, price_out, price_read = meta.effective_prices(int(prompt))
    else:
        price_in, price_out = meta.price_input, meta.price_output
    # OpenRouter passes Anthropic's cache prices on.
    anthropic = "anthropic" in (meta.provider, meta.model.split("/")[0])
    if price_read is None:
        price_read = price_in * (0.1 if anthropic else 0.5)
    price_write = price_in * 1.25 if anthropic else 0
    out = output * price_out
    cached = fresh * price_in + read * price_read + written * price_write + out
    return cached / 1e6, (prompt * price_in + out) / 1e6


def wrapped_stats(
    year: int | None = None, logs_dir: Path | None = None
) -> dict[str, Any]:
    """
    Count a year of gptme usage.

    A message counts in the year of its own timestamp, whatever the conversation is
    called. Token totals include cached tokens, as in `gptme-util chats stats`.

    Args:
        year: The year (default: this year, in January the year before)
        logs_dir: Override logs directory (for testing)

    Returns:
        Dictionary with usage statistics
    """
    year = default_year() if year is None else year
    logs_dir = _logs_dir() if logs_dir is None else logs_dir

    totals: defaultdict[str, float] = defaultdict(float)
    models: dict[str, dict[str, Any]] = {}
    by_month: dict[str, dict[str, Any]] = {}
    by_day: dict[str, dict[str, Any]] = {}
    hours: Counter[int] = Counter()
    weekdays: Counter[int] = Counter()
    tools: Counter[str] = Counter()
    files: set[str] = set()
    longest: dict[str, Any] | None = None
    prices: dict[str, Any] = {}

    for path in sorted(logs_dir.glob("*/conversation.jsonl")):
        if _is_test(path.parent.name):
            continue
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime)
            rows = list(_rows(path))
        except OSError:
            continue
        # A row without a usable time takes the one before it, or else the
        # file's first real time; the file's mtime only if it has none at all.
        times = (_local_time(row.get("timestamp")) for row in rows)
        fallback = next((t for t in times if t), mtime)
        workspace = os.path.realpath(path.parent / "workspace")
        previous: datetime | None = None
        first_day = ""
        active = 0.0
        calls = 0
        has_usage = False
        last_model = "unknown"

        for row in rows:
            time = _local_time(row.get("timestamp")) or previous or fallback
            gap = (time - previous).total_seconds() if previous else 0
            previous = time
            raw_meta = row.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            if isinstance(meta.get("model"), str) and meta["model"]:
                last_model = meta["model"]
            if time.year != year:
                continue

            day_key = time.strftime("%Y-%m-%d")
            empty = {"conversations": 0, "messages": 0, "tokens": 0, "cost": 0.0}
            day = by_day.setdefault(day_key, dict(empty))
            month = by_month.setdefault(day_key[:7], dict(empty))
            for bucket in (day, month):
                bucket["messages"] += 1
                bucket["conversations"] += not first_day
            first_day = first_day or day_key
            if 0 < gap <= MAX_PAUSE_SECONDS:
                active += gap
            totals["messages"] += 1
            hours[time.hour] += 1
            weekdays[time.weekday()] += 1

            content = row.get("content")
            if isinstance(content, str):
                if row.get("role") == "assistant":
                    names = _tool_names(content)
                    tools.update(names)
                    calls += len(names)
                elif row.get("role") == "system":
                    files.update(
                        os.path.normpath(os.path.join(workspace, os.path.expanduser(p)))
                        for p in _files_written(content)
                    )

            # Older gptme wrote the token fields directly into the metadata.
            usage = meta.get("usage")
            usage = usage if isinstance(usage, dict) and usage else meta
            fresh = _num(usage.get("input_tokens"))
            output = _num(usage.get("output_tokens"))
            read = _num(usage.get("cache_read_tokens"))
            written = _num(usage.get("cache_creation_tokens"))
            cost = _num(meta.get("cost"))
            tokens = fresh + read + written + output
            if not tokens and not cost:
                continue
            has_usage = True
            totals["input_tokens"] += fresh + read + written
            totals["output_tokens"] += output
            totals["cache_read_tokens"] += read
            totals["cache_creation_tokens"] += written
            totals["cost"] += cost
            for bucket in (day, month):
                bucket["tokens"] += tokens
                bucket["cost"] += cost

            if last_model not in prices:
                prices[last_model] = _price(last_model)
            price = prices[last_model]
            model = models.setdefault(
                last_model,
                {"count": 0, "tokens": 0, "cost": 0.0, "without_price": 0}
                | {"list_cost": 0.0, "list_uncached": 0.0},
            )
            model["count"] += 1
            model["tokens"] += tokens
            model["cost"] += cost
            model["without_price"] += not cost
            if cost and price:
                cached, uncached = _list_cost(price, fresh, output, read, written)
                model["list_cost"] += cached
                model["list_uncached"] += uncached

        if first_day:
            totals["conversations"] += 1
            totals["conversations_with_metadata"] += has_usage
            totals["active_seconds"] += active
            if active and (longest is None or active > longest["seconds"]):
                longest = {"seconds": active, "day": first_day, "tool_calls": calls}

    for name, model in models.items():
        listed, uncached = model.pop("list_cost"), model.pop("list_uncached")
        # Trust the price list only where it explains what was really paid.
        known = listed > 0 and 0.8 < model["cost"] / listed < 1.25
        model["cost_uncached"] = model["cost"] * uncached / listed if known else None
        if model["cost"]:
            model["pricing"] = "paid"
        elif name.partition("/")[0].endswith("-subscription"):
            model["pricing"] = "subscription"
        elif name.startswith("local/"):
            model["pricing"] = "local"
        else:
            model["pricing"] = "unknown"

    keys = (
        "conversations messages input_tokens output_tokens cache_read_tokens "
        "cache_creation_tokens conversations_with_metadata active_seconds"
    )
    compared = [m for m in models.values() if m["cost_uncached"] is not None]
    return {
        "year": year,
        **{key: int(totals[key]) for key in keys.split()},
        "cost": float(totals["cost"]),
        # The two sides of "with and without the cache", over the same models.
        "cost_compared": sum(m["cost"] for m in compared),
        "cost_uncached": sum(m["cost_uncached"] for m in compared),
        "cache_hit_rate": totals["cache_read_tokens"] / (totals["input_tokens"] or 1),
        "models": models,
        "by_month": dict(sorted(by_month.items())),
        "by_day": dict(sorted(by_day.items())),
        "hours": dict(hours),
        "weekdays": dict(weekdays),
        "tools": dict(tools.most_common()),
        "files_changed": len(files),
        "longest": longest,
    }
