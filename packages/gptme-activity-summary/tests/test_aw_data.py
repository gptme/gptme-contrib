"""Tests for aw_data.py — ActivityWatch integration."""

import json
from contextlib import nullcontext
from datetime import date, datetime, timezone
from io import BytesIO

import pytest

from gptme_activity_summary.aw_data import (
    AppUsage,
    AWActivity,
    BrowserDomain,
    CategoryUsage,
    fetch_aw_activity,
    format_aw_activity_for_prompt,
    _build_timeperiod,
    _fetch_category_usage,
    _fetch_category_rules,
    _fetch_category_rules_with_source,
    _get_client,
)


def test_format_aw_activity_empty():
    """Empty/unavailable activity returns empty string."""
    activity = AWActivity(start_date=date.today(), end_date=date.today(), available=False)
    assert format_aw_activity_for_prompt(activity) == ""


def test_format_aw_activity_no_apps():
    """Available activity with no apps returns empty string."""
    activity = AWActivity(start_date=date.today(), end_date=date.today(), available=True)
    assert format_aw_activity_for_prompt(activity) == ""


def test_format_aw_activity_with_data():
    """Activity with apps formats correctly."""
    activity = AWActivity(
        start_date=date(2026, 2, 28),
        end_date=date(2026, 2, 28),
        available=True,
        total_active_seconds=7200,  # 2 hours
        top_apps=[
            AppUsage(app="nvim", duration=3600),
            AppUsage(app="Firefox", duration=1800),
            AppUsage(app="Terminal", duration=1800),
        ],
    )
    text = format_aw_activity_for_prompt(activity)
    assert "ActivityWatch" in text
    assert "nvim" in text
    assert "Firefox" in text
    assert "Terminal" in text
    assert "2.0h" in text  # total active hours
    assert "2026-02-28" in text


def test_format_aw_activity_percentages():
    """App percentages are calculated correctly."""
    activity = AWActivity(
        start_date=date.today(),
        end_date=date.today(),
        available=True,
        total_active_seconds=3600,
        top_apps=[
            AppUsage(app="AppA", duration=1800),  # 50%
            AppUsage(app="AppB", duration=900),  # 25%
            AppUsage(app="AppC", duration=900),  # 25%
        ],
    )
    text = format_aw_activity_for_prompt(activity)
    assert "50%" in text
    assert "25%" in text


def test_format_aw_activity_with_domains():
    """Activity with browser domains includes websites section."""
    activity = AWActivity(
        start_date=date.today(),
        end_date=date.today(),
        available=True,
        total_active_seconds=7200,
        top_apps=[
            AppUsage(app="Firefox", duration=5400),
            AppUsage(app="Terminal", duration=1800),
        ],
        top_domains=[
            BrowserDomain(domain="github.com", duration=3600),
            BrowserDomain(domain="docs.python.org", duration=1800),
        ],
    )
    text = format_aw_activity_for_prompt(activity)
    assert "### Top Websites" in text
    assert "github.com" in text
    assert "docs.python.org" in text


def test_format_aw_activity_domain_minutes():
    """Short domain durations are formatted as minutes, not hours."""
    activity = AWActivity(
        start_date=date.today(),
        end_date=date.today(),
        available=True,
        total_active_seconds=3600,
        top_apps=[AppUsage(app="Firefox", duration=3600)],
        top_domains=[
            BrowserDomain(domain="short-visit.com", duration=120),  # 2 minutes
        ],
    )
    text = format_aw_activity_for_prompt(activity)
    assert "2min" in text


def test_fetch_aw_activity_returns_unavailable_when_no_server():
    """fetch_aw_activity returns empty activity if AW server not running."""
    from unittest.mock import patch

    from gptme_activity_summary import aw_data

    original_server = aw_data.AW_SERVER
    aw_data.AW_SERVER = "http://localhost:59999"

    try:
        # Patch SingleInstance so a co-running AW process doesn't block client creation.
        # The real "no server" failure happens at get_info() when :59999 is unreachable.
        with patch("aw_client.singleinstance.SingleInstance"):
            activity = fetch_aw_activity(date.today(), date.today())
        assert not activity.available
        assert activity.top_apps == []
        assert activity.total_active_seconds == 0.0
    finally:
        aw_data.AW_SERVER = original_server


