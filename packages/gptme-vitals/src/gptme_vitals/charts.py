"""Dependency-free SVG/HTML chart kit for agent dashboards.

Every chart form returns an HTML string: a ``<figure class="viz">`` holding the
chart, a legend when there are two or more series, and a collapsed table view
with every value (tooltips enhance, never gate; the table is also the
contrast relief for the light-mode hues below 3:1). :func:`stat_tiles` is the
one exception: it is a KPI tile row (``<div class="viz viz-tiles">``) whose
values are plain text rather than a visual encoding, so it needs no table.

Include :data:`CHART_CSS` (or :func:`chart_css` for a dark-only page) once
in the page's ``<style>`` and
:data:`CHART_JS` once before ``</body>``. Colours are CSS custom properties,
validated with the dataviz skill's validator on this dashboard's card
surfaces (dark ``#181e2b``, light ``#ffffff``): the categorical slots pass every
adjacent gate in both modes. Status colours are reserved for state.

Forms (see the dataviz skill's choosing-a-form table):
  stat_tiles      KPI row: value, signed delta, sparkline
  line_chart      trend over time, 1-4 series, crosshair tooltip
  area_chart      a single series over time
  column_chart    magnitude per period, one series
  stacked_columns composition over time (parts of each period's whole)
  ranked_bars     compare parts, largest first
  segmented_bar   one whole split into <= 6 parts, at a glance
  meter_list      several ratios, each against its own limit
  heatmap         magnitude on a grid (weekday x hour, category x period)
  diverging_bars  above/below a baseline or target
  dumbbell        before -> after per item
  waterfall       a total built up step by step
  dot_timeline    age/recency per item (freshness)
  small_multiples many small sparklines on a shared layout
  stacked_area    allocation over time on a flat baseline (a readable streamgraph)
  horizon_chart   many parallel series in tight rows, banded by intensity
  ridgeline       distributions compared across groups, sorted by median
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from html import escape
from typing import Any

__all__ = [
    "CHART_CSS",
    "CHART_JS",
    "chart_css",
    "area_chart",
    "column_chart",
    "diverging_bars",
    "dot_timeline",
    "dumbbell",
    "fmt_num",
    "heatmap",
    "horizon_chart",
    "line_chart",
    "meter_list",
    "ranked_bars",
    "ridgeline",
    "segmented_bar",
    "small_multiples",
    "sparkline",
    "stacked_area",
    "stacked_columns",
    "stat_tiles",
    "waterfall",
]

#: Categorical slots, fixed order (never cycled). Index into ``--s1``..``--s6``.
MAX_SERIES = 6
UNKNOWN_HBAR_W = 20

_BASE_CSS = """
/* Ink, surface and grid follow the page's own tokens, so a chart matches its page
   whichever theme the page runs (dark-only pages vs pages that follow the OS).
   The light series steps follow an explicit light theme, and the OS setting
   too when follow_os_theme is set (pages whose own tokens follow the OS). */
