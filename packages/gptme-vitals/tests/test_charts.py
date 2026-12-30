"""Tests for gptme_vitals.charts: structure, escaping, gaps, stdlib-only contract."""

from __future__ import annotations

import re

import pytest
from gptme_vitals import charts as c

DAYS = [f"11-{d:02d}" for d in range(1, 15)]


def _assert_figure(html: str) -> None:
    assert html.startswith('<figure class="viz">') or html.startswith('<div class="viz')
    assert html.count("<svg") == html.count("</svg>")


@pytest.mark.parametrize(
    "html",
    [
        c.line_chart(
            "t", DAYS, [("a", list(range(14))), ("b", [None] * 3 + list(range(11)))]
        ),
        c.area_chart("t", DAYS, [1.5] * 14, unit="$"),
        c.stacked_columns("t", DAYS, [("x", [1] * 14), ("y", [2] * 14)]),
        c.column_chart("t", DAYS, list(range(14)), highlight_last=True),
        c.ranked_bars("t", [("a", 3), ("b", 1)]),
        c.segmented_bar("t", [("a", 3), ("b", 1)]),
        c.heatmap("t", ["r1", "r2"], ["c1", "c2"], [[1, None], [0, 4]]),
        c.diverging_bars("t", [("a", 3), ("b", -2)]),
        c.dumbbell("t", [("a", 1, 2), ("b", None, 3)]),
        c.waterfall("t", [("a", 10), ("b", 5), ("c", None)]),
        c.dot_timeline(
            "t", [{"name": "a", "age_days": 2}, {"name": "b", "age_days": None}]
        ),
        c.small_multiples("t", [{"name": "a", "values": [1, 2, 3]}]),
    ],
)
def test_every_form_renders_a_figure_with_table_view(html: str) -> None:
    _assert_figure(html)
    assert "Table view" in html


def test_stat_tiles_and_meters_render() -> None:
    tiles = c.stat_tiles(
        [
            {
                "label": "Cost",
                "value": "$1",
                "delta": "+1",
                "good": False,
                "trend": [1, 2],
            }
        ]
    )
    assert 'class="dlt bad"' in tiles and "<svg" in tiles
    meters = c.meter_list(
        "q",
        [
            {"name": "bob", "ratio": 0.97, "figure": "97%"},
            {"name": "x", "ratio": None, "figure": "?"},
        ],
    )
    assert "var(--viz-crit)" in meters and "97%" in meters
    assert "Table view" in meters


def test_labels_are_escaped_everywhere() -> None:
    evil = '<script>alert("x")</script>'
    for html in (
        c.ranked_bars(evil, [(evil, 1)]),
        c.line_chart(evil, [evil, "b"], [(evil, [1, 2])]),
        c.dot_timeline(evil, [{"name": evil, "age_days": 1, "detail": evil}]),
        c.stat_tiles([{"label": evil, "value": evil}]),
    ):
        assert "<script>" not in html


def test_legend_only_for_two_or_more_series() -> None:
    assert "viz-legend" not in c.line_chart("t", DAYS, [("a", [1] * 14)])
    assert "viz-legend" in c.line_chart("t", DAYS, [("a", [1] * 14), ("b", [2] * 14)])


def test_series_cap_never_cycles_hues() -> None:
    many = [(f"s{i}", [1] * 14) for i in range(9)]
    html = c.line_chart("t", DAYS, many)
    assert "var(--s7)" not in html and "s8" not in re.findall(
        r"<span[^>]*>(s\d)</span>", html
    )


def test_ranked_bars_folds_tail_into_other() -> None:
    html = c.ranked_bars("t", [(f"k{i}", 20 - i) for i in range(20)], limit=5)
    assert "Other (16)" in html


def _waterfall_total_label(html: str) -> str:
    labels = re.findall(r'<text class="viz-val"[^>]*>(.*?)</text>', html)
    return re.sub(r"<[^>]+>", "", labels[-1])


@pytest.mark.parametrize("step", [100, -100])
def test_waterfall_dense_unknown_total_wraps_qualifier(step) -> None:
    html = c.waterfall(
        "t", [("unknown", None)] + [(str(i), step) for i in range(15)], unit="$"
    )
    assert _waterfall_total_label(html) == f"Known: {c.fmt_num(15 * step, '$')}"
    qualifier_offset = -12 if step > 0 else 0
    assert f'dy="{qualifier_offset}">Known: </tspan>' in html
    assert f'dy="12">{c.fmt_num(15 * step, "$")}</tspan>' in html
    # The upper tspan can land at baseline zero; include its glyphs in the SVG.
    assert 'viewBox="0 -16 880 240"' in html