def test_aw_activity_total_hours():
    """total_active_hours property works correctly."""
    activity = AWActivity(
        start_date=date.today(),
        end_date=date.today(),
        total_active_seconds=5400,  # 1.5 hours
    )
    assert activity.total_active_hours == pytest.approx(1.5)


def test_build_timeperiod():
    """Time period tuple is built correctly."""
    start_dt, end_dt = _build_timeperiod(date(2026, 2, 28), date(2026, 2, 28))
    assert start_dt == datetime(2026, 2, 28, 0, 0, 0, tzinfo=timezone.utc)
    assert end_dt == datetime(2026, 3, 1, 0, 0, 0, tzinfo=timezone.utc)  # exclusive end = next day


def test_build_timeperiod_multi_day():
    """Multi-day time period works correctly."""
    start_dt, end_dt = _build_timeperiod(date(2026, 2, 25), date(2026, 2, 28))
    assert start_dt == datetime(2026, 2, 25, 0, 0, 0, tzinfo=timezone.utc)
    assert end_dt == datetime(2026, 3, 1, 0, 0, 0, tzinfo=timezone.utc)  # day after end date


def test_browser_domain_dataclass():
    """BrowserDomain dataclass works correctly."""
    d = BrowserDomain(domain="github.com", duration=3600)
    assert d.domain == "github.com"
    assert d.duration == 3600


def test_category_usage_name():
    """CategoryUsage.name joins path with ' > '."""
    cat = CategoryUsage(category=["Coding", "Python"], duration=3600)
    assert cat.name == "Coding > Python"


def test_category_usage_top_level():
    """CategoryUsage.top_level returns first element."""
    cat = CategoryUsage(category=["Work", "Meetings"], duration=1800)
    assert cat.top_level == "Work"


def test_category_usage_empty():
    """CategoryUsage with empty path returns 'Uncategorized'."""
    cat = CategoryUsage(category=[], duration=600)
    assert cat.name == "Uncategorized"
    assert cat.top_level == "Uncategorized"


def test_format_aw_activity_with_categories():
    """Activity with categories shows category breakdown before apps."""
    activity = AWActivity(
        start_date=date(2026, 3, 11),
        end_date=date(2026, 3, 11),
        available=True,
        total_active_seconds=14400,  # 4 hours
        top_apps=[
            AppUsage(app="nvim", duration=7200),
            AppUsage(app="Firefox", duration=7200),
        ],
        categories=[
            CategoryUsage(category=["Coding"], duration=7200),
            CategoryUsage(category=["Web"], duration=5400),
            CategoryUsage(category=["Uncategorized"], duration=1800),
        ],
    )
    text = format_aw_activity_for_prompt(activity)
    assert "### Time by Category" in text
    assert "Coding" in text
    assert "Web" in text
    assert "Uncategorized" in text
    # Category section should appear before apps section
    cat_pos = text.index("### Time by Category")
    apps_pos = text.index("### Top Applications")
    assert cat_pos < apps_pos


def test_format_aw_activity_without_categories():
    """Activity without categories skips category section."""
    activity = AWActivity(
        start_date=date.today(),
        end_date=date.today(),
        available=True,
        total_active_seconds=3600,
        top_apps=[AppUsage(app="nvim", duration=3600)],
        categories=[],
    )
    text = format_aw_activity_for_prompt(activity)
    assert "### Time by Category" not in text
    assert "### Top Applications" in text


def test_format_aw_activity_only_uncategorized():
    """Activity where all time is 'Uncategorized' (no rules configured) skips category section.

    When a user has no AW category rules, categorize(events, []) returns all events
    as ['Uncategorized']. This should suppress the section rather than showing
    a meaningless 'Uncategorized: 100%' entry.
    """
    activity = AWActivity(
        start_date=date.today(),
        end_date=date.today(),
        available=True,
        total_active_seconds=3600,
        top_apps=[AppUsage(app="nvim", duration=3600)],
        categories=[CategoryUsage(category=["Uncategorized"], duration=3600)],
    )
    text = format_aw_activity_for_prompt(activity)
    assert "### Time by Category" not in text
    assert "### Top Applications" in text