.viz { margin: 8px 0 16px; --s1:#338ced; --s2:#e76624; --s3:#00a888; --s4:#d28e05;
  --s5:#e24d8b; --s6:#0aac23;
  --viz-ink:var(--text,#e6e9ef); --viz-ink2:var(--dim,#8b93a7);
  --viz-surface:var(--card-bg,#181e2b); --viz-grid:var(--sep,#202839);
  --viz-axis:var(--border,#283147); --viz-track:color-mix(in srgb, var(--viz-ink2) 18%, transparent);
  --viz-deemph:color-mix(in srgb, var(--viz-ink2) 55%, transparent);
  --viz-good:#0aac23; --viz-warn:#fbb315; --viz-serious:#f18a59; --viz-crit:#dc3c3d;
  --viz-div-neg:#eb6263; --viz-div-pos:#338ced;
  --viz-seq1:#0f4a96; --viz-seq2:#1757ac; --viz-seq3:#2370cd; --viz-seq4:#338ced;
  --viz-seq5:#6aabf1; --viz-seq6:#b6d5f8; }
:root[data-theme="light"] .viz { --s1:#257de0; --s2:#f47230; --s3:#00b894; --s4:#f2a600;
  --s5:#ee7fac; --s6:#008a17; --viz-div-neg:#ec4647; --viz-div-pos:#257de0;
  --viz-seq1:#cce3fd; --viz-seq2:#9dc8f7; --viz-seq3:#6aabf1; --viz-seq4:#338ced;
  --viz-seq5:#2370cd; --viz-seq6:#0f4a96; }
.viz svg { display:block; width:100%; height:auto; overflow:visible; }
.viz svg text { fill:var(--viz-ink2); font-size:11px; }
.viz svg .viz-val { fill:var(--viz-ink); font-weight:600; }
.viz svg .viz-grid { stroke:var(--viz-grid); stroke-width:1; }
.viz svg .viz-axis { stroke:var(--viz-axis); stroke-width:1; }
.viz svg [data-tip] { cursor:default; }
.viz svg [data-tip]:hover, .viz svg [data-tip]:focus { opacity:.8; outline:none; }
.viz figcaption { color:var(--viz-ink2); font-size:12px; margin-bottom:6px; }
.viz figcaption strong { color:var(--viz-ink); font-weight:600; }
.viz-legend { display:flex; flex-wrap:wrap; gap:4px 14px; font-size:11px;
  color:var(--viz-ink2); margin-top:6px; }
.viz-legend span::before { content:""; display:inline-block; width:10px; height:10px;
  border-radius:2px; margin-right:5px; vertical-align:-1px; background:var(--k); }
.viz-legend.lines span::before { height:2px; width:14px; vertical-align:3px; }
.viz details { font-size:11px; color:var(--viz-ink2); margin-top:4px; }
.viz details table { width:auto; min-width:50%; margin-top:4px; font-size:11px; }
.viz details td, .viz details th { padding:2px 8px; text-align:right;
  font-variant-numeric:tabular-nums; }
.viz details td:first-child, .viz details th:first-child { text-align:left; }
.viz-tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; }
.viz-tile { background:var(--card-bg, var(--viz-surface)); border:1px solid var(--border, var(--viz-grid));
  border-radius:8px; padding:12px 14px; }
.viz-tile .lbl { font-size:11px; color:var(--viz-ink2); }
.viz-tile .val { font-size:24px; font-weight:600; color:var(--viz-ink); margin-top:2px; }
.viz-tile .dlt { font-size:11px; color:var(--viz-ink2); }
.viz-tile .dlt.good { color:var(--green, #0aac23); } .viz-tile .dlt.bad { color:var(--red, #dc3c3d); }
.viz-tile svg { margin-top:6px; }
.viz-tip { position:fixed; z-index:50; pointer-events:none; background:var(--card-bg,#181e2b);
  color:var(--text,#e6e9ef); border:1px solid var(--border,#283147); border-radius:6px;
  padding:6px 9px; font-size:12px; line-height:1.4; box-shadow:0 4px 14px rgba(0,0,0,.25);
  max-width:320px; display:none; white-space:pre-line; }
.viz-meters { display:grid; grid-template-columns:minmax(90px,max-content) 1fr max-content;
  gap:6px 10px; align-items:center; font-size:12px; }
.viz-meters .name { color:var(--viz-ink); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.viz-meters .fig { color:var(--viz-ink); font-variant-numeric:tabular-nums; text-align:right; }
.viz-meters .track { height:8px; border-radius:4px; background:var(--viz-track); position:relative; }
.viz-meters .fill { height:8px; border-radius:4px; position:absolute; left:0; top:0; }
.viz-multiples { display:grid; grid-template-columns:repeat(auto-fill,minmax(150px,1fr)); gap:10px; }
.viz-multiples .cell { font-size:11px; color:var(--viz-ink2); }
.viz-multiples .cell b { color:var(--viz-ink); font-weight:600; }
"""

_LIGHT_VARS = """--s1:#257de0; --s2:#f47230; --s3:#00b894; --s4:#f2a600;
  --s5:#ee7fac; --s6:#008a17; --viz-div-neg:#ec4647; --viz-div-pos:#257de0;
  --viz-seq1:#cce3fd; --viz-seq2:#9dc8f7; --viz-seq3:#6aabf1; --viz-seq4:#338ced;
  --viz-seq5:#2370cd; --viz-seq6:#0f4a96;"""


def chart_css(follow_os_theme: bool = True) -> str:
    """The kit's stylesheet.

    ``follow_os_theme`` must match the page: True for pages whose tokens follow
    ``prefers-color-scheme`` (gptme-vitals' ``tokens.css``), False for dark-only
    pages, so an OS-light reading never repaints the series for a light surface
    the page does not have.
    """
    if not follow_os_theme:
        return _BASE_CSS
    return (
        _BASE_CSS
        + "@media (prefers-color-scheme: light) {\n"
        + '  :root:not([data-theme="dark"]) .viz { '
        + _LIGHT_VARS
        + " }\n}\n"
    )


#: Stylesheet for gptme-vitals pages (follows the OS theme like tokens.css).
CHART_CSS = chart_css(follow_os_theme=True)


#: One tooltip element, driven by ``data-tip`` on marks (bars, cells, dots) and
#: ``data-xs``/``data-rows`` crosshair data on line charts. Text only, never HTML.
CHART_JS = """<script>
(function(){
  var tip=document.createElement('div'); tip.className='viz-tip'; document.body.appendChild(tip);
  function show(t,e){ tip.textContent=t; tip.style.display='block';
    var x=e.clientX+14, y=e.clientY+14, r=tip.getBoundingClientRect();
    if(x+r.width>innerWidth-8) x=e.clientX-r.width-14;
    if(y+r.height>innerHeight-8) y=e.clientY-r.height-14;
    tip.style.left=x+'px'; tip.style.top=y+'px'; }
  function hide(){ tip.style.display='none'; }
  document.addEventListener('pointermove',function(e){
    var m=e.target.closest&&e.target.closest('[data-tip]');
    if(m){ show(m.getAttribute('data-tip'),e); return; }
    var s=e.target.closest&&e.target.closest('svg[data-xs]');
    if(!s){ hide(); return; }
    var xs=JSON.parse(s.getAttribute('data-xs')), rows=JSON.parse(s.getAttribute('data-rows'));
    var pt=s.createSVGPoint(); pt.x=e.clientX; pt.y=e.clientY;
    var p=pt.matrixTransform(s.getScreenCTM().inverse()), best=0;
    for(var i=1;i<xs.length;i++){ if(Math.abs(xs[i]-p.x)<Math.abs(xs[best]-p.x)) best=i; }
    var h=s.querySelector('.viz-hair'); if(h){ h.setAttribute('x1',xs[best]); h.setAttribute('x2',xs[best]); h.style.display='inline'; }
    show(rows[best],e);
  });
  document.addEventListener('pointerout',function(e){
    var s=e.target.closest&&e.target.closest('svg[data-xs]');
    if(s&&!s.contains(e.relatedTarget)){ var h=s.querySelector('.viz-hair'); if(h) h.style.display='none'; hide(); }
  });
  document.addEventListener('focusin',function(e){
    var m=e.target.closest&&e.target.closest('[data-tip]'); if(!m) return;
    var r=m.getBoundingClientRect(); show(m.getAttribute('data-tip'),{clientX:r.right,clientY:r.top});
  });
  document.addEventListener('focusout',hide);
})();
</script>"""


# ── formatting helpers ───────────────────────────────────────────────────────


def fmt_num(value: float | None, unit: str = "", digits: int | None = None) -> str:
    """Compact number: 1,284 / 12.9K / 4.2M; ``unit`` '$' prefixes, others suffix."""
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "—"
    v = float(value)
    a = abs(v)
    if digits is not None:
        body = f"{v:,.{digits}f}"
    elif a >= 1e6:
        body = f"{v / 1e6:.1f}M"
    elif a >= 1e4:
        body = f"{v / 1e3:.1f}K" if a < 1e5 else f"{v / 1e3:.0f}K"
    elif a >= 100 or v == int(v):
        body = f"{v:,.0f}"
    else:
        body = f"{v:,.2f}" if a < 10 else f"{v:,.1f}"
    if unit == "$":
        return ("-$" + body[1:]) if body.startswith("-") else "$" + body
    return body + unit


def _finite(value: object) -> bool:
    """True when ``value`` is a real, finite number (not None/NaN/inf)."""
    if value is None:
        return False
    try:
        return math.isfinite(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def _num(value: object) -> float:
    """A finite float; None/NaN/inf collapse to 0.0 for stacking arithmetic."""
    if value is None:
        return 0.0
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return f if math.isfinite(f) else 0.0


def _nice_step(raw: float) -> float:
    exp = 10.0 ** math.floor(math.log10(raw))
    for m in (1.0, 2.0, 2.5, 5.0, 10.0):
        if m * exp >= raw:
            return m * exp
    return 10.0 * exp


def _nice_max(value: float, n: int = 4) -> float:
    """A round axis maximum: ``n`` round steps (1/2/2.5/5 x 10^k) covering ``value``."""
    if value <= 0:
        return 1.0
    step = _nice_step(value / n)
    return step * math.ceil(value / step - 1e-9)


def _ticks(vmax: float, n: int = 4) -> list[float]:
    """Round ticks from 0 to ``vmax`` (which :func:`_nice_max` made a step multiple)."""
    step = _nice_step(vmax / n)
    count = max(1, round(vmax / step))
    return [step * i for i in range(count + 1)]


def _color(i: int) -> str:
    return f"var(--s{i % MAX_SERIES + 1})"


def _legend(names: Sequence[str], lines: bool = False) -> str:
    if len(names) < 2:
        return ""
    items = "".join(
        f'<span style="--k:{_color(i)}">{escape(n)}</span>' for i, n in enumerate(names)
    )
    return f'<div class="viz-legend{" lines" if lines else ""}">{items}</div>'


def _table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    head = "".join(f"<th>{escape(str(h))}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in r) + "</tr>"
        for r in rows
    )
    return (
        "<details><summary>Table view</summary>"
        f"<table><tr>{head}</tr>{body}</table></details>"
    )


def _figure(title: str, body: str, *, note: str = "", table: str = "") -> str:
    cap = f"<figcaption><strong>{escape(title)}</strong>"
    if note:
        cap += f" · {escape(note)}"
    cap += "</figcaption>"
    return f'<figure class="viz">{cap}{body}{table}</figure>'


def _tip(*parts: str) -> str:
    return escape("\n".join(p for p in parts if p), quote=True)


def _bar_path(
    x: float, y: float, w: float, h: float, r: float = 4.0, up: bool = True
) -> str:
    """A column with a rounded data-end and a square baseline."""
    if h <= 0 or w <= 0:
        return ""
    r = min(r, w / 2, h)
    if up:
        return (
            f"M{x:.1f},{y + h:.1f}V{y + r:.1f}Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f}"
            f"H{x + w - r:.1f}Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f}V{y + h:.1f}Z"
        )
    return (
        f"M{x:.1f},{y:.1f}V{y + h - r:.1f}Q{x:.1f},{y + h:.1f} {x + r:.1f},{y + h:.1f}"
        f"H{x + w - r:.1f}Q{x + w:.1f},{y + h:.1f} {x + w:.1f},{y + h - r:.1f}V{y:.1f}Z"
    )


def _hbar_path(x: float, y: float, w: float, h: float, r: float = 4.0) -> str:
    """A horizontal bar: square at the baseline (left), rounded data-end (right)."""
    if w <= 0 or h <= 0:
        return ""
    r = min(r, h / 2, w)
    return (
        f"M{x:.1f},{y:.1f}H{x + w - r:.1f}Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f}"
        f"V{y + h - r:.1f}Q{x + w:.1f},{y + h:.1f} {x + w - r:.1f},{y + h:.1f}H{x:.1f}Z"
    )


def _unknown_hbar(x: float, y: float, h: float, attrs: str = "") -> str:
    """Dashed outline where a horizontal bar would start: a gap, never a zero."""
    return (
        f'<rect x="{x:.1f}" y="{y}" width="{UNKNOWN_HBAR_W}" height="{h}" rx="3" fill="none" '
        f'stroke="var(--viz-ink2)" stroke-dasharray="4 3" {attrs}/>'
    )


def _x_labels(
    labels: Sequence[str], xs: Sequence[float], y: float, max_labels: int = 8
) -> str:
    """Every n-th label plus the last, dropping one that would crowd the last."""
    if not labels:
        return ""
    step = max(1, math.ceil(len(labels) / max_labels))
    last = len(labels) - 1
    keep = [
        i for i in range(0, len(labels), step) if last - i >= step * 0.8 or i == last
    ]
    if last not in keep:
        keep.append(last)
    return "".join(
        f'<text x="{xs[i]:.1f}" y="{y}" text-anchor="middle">{escape(labels[i])}</text>'
        for i in keep
    )


def _axis_span(
    vmin: float, vmax: float, n: int = 4
) -> tuple[float, float, list[float]]:
    """Round axis bounds and ticks covering ``[vmin, vmax]``; zero is always
    included, so a chart that can go negative keeps a visible baseline."""
    lo = min(vmin, 0.0)
    hi = max(vmax, 0.0)
    if hi <= lo:
        hi = lo + 1.0
    step = _nice_step((hi - lo) / n)
    lo = step * math.floor(lo / step + 1e-9)
    hi = step * math.ceil(hi / step - 1e-9)
    count = max(1, round((hi - lo) / step))
    return lo, hi, [lo + step * i for i in range(count + 1)]


def _y_axis(
    vmax: float, top: float, bottom: float, left: float, right: float, unit: str
) -> str:
    return _y_axis_range(0.0, vmax, _ticks(vmax), top, bottom, left, right, unit)


def _y_axis_range(
    lo: float,
    hi: float,
    ticks: Sequence[float],
    top: float,
    bottom: float,
    left: float,
    right: float,
    unit: str,
) -> str:
    span = (hi - lo) or 1.0
    out = []
    for t in ticks:
        y = bottom - (bottom - top) * ((t - lo) / span)
        cls = "viz-axis" if abs(t) < 1e-9 else "viz-grid"
        out.append(
            f'<line class="{cls}" x1="{left}" x2="{right}" y1="{y:.1f}" y2="{y:.1f}"/>'
        )
        out.append(
            f'<text x="{left - 6}" y="{y + 3.5:.1f}" text-anchor="end">{escape(fmt_num(t, unit))}</text>'
        )
    return "".join(out)


# ── figures ──────────────────────────────────────────────────────────────────


def sparkline(
    values: Sequence[float | None], width: int = 140, height: int = 28
) -> str:
    """Inline trend: de-emphasis line, last point in the accent.

    A ``None`` (or non-finite) value breaks the line into runs instead of
    being bridged across, matching the module's "gap, never a zero" contract.
    """
    pts = [
        (i, float(v))
        for i, v in enumerate(values)
        if v is not None and math.isfinite(float(v))
    ]
    if len(pts) < 2:
        return ""
    lo = min(v for _, v in pts)
    hi = max(v for _, v in pts)
    span = (hi - lo) or 1.0
    n = max(len(values) - 1, 1)

    def xy(i: int, v: float) -> tuple[float, float]:
        return 2 + (width - 4) * i / n, height - 3 - (height - 6) * (v - lo) / span

    runs: list[list[tuple[float, float]]] = []
    prev_i: int | None = None
    for i, v in pts:
        pt = xy(i, v)
        if runs and prev_i is not None and i == prev_i + 1:
            runs[-1].append(pt)
        else:
            runs.append([pt])
        prev_i = i
    paths = "".join(
        f'<path d="M{" L".join(f"{x:.1f},{y:.1f}" for x, y in run)}" fill="none" '
        'stroke="var(--viz-deemph)" stroke-width="1.5" stroke-linejoin="round" '
        'stroke-linecap="round"/>'
        for run in runs
        if len(run) > 1
    )
    lx, ly = xy(*pts[-1])
    return (
        f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" aria-hidden="true">'
        f'{paths}<circle cx="{lx:.1f}" cy="{ly:.1f}" r="3" fill="var(--s1)"/></svg>'
    )


def stat_tiles(tiles: Sequence[dict]) -> str:
    """KPI row. Each tile: label, value (str), delta (str, optional),
    good (True/False/None colours the delta), trend (list of numbers, optional)."""
    cells = []
    for t in tiles:
        good = t.get("good")
        cls = "good" if good is True else "bad" if good is False else ""
        delta = (
            f'<div class="dlt {cls}">{escape(str(t["delta"]))}</div>'
            if t.get("delta")
            else ""
        )
        spark = sparkline(t["trend"]) if t.get("trend") else ""
        cells.append(
            f'<div class="viz-tile"><div class="lbl">{escape(str(t["label"]))}</div>'
            f'<div class="val">{escape(str(t["value"]))}</div>{delta}{spark}</div>'
        )
    return f'<div class="viz viz-tiles">{"".join(cells)}</div>'


def line_chart(
    title: str,
    labels: Sequence[str],
    series: Sequence[tuple[str, Sequence[float | None]]],
    *,
    unit: str = "",
    note: str = "",
    area: bool = False,
    height: int = 200,
    baseline: float | None = None,
    baseline_label: str = "",
    targets: Mapping[str, Sequence[tuple[float, str] | None]] | None = None,
) -> str:
    """Trend over time; 1-4 series; crosshair tooltip lists every series.

    ``targets`` maps a series name to where it should have been: one
    ``(value, reason)`` per label, or None for a gap. It is drawn as a thin
    dashed line in the colour of its series, underneath all of them. Tooltip
    and table show it next to the value.
    """
    series = [(name, vs[: len(labels)]) for name, vs in list(series)[:MAX_SERIES]]
    W, H, L, R, T, B = 880, height, 48, 16, 12, height - 24
    values = [
        float(v)
        for _, vs in series
        for v in vs
        if v is not None and math.isfinite(float(v))
    ]
    baseline_val = (
        float(baseline) if baseline is not None and _finite(baseline) else None
    )
    if baseline_val is not None:
        values.append(baseline_val)
    goals: dict[str, list[tuple[float, str] | None]] = {}
    for name, _ in series:
        points = list((targets or {}).get(name, ()))[: len(labels)]
        kept = [p if p is not None and _finite(p[0]) else None for p in points]
        if any(p is not None for p in kept):
            goals[name] = kept + [None] * (len(labels) - len(kept))
            values.extend(float(p[0]) for p in kept if p is not None)
    if values and min(values) < 0:
        vmin, vmax, ticks = _axis_span(min(values), max(values))
    else:
        vmin, vmax, ticks = 0.0, _nice_max(max(values) if values else 1), None
    span = (vmax - vmin) or 1.0
    n = max(len(labels) - 1, 1)
    xs = [L + (W - L - R) * i / n for i in range(len(labels))]

    def y(v: float) -> float:
        return B - (B - T) * ((v - vmin) / span)

    parts = [
        _y_axis(vmax, T, B, L, W - R, unit)
        if ticks is None
        else _y_axis_range(vmin, vmax, ticks, T, B, L, W - R, unit)
    ]
    if baseline_val is not None:
        by = y(baseline_val)
        parts.append(
            f'<line x1="{L}" x2="{W - R}" y1="{by:.1f}" y2="{by:.1f}" stroke="var(--viz-ink2)" '
            'stroke-width="1" stroke-dasharray="4 3"/>'
            f'<text x="{W - R}" y="{by - 4:.1f}" text-anchor="end">{escape(baseline_label)}</text>'
        )
    for si, (name, _) in enumerate(series):
        d, points = "", goals.get(name, [])
        for i, point in enumerate(points):
            if point is None:
                continue
            at = f"{xs[i]:.1f},{y(float(point[0])):.1f}"
            if i and points[i - 1] is not None:
                d += f"L{at}"
            elif i + 1 < len(points) and points[i + 1] is not None:
                d += f"M{at}"
            else:  # on its own: a short dash, since a bare move draws nothing
                d += f"M{at}m-3,0h6"
        if d:
            parts.append(
                f'<path class="viz-target" d="{d}" fill="none" stroke="{_color(si)}" '
                'stroke-width="1.25" stroke-dasharray="5 4" opacity="0.6"/>'
            )
    for si, (name, vs) in enumerate(series):
        seg: list[str] = []
        cur: list[tuple[float, float]] = []
        runs = []
        for i, v in enumerate(vs):
            if v is None or not math.isfinite(float(v)):
                if cur:
                    runs.append(cur)
                cur = []
            else:
                cur.append((xs[i], y(float(v))))
        if cur:
            runs.append(cur)
        for run in runs:
            d = "M" + " L".join(f"{px:.1f},{py:.1f}" for px, py in run)
            if area and len(series) == 1 and len(run) > 1:
                zero = y(0.0)
                seg.append(
                    f'<path d="{d} L{run[-1][0]:.1f},{zero:.1f} L{run[0][0]:.1f},{zero:.1f}Z" '
                    f'fill="{_color(si)}" opacity="0.12"/>'
                )
            seg.append(
                f'<path d="{d}" fill="none" stroke="{_color(si)}" stroke-width="2" '
                'stroke-linejoin="round" stroke-linecap="round"/>'
            )
        if runs:
            lx, ly = runs[-1][-1]
            seg.append(
                f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="4" fill="{_color(si)}" '
                'stroke="var(--viz-surface)" stroke-width="2"/>'
            )
            last = next(
                (v for v in reversed(vs) if v is not None and math.isfinite(float(v))),
                None,
            )
            if len(series) <= 3:
                seg.append(
                    f'<text class="viz-val" x="{lx + 7:.1f}" y="{ly + 4:.1f}">{escape(fmt_num(last, unit))}</text>'
                )
        parts.append("".join(seg))
    parts.append(_x_labels(labels, xs, H - 6))
    parts.append(
        f'<line class="viz-hair" x1="0" x2="0" y1="{T}" y2="{B}" stroke="var(--viz-ink2)" '
        'stroke-width="1" style="display:none"/>'
    )
    rows = []
    for i, lab in enumerate(labels):
        lines = [lab]
        for name, vs in series:
            v = vs[i] if i < len(vs) else None
            line = (
                f"{fmt_num(v, unit)}  {name}" if len(series) > 1 else fmt_num(v, unit)
            )
            goal = goals[name][i] if name in goals else None
            if goal is not None:
                reason = f", {goal[1]}" if goal[1] else ""
                line += f"  (target {fmt_num(goal[0], unit)}{reason})"
            lines.append(line)
        rows.append("\n".join(lines))
    svg = (
        f'<svg viewBox="0 0 {W + 40} {H}" role="img" aria-label="{escape(title, quote=True)}" '
        f"data-xs='{escape(json.dumps([round(x, 1) for x in xs]), quote=True)}' "
        f"data-rows='{escape(json.dumps(rows), quote=True)}'>{''.join(parts)}</svg>"
    )
    head, body = [""], [[lab] for lab in labels]
    for name, vs in series:
        head.append(name)
        for i, cells in enumerate(body):
            cells.append(fmt_num(vs[i] if i < len(vs) else None, unit))
        if name in goals:
            head.append(f"{name} target")
            for cells, goal in zip(body, goals[name]):
                cells.append(fmt_num(goal[0] if goal else None, unit))
    table = _table(head, body)
    return _figure(
        title, svg + _legend([n for n, _ in series], lines=True), note=note, table=table
    )


def area_chart(
    title: str, labels: Sequence[str], values: Sequence[float | None], **kw: Any
) -> str:
    """A single series over time with a light wash beneath the line."""
    name = kw.pop("name", title)
    return line_chart(title, labels, [(name, values)], area=True, **kw)


def stacked_columns(
    title: str,
    labels: Sequence[str],
    series: Sequence[tuple[str, Sequence[float | None]]],
    *,
    unit: str = "",
    note: str = "",
    height: int = 200,
    totals: bool = True,
) -> str:
    """Columns per period, stacked by part (2px surface gap between segments).

    A period where any part is missing (``None``/non-finite) is drawn as an
    empty gap with a ``?`` marker, never as a shorter column: a missing part
    must not read as a zero contribution.
    """
    series = list(series)[:MAX_SERIES]
    W, H, L, R, T, B = 880, height, 48, 8, 14, height - 24
    missing = [
        any(i >= len(vs) or not _finite(vs[i]) for _, vs in series)
        for i in range(len(labels))
    ]
    sums: list[float | None] = [
        None if missing[i] else sum(_num(vs[i]) for _, vs in series if i < len(vs))
        for i in range(len(labels))
    ]
    known = [s for s in sums if s is not None]
    vmax = _nice_max(max(known) if known else 1)
    slot = (W - L - R) / max(len(labels), 1)
    bw = min(24.0, slot * 0.7)
    parts = [_y_axis(vmax, T, B, L, W - R, unit)]
    xs = []
    for i, lab in enumerate(labels):
        cx = L + slot * (i + 0.5)
        xs.append(cx)
        if missing[i]:
            parts.append(
                f'<rect x="{cx - bw / 2:.1f}" y="{T}" width="{bw:.1f}" height="{B - T:.1f}" rx="3" '
                f'fill="none" stroke="var(--viz-ink2)" stroke-dasharray="4 3" '
                f'data-tip="{_tip(lab, "unknown")}" tabindex="0"/>'
                f'<text class="viz-val" x="{cx:.1f}" y="{T + 14}" text-anchor="middle">?</text>'
            )
            continue
        y0: float = B
        nonzero = [
            (si, vs[i]) for si, (_, vs) in enumerate(series) if i < len(vs) and vs[i]
        ]
        for k, (si, v) in enumerate(nonzero):
            h = (B - T) * (v or 0) / vmax
            top_seg = k == len(nonzero) - 1
            gap = 0 if k == 0 else 2
            hh = max(h - gap, 0)
            ytop = y0 - h
            d = (
                _bar_path(cx - bw / 2, ytop, bw, hh)
                if top_seg
                else f"M{cx - bw / 2:.1f},{ytop:.1f}h{bw:.1f}v{hh:.1f}h{-bw:.1f}Z"
            )
            tip = _tip(
                lab,
                f"{fmt_num(v, unit)}  {series[si][0]}",
                f"{fmt_num(sums[i], unit)}  total" if len(series) > 1 else "",
            )
            parts.append(
                f'<path d="{d}" fill="{_color(si)}" data-tip="{tip}" tabindex="0"/>'
            )
            y0 = ytop
        if totals and sums[i] and len(labels) <= 14:
            parts.append(
                f'<text class="viz-val" x="{cx:.1f}" y="{y0 - 4:.1f}" text-anchor="middle">{escape(fmt_num(sums[i], unit))}</text>'
            )
    parts.append(_x_labels(labels, xs, H - 6, max_labels=14))
    svg = f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title, quote=True)}">{"".join(parts)}</svg>'
    table = _table(
        ["", *[n for n, _ in series], "Total"],
        [
            [
                lab,
                *[fmt_num(vs[i] if i < len(vs) else None, unit) for _, vs in series],
                fmt_num(sums[i], unit),
            ]
            for i, lab in enumerate(labels)
        ],
    )
    return _figure(title, svg + _legend([n for n, _ in series]), note=note, table=table)


def column_chart(
    title: str,
    labels: Sequence[str],
    values: Sequence[float | None],
    *,
    unit: str = "",
    note: str = "",
    height: int = 180,
    highlight_last: bool = False,
) -> str:
    """Magnitude per period, one series in one colour.

    ``highlight_last=True`` greys every column but the latest. Use it for a
    partial current period; leave it off for a neutral single-colour chart.
    """
    if not highlight_last:
        return stacked_columns(
            title,
            labels,
            [(title, values)],
            unit=unit,
            note=note,
            height=height,
            totals=len(labels) <= 12,
        )
    W, H, L, R, T, B = 880, height, 48, 8, 14, height - 24
    clean: list[float | None] = [
        None if v is None or not math.isfinite(float(v)) else float(v) for v in values
    ]
    known = [v for v in clean if v is not None]
    vmax = _nice_max(max(known) if known else 1)
    slot = (W - L - R) / max(len(labels), 1)
    bw = min(24.0, slot * 0.7)
    parts = [_y_axis(vmax, T, B, L, W - R, unit)]
    xs = []
    last_i = min(len(clean), len(labels)) - 1
    for i, lab in enumerate(labels):
        cx = L + slot * (i + 0.5)
        xs.append(cx)
        v = clean[i] if i < len(clean) else None
        if v is None:
            parts.append(
                f'<rect x="{cx - bw / 2:.1f}" y="{T}" width="{bw:.1f}" height="{B - T:.1f}" rx="3" '
                f'fill="none" stroke="var(--viz-ink2)" stroke-dasharray="4 3" '
                f'data-tip="{_tip(lab, "unknown")}" tabindex="0"/>'
                f'<text class="viz-val" x="{cx:.1f}" y="{T + 14}" text-anchor="middle">?</text>'
            )
            continue
        h = (B - T) * v / vmax
        color = "var(--s1)" if i == last_i else "var(--viz-deemph)"
        parts.append(
            f'<path d="{_bar_path(cx - bw / 2, B - h, bw, h)}" fill="{color}" '
            f'data-tip="{_tip(lab, fmt_num(v, unit))}" tabindex="0"/>'
        )
    if last_i >= 0:
        lv = clean[last_i]
        if lv is not None:
            h = (B - T) * lv / vmax
            parts.append(
                f'<text class="viz-val" x="{xs[last_i]:.1f}" y="{B - h - 4:.1f}" text-anchor="middle">{escape(fmt_num(lv, unit))}</text>'
            )
    parts.append(_x_labels(labels, xs, H - 6, max_labels=14))
    svg = f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title, quote=True)}">{"".join(parts)}</svg>'
    return _figure(
        title,
        svg,
        note=note,
        table=_table(
            ["", title], [[lab, fmt_num(v, unit)] for lab, v in zip(labels, values)]
        ),
    )


def ranked_bars(
    title: str,
    items: Sequence[tuple[str, float]],
    *,
    unit: str = "",
    note: str = "",
    limit: int = 12,
    emphasize: str | None = None,
) -> str:
    """Horizontal bars, largest first, one hue; the tail folds into 'Other'."""
    # A non-finite value ranks last and keeps its row, outlined and labelled "—".
    items = sorted(
        ((n, float(v or 0)) for n, v in items),
        key=lambda kv: (not _finite(kv[1]), -_num(kv[1])),
    )
    if len(items) > limit:
        tail = [v for _, v in items[limit - 1 :]]
        # The total covers the known values only, so the label says what it lacks.
        unknown = sum(not _finite(v) for v in tail)
        missing = f", {unknown} unknown" if unknown else ""
        other = f"Other ({len(tail)}{missing})"
        rest = math.nan if unknown == len(tail) else sum(_num(v) for v in tail)
        items = items[: limit - 1] + [(other, rest)]
    W, L, R, rowh, bh = 880, 150, 70, 26, 14
    H = rowh * len(items) + 6
    # A magnitude chart: scale by the largest absolute value and clamp
    # negatives to a hairline rather than inverting the bar widths.
    vmax = max((abs(_num(v)) for _, v in items), default=1) or 1
    parts = []
    for i, (name, v) in enumerate(items):
        y = 4 + i * rowh
        color = "var(--s1)" if emphasize in (None, name) else "var(--viz-deemph)"
        if _finite(v):
            w = (W - L - R) * max(v, 0.0) / vmax
            bar = f'<path d="{_hbar_path(L, y, max(w, 0.5), bh)}" fill="{color}" pointer-events="none"/>'
        else:
            w = UNKNOWN_HBAR_W
            bar = _unknown_hbar(L, y, bh, 'pointer-events="none"')
        label = name if len(name) <= 22 else name[:21] + "…"
        parts.append(
            f'<text x="{L - 8}" y="{y + bh - 2}" text-anchor="end">{escape(label)}</text>'
            f'<rect x="{L}" y="{y - 4}" width="{W - L}" height="{rowh - 2}" fill="transparent" '
            f'data-tip="{_tip(name, fmt_num(v, unit))}" tabindex="0"/>'
            f"{bar}"
            f'<text class="viz-val" x="{L + w + 6:.1f}" y="{y + bh - 2}">{escape(fmt_num(v, unit))}</text>'
        )
    parts.append(f'<line class="viz-axis" x1="{L}" x2="{L}" y1="0" y2="{H}"/>')
    svg = f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title, quote=True)}">{"".join(parts)}</svg>'
    return _figure(
        title,
        svg,
        note=note,
        table=_table(["", "Value"], [[n, fmt_num(v, unit)] for n, v in items]),
    )


def segmented_bar(
    title: str,
    parts_in: Sequence[tuple[str, float]],
    *,
    unit: str = "",
    note: str = "",
) -> str:
    """Tall segmented bar: one whole split into <= 6 parts, share printed where it fits."""
    parts_in = [(n, float(v or 0)) for n, v in parts_in if _num(v) > 0]
    if len(parts_in) > MAX_SERIES:
        rest = sum(v for _, v in parts_in[MAX_SERIES - 1 :])
        parts_in = parts_in[: MAX_SERIES - 1] + [("Other", rest)]
    total = sum(v for _, v in parts_in) or 1
    W, H, gap = 880, 28, 2
    x = 0.0
    out = []
    avail = W - gap * (len(parts_in) - 1)
    for i, (name, v) in enumerate(parts_in):
        w = avail * v / total
        share = v / total
        out.append(
            f'<rect x="{x:.1f}" y="0" width="{w:.1f}" height="{H}" rx="4" fill="{_color(i)}" '
            f'data-tip="{_tip(name, f"{fmt_num(v, unit)} · {share:.0%}")}" tabindex="0"/>'
        )
        label = f"{share:.0%}"
        if w > 7 * len(label) + 12:
            ink = "#0b0b0b" if i == 3 else "#ffffff"
            out.append(
                f'<text x="{x + 6:.1f}" y="18" style="fill:{ink};font-weight:600" pointer-events="none">{label}</text>'
            )
        x += w + gap
    svg = f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title, quote=True)}">{"".join(out)}</svg>'
    legend = (
        '<div class="viz-legend">'
        + "".join(
            f'<span style="--k:{_color(i)}">{escape(n)} {escape(fmt_num(v, unit))}</span>'
            for i, (n, v) in enumerate(parts_in)
        )
        + "</div>"
    )
    table = _table(
        ["", "Value", "Share"],
        [[n, fmt_num(v, unit), f"{v / total:.0%}"] for n, v in parts_in],
    )
    return _figure(title, svg + legend, note=note, table=table)


def meter_list(
    title: str,
    rows: Sequence[dict],
    *,
    note: str = "",
) -> str:
    """Ratios against their own limits. Row: name, ratio (0..1+), figure (str),
    warn/crit thresholds (defaults .8/.95). Fill carries severity; an icon-free
    figure always states the number, so colour is never the only channel.

    ``good_high=True`` on a row (coverage, uptime) flips the direction: at or
    below warn is amber and at or below crit is red (defaults .8/.5)."""
    cells = []
    for r in rows:
        ratio = r.get("ratio")
        fig = escape(str(r.get("figure", "")))
        if ratio is None or math.isnan(ratio):
            fill = ""
        else:
            good_high = bool(r.get("good_high"))
            warn, crit = r.get("warn", 0.8), r.get("crit", 0.5 if good_high else 0.95)
            # Negating both sides turns "at or above" into "at or below".
            sign = -1 if good_high else 1
            color = (
                "var(--viz-crit)"
                if sign * ratio >= sign * crit
                else "var(--viz-warn)"
                if sign * ratio >= sign * warn
                else "var(--s1)"
            )
            fill = f'<div class="fill" style="width:{min(max(ratio, 0), 1) * 100:.1f}%;background:{color}"></div>'
        tip = _tip(
            str(r.get("name")), str(r.get("figure", "")), str(r.get("detail", ""))
        )
        cells.append(
            f'<div class="name" title="{escape(str(r.get("name")), quote=True)}">{escape(str(r.get("name")))}</div>'
            f'<div class="track" data-tip="{tip}" tabindex="0">{fill}</div><div class="fig">{fig}</div>'
        )
    body = f'<div class="viz-meters">{"".join(cells)}</div>'
    table = _table(
        ["", "Ratio", "Value"],
        [
            [
                r.get("name", ""),
                "∞" if r.get("ratio") == math.inf else fmt_num(r.get("ratio")),
                r.get("figure", ""),
            ]
            for r in rows
        ],
    )
    return _figure(title, body, note=note, table=table)


def heatmap(
    title: str,
    row_labels: Sequence[str],
    col_labels: Sequence[str],
    matrix: Sequence[Sequence[float | None]],
    *,
    unit: str = "",
    note: str = "",
    cell: int = 18,
) -> str:
    """Magnitude on a grid, one sequential hue (six steps), empty cells recede.

    The ramp follows the surface: on a dark page lighter is higher, on a light
    page darker is higher. The drawing never scales past its natural size, so
    axis labels keep the size of every other chart's.
    """
    vals = [float(v) for row in matrix for v in row if v is not None and _finite(v)]
    vmax = max(vals) if vals else 1
    L, T = 86, 18
    W = L + cell * len(col_labels) + 4
    H = T + cell * len(row_labels) + 4
    out = []
    step = max(1, math.ceil(len(col_labels) / 24))
    for j, c in enumerate(col_labels):
        if j % step == 0:
            out.append(
                f'<text x="{L + j * cell + cell / 2:.1f}" y="{T - 6}" text-anchor="middle">{escape(c)}</text>'
            )
    for i, rl in enumerate(row_labels):
        out.append(
            f'<text x="{L - 6}" y="{T + i * cell + cell / 2 + 4:.1f}" text-anchor="end">{escape(rl)}</text>'
        )
        for j, _c in enumerate(col_labels):
            v = matrix[i][j] if i < len(matrix) and j < len(matrix[i]) else None
            if v is None or not _finite(v):
                fill = "var(--viz-track)"
            else:
                # A measured zero (or negative value clamped to the bottom of
                # the sequential ramp) is the lowest ramp step, distinct from
                # "no data" (the track fill) — the table and tooltip agree.
                fv = float(v)
                level = max(1, min(6, 1 + int(5 * fv / vmax))) if vmax > 0 else 1
                fill = f"var(--viz-seq{level})"
            out.append(
                f'<rect x="{L + j * cell + 1}" y="{T + i * cell + 1}" width="{cell - 2}" height="{cell - 2}" '
                f'rx="3" fill="{fill}" data-tip="{_tip(f"{rl} · {col_labels[j]}", fmt_num(v, unit))}" tabindex="0"/>'
            )
    svg = (
        f'<svg viewBox="0 0 {W} {H}" style="max-width:{W}px" role="img" '
        f'aria-label="{escape(title, quote=True)}">{"".join(out)}</svg>'
    )
    scale = (
        '<div class="viz-legend">'
        + "".join(
            f'<span style="--k:var(--viz-seq{k})">{"low" if k == 1 else "high" if k == 6 else ""}</span>'
            for k in range(1, 7)
        )
        + f'<span style="--k:var(--viz-track)">no data</span> max {escape(fmt_num(vmax, unit))}</div>'
    )
    table = _table(
        ["", *col_labels],
        [
            [
                rl,
                *[
                    fmt_num(
                        matrix[i][j]
                        if i < len(matrix) and j < len(matrix[i])
                        else None,
                        unit,
                    )
                    for j in range(len(col_labels))
                ],
            ]
            for i, rl in enumerate(row_labels)
        ],
    )
    return _figure(title, svg + scale, note=note, table=table)


def diverging_bars(
    title: str,
    items: Sequence[tuple[str, float]],
    *,
    unit: str = "",
    note: str = "",
    pos_label: str = "above",
    neg_label: str = "below",
    positive_is_good: bool = True,
) -> str:
    """Signed deltas around zero: one pole each side, neutral axis in the middle."""
    items = [(n, float(v or 0)) for n, v in items]
    W, L, rowh, bh = 880, 150, 24, 14
    H = rowh * len(items) + 22
    vmax = max((abs(_num(v)) for _, v in items), default=1) or 1
    mid = L + (W - L) / 2
    half = (W - L) / 2 - 50
    pos = "var(--viz-div-pos)" if positive_is_good else "var(--viz-div-neg)"
    neg = "var(--viz-div-neg)" if positive_is_good else "var(--viz-div-pos)"
    out = []
    for i, (name, v) in enumerate(items):
        y = 4 + i * rowh
        if not _finite(v):
            tip = f'data-tip="{_tip(name, "unknown")}" tabindex="0"'
            out.append(
                f'<text x="{L - 8}" y="{y + bh - 2}" text-anchor="end">{escape(name[:24])}</text>'
                f"{_unknown_hbar(mid, y, bh, tip)}"
                f'<text class="viz-val" x="{mid + UNKNOWN_HBAR_W + 5:.1f}" y="{y + bh - 2}">—</text>'
            )
            continue
        w = half * abs(v) / vmax
        if v >= 0:
            d = _hbar_path(mid, y, max(w, 0.5), bh)
            tx, anchor = mid + w + 5, "start"
        else:
            d = (
                f"M{mid:.1f},{y}H{mid - w + 4:.1f}Q{mid - w:.1f},{y} {mid - w:.1f},{y + 4}"
                f"V{y + bh - 4}Q{mid - w:.1f},{y + bh} {mid - w + 4:.1f},{y + bh}H{mid:.1f}Z"
                if w > 4
                else f"M{mid:.1f},{y}h{-max(w, 0.5):.1f}v{bh}h{max(w, 0.5):.1f}Z"
            )
            tx, anchor = mid - w - 5, "end"
        sign = "+" if v > 0 else ""
        out.append(
            f'<text x="{L - 8}" y="{y + bh - 2}" text-anchor="end">{escape(name[:24])}</text>'
            f'<path d="{d}" fill="{pos if v >= 0 else neg}" data-tip="{_tip(name, sign + fmt_num(v, unit))}" tabindex="0"/>'
            f'<text class="viz-val" x="{tx:.1f}" y="{y + bh - 2}" text-anchor="{anchor}">{escape(sign + fmt_num(v, unit))}</text>'
        )
    out.append(f'<line class="viz-axis" x1="{mid}" x2="{mid}" y1="0" y2="{H - 18}"/>')
    out.append(
        f'<text x="{mid - 6}" y="{H - 4}" text-anchor="end">← {escape(neg_label)}</text>'
    )
    out.append(f'<text x="{mid + 6}" y="{H - 4}">{escape(pos_label)} →</text>')
    # Capped at its natural width: a few short rows stretched across a wide
    # page scaled the labels ~1.5x and pushed names far from their bars.
    svg = (
        f'<svg viewBox="0 0 {W} {H}" style="max-width:{W}px" role="img" '
        f'aria-label="{escape(title, quote=True)}">{"".join(out)}</svg>'
    )
    return _figure(
        title,
        svg,
        note=note,
        table=_table(["", "Delta"], [[n, fmt_num(v, unit)] for n, v in items]),
    )


def dumbbell(
    title: str,
    items: Sequence[tuple[str, float | None, float | None]],
    *,
    unit: str = "",
    note: str = "",
    before_label: str = "before",
    after_label: str = "after",
) -> str:
    """Before -> after per item: a light dot, a dark dot, a connecting rule."""
    clean_items = [
        (
            name,
            float(a) if a is not None and _finite(a) else None,
            float(b) if b is not None and _finite(b) else None,
        )
        for name, a, b in items
    ]
    W, L, R, rowh = 880, 150, 60, 24
    H = rowh * len(clean_items) + 24
    vals = [v for _, a, b in clean_items for v in (a, b) if v is not None]
    # Include zero so a negative before/after value stays inside the viewBox
    # instead of being drawn left of the axis.
    if vals and min(vals) < 0:
        vmin, vmax, ticks = _axis_span(min(vals), max(vals))
    else:
        vmin, vmax, ticks = 0.0, _nice_max(max(vals) if vals else 1), None
    ticks = ticks if ticks is not None else _ticks(vmax)
    span = (vmax - vmin) or 1.0

    def x(v: float) -> float:
        return L + (W - L - R) * ((v - vmin) / span)

    out = []
    for t in ticks:
        out.append(
            f'<line class="viz-grid" x1="{x(t):.1f}" x2="{x(t):.1f}" y1="0" y2="{H - 20}"/>'
        )
        out.append(
            f'<text x="{x(t):.1f}" y="{H - 6}" text-anchor="middle">{escape(fmt_num(t, unit))}</text>'
        )
    for i, (name, a, b) in enumerate(clean_items):
        y = 12 + i * rowh
        out.append(
            f'<text x="{L - 8}" y="{y + 4}" text-anchor="end">{escape(name[:24])}</text>'
        )
        if a is not None and b is not None:
            out.append(
                f'<line x1="{x(a):.1f}" x2="{x(b):.1f}" y1="{y}" y2="{y}" stroke="var(--viz-deemph)" stroke-width="2"/>'
            )
        tip = _tip(
            name,
            f"{before_label}: {fmt_num(a, unit)}",
            f"{after_label}: {fmt_num(b, unit)}",
        )
        for v, col in ((a, "var(--viz-seq3)"), (b, "var(--s1)")):
            if v is not None:
                out.append(
                    f'<circle cx="{x(v):.1f}" cy="{y}" r="5" fill="{col}" stroke="var(--viz-surface)" '
                    f'stroke-width="2" data-tip="{tip}" tabindex="0"/>'
                )
    svg = f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title, quote=True)}">{"".join(out)}</svg>'
    legend = (
        f'<div class="viz-legend"><span style="--k:var(--viz-seq3)">{escape(before_label)}</span>'
        f'<span style="--k:var(--s1)">{escape(after_label)}</span></div>'
    )
    table = _table(
        ["", before_label, after_label],
        [[n, fmt_num(a, unit), fmt_num(b, unit)] for n, a, b in clean_items],
    )
    return _figure(title, svg + legend, note=note, table=table)