def test_waterfall_unknown_step_labels_known_subtotal_without_a_bound() -> None:
    html = c.waterfall("t", [("a", 10), ("b", None)])
    assert _waterfall_total_label(html) == "Known: 10" and "unknown" in html
    assert "Total (known part)" in html
    assert "≥" not in html


@pytest.mark.parametrize("gross", [100, -100, 0])
def test_waterfall_unknown_signed_step_cannot_claim_a_lower_bound(gross) -> None:
    partial = c.waterfall("Net revenue", [("gross", gross), ("refund", None)], unit="$")
    complete = c.waterfall(
        "Net revenue", [("gross", gross), ("refund", -200)], unit="$"
    )
    assert _waterfall_total_label(partial) == f"Known: {c.fmt_num(gross, '$')}"
    assert "≥" not in partial
    complete_labels = re.findall(r'<text class="viz-val"[^>]*>([^<]*)</text>', complete)
    assert complete_labels[-1] == c.fmt_num(gross - 200, "$")
    assert "Known:" not in complete
    assert "known part" not in complete


def test_waterfall_table_marks_running_subtotals_after_unknown_step() -> None:
    html = c.waterfall("t", [("a", 100), ("b", None), ("c", -30)], unit="$")
    assert "<tr><td>a</td><td>$100</td><td>$100</td></tr>" in html
    assert "<tr><td>b</td><td>—</td><td>Known: $100</td></tr>" in html
    assert "<tr><td>c</td><td>-$30</td><td>Known: $70</td></tr>" in html
    assert "running $100" in html
    assert "known subtotal $70" in html
    assert "running $70" not in html


def test_waterfall_all_unknown_steps_do_not_claim_a_zero_total() -> None:
    html = c.waterfall("t", [("a", None), ("b", None)])
    assert _waterfall_total_label(html) == "Known: 0"
    assert "≥" not in html


def test_axis_ticks_are_round() -> None:
    for raw in (0.96, 7.7, 25, 62.8, 114, 1248):
        vmax = c._nice_max(raw)
        assert vmax >= raw
        for t in c._ticks(vmax):
            assert float(f"{t:.6g}") == t


def test_fmt_num_compacts_and_prefixes_dollars() -> None:
    assert c.fmt_num(1284) == "1,284"
    assert c.fmt_num(12900) == "12.9K"
    assert c.fmt_num(4_200_000, "$") == "$4.2M"
    assert c.fmt_num(-5, "$") == "-$5"
    assert c.fmt_num(None) == "—"


def test_new_forms_render_with_gaps_and_table_views() -> None:
    labels = ["a", "b", "c"]
    for html in (
        c.stacked_area("t", labels, [("x", [1, None, 2]), ("y", [2, 2, 2])]),
        c.horizon_chart("t", labels, [("r1", [1, None, 5]), ("r2", [0, 0, 0])]),
        c.ridgeline("t", [("g1", [0.1, 0.2, 0.3]), ("g2", [0.5, 0.6])]),
    ):
        _assert_figure(html)
        assert "Table view" in html
    assert "no data" in c.ridgeline("t", [("g", [])])


def test_stacked_area_breaks_at_fully_missing_periods() -> None:
    html = c.stacked_area(
        "t", ["a", "b", "c", "d"], [("x", [1, None, 2, 3]), ("y", [1, None, 1, 1])]
    )
    # two runs (a) and (c,d) per series -> 2 series x 2 runs fill paths
    assert html.count('opacity="0.85"') == 4


def test_stacked_area_missing_period_total_is_gap_not_zero() -> None:
    html = c.stacked_area(
        "t", ["a", "b", "c"], [("x", [1, None, 2]), ("y", [2, None, 2])]
    )
    # period b is fully missing: layers and Total must be em-dash, never 0
    assert "<td>b</td><td>—</td><td>—</td><td>—</td>" in html
    assert "<td>b</td><td>—</td><td>—</td><td>0</td>" not in html
    assert "<td>a</td><td>1</td><td>2</td><td>3</td>" in html
    # tooltip is json.dumps'd into data-rows (ensure_ascii), so the dash is \u2014
    assert r"\u2014  total" in html
    assert r"0  total" not in html


def test_charts_module_imports_only_stdlib() -> None:
    import ast
    import sys
    from pathlib import Path

    tree = ast.parse(Path(c.__file__).read_text(encoding="utf-8"))
    modules = {
        (n.module or "").split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom)
    } | {
        a.name.split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Import)
        for a in n.names
    }
    assert modules <= set(sys.stdlib_module_names) | {"__future__"}