def test_format_aw_activity_category_percentages():
    """Category percentages are calculated relative to total categorized time (category_total).

    total_active_seconds (4000) intentionally differs from sum(category durations) (3600)
    to verify the code uses category_total as the denominator, not total_active_seconds.
    With category_total=3600: Coding=75%, Other=25%.
    With total_active_seconds=4000: Coding=67%, Other=22% — would fail this test.
    """
    activity = AWActivity(
        start_date=date.today(),
        end_date=date.today(),
        available=True,
        total_active_seconds=4000,  # deliberately != sum(category durations)
        top_apps=[AppUsage(app="nvim", duration=4000)],
        categories=[
            CategoryUsage(category=["Coding"], duration=2700),  # 75% of 3600
            CategoryUsage(category=["Other"], duration=900),  # 25% of 3600
        ],
    )
    text = format_aw_activity_for_prompt(activity)
    assert "75%" in text
    assert "25%" in text


def test_format_aw_activity_category_truncation():
    """When more than 12 categories exist, a truncation notice is shown.

    Ensures the LLM knows not all categories are shown and that displayed
    percentages won't sum to 100%.
    """
    cats = [CategoryUsage(category=[f"Cat{i}"], duration=100) for i in range(15)]
    activity = AWActivity(
        start_date=date.today(),
        end_date=date.today(),
        available=True,
        total_active_seconds=1500,
        top_apps=[AppUsage(app="nvim", duration=1500)],
        categories=cats,
    )
    text = format_aw_activity_for_prompt(activity)
    # Should show truncation notice for the 3 omitted categories
    assert "3 more categories" in text
    # Cat0–Cat11 shown, Cat12–Cat14 omitted
    assert "Cat11" in text
    assert "Cat12" not in text


def test_format_aw_activity_category_sort_order():
    """Categories are displayed sorted by duration descending, regardless of input order.

    Ensures the formatter sorts defensively rather than trusting callers to pre-sort.
    """
    cats = [
        CategoryUsage(category=["Web"], duration=1800),  # 2nd in output
        CategoryUsage(category=["Coding"], duration=5400),  # 1st in output
        CategoryUsage(category=["Misc"], duration=900),  # 3rd in output
    ]
    activity = AWActivity(
        start_date=date.today(),
        end_date=date.today(),
        available=True,
        total_active_seconds=8100,
        top_apps=[AppUsage(app="nvim", duration=8100)],
        categories=cats,
    )
    text = format_aw_activity_for_prompt(activity)
    coding_pos = text.index("Coding")
    web_pos = text.index("Web")
    misc_pos = text.index("Misc")
    assert coding_pos < web_pos < misc_pos, "Categories should be sorted by duration descending"


def test_fetch_category_usage_non_list_category():
    """Defensive branch: non-list $category values are cast to a single-element list."""
    from unittest.mock import MagicMock, patch

    timeperiod = (
        datetime(2026, 3, 1, tzinfo=timezone.utc),
        datetime(2026, 3, 2, tzinfo=timezone.utc),
    )
    mock_results = [
        {"duration": 3600, "data": {"$category": "FlatString"}},  # string instead of list
    ]
    with patch("gptme_activity_summary.aw_data._run_aw_query", return_value=mock_results):
        mock_client = MagicMock()
        result = _fetch_category_usage(mock_client, "aw-watcher-window_host", None, timeperiod)

    assert len(result) == 1
    assert result[0].category == ["FlatString"]
    assert result[0].duration == 3600


def test_fetch_category_rules_reads_aw_settings_classes():
    """Saved AW classes are converted into categorize() query rules."""
    from unittest.mock import patch

    payload = [
        {"name": ["Coding"], "rule": {"type": "regex", "regex": "nvim"}},
        {"name": ["IgnoreMe"], "rule": {"type": None}},
        {"name": "bad-shape", "rule": {"type": "regex", "regex": "bad"}},
    ]

    with patch(
        "gptme_activity_summary.aw_data.urlopen",
        return_value=nullcontext(BytesIO(json.dumps(payload).encode())),
    ):
        result = _fetch_category_rules()

    assert result == [[["Coding"], {"type": "regex", "regex": "nvim"}]]