def waterfall(
    title: str,
    steps: Sequence[tuple[str, float | None]],
    *,
    unit: str = "",
    note: str = "",
    total_label: str = "Total",
) -> str:
    """A total built step by step: floating increments, then the total column.
    A step whose value is None is drawn as an unknown (hatched outline) and
    stops the running total from claiming to be complete. Unknown signed steps
    leave a known subtotal, not a lower bound on the final total."""
    clean_steps = [
        (name, float(v) if v is not None and _finite(v) else None) for name, v in steps
    ]
    W, H, L, R, T, B = 880, 200, 48, 8, 16, 176
    running = 0.0
    known = True
    tops = []
    for _, v in clean_steps:
        if v is None:
            known = False
            tops.append(running)
        else:
            running += v
            tops.append(running)
    span_vals = (tops + [running]) if tops else [1.0]
    if min(span_vals) < 0:
        vmin, vmax, ticks = _axis_span(min(span_vals), max(span_vals))
    else:
        vmin, vmax, ticks = 0.0, _nice_max(max(span_vals)), None
    axis_span = (vmax - vmin) or 1.0
    slot = (W - L - R) / (len(clean_steps) + 1)
    bw = min(48.0, slot * 0.6)
    view_top = 0
    out = [
        _y_axis(vmax, T, B, L, W - R, unit)
        if ticks is None
        else _y_axis_range(vmin, vmax, ticks, T, B, L, W - R, unit)
    ]
    base = 0.0
    complete = True

    def y(v: float) -> float:
        return B - (B - T) * ((v - vmin) / axis_span)

    xs = []
    for i, (name, v) in enumerate(clean_steps):
        cx = L + slot * (i + 0.5)
        xs.append(cx)
        if v is None:
            complete = False
            out.append(
                f'<rect x="{cx - bw / 2:.1f}" y="{T}" width="{bw:.1f}" height="{max(y(base) - T, 1.0):.1f}" rx="4" '
                f'fill="none" stroke="var(--viz-ink2)" stroke-dasharray="4 3" data-tip="{_tip(name, "unknown")}" tabindex="0"/>'
                f'<text class="viz-val" x="{cx:.1f}" y="{T + 14}" text-anchor="middle">?</text>'
            )
            continue
        # A negative step's bar hangs below its base, so take the screen-space
        # top/bottom from the ordered values rather than assuming an increase.
        y_top, y_bot = y(max(base, base + v)), y(min(base, base + v))
        sign = "+" if i and v > 0 else ""
        label_y = y_top - 4 if v >= 0 else y_bot + 12
        running_label = "running" if complete else "known subtotal"
        out.append(
            f'<path d="{_bar_path(cx - bw / 2, y_top, bw, max(y_bot - y_top, 1), up=v >= 0)}" fill="var(--s1)" '
            f'data-tip="{_tip(name, sign + fmt_num(v, unit), f"{running_label} {fmt_num(base + v, unit)}")}" tabindex="0"/>'
            f'<text class="viz-val" x="{cx:.1f}" y="{label_y:.1f}" text-anchor="middle">{escape(sign + fmt_num(v, unit))}</text>'
        )
        if i + 1 < len(clean_steps):
            nx = L + slot * (i + 1.5)
            out.append(
                f'<line x1="{cx + bw / 2:.1f}" x2="{nx - bw / 2:.1f}" y1="{y(base + v):.1f}" y2="{y(base + v):.1f}" class="viz-axis"/>'
            )
        base += v
    cx = L + slot * (len(clean_steps) + 0.5)
    xs.append(cx)
    label = total_label + ("" if known else " (known part)")
    tot_top, tot_bot = y(max(running, 0.0)), y(min(running, 0.0))
    tot_label_y = tot_top - 4 if running >= 0 else tot_bot + 12
    total_value = escape(fmt_num(running, unit))
    if not known:
        if len("Known: " + fmt_num(running, unit)) * 6 > slot:
            # Keep both lines outside the bar, above positive totals and below
            # negative totals. Extra footer space separates them from x labels.
            H += 24
            view_top = -16
            qualifier_offset = -12 if running >= 0 else 0
            total_value = (
                f'<tspan x="{cx:.1f}" dy="{qualifier_offset}">Known: </tspan>'
                f'<tspan x="{cx:.1f}" dy="12">{total_value}</tspan>'
            )
        else:
            total_value = "Known: " + total_value
    out.append(
        f'<path d="{_bar_path(cx - bw / 2, tot_top, bw, max(tot_bot - tot_top, 1), up=running >= 0)}" fill="var(--viz-ink2)" '
        f'data-tip="{_tip(label, fmt_num(running, unit))}" tabindex="0"/>'
        f'<text class="viz-val" x="{cx:.1f}" y="{tot_label_y:.1f}" text-anchor="middle">{total_value}</text>'
    )
    out.append(
        _x_labels([n for n, _ in clean_steps] + [total_label], xs, H - 6, max_labels=20)
    )
    svg = f'<svg viewBox="0 {view_top} {W} {H - view_top}" role="img" aria-label="{escape(title, quote=True)}">{"".join(out)}</svg>'
    rows = []
    acc = 0.0
    complete = True
    for name, v in clean_steps:
        if v is not None:
            acc += v
        else:
            complete = False
        subtotal = ("" if complete else "Known: ") + fmt_num(acc, unit)
        rows.append([name, fmt_num(v, unit), subtotal])
    table = _table(["Step", "Adds", "Running"], rows)
    return _figure(title, svg, note=note, table=table)


