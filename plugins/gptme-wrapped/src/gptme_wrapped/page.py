"""The year as one self-contained page, with a picture to post."""

from calendar import month_abbr, monthrange
from datetime import date
from html import escape
from typing import Any

WEEKDAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
_PICTURE_RAMP = ["#2b2f36", "#184f95", "#2a78d6", "#6da7ec", "#cde2fb"]


def fmt_count(n: float) -> str:
    # The unit follows the rounded figure, so 999,960 is "1.0M", not "1000.0K".
    for size, unit, least in ((1e9, "B", 1e3), (1e6, "M", 1e3), (1e3, "K", 1e4)):
        if round(n / size * 1e3, 1) >= least:
            return f"{n / size:.1f}{unit}"
    return f"{int(n):,}"


def fmt_cost(cost: float) -> str:
    return "under $0.01" if 0 < cost < 0.01 else f"${cost:,.2f}"


def fmt_duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return "under a minute" if seconds else "0 min"
    if minutes >= 6000:
        return f"{minutes // 60:,} h"
    return (
        f"{minutes // 60:,} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"
    )


def fmt_day(key: str) -> str:
    day = date.fromisoformat(key)
    return f"{day.day} {month_abbr[day.month]}"


_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}


def short_model(name: str) -> str:
    """The model without provider, routing or effort: `openrouter/a/b@c` is `b`.

    Only an effort suffix (`gpt-5.6-sol:high`) goes; in `llama3:8b` and
    `ft:gpt-4o-mini:org::abc` the part after `:` is the model itself.
    """
    base = name.split("@", 1)[0].rsplit("/", 1)[-1]
    head, sep, tail = base.rpartition(":")
    return head if sep and tail in _EFFORTS else base


def plural(n: float, word: str) -> str:
    return f"{fmt_count(n)} {word}" + ("" if n == 1 else "s")