def test_chart_css_follows_os_theme_only_when_asked() -> None:
    assert "prefers-color-scheme" in c.chart_css(follow_os_theme=True)
    assert "prefers-color-scheme" not in c.chart_css(follow_os_theme=False)
    assert c.CHART_CSS == c.chart_css(follow_os_theme=True)
    # Ink and surfaces come from the page tokens, not hard-coded colours.
    for token in ("var(--text", "var(--dim", "var(--card-bg"):
        assert token in c.CHART_CSS


def test_waterfall_negative_step_is_a_visible_signed_bar() -> None:
    html = c.waterfall("t", [("gross", 100), ("refunds", -30)])
    assert "+-" not in html
    assert "-30" in html
    # The refunds bar spans 100 -> 70, so its screen height must not collapse
    # to the 1px floor that the pre-fix code clamped it to. The first s1 path
    # is the gross step; the second is refunds.
    paths = re.findall(r'<path d="(M[^"]+)" fill="var\(--s1\)"', html)
    assert len(paths) == 2
    ys = [float(y) for _, y in re.findall(r"(-?\d+\.\d+),(-?\d+\.\d+)", paths[1])]
    assert max(ys) - min(ys) >= 20
    assert max(ys) - min(ys) <= 60


def test_line_chart_negative_values_stay_inside_the_viewbox() -> None:
    html = c.line_chart("t", ["a", "b", "c"], [("s", [-5, -2, 3])], height=200)
    d = re.search(r'<path d="(M[^"]+)" fill="none"', html)
    assert d is not None
    ys = [float(y) for _, y in re.findall(r"(-?\d+\.\d+),(-?\d+\.\d+)", d.group(1))]
    assert ys and min(ys) >= 0 and max(ys) <= 200
    # Negative ticks are drawn, so the axis describes the whole domain.
    assert "-4" in html or "-6" in html


def test_heatmap_distinguishes_measured_zero_from_missing() -> None:
    html = c.heatmap("t", ["r"], ["c0", "c1"], [[0, None]])
    assert html.count('fill="var(--viz-track)"') == 1
    assert "var(--viz-seq1)" in html
    assert "<td>0</td>" in html and "<td>—</td>" in html
    assert "no data" in html


def test_line_chart_clips_a_series_longer_than_its_labels() -> None:
    html = c.line_chart("t", ["a", "b"], [("s", [1, 2, 3, 4])])
    assert html.count("<svg") == 1
    d = re.search(r'<path d="(M[^"]+)" fill="none"', html)
    assert d is not None and d.group(1).count("L") == 1


@pytest.mark.parametrize("trailing_value", [1e9, -1e9])
def test_unlabelled_line_values_do_not_change_rendering(trailing_value: float) -> None:
    labels = ["a", "b", "c"]
    visible_series = [("long", [1, 2, None]), ("short", [4])]
    longer_series = [("long", [1, 2, None, trailing_value]), ("short", [4])]
    assert c.line_chart("t", labels, longer_series, baseline=3) == c.line_chart(
        "t", labels, visible_series, baseline=3
    )


def test_line_endpoint_annotation_uses_last_drawn_value() -> None:
    html = c.line_chart("t", ["a", "b", "c"], [("s", [2, 3, float("inf")])])
    assert re.findall(r'<text class="viz-val"[^>]*>([^<]*)</text>', html) == ["3"]


def test_sparkline_breaks_at_missing_values() -> None:
    one_run = c.sparkline([1, 2, 3])
    two_runs = c.sparkline([1, 2, None, 4, 5])
    assert one_run.count("<path") == 1
    assert two_runs.count("<path") == 2


def test_stacked_columns_mark_a_partial_period_as_unknown() -> None:
    html = c.stacked_columns("t", ["a", "b"], [("x", [1, 2]), ("y", [1, None])])
    # Period b has a missing part: a hatched marker, not a short column.
    assert "unknown" in html and ">" + "?" + "<" in html


def test_column_chart_with_fewer_values_than_labels_renders() -> None:
    html = c.column_chart("t", ["a", "b", "c"], [1, 2], highlight_last=True)
    assert html.count("<svg") == 1


def test_heatmap_with_fewer_matrix_rows_than_labels_renders() -> None:
    html = c.heatmap("t", ["r1", "r2"], ["c1", "c2"], [[1, 2]])
    assert html.count("<svg") == 1
    assert "<td>—</td>" in html


def test_heatmap_never_scales_past_its_natural_size() -> None:
    html = c.heatmap("t", ["r"], [str(i) for i in range(26)], [[1] * 26])
    width = re.search(r'viewBox="0 0 (\d+) ', html)
    assert width and f"max-width:{width.group(1)}px" in html