def dot_timeline(
    title: str,
    items: Sequence[dict],
    *,
    note: str = "",
    horizon_days: float = 60,
    warn_days: float | None = None,
    crit_days: float | None = None,
) -> str:
    """Recency per item: one dot per item at its age (days since last activity),
    'now' on the left. Item: name, age_days (None = never/unknown), detail.
    Optional thresholds shade the late zones; the age figure is always printed."""
    W, L, R, rowh = 880, 170, 60, 22
    H = rowh * len(items) + 26
    span = W - L - R
    scale = math.log1p(max(horizon_days, 1.0))

    def x(days: float) -> float:
        return L + span * min(math.log1p(max(days, 0)) / scale, 1.0)

    out = []
    ticks: dict[float, str] = {
        0: "now",
        1: "1d",
        7: "1w",
        30: "1mo",
        horizon_days: f"{horizon_days:.0f}d+",
    }
    # Labels are placed greedily in priority order: the axis anchors first (they
    # define the scale and cannot be inferred from the shading), then band
    # edges, then the standard ticks. A label landing within 28px of one
    # already placed gives way, so no two labels overlap — including
    # edge-vs-edge and edge-vs-anchor. A dropped edge is still visible as its
    # shaded band.
    edges = [d for d in (warn_days, crit_days) if d is not None and d <= horizon_days]
    placed: dict[float, str] = {}
    for d in [0, horizon_days, *edges, 1, 7, 30]:
        if d > horizon_days or d in placed:
            continue
        if any(abs(x(d) - x(p)) < 28 for p in placed):
            continue
        placed[d] = ticks.get(d, f"{d:g}d")
    for d, lab in sorted(placed.items()):
        out.append(
            f'<line class="viz-grid" x1="{x(d):.1f}" x2="{x(d):.1f}" y1="0" y2="{H - 20}"/>'
        )
        out.append(
            f'<text x="{x(d):.1f}" y="{H - 6}" text-anchor="middle">{lab}</text>'
        )
    if warn_days is not None:
        x2 = x(crit_days) if crit_days is not None else W - R
        out.append(
            f'<rect x="{x(warn_days):.1f}" y="0" width="{x2 - x(warn_days):.1f}" height="{H - 20}" fill="var(--viz-warn)" opacity="0.08"/>'
        )
    if crit_days is not None:
        out.append(
            f'<rect x="{x(crit_days):.1f}" y="0" width="{W - R - x(crit_days):.1f}" height="{H - 20}" fill="var(--viz-crit)" opacity="0.08"/>'
        )
    for i, it in enumerate(items):
        y = 12 + i * rowh
        age = it.get("age_days")
        name = str(it.get("name"))
        out.append(
            f'<text x="{L - 8}" y="{y + 4}" text-anchor="end">{escape(name[:28])}</text>'
        )
        if age is None:
            out.append(f'<text x="{L + 4}" y="{y + 4}">no data</text>')
            continue
        late = crit_days is not None and age >= crit_days
        color = (
            "var(--viz-crit)"
            if late
            else "var(--viz-warn)"
            if warn_days is not None and age >= warn_days
            else "var(--s1)"
        )
        agetxt = f"{age * 24:.0f}h" if age < 1 else f"{age:.0f}d"
        out.append(
            f'<line x1="{L}" x2="{x(age):.1f}" y1="{y}" y2="{y}" stroke="var(--viz-track)" stroke-width="2"/>'
            f'<circle cx="{x(age):.1f}" cy="{y}" r="5" fill="{color}" stroke="var(--viz-surface)" stroke-width="2" '
            f'data-tip="{_tip(name, f"{agetxt} ago", str(it.get("detail", "")))}" tabindex="0"/>'
            f'<text class="viz-val" x="{x(age) + 9:.1f}" y="{y + 4}">{agetxt}</text>'
        )
    svg = f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title, quote=True)}">{"".join(out)}</svg>'
    table = _table(
        ["", "Days since", "Detail"],
        [
            [
                str(it.get("name")),
                "—" if it.get("age_days") is None else f"{it['age_days']:.1f}",
                str(it.get("detail", "")),
            ]
            for it in items
        ],
    )
    return _figure(title, svg, note=note, table=table)