def test_fetch_category_rules_uses_defaults_when_setting_is_null():
    """A null classes setting falls back to aw-webui's defaults, not no rules."""
    from unittest.mock import patch

    with patch(
        "gptme_activity_summary.aw_data.urlopen",
        return_value=nullcontext(BytesIO(b"null")),
    ):
        result = _fetch_category_rules()

    assert result, "null settings should resolve to default classes"
    assert all(isinstance(name, list) and rule.get("type") for name, rule in result)


def test_fetch_category_usage_inlines_saved_category_rules():
    """Category queries inline server-backed rules instead of the dead $categories token."""
    from unittest.mock import MagicMock, patch

    timeperiod = (
        datetime(2026, 3, 1, tzinfo=timezone.utc),
        datetime(2026, 3, 2, tzinfo=timezone.utc),
    )
    captured: dict[str, list[str]] = {}

    def fake_run(_client, query, _timeperiod):
        captured["query"] = query
        return []

    with (
        patch(
            "gptme_activity_summary.aw_data._fetch_category_rules",
            return_value=[[["Coding"], {"type": "regex", "regex": "nvim"}]],
        ),
        patch("gptme_activity_summary.aw_data._run_aw_query", side_effect=fake_run),
    ):
        mock_client = MagicMock()
        _fetch_category_usage(mock_client, "aw-watcher-window_host", None, timeperiod)

    query_text = "\n".join(captured["query"])
    assert "$categories" not in query_text
    assert 'categorize(events, [[["Coding"], {"type": "regex", "regex": "nvim"}]])' in query_text


def test_fetch_category_usage_keeps_rule_regex_backslashes_single():
    """A saved regex like ``foo\\.bar`` reaches ``categorize()`` as stored.

    AQL takes string backslashes literally, so the doubled ones ``json.dumps``
    emits made such a rule match a literal backslash and left its events
    Uncategorized (reproduced against aw-server v0.14.3).
    """
    from unittest.mock import MagicMock, patch

    timeperiod = (
        datetime(2026, 3, 1, tzinfo=timezone.utc),
        datetime(2026, 3, 2, tzinfo=timezone.utc),
    )
    captured: dict[str, list[str]] = {}

    def fake_run(_client, query, _timeperiod):
        captured["query"] = query
        return []

    with (
        patch(
            "gptme_activity_summary.aw_data._fetch_category_rules",
            return_value=[[["Docs"], {"type": "regex", "regex": r"foo\.bar|\bwiki\b"}]],
        ),
        patch("gptme_activity_summary.aw_data._run_aw_query", side_effect=fake_run),
    ):
        _fetch_category_usage(
            MagicMock(), "aw-watcher-window_host", "aw-watcher-afk_host", timeperiod
        )

    query_text = "\n".join(captured["query"])
    assert r'"regex": "foo\.bar|\bwiki\b"' in query_text
    assert "\\\\" not in query_text


def test_fetch_category_usage_keeps_non_ascii_rules_literal():
    """A category named ``Café`` reaches ``categorize()`` as ``Café``.

    AQL does not decode ``\\uXXXX`` escapes: against aw-server v0.14.3,
    ``RETURN = ["Caf\\u00e9"];`` returns the 9-character string ``Caf\\u00e9``,
    so ``json.dumps``'s default ASCII escaping corrupted non-ASCII category names.
    """
    from unittest.mock import MagicMock, patch

    timeperiod = (
        datetime(2026, 3, 1, tzinfo=timezone.utc),
        datetime(2026, 3, 2, tzinfo=timezone.utc),
    )
    captured: dict[str, list[str]] = {}

    def fake_run(_client, query, _timeperiod):
        captured["query"] = query
        return []

    with (
        patch(
            "gptme_activity_summary.aw_data._fetch_category_rules",
            return_value=[[["Café", "Läsning"], {"type": "regex", "regex": "kafé|\\bwiki\\b"}]],
        ),
        patch("gptme_activity_summary.aw_data._run_aw_query", side_effect=fake_run),
    ):
        _fetch_category_usage(
            MagicMock(), "aw-watcher-window_host", "aw-watcher-afk_host", timeperiod
        )

    query_text = "\n".join(captured["query"])
    assert '[["Café", "Läsning"], {"type": "regex", "regex": "kafé|\\bwiki\\b"}]' in query_text
    assert "\\u" not in query_text