def test_dot_timeline_labels_both_band_edges() -> None:
    html = c.dot_timeline("t", [{"name": "a", "age_days": 2}], warn_days=3, crit_days=6)
    assert ">3d</text>" in html and ">6d</text>" in html
    # 1w would overlap the 6d edge label, so it gives way.
    assert ">1w</text>" not in html and ">1mo</text>" in html


def test_dot_timeline_edges_on_standard_ticks_keep_their_labels() -> None:
    html = c.dot_timeline(
        "t", [{"name": "a", "age_days": 2}], warn_days=7, crit_days=30
    )
    for label in ("now", "1d", "1w", "1mo", "60d+"):
        assert html.count(f">{label}</text>") == 1
    plain = c.dot_timeline("t", [{"name": "a", "age_days": 2}])
    assert plain.count(">1w</text>") == 1


@pytest.mark.parametrize(
    ("ratio", "color"),
    [
        (1.0, "--s1"),
        (0.81, "--s1"),
        (0.8, "--viz-warn"),
        (0.5, "--viz-crit"),
        (0, "--viz-crit"),
    ],
)
def test_meter_good_high_flags_low_ratios(ratio: float, color: str) -> None:
    row = {"name": "a", "ratio": ratio, "figure": "x", "good_high": True}
    assert f"background:var({color})" in c.meter_list("t", [row])


def test_column_chart_without_highlight_uses_one_colour() -> None:
    html = c.column_chart("t", DAYS, list(range(1, 15)))
    assert "var(--s1)" in html and "var(--viz-deemph)" not in html


def _tick_labels(html: str) -> list[tuple[float, str]]:
    """(x, label) for every centred text — in dot_timeline those are the ticks."""
    return [
        (float(x), lab)
        for x, lab in re.findall(
            r'<text x="([\d.]+)" y="[\d.]+" text-anchor="middle">([^<]+)</text>', html
        )
    ]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"warn_days": 7, "crit_days": 7.1},
        {"crit_days": 6, "horizon_days": 7},
        {"warn_days": 58, "horizon_days": 60},
        {"warn_days": 0.1},
        {"warn_days": 3, "crit_days": 6},
    ],
)
def test_dot_timeline_ticks_never_overlap(kwargs: dict) -> None:
    html = c.dot_timeline("t", [{"name": "a", "age_days": 2}], **kwargs)
    xs = sorted(x for x, _ in _tick_labels(html))
    assert len(xs) >= 2
    for left, right in zip(xs, xs[1:]):
        assert right - left >= 28, f"labels {left:.1f} and {right:.1f} overlap"


def test_dot_timeline_keeps_axis_anchors_over_colliding_edges() -> None:
    # A band edge within 28px of an anchor gives way; the anchor stays labelled.
    # At horizon=60, x(58) and x(60) are ~5px apart.
    html = c.dot_timeline("t", [{"name": "a", "age_days": 2}], warn_days=58)
    labels = [lab for _, lab in _tick_labels(html)]
    assert "60d+" in labels and "58d" not in labels

    # At horizon=60, x(0) and x(0.1) are ~15px apart.
    html = c.dot_timeline("t", [{"name": "a", "age_days": 2}], warn_days=0.1)
    labels = [lab for _, lab in _tick_labels(html)]
    assert "now" in labels and "0.1d" not in labels


def test_line_chart_draws_targets_dashed_under_the_lines() -> None:
    html = c.line_chart(
        "t",
        ["a", "b", "c", "d"],
        [("one", [1, 2, 3, 4]), ("two", [4, 3, 2, 1])],
        unit="%",
        targets={"two": [(50, "even"), (60, "even"), None, (90, "<burn>")]},
    )
    target = re.search(r'<path class="viz-target" d="([^"]+)"[^>]*>', html)
    assert target is not None
    assert "stroke-dasharray" in target.group(0)
    assert 'stroke="var(--s2)"' in target.group(0)  # the colour of "two"
    assert target.group(1).count("M") == 2  # a gap, not a line across it
    assert target.group(1).endswith("m-3,0h6")  # a lone point is still visible
    ys = [float(v) for v in re.findall(r",(-?\d+\.\d)", target.group(1))]
    assert min(ys) >= 0  # the axis covers the target as well
    assert target.start() < html.index('stroke-width="2"')  # drawn first
    assert "4%  two  (target 50%, even)" in html
    assert "<burn>" not in html and "burn" in html
    assert "<th>two target</th>" in html and "<th>one target</th>" not in html