def small_multiples(
    title: str,
    cells: Sequence[dict],
    *,
    note: str = "",
    unit: str = "",
) -> str:
    """A grid of tiny sparklines. Cell: name, values (list), latest (optional)."""
    out = []
    for c in cells:
        vals = c.get("values") or []
        latest = c.get("latest")
        if latest is None:
            latest = next((v for v in reversed(vals) if v is not None), None)
        out.append(
            f'<div class="cell"><div>{escape(str(c.get("name")))} <b>{escape(fmt_num(latest, unit))}</b></div>'
            f"{sparkline(vals, width=150, height=30)}</div>"
        )
    body = f'<div class="viz-multiples">{"".join(out)}</div>'
    table = _table(
        ["", "Latest", "Points"],
        [
            [
                str(c.get("name")),
                fmt_num(
                    c.get("latest")
                    if c.get("latest") is not None
                    else next(
                        (v for v in reversed(c.get("values") or []) if v is not None),
                        None,
                    ),
                    unit,
                ),
                len(c.get("values") or []),
            ]
            for c in cells
        ],
    )
    return _figure(title, body, note=note, table=table)


def stacked_area(
    title: str,
    labels: Sequence[str],
    series: Sequence[tuple[str, Sequence[float | None]]],
    *,
    unit: str = "",
    note: str = "",
    height: int = 200,
) -> str:
    """Allocation over time on a flat baseline (the readable streamgraph).

    Layers stack bottom-up in series order. A period where any layer is
    missing breaks the area into runs, so a gap is never bridged or read as a
    zero contribution; the tooltip and table show "—" for that period.
    """
    series = list(series)[:MAX_SERIES]
    W, H, L, R, T, B = 880, height, 48, 16, 12, height - 24
    n = len(labels)
    cum = [[0.0] * n]
    for _, vs in series:
        prev = cum[-1]
        cum.append([prev[i] + _num(vs[i] if i < len(vs) else None) for i in range(n)])
    vmax = _nice_max(max(cum[-1]) if n else 1)
    xs = [L + (W - L - R) * i / max(n - 1, 1) for i in range(n)]

    def y(v: float) -> float:
        return B - (B - T) * v / vmax

    parts = [_y_axis(vmax, T, B, L, W - R, unit)]
    # A period is present only when every layer has a finite value; any gap
    # breaks the area into runs instead of being bridged or dipped to zero.
    present = [
        all(i < len(vs) and _finite(vs[i]) for _, vs in series) for i in range(n)
    ]
    runs: list[list[int]] = []
    for i in range(n):
        if present[i]:
            if runs and runs[-1][-1] == i - 1:
                runs[-1].append(i)
            else:
                runs.append([i])
    for si in range(len(series)):
        for run in runs:
            top = [(xs[i], y(cum[si + 1][i])) for i in run]
            bot = [(xs[i], y(cum[si][i])) for i in reversed(run)]
            if len(run) == 1:
                x0 = xs[run[0]]
                top = [(x0 - 2, top[0][1]), (x0 + 2, top[0][1])]
                bot = [(x0 + 2, bot[0][1]), (x0 - 2, bot[0][1])]
            d = "M" + " L".join(f"{px:.1f},{py:.1f}" for px, py in top + bot) + "Z"
            parts.append(f'<path d="{d}" fill="{_color(si)}" opacity="0.85"/>')
            line = "M" + " L".join(f"{px:.1f},{py:.1f}" for px, py in top)
            parts.append(
                f'<path d="{line}" fill="none" stroke="var(--viz-surface)" stroke-width="1.5"/>'
            )
    parts.append(_x_labels(labels, xs, H - 6))
    parts.append(
        f'<line class="viz-hair" x1="0" x2="0" y1="{T}" y2="{B}" stroke="var(--viz-ink)" '
        'stroke-width="1" style="display:none"/>'
    )
    rows = []
    for i, lab in enumerate(labels):
        lines = [lab]
        for name, vs in reversed(series):
            lines.append(f"{fmt_num(vs[i] if i < len(vs) else None, unit)}  {name}")
        lines.append(f"{fmt_num(cum[-1][i] if present[i] else None, unit)}  total")
        rows.append("\n".join(lines))
    svg = (
        f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title, quote=True)}" '
        f"data-xs='{escape(json.dumps([round(x, 1) for x in xs]), quote=True)}' "
        f"data-rows='{escape(json.dumps(rows), quote=True)}'>{''.join(parts)}</svg>"
    )
    table = _table(
        ["", *[nm for nm, _ in series], "Total"],
        [
            [
                lab,
                *[fmt_num(vs[i] if i < len(vs) else None, unit) for _, vs in series],
                fmt_num(cum[-1][i] if present[i] else None, unit),
            ]
            for i, lab in enumerate(labels)
        ],
    )
    return _figure(
        title, svg + _legend([nm for nm, _ in series]), note=note, table=table
    )