def test_fetch_category_usage_inlines_defaults_when_settings_fail(caplog):
    """A failed settings fetch queries with default rules, not an empty list.

    Production code can only reach an empty rule set when aw_client is missing
    (``_AW_DEFAULT_CLASSES`` empty), so an empty ``categorize(events, [])`` query
    is not the "no saved classes" outcome and must not be pinned as one.
    """
    import logging
    from unittest.mock import MagicMock, patch

    timeperiod = (
        datetime(2026, 3, 1, tzinfo=timezone.utc),
        datetime(2026, 3, 2, tzinfo=timezone.utc),
    )
    captured: dict[str, list[str]] = {}

    def fake_run(_client, query, _timeperiod):
        captured["query"] = query
        return []

    with (
        caplog.at_level(logging.WARNING, logger="gptme_activity_summary.aw_data"),
        patch(
            "gptme_activity_summary.aw_data.urlopen",
            side_effect=OSError("connection refused"),
        ),
        patch("gptme_activity_summary.aw_data._run_aw_query", side_effect=fake_run),
    ):
        mock_client = MagicMock()
        _fetch_category_usage(
            mock_client, "aw-watcher-window_host", "aw-watcher-afk_host", timeperiod
        )

    query_text = "\n".join(captured["query"])
    assert "categorize(events, []);" not in query_text
    assert "categorize(events, [[" in query_text
    assert any(
        "substituting default ActivityWatch categories" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.skipif(_get_client() is None, reason="aw-client not installed")
def test_get_client_returns_client():
    """_get_client returns a client instance when aw-client is installed."""
    client = _get_client()
    assert client is not None


@pytest.mark.skipif(_get_client() is None, reason="aw-client not installed")
def test_get_client_custom_server():
    """_get_client parses custom AW_SERVER."""
    from gptme_activity_summary import aw_data

    original_server = aw_data.AW_SERVER
    aw_data.AW_SERVER = "http://10.0.0.1:5601"

    try:
        client = _get_client()
        assert client is not None
    finally:
        aw_data.AW_SERVER = original_server


def test_fetch_category_rules_falls_back_to_defaults_on_fetch_error():
    """A failed settings fetch uses aw-webui's defaults, not an empty rule set."""
    from unittest.mock import patch

    with patch(
        "gptme_activity_summary.aw_data.urlopen",
        side_effect=OSError("connection refused"),
    ):
        rules = _fetch_category_rules()

    assert rules, "expected default classes, not an empty list"
    for name, rule in rules:
        assert isinstance(name, list) and name
        assert isinstance(rule, dict) and rule.get("type")


def test_fetch_category_rules_falls_back_to_defaults_when_none_saved():
    """An empty/absent ``classes`` setting resolves like aw-webui does."""
    from unittest.mock import patch

    with patch(
        "gptme_activity_summary.aw_data.urlopen",
        return_value=nullcontext(BytesIO(json.dumps([]).encode())),
    ):
        rules = _fetch_category_rules()

    assert rules
    assert ["Uncategorized"] not in [name for name, _rule in rules]


def test_fetch_category_rules_prefers_saved_classes_over_defaults():
    """Saved classes still win, so configured servers are unaffected."""
    from unittest.mock import patch

    payload = [{"name": ["Coding"], "rule": {"type": "regex", "regex": "nvim"}}]
    with patch(
        "gptme_activity_summary.aw_data.urlopen",
        return_value=nullcontext(BytesIO(json.dumps(payload).encode())),
    ):
        rules = _fetch_category_rules()

    assert rules == [[["Coding"], {"type": "regex", "regex": "nvim"}]]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            [{"name": ["Coding"], "rule": {"type": "regex", "regex": "nvim"}}],
            "saved classes (1 rule(s))",
        ),
        (None, "aw-client defaults (no saved classes on the server)"),
        (
            [{"name": ["Off"], "rule": {"type": None}}],
            "aw-client defaults (no saved classes on the server)",
        ),
        (OSError("refused"), "aw-client defaults (category settings unreachable)"),
    ],
)
@pytest.mark.skipif(_get_client() is None, reason="aw-client not installed")
def test_fetch_category_rules_reports_its_source(response, expected):
    """The source label describes the rules actually returned."""
    from unittest.mock import patch

    if isinstance(response, Exception):
        kwargs = {"side_effect": response}
    else:
        kwargs = {"return_value": nullcontext(BytesIO(json.dumps(response).encode()))}
    with patch("gptme_activity_summary.aw_data.urlopen", **kwargs):
        rules, source = _fetch_category_rules_with_source()

    assert rules
    assert source == expected