def test_line_chart_without_usable_targets_is_unchanged() -> None:
    args = ("t", ["a", "b"], [("s", [1, 2])])
    plain = c.line_chart(*args)
    assert c.line_chart(*args, targets={}) == plain
    assert c.line_chart(*args, targets={"other": [(9, "x")]}) == plain
    assert c.line_chart(*args, targets={"s": [None, (float("nan"), "x")]}) == plain


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_heatmap_handles_non_finite_cells(bad: float) -> None:
    html = c.heatmap("H", ["r1"], ["c1", "c2"], [[bad, 1.0]])
    assert 'fill="var(--viz-track)"' in html
    assert 'fill="var(--viz-seq6)"' in html


def test_heatmap_clamps_negative_cells_to_valid_seq_var() -> None:
    html = c.heatmap("H", ["r1"], ["c1", "c2"], [[-10.0, 10.0]])
    assert "var(--viz-seq-" not in html
    assert 'fill="var(--viz-seq1)"' in html
    assert 'fill="var(--viz-seq6)"' in html

    all_neg = c.heatmap("H", ["r1"], ["c1", "c2"], [[-10.0, -1.0]])
    assert "var(--viz-seq-" not in all_neg
    assert 'fill="var(--viz-seq1)"' in all_neg
    assert 'fill="var(--viz-seq6)"' not in all_neg


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_line_chart_dumbbell_waterfall_handle_non_finite(bad: float) -> None:
    line_html = c.line_chart(
        "T", ["a", "b"], [("s", [1.0, 2.0])], baseline=bad, baseline_label="base"
    )
    assert "stroke-dasharray" not in line_html

    db_html = c.dumbbell("T", [("item", bad, 1.0), ("item2", 2.0, bad)])
    assert "<circle" in db_html
    assert "nan" not in db_html.lower()

    wf_html = c.waterfall("T", [("step1", 5.0), ("step2", bad)])
    assert "Known:" in wf_html
    assert 'stroke-dasharray="4 3"' in wf_html


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_remaining_forms_handle_non_finite(bad: float) -> None:
    ranked = c.ranked_bars("T", [("bad", bad), ("a", 4.0), ("b", 2.0)])
    # The finite bars are drawn as if the bad row were absent, and rank first.
    for bar in re.findall(
        r'<path d="[^"]+"', c.ranked_bars("T", [("a", 4.0), ("b", 2.0)])
    ):
        assert bar in ranked
    assert ranked.index(">b</text>") < ranked.index(">bad</text>")
    folded = c.ranked_bars("T", [("a", 4.0), ("b", 2.0), ("bad", bad)], limit=2)
    assert "Other (2, 1 unknown)" in folded and "<td>2</td>" in folded

    # With nothing known in the tail, its total is unknown too, not zero.
    unknown_tail = c.ranked_bars("T", [("a", 4.0), ("x", bad), ("y", bad)], limit=2)
    assert "<td>Other (2, 2 unknown)</td><td>—</td>" in unknown_tail

    diverging = c.diverging_bars("T", [("a", 4.0), ("bad", bad)])
    # One bar for the known row; the unknown one is outlined, not a tiny bar.
    for html in (ranked, diverging):
        assert html.count('stroke-dasharray="4 3"') == 1
    assert len(re.findall(r'<path d="', ranked)) == 2
    assert len(re.findall(r'<path d="', diverging)) == 1
    assert re.findall(r'<path d="[^"]+"', diverging)[0] in c.diverging_bars(
        "T", [("a", 4.0)]
    )
    assert "+—" not in diverging

    good_parts = [("a", 3.0), ("b", 1.0)]
    assert c.segmented_bar("T", [*good_parts, ("bad", bad)]) == c.segmented_bar(
        "T", good_parts
    )
    assert c.ridgeline("T", [("g", [1.0, 2.0, bad])]) == c.ridgeline(
        "T", [("g", [1.0, 2.0])]
    )
    assert c.ridgeline("T", [("g", [1.0, 2.0])], lo=bad, hi=bad) == c.ridgeline(
        "T", [("g", [1.0, 2.0])]
    )

    assert "—" in ranked and "—" in diverging
    for html in (ranked, folded, unknown_tail, diverging):
        assert not re.search(r"\b(nan|inf)\b", html)


def test_meter_list_nan_ratio_has_no_fill() -> None:
    html = c.meter_list("T", [{"name": "a", "ratio": float("nan"), "figure": "?"}])
    assert 'class="fill"' not in html
    # An infinite ratio (a zero limit in use) is over its limit, so stays full.
    full = c.meter_list("T", [{"name": "a", "ratio": float("inf"), "figure": "?"}])
    assert "width:100.0%;background:var(--viz-crit)" in full
    assert "<td>∞</td>" in full and "<td>∞</td>" not in html