def horizon_chart(
    title: str,
    labels: Sequence[str],
    rows: Sequence[tuple[str, Sequence[float | None]]],
    *,
    unit: str = "",
    note: str = "",
    bands: int = 3,
    row_height: int = 22,
) -> str:
    """Many series in tight rows: each value folds into ``bands`` stacked
    layers of one sequential hue, so darker/brighter = higher. All rows share
    one scale (the max across rows), so rows are comparable. Gaps stay empty."""
    W, L, R = 880, 130, 8
    n = len(labels)
    vals = [
        float(v)
        for _, vs in rows
        for v in vs
        if v is not None and math.isfinite(float(v))
    ]
    vmax = max(vals) if vals else 1.0
    band = (vmax / bands) or 1.0
    xs = [L + (W - L - R) * i / max(n - 1, 1) for i in range(n)]
    H = row_height * len(rows) + 18
    levels = (
        [2, 4, 6]
        if bands == 3
        else [min(6, 1 + round(5 * (b + 1) / bands)) for b in range(bands)]
    )
    out = []
    for ri, (name, vs) in enumerate(rows):
        y0 = ri * row_height
        base = y0 + row_height - 1
        out.append(
            f'<rect x="{L}" y="{y0}" width="{W - L - R}" height="{row_height - 1}" fill="var(--viz-track)" opacity="0.5"/>'
        )
        for b in range(bands):
            pts = []
            for i in range(n):
                v = vs[i] if i < len(vs) else None
                part = (
                    0.0 if not _finite(v) else min(max(float(v) - b * band, 0.0), band)  # type: ignore[arg-type]
                )
                pts.append((xs[i], base - (row_height - 2) * part / band))
            if all(py >= base - 0.01 for _, py in pts):
                continue
            d = (
                f"M{xs[0]:.1f},{base} L"
                + " L".join(f"{px:.1f},{py:.1f}" for px, py in pts)
                + f" L{xs[-1]:.1f},{base}Z"
            )
            out.append(f'<path d="{d}" fill="var(--viz-seq{levels[b]})"/>')
        peak = max((v for v in vs if v is not None), default=None)
        out.append(
            f'<text x="{L - 6}" y="{y0 + row_height / 2 + 4:.1f}" text-anchor="end">{escape(name[:20])}</text>'
        )
        tip_rows = "\n".join(
            f"{labels[i]}: {fmt_num(vs[i], unit)}"
            for i in range(max(0, n - 6), n)
            if i < len(vs)
        )
        out.append(
            f'<rect x="{L}" y="{y0}" width="{W - L - R}" height="{row_height - 1}" fill="transparent" '
            f'data-tip="{_tip(name, f"peak {fmt_num(peak, unit)}", "latest:", tip_rows)}" tabindex="0"/>'
        )
    out.append(_x_labels(labels, xs, H - 4))
    svg = f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title, quote=True)}">{"".join(out)}</svg>'
    key = (
        '<div class="viz-legend">'
        + "".join(
            f'<span style="--k:var(--viz-seq{lv})">{escape(fmt_num(band * (b + 1), unit))}</span>'
            for b, lv in enumerate(levels)
        )
        + '<span style="--k:transparent">band tops (shared scale)</span></div>'
    )
    table = _table(
        ["", *labels], [[nm, *[fmt_num(v, unit) for v in vs]] for nm, vs in rows]
    )
    return _figure(title, svg + key, note=note, table=table)