def busiest_day(stats: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    days = stats["by_day"].items()
    return max(days, key=lambda d: d[1]["messages"], default=None)


def _pricing(pricings: set[str]) -> str:
    """One pricing for several models or routes shown as one row."""
    if len(pricings) == 1:
        return next(iter(pricings))
    if "paid" in pricings:
        return "paid"  # a lower bound: the other requests carry no cost
    return "unknown" if "unknown" in pricings else " or ".join(sorted(pricings))


def top_models(stats: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Models by tokens; one entry for the same model over several routes."""
    merged: dict[str, dict[str, Any]] = {}
    for name, model in stats["models"].items():
        into = merged.setdefault(
            short_model(name),
            {"tokens": 0, "cost": 0.0, "without_price": 0, "pricings": set()},
        )
        for field in ("tokens", "cost", "without_price"):
            into[field] += model[field]
        into["pricings"].add(model["pricing"])
    for model in merged.values():
        model["pricing"] = _pricing(model.pop("pricings"))
    return sorted(merged.items(), key=lambda m: -m[1]["tokens"])


def model_cost(model: dict[str, Any]) -> str:
    if model["pricing"] == "paid":
        # Some requests carry no cost: the sum is only a lower bound.
        return ("at least " if model["without_price"] else "") + fmt_cost(model["cost"])
    return "cost unknown" if model["pricing"] == "unknown" else model["pricing"]


def _levels(stats: dict[str, Any]) -> dict[str, int]:
    """Shade 1-4 per day by rank, so that one huge day doesn't pale all others."""
    counts = sorted({d["messages"] for d in stats["by_day"].values()})
    rank = {
        n: 4 - 4 * (len(counts) - 1 - i) // len(counts) for i, n in enumerate(counts)
    }
    return {key: rank[d["messages"]] for key, d in stats["by_day"].items()}


def _calendar(stats: dict[str, Any]) -> str:
    levels, months = _levels(stats), []
    for month in range(1, 13):
        first, length = monthrange(stats["year"], month)
        cells = "<i></i>" * first
        for day in range(1, length + 1):
            key = f"{stats['year']}-{month:02}-{day:02}"
            data = stats["by_day"].get(key, {"messages": 0, "conversations": 0})
            label = f"{fmt_day(key)}: {plural(data['messages'], 'message')}"
            if data["conversations"]:
                label += f", {plural(data['conversations'], 'new conversation')}"
            cells += f'<b class="l{levels.get(key, 0)}" title="{label}"></b>'
        months.append(
            f'<div><h3>{month_abbr[month]}</h3><div class="days">{cells}</div></div>'
        )
    return "".join(months)


def _bars(rows: list[tuple[str, float, str]]) -> str:
    top = max((value for _, value, _ in rows), default=0) or 1
    return "".join(
        f'<li><span class="name">{escape(name)}</span><span class="value">{escape(text)}</span>'
        f'<span class="bar" style="width:{max(value / top * 100, 0.5):.1f}%"></span></li>'
        for name, value, text in rows
    )


def _picture(stats: dict[str, Any]) -> str:
    """An SVG of 1200x630 with totals only: no money, no text from conversations."""
    levels = _levels(stats)
    year, busiest = stats["year"], busiest_day(stats)
    offset = date(year, 1, 1).weekday()
    cells = ""
    for n in range((date(year + 1, 1, 1) - date(year, 1, 1)).days):
        week, weekday = divmod(n + offset, 7)
        key = date.fromordinal(date(year, 1, 1).toordinal() + n).isoformat()
        color = _PICTURE_RAMP[levels.get(key, 0)]
        cells += (
            f'<rect x="{70 + week * 20}" y="{370 + weekday * 20}" width="17" '
            f'height="17" rx="4" fill="{color}"/>'
        )
    # Rounded like the tile above (fmt_duration); "under a minute" reads 1 here.
    seconds = stats["active_seconds"]
    minutes = max(round(seconds / 60), 1 if seconds else 0)
    # Half an hour rounds up (round() would round half to even).
    hours = minutes // 60 if minutes >= 6000 else (minutes + 30) // 60
    time = (hours, "hour") if minutes >= 60 else (minutes, "minute")
    numbers = [
        (fmt_count(n), word if n == 1 else f"{word}s")
        for n, word in (
            (stats["conversations"], "conversation"),
            time,
            (sum(stats["tools"].values()), "tool call"),
            (stats["files_changed"], "changed file"),
        )
    ]
    text = "".join(
        f'<text x="{70 + i * 270}" y="230" font-size="68" font-weight="700" fill="#fff">'
        f'{value}</text><text x="{70 + i * 270}" y="272" font-size="26" fill="#b6bac2">'
        f"{label}</text>"
        for i, (value, label) in enumerate(numbers)
    )
    line = f"Busiest day: {fmt_day(busiest[0])}" if busiest else ""
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630" width="1200" '
        'height="630" role="img" aria-label="My year with gptme, as a picture" '
        'font-family="system-ui,-apple-system,Segoe UI,Roboto,sans-serif">'
        '<rect width="1200" height="630" fill="#15181d"/>'
        f'<text x="70" y="115" font-size="46" font-weight="700" fill="#fff">My {year} '
        f'with gptme</text>{text}<text x="70" y="342" font-size="24" fill="#b6bac2">'
        f"{line}</text>{cells}"
        '<text x="70" y="575" font-size="24" fill="#b6bac2">gptme.org</text></svg>'
    )


_STYLE = """
:root{color-scheme:light dark;--bg:#f6f6f4;--card:#fff;--ink:#191919;--soft:#666;
--l0:#e9e9e6;--l1:#b7d3f6;--l2:#6da7ec;--l3:#2a78d6;--l4:#104281;--bar:#257de0}
@media(prefers-color-scheme:dark){:root{--bg:#101010;--card:#191919;--ink:#efefef;
--soft:#9c9c9c;--l0:#2b2b2b;--l1:#184f95;--l2:#2a78d6;--l3:#6da7ec;--l4:#cde2fb;--bar:#338ced}}
*{box-sizing:border-box}
body{margin:0 auto;padding:32px 16px;max-width:960px;background:var(--bg);color:var(--ink);
font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
h1{font-size:clamp(32px,7vw,56px);line-height:1.1;margin:0 0 8px}
h2{font-size:20px;margin:0 0 12px}h3{font-size:13px;margin:0 0 4px;color:var(--soft)}
p{margin:0 0 12px}.soft{color:var(--soft)}
section{background:var(--card);border-radius:12px;padding:20px;margin:16px 0}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(max(130px,28%),1fr));gap:20px}
.tiles strong{display:block;font-size:32px;line-height:1.2}
.months{display:grid;grid-template-columns:repeat(auto-fill,minmax(126px,1fr));gap:16px}
.days{display:grid;grid-template-columns:repeat(7,1fr);gap:2px}
.days b,.key b{aspect-ratio:1;border-radius:3px;background:var(--l0)}
.key b{display:inline-block;width:12px;margin:0 1px}
.days b:hover,.days b.on{outline:2px solid var(--ink)}
.days .l1,.key .l1{background:var(--l1)}.days .l2,.key .l2{background:var(--l2)}
.days .l3,.key .l3{background:var(--l3)}.days .l4,.key .l4{background:var(--l4)}
.under{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;margin:12px 0 0}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr));gap:0 16px}
ul{list-style:none;margin:0;padding:0}
li{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:2px 12px;margin:0 0 10px}
.name{overflow-wrap:anywhere}.value{color:var(--soft);text-align:right}
.bar{grid-column:1/-1;height:8px;border-radius:0 4px 4px 0;background:var(--bar)}
svg{display:block;width:100%;height:auto;border-radius:8px}
button{font:inherit;font-weight:600;margin:12px 0 0;padding:10px 18px;border:0;border-radius:8px;
background:var(--ink);color:var(--card);cursor:pointer}
"""

_SCRIPT = """
const days=document.querySelector('.months'),say=document.getElementById('day');
function show(e){const d=e.target.closest('b');if(!d)return;
  days.querySelector('.on')?.classList.remove('on');d.classList.add('on');say.textContent=d.title}
days?.addEventListener('pointerover',show);days?.addEventListener('click',show);
document.getElementById('save')?.addEventListener('click',()=>{
  const svg=new XMLSerializer().serializeToString(document.querySelector('svg'));
  const img=new Image();
  img.onload=()=>{const c=document.createElement('canvas');c.width=1200;c.height=630;
    c.getContext('2d').drawImage(img,0,0,1200,630);
    c.toBlob(b=>{const a=document.createElement('a');a.href=URL.createObjectURL(b);
      a.download=document.title.toLowerCase().replaceAll(' ','-')+'.png';a.click()})};
  img.src='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(svg)});
"""


def _money(stats: dict[str, Any]) -> str:
    models = top_models(stats)
    if not models:
        return ""
    lines = [f"<strong>{fmt_cost(stats['cost'])}</strong> recorded by gptme."]
    if stats["cost_uncached"] > stats["cost_compared"]:
        some = (
            ""
            if stats["cost_compared"] > stats["cost"] * 0.995
            else (
                f" (for the {fmt_cost(stats['cost_compared'])} where the price is known)"
            )
        )
        lines.append(
            f"Without the cache it would have been about "
            f"<strong>{fmt_cost(stats['cost_uncached'])}</strong>{some}."
        )
    if stats["cache_read_tokens"]:
        lines.append(f"{stats['cache_hit_rate']:.0%} of the input came from the cache.")
    rows = [
        (
            name,
            m["tokens"],
            f"{fmt_count(m['tokens'])} tokens · {model_cost(m)}",
        )
        for name, m in models[:8]
    ]
    if len(models) > 8:
        tail = [m for _, m in models[8:]]
        rest: dict[str, Any] = {
            key: sum(m[key] for m in tail)
            for key in ("tokens", "cost", "without_price")
        }
        pricings = {m["pricing"] for m in tail}
        free = pricings - {"paid"} or pricings
        rest["pricing"] = "paid" if rest["cost"] else _pricing(free)
        text = f"{fmt_count(rest['tokens'])} tokens · {model_cost(rest)}"
        rows.append((f"{len(tail)} more", rest["tokens"], text))
    note = ""
    if any(m["pricing"] == "unknown" for m in stats["models"].values()):
        note = (
            '<p class="soft">“Cost unknown”: gptme recorded no cost for this model.</p>'
        )
    return (
        f"<section><h2>Models and money</h2><p>{' '.join(lines)}</p>"
        f"<ul>{_bars(rows)}</ul>{note}</section>"
    )


def render_page(stats: dict[str, Any]) -> str:
    """Render `wrapped_stats()` as one HTML file without outside resources."""
    year = stats["year"]
    head = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>gptme Wrapped {year}</title><style>{_STYLE}</style></head><body>"
        f"<h1>Your {year} with gptme</h1>"
    )
    busiest = busiest_day(stats)
    if not busiest:
        return (
            f"{head}<p>No conversations from {year} on this computer.</p></body></html>"
        )

    tiles = [
        (fmt_count(stats["conversations"]), "conversations"),
        (fmt_duration(stats["active_seconds"]), "with gptme"),
        (str(len(stats["by_day"])), f"days of {year}"),
        (fmt_count(sum(stats["tools"].values())), "tool calls"),
        (fmt_count(stats["files_changed"]), "files changed"),
        (fmt_count(stats["input_tokens"] + stats["output_tokens"]), "tokens"),
    ]
    tile_html = "".join(f"<div><strong>{v}</strong>{label}</div>" for v, label in tiles)
    hour = max(stats["hours"], key=stats["hours"].get)
    weekday = WEEKDAYS[max(stats["weekdays"], key=stats["weekdays"].get)]
    facts = [
        f"Busiest day: <strong>{fmt_day(busiest[0])}</strong>, "
        f"{plural(busiest[1]['messages'], 'message')}.",
        f"Most active on <strong>{weekday}s</strong> and between "
        f"<strong>{hour}:00 and {(hour + 1) % 24}:00</strong>.",
    ]
    if longest := stats["longest"]:
        facts.append(
            f"Longest task: <strong>{fmt_duration(longest['seconds'])}</strong>, started "
            f"{fmt_day(longest['day'])}, {plural(longest['tool_calls'], 'tool call')}."
        )
    tools = [(name, n, fmt_count(n)) for name, n in list(stats["tools"].items())[:8]]
    key = "".join(f'<b class="l{level}"></b>' for level in range(5))
    tool_section = (
        f"<section><h2>Tools used most</h2><ul>{_bars(tools)}</ul></section>"
        if tools
        else ""
    )
    return (
        f'{head}<p class="soft">Made on this computer from your own logs. '
        "Nothing leaves it unless you post it.</p>"
        f'<section class="tiles">{tile_html}</section>'
        f"<section><h2>The days</h2>{''.join(f'<p>{fact}</p>' for fact in facts)}"
        f'<div class="months">{_calendar(stats)}</div>'
        '<div class="under soft"><span id="day" aria-live="polite">Point at or tap a day.'
        f'</span><span class="key">fewer {key} more messages</span></div></section>'
        f'<div class="two">{_money(stats)}{tool_section}</div>'
        f"<section><h2>A picture to post</h2>{_picture(stats)}"
        '<button id="save">Save as PNG</button></section>'
        '<p class="soft">Time counts the pauses between messages up to 15 minutes; '
        "conversations that ran at the same time add up. Files are those that gptme's save, "
        "append, patch and morph tools wrote.</p>"
        f"<script>{_SCRIPT}</script></body></html>"
    )