def test_aql_rules_close_a_regex_ending_in_escaped_backslash():
    """``C:\\\\`` must not leave ``\\"`` before the closing quote (an unclosed AQL string)."""
    import re

    from gptme_activity_summary import aw_data

    rules = [[["Win"], {"type": "regex", "regex": "C:\\\\", "ignore_case": True}]]
    literal = aw_data._aql_category_rules(rules)
    assert '"regex": "C:\\\\(?:)"' in literal
    assert re.search("C:\\\\(?:)", "C:\\Users")
    assert rules[0][1]["regex"] == "C:\\\\"  # caller's rules are not mutated


def test_regex_ending_in_escaped_backslash_runs_in_aw_query():
    """End-to-end through aw-core's query engine (skipped without aw-server)."""
    pytest.importorskip("aw_query")
    from gptme_activity_summary import aw_data
    from aw_core.models import Event
    from aw_datastore import Datastore
    from aw_datastore.storages import MemoryStorage
    from aw_query.query2 import query as aw_query

    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    ds = Datastore(MemoryStorage, testing=True)
    window = ds.create_bucket("aw-watcher-window_h", "currentwindow", "c", "h")
    afk = ds.create_bucket("aw-watcher-afk_h", "afkstatus", "c", "h")
    window.insert(Event(timestamp=t0, duration=600, data={"app": "x", "title": "C:\\Users"}))
    afk.insert(Event(timestamp=t0, duration=3600, data={"status": "not-afk"}))

    class _Client:
        def query(self, q, timeperiods):
            start, end = timeperiods[0]
            result = aw_query("t", q, start, end, ds)
            events = [e.to_json_dict() if hasattr(e, "to_json_dict") else e for e in result]
            return [json.loads(json.dumps(events, default=str))]

    rules = [[["Win"], {"type": "regex", "regex": "C:\\\\", "ignore_case": True}]]
    timeperiod = aw_data._build_timeperiod(t0.date(), t0.date())
    usage = aw_data._fetch_category_usage(
        _Client(), "aw-watcher-window_h", "aw-watcher-afk_h", timeperiod, rules=rules
    )
    assert {c.name: round(c.duration) for c in usage} == {"Win": 600}


@pytest.mark.parametrize(
    ("regex", "expected"),
    [
        ("a;b", "a\\x3bb"),
        ("[^;]+", "[^\\x3b]+"),
        ("a\\;b", "a\\x3bb"),  # escaped ';' is rewritten as a unit
        ("a\\\\;b", "a\\\\\\x3bb"),  # escaped backslash, then a bare ';'
        ("no-semicolon\\.", "no-semicolon\\."),
    ],
)
def test_escape_semicolons_matches_the_same_text(regex, expected):
    """``;`` becomes ``\\x3b`` and the rewritten regex matches what the original did."""
    import re

    from gptme_activity_summary import aw_data

    rewritten = aw_data._escape_semicolons(regex)
    assert rewritten == expected
    assert ";" not in rewritten
    for text in ["a;b", "x;y;z", "a\\;b", "plain", "no-semicolon."]:
        assert bool(re.search(rewritten, text)) == bool(re.search(regex, text)), text