def ridgeline(
    title: str,
    groups: Sequence[tuple[str, Sequence[float]]],
    *,
    unit: str = "",
    note: str = "",
    bins: int = 24,
    lo: float | None = None,
    hi: float | None = None,
    sort_by_median: bool = True,
) -> str:
    """Distributions compared across groups: one smoothed histogram per row on
    a shared x scale, overlapping slightly; a tick marks each row's median."""
    clean: list[tuple[str, list[float]]] = [
        (n, [float(v) for v in vs if _finite(v)]) for n, vs in groups
    ]
    groups = [(n, vs) for n, vs in clean if vs]
    if not groups:
        return _figure(title, "<p>no data</p>")

    def median(vs: Sequence[float]) -> float:
        s = sorted(vs)
        m = len(s) // 2
        return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2

    if sort_by_median:
        groups.sort(key=lambda g: median(g[1]))
    all_v = [v for _, vs in groups for v in vs]
    lo = min(all_v) if lo is None or not _finite(lo) else lo
    hi = max(all_v) if hi is None or not _finite(hi) else hi
    span = (hi - lo) or 1.0
    W, L, R, rowh, peak_h = 880, 140, 16, 26, 40
    H = rowh * len(groups) + peak_h + 20
    out = []

    def x(v: float) -> float:
        return L + (W - L - R) * (v - lo) / span

    for t in range(5):
        tv = lo + span * t / 4
        out.append(
            f'<line class="viz-grid" x1="{x(tv):.1f}" x2="{x(tv):.1f}" y1="0" y2="{H - 18}"/>'
        )
        out.append(
            f'<text x="{x(tv):.1f}" y="{H - 4}" text-anchor="middle">{escape(fmt_num(tv, unit))}</text>'
        )
    for gi, (name, vs) in enumerate(groups):
        counts = [0.0] * bins
        for v in vs:
            k = min(bins - 1, max(0, int((v - lo) / span * bins)))
            counts[k] += 1
        smooth = [
            (counts[max(i - 1, 0)] + 2 * counts[i] + counts[min(i + 1, bins - 1)]) / 4
            for i in range(bins)
        ]
        top = max(smooth) or 1.0
        base = peak_h + gi * rowh
        pts = [
            (x(lo + span * (i + 0.5) / bins), base - peak_h * s / top)
            for i, s in enumerate(smooth)
        ]
        d = (
            f"M{x(lo):.1f},{base} L"
            + " L".join(f"{px:.1f},{py:.1f}" for px, py in pts)
            + f" L{x(hi):.1f},{base}Z"
        )
        med = median(vs)
        out.append(
            f'<path d="{d}" fill="var(--s1)" fill-opacity="0.22" stroke="var(--s1)" stroke-width="1.5" '
            f'stroke-linejoin="round" data-tip="{_tip(name, f"n={len(vs)}", f"median {fmt_num(med, unit)}", f"range {fmt_num(min(vs), unit)}–{fmt_num(max(vs), unit)}")}" tabindex="0"/>'
            f'<circle cx="{x(med):.1f}" cy="{base}" r="3.5" fill="var(--viz-ink)" stroke="var(--viz-surface)" stroke-width="2"/>'
            f'<line class="viz-axis" x1="{L}" x2="{W - R}" y1="{base}" y2="{base}"/>'
            f'<text x="{L - 6}" y="{base - 2}" text-anchor="end">{escape(name[:20])}</text>'
        )
    svg = f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{escape(title, quote=True)}">{"".join(out)}</svg>'
    table = _table(
        ["", "n", "median", "min", "max"],
        [
            [
                nm,
                len(vs),
                fmt_num(median(vs), unit),
                fmt_num(min(vs), unit),
                fmt_num(max(vs), unit),
            ]
            for nm, vs in groups
        ],
    )
    return _figure(title, svg, note=note, table=table)