def test_aql_rules_contain_no_semicolon():
    """aw-server splits the query on every ``;``, so the literal must contain none."""
    from gptme_activity_summary import aw_data

    rules = [
        [["Docs"], {"type": "regex", "regex": "a;b"}],
        [["Bad;Name"], {"type": "regex", "regex": "x"}],
        [["Code"], {"type": "regex", "regex": "nvim"}],
    ]
    literal = aw_data._aql_category_rules(rules)
    assert ";" not in literal
    assert '"regex": "a\\x3bb"' in literal
    assert "Bad" not in literal  # a ';' in a name cannot be rewritten, so the rule is skipped
    assert '"Code"' in literal
    assert rules[0][1]["regex"] == "a;b"  # caller's rules are not mutated


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        ([[["Docs"], {"type": "regex", "regex": "a;b"}]], {"Docs": 600}),
        (
            [
                [["Bad;Name"], {"type": "regex", "regex": "x"}],
                [["Docs"], {"type": "regex", "regex": "a;b"}],
            ],
            {"Docs": 600},
        ),
    ],
)
def test_regex_containing_semicolon_runs_in_aw_query(rules, expected):
    """End-to-end through aw-core's query engine (skipped without aw-server)."""
    pytest.importorskip("aw_query")
    from gptme_activity_summary import aw_data
    from aw_core.models import Event
    from aw_datastore import Datastore
    from aw_datastore.storages import MemoryStorage
    from aw_query.query2 import query as aw_query

    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    ds = Datastore(MemoryStorage, testing=True)
    window = ds.create_bucket("aw-watcher-window_h", "currentwindow", "c", "h")
    afk = ds.create_bucket("aw-watcher-afk_h", "afkstatus", "c", "h")
    window.insert(Event(timestamp=t0, duration=600, data={"app": "x", "title": "a;b"}))
    afk.insert(Event(timestamp=t0, duration=3600, data={"status": "not-afk"}))

    class _Client:
        def query(self, q, timeperiods):
            start, end = timeperiods[0]
            result = aw_query("t", q, start, end, ds)
            events = [e.to_json_dict() if hasattr(e, "to_json_dict") else e for e in result]
            return [json.loads(json.dumps(events, default=str))]

    timeperiod = aw_data._build_timeperiod(t0.date(), t0.date())
    usage = aw_data._fetch_category_usage(
        _Client(), "aw-watcher-window_h", "aw-watcher-afk_h", timeperiod, rules=rules
    )
    assert {c.name: round(c.duration) for c in usage} == expected


def test_known_vocabulary_includes_configured_categories_with_zero_time(monkeypatch):
    from unittest.mock import Mock
    from gptme_activity_summary import aw_data

    client = Mock()
    client.get_buckets.return_value = {
        "window": {"type": "currentwindow", "hostname": "fixture"},
        "afk": {"type": "afkstatus", "hostname": "fixture"},
    }
    monkeypatch.setattr(aw_data, "_get_client", lambda: client)
    monkeypatch.setattr(
        aw_data, "_fetch_app_usage", lambda *a, **k: ([AppUsage("editor", 7200)], 7200)
    )
    rules = [
        [["Work", "Release"], {"type": "none"}],
        [["Work", "Maintenance"], {"type": "regex", "regex": "editor"}],
    ]
    monkeypatch.setattr(aw_data, "_fetch_category_rules_with_source", lambda: (rules, "fixture"))
    monkeypatch.setattr(
        aw_data,
        "_fetch_category_usage",
        lambda *a, **k: [CategoryUsage(["Work", "Maintenance"], 7200)],
    )
    activity = fetch_aw_activity(date(2026, 12, 6), date(2026, 12, 6), hostname="fixture")
    assert activity.available
    assert activity.known_categories == [("Work", "Release"), ("Work", "Maintenance")]
    assert [category.category for category in activity.categories] == [["Work", "Maintenance"]]
