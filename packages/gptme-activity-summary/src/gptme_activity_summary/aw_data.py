"""Fetch ActivityWatch data for summarization context.

Uses the aw-client library to query window activity and time tracking data
from a local ActivityWatch server.

Default AW server: http://localhost:5600 (configurable via AW_SERVER env var)
"""

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, cast
from urllib.parse import urlsplit
from urllib.request import urlopen

from aw_client import queries as _aw_queries  # canonicalEvents needs aw-client >= 0.5.8

try:  # aw-client has shipped these defaults for a long time; stay defensive
    from aw_client.classes import default_classes as _AW_DEFAULT_CLASSES
except Exception:  # pragma: no cover - only without a usable aw-client
    _AW_DEFAULT_CLASSES = []

logger = logging.getLogger(__name__)

AW_SERVER = os.environ.get("AW_SERVER", "http://localhost:5600")
AW_TIMEOUT = 5  # seconds


@dataclass
class AppUsage:
    """Time spent in a single application."""

    app: str
    duration: float  # seconds
    title_count: int = 0  # number of distinct window titles seen


@dataclass
class BrowserDomain:
    """Time spent on a web domain."""

    domain: str
    duration: float  # seconds


@dataclass
class CategoryUsage:
    """Time spent in an AW category (from user's categorization rules)."""

    category: list[str]  # Category path, e.g. ["Coding", "Python"] or ["Uncategorized"]
    duration: float  # seconds

    @property
    def name(self) -> str:
        """Human-readable category path joined with ' > '."""
        return " > ".join(self.category) if self.category else "Uncategorized"

    @property
    def top_level(self) -> str:
        """Top-level category name (first element of path)."""
        return self.category[0] if self.category else "Uncategorized"


@dataclass
class AWActivity:
    """Aggregated ActivityWatch data for a time period."""

    start_date: date
    end_date: date
    total_active_seconds: float = 0.0
    top_apps: list[AppUsage] = field(default_factory=list)
    top_domains: list[BrowserDomain] = field(default_factory=list)
    categories: list[CategoryUsage] = field(default_factory=list)
    # AW was reachable and returned data
    available: bool = False
    hostname: str | None = None
    afk_filtered: bool = False
    warnings: list[str] = field(default_factory=list)
    # Which category rules produced ``categories``: saved classes or aw-client
    # defaults (and why). Set from the same fetch that built the query, so a
    # caller can certify the totals it prints. None when categories were not queried,
    # or when the category query failed (then ``warnings`` says so).
    category_source: str | None = None
    # Concurrent agent sessions sum to session-seconds, not human active time.
    time_basis: Literal["window", "agent-session"] = "window"
    # Configured vocabulary is distinct from categories with observed time.
    known_categories: list[tuple[str, ...]] | None = None

    @property
    def total_active_hours(self) -> float:
        return self.total_active_seconds / 3600


def _parse_aw_server() -> tuple[str, str, int, str] | None:
    """Parse AW_SERVER into the aw-client arguments and canonical origin."""
    if not AW_SERVER or any(
        char.isspace() or ord(char) < 32 or ord(char) == 127 for char in AW_SERVER
    ):
        return None

    try:
        parsed = urlsplit(AW_SERVER)
        protocol = parsed.scheme.lower()
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None

    if (
        protocol not in {"http", "https"}
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or "?" in AW_SERVER
        or "#" in AW_SERVER
    ):
        return None

    # A colon with no port is malformed, not an omitted port. For bracketed
    # IPv6, allow only an optional :port after the closing bracket.
    authority = parsed.netloc
    if authority.endswith(":"):
        return None
    if authority.startswith("["):
        bracket_end = authority.find("]")
        suffix = authority[bracket_end + 1 :]
        if suffix and not suffix.startswith(":"):
            return None

    port = port if port is not None else (80 if protocol == "http" else 443)
    if not 1 <= port <= 65535:
        return None

    # aw-client inserts its host verbatim between :// and :port. Restore IPv6
    # brackets so its server_address remains a valid URL.
    host = f"[{hostname}]" if ":" in hostname else hostname
    base_url = f"{protocol}://{host}:{port}"
    return protocol, host, port, base_url


def _get_client() -> Any:
    """Create an aw-client instance.

    Returns the client or None if aw-client is not available.
    """
    try:
        from aw_client import ActivityWatchClient
    except ImportError:
        logger.debug("aw-client not installed")
        return None

    server = _parse_aw_server()
    if server is None:
        logger.warning("Invalid AW_SERVER URL; ActivityWatch is unavailable")
        return None
    protocol, host, port, _base_url = server

    return ActivityWatchClient(
        "gptme-activity-summary",
        host=host,
        port=port,
        protocol=protocol,
        testing=False,
    )


def _select_bucket(
    buckets: dict[str, Any],
    hostname: str,
    event_type: str,
    label: str,
    warnings: list[str],
) -> str | None:
    """Select one source by metadata, never by ID suffix or listing order."""
    matches = [
        bucket_id
        for bucket_id, metadata in buckets.items()
        if metadata.get("hostname") == hostname and metadata.get("type") == event_type
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        warnings.append(f"No {label} source for host {hostname!r}.")
    else:
        warnings.append(f"Multiple {label} sources for host {hostname!r}; {label} data omitted.")
    return None


def _build_timeperiod(start: date, end: date) -> tuple[datetime, datetime]:
    """Build a (start_dt, end_dt) tuple for aw-client query.

    Args:
        start: Start date (inclusive)
        end: End date (inclusive — will be extended to next day)
    """
    start_dt = datetime(start.year, start.month, start.day, 0, 0, 0, tzinfo=timezone.utc)
    end_next = end + timedelta(days=1)
    end_dt = datetime(end_next.year, end_next.month, end_next.day, 0, 0, 0, tzinfo=timezone.utc)
    return (start_dt, end_dt)


def _run_aw_query(
    client: Any, query: list[str], timeperiod: tuple[datetime, datetime]
) -> list | None:
    """Run an AW query via aw-client and return the result list.

    Args:
        client: ActivityWatchClient instance
        query: List of AW query language statements
        timeperiod: (start, end) datetime tuple

    Returns:
        Query result list, or None on failure
    """
    try:
        query_str = "\n".join(query)
        result = client.query(query_str, [timeperiod])
        if isinstance(result, list) and result:
            return cast(list, result[0])  # First (only) timeperiod result
    except Exception as e:
        logger.debug("AW query failed: %s", e)
    return None


def _default_category_rules() -> list[list[Any]]:
    """Return aw-client's default category rules in ``categorize()`` shape.

    aw-webui and aw-mcp use these defaults when a server has no saved classes.
    Copying the name lists keeps callers from mutating the module-level constant.
    """
    return [[list(name), rule] for name, rule in _AW_DEFAULT_CLASSES]


def _fetch_category_rules() -> list[list[Any]]:
    """Fetch category rules; see ``_fetch_category_rules_with_source``."""
    return _fetch_category_rules_with_source()[0]


def _fetch_category_rules_with_source() -> tuple[list[list[Any]], str]:
    """Fetch category rules from the ActivityWatch settings API, with their source.

    AW webui persists categorization rules under the ``classes`` setting and
    injects them directly into queries. The Python aw-client does not expose a
    settings helper, so we read the REST endpoint directly and convert the saved
    categories into the ``[category_path, rule]`` shape expected by
    ``categorize(...)``.

    When no classes are saved, or the settings endpoint is unavailable, fall
    back to ``aw_client.classes.default_classes`` — the same defaults aw-webui
    and aw-mcp use. Returning an empty list instead would silently label every
    event ``Uncategorized`` for users who never opened the category editor,
    which is a different answer than the rest of the ActivityWatch stack gives.

    The second element describes which rules were used, so a report can state
    the source of the totals it prints without fetching the settings again.
    """
    server = _parse_aw_server()
    if server is None:
        logger.warning("Invalid AW_SERVER URL; using default ActivityWatch categories")
        return _default_category_rules(), "aw-client defaults (invalid AW_SERVER URL)"
    settings_url = f"{server[3]}/api/0/settings/classes"
    try:
        with urlopen(settings_url, timeout=AW_TIMEOUT) as response:
            payload = json.load(response)
    except Exception as e:
        logger.warning(
            "AW category settings fetch failed (%s); substituting default ActivityWatch categories",
            e,
        )
        return _default_category_rules(), "aw-client defaults (category settings unreachable)"

    no_saved = "aw-client defaults (no saved classes on the server)"
    if not isinstance(payload, list):
        return _default_category_rules(), no_saved

    rules: list[list[Any]] = []
    for category in payload:
        if not isinstance(category, dict):
            continue
        name = category.get("name")
        rule = category.get("rule")
        if not isinstance(name, list) or not isinstance(rule, dict):
            continue
        if rule.get("type") is None:
            continue
        rules.append([name, rule])
    if not rules:
        return _default_category_rules(), no_saved
    return rules, f"saved classes ({len(rules)} rule(s))"


def _fetch_app_usage(
    client: Any, window_bucket: str, afk_bucket: str | None, timeperiod: tuple[datetime, datetime]
) -> tuple[list[AppUsage], float]:
    """Fetch per-app time usage, filtering out AFK periods when possible.

    When an AFK bucket is available, window events are intersected with
    not-afk periods to produce accurate active-only durations.

    Returns:
        Tuple of (app_usage_list, total_active_seconds)
    """
    query = _canonical_events_query(window_bucket, afk_bucket) + [
        'events = merge_events_by_keys(events, ["app"]);',
        "events = sort_by_duration(events);",
        "RETURN = events;",
    ]

    results = _run_aw_query(client, query, timeperiod)
    if results is None:
        return [], 0.0

    top_apps: list[AppUsage] = []
    total_seconds = 0.0

    for event in results:
        if not isinstance(event, dict):
            continue
        duration = float(event.get("duration", 0))
        data = event.get("data", {})
        app = data.get("app", "Unknown")
        if duration < 1:
            continue
        top_apps.append(AppUsage(app=app, duration=duration))
        total_seconds += duration

    return top_apps, total_seconds


def _fetch_browser_domains(
    client: Any,
    window_bucket: str,
    web_bucket: str,
    afk_bucket: str | None,
    timeperiod: tuple[datetime, datetime],
) -> list[BrowserDomain]:
    """Fetch top domains from aw-watcher-web, with optional AFK filtering.

    Browser events come from aw-client's canonical query, so they only count time
    the browser was the focused window (matching aw-webui), which is why the
    window bucket is needed here.
    """
    if not _aw_queries.browsersWithBuckets([web_bucket]):
        # canonicalEvents only picks up browser buckets named after a known browser.
        logger.warning("Browser source %r is not a recognised browser bucket; skipping", web_bucket)
        return []
    query = _canonical_events_query(window_bucket, afk_bucket, web_bucket=web_bucket) + [
        # canonicalEvents leaves browser events unfiltered by AFK; keep time away out.
        *(
            ["browser_events = filter_period_intersect(browser_events, not_afk);"]
            if afk_bucket
            else []
        ),
        'events = merge_events_by_keys(browser_events, ["$domain"]);',
        "events = sort_by_duration(events);",
        "RETURN = events;",
    ]

    results = _run_aw_query(client, query, timeperiod)
    if results is None:
        return []

    domains: list[BrowserDomain] = []
    for event in results:
        if not isinstance(event, dict):
            continue
        duration = float(event.get("duration", 0))
        data = event.get("data", {})
        domain = data.get("$domain", "")
        if duration < 1 or not domain:
            continue
        domains.append(BrowserDomain(domain=domain, duration=duration))

    return domains


def _canonical_events_query(
    window_bucket: str, afk_bucket: str | None, web_bucket: str | None = None
) -> list[str]:
    """Build the canonical-events AQL prelude via aw-client's ``canonicalEvents``.

    ``canonicalEvents`` is the query aw-webui and aw-mcp run, so window events
    are flooded and AFK-intersected the same way here. It leaves ``events``
    (window events) and, when ``web_bucket`` is given, ``browser_events`` bound.

    Categorization is deliberately not delegated (``classes=[]``): canonicalEvents
    JSON-encodes rules with ``ensure_ascii=True`` and AQL does not decode
    ``\\uXXXX``, so non-ASCII rules would silently stop matching. Callers append
    ``categorize()`` with ``_aql_category_rules`` instead.

    Without an AFK bucket ``canonicalEvents`` cannot be used (it always queries
    one), so the same flooded window events are selected directly. Bucket lookups
    are pinned to the exact ids (see the ``find_bucket`` note below).
    """
    params = _aw_queries.DesktopQueryParams(
        bid_window=window_bucket,
        bid_afk=afk_bucket or "",
        bid_browsers=[web_bucket] if web_bucket else [],
        classes=[],
    )
    if afk_bucket:
        query = _aw_queries.canonicalEvents(params)
    else:
        query = f'events = flood(query_bucket(find_bucket("{window_bucket}")));'
        if web_bucket:
            query += "\n" + _aw_queries.browserEvents(params)
    # find_bucket() substring-matches, so host "A" would also read host "AB"'s
    # bucket. Every bucket id here was already selected exactly; pin the query to it.
    for bucket in (window_bucket, afk_bucket, web_bucket):
        if bucket:
            query = query.replace(f'find_bucket("{bucket}")', f'"{bucket}"')
    if "find_bucket(" in query:  # pragma: no cover - guards against aw-client changes
        raise RuntimeError("canonicalEvents emitted an unpinned find_bucket()")
    return [query]


def _escape_semicolons(regex: str) -> str:
    """Rewrite every ``;`` in ``regex`` as ``\\x3b``, which matches the same character.

    An escaped ``\\;`` is rewritten as a unit, so the backslash is not left
    escaping the ``\\`` of the replacement. ``\\x3b`` means ``;`` in Python ``re``
    and in the Rust ``regex`` crate, inside and outside character classes.
    """
    out: list[str] = []
    i = 0
    while i < len(regex):
        ch = regex[i]
        if ch == "\\" and i + 1 < len(regex):
            nxt = regex[i + 1]
            out.append("\\x3b" if nxt == ";" else ch + nxt)
            i += 2
            continue
        out.append("\\x3b" if ch == ";" else ch)
        i += 1
    return "".join(out)


def _aql_safe_rule(rule: Any) -> Any:
    """Rewrite a rule regex so it survives aw-server's AQL parser unchanged in meaning.

    A ``;`` becomes ``\\x3b`` (see ``_escape_semicolons``), and a regex that ends
    in an escaped backslash gets an empty group appended (``(?:)``).
    """
    if not (isinstance(rule, list) and len(rule) >= 2 and isinstance(rule[1], dict)):
        return rule
    regex = rule[1].get("regex")
    if not isinstance(regex, str):
        return rule
    regex = _escape_semicolons(regex)
    if regex.endswith("\\"):
        regex += "(?:)"
    if regex == rule[1]["regex"]:
        return rule
    return [rule[0], {**rule[1], "regex": regex}, *rule[2:]]


def _aql_category_rules(rules: list[list[Any]]) -> str:
    """Render category rules as an AQL literal that ``categorize()`` matches as stored.

    AQL string literals take backslashes as written, so ``json.dumps``'s doubled
    backslashes would turn a rule regex like ``foo\\.bar`` into one matching a
    literal backslash, and those events would come back ``Uncategorized``.
    Collapse them the way aw-client's ``canonicalEvents`` does. AQL does not
    decode ``\\uXXXX`` escapes either, so non-ASCII names and regexes are
    emitted as-is (``ensure_ascii=False``) instead of as six literal characters.

    aw-server's AQL scanner reads any backslash before a quote as an escaped
    quote, so a regex ending in an escaped backslash (``C:\\\\``) would leave the
    string unclosed and the whole query would fail. Such a regex gets an empty
    group appended (``(?:)``), which matches the same text in every engine.

    aw-server also splits the query into statements on every ``;``, quoted or
    not, so a single ``;`` would cut ``categorize()`` in half and every category
    would be lost. A ``;`` in a regex is rewritten as ``\\x3b``. A category name
    cannot be rewritten without changing it, so a rule whose name contains ``;``
    is skipped with a warning; its events come back ``Uncategorized``.
    """
    safe_rules = []
    for rule in rules:
        rule = _aql_safe_rule(rule)
        if _aql_unsendable(rule):
            logger.warning(
                "Skipping category rule %r: a ';' outside its regex cannot be sent in an AW query",
                _rule_name(rule),
            )
            continue
        safe_rules.append(rule)
    return re.sub(r"\\\\", r"\\", json.dumps(safe_rules, ensure_ascii=False))


def _aql_unsendable(rule: Any) -> bool:
    """Whether ``rule`` still contains a ``;`` after ``_aql_safe_rule`` (e.g. in its name)."""
    return ";" in json.dumps(_aql_safe_rule(rule), ensure_ascii=False)


def _rule_name(rule: Any) -> str:
    """Display name of a ``categorize()`` rule (``A > B``), for warnings."""
    name = rule[0] if isinstance(rule, list) and rule else rule
    return " > ".join(map(str, name)) if isinstance(name, list) else str(name)


def _skipped_rules_warning(rules: list[list[Any]]) -> str | None:
    """Coverage warning naming the rules ``_aql_category_rules`` will skip, if any."""
    skipped = [_rule_name(rule) for rule in rules if _aql_unsendable(rule)]
    if not skipped:
        return None
    return (
        f"{len(skipped)} category rule(s) skipped because their name contains ';', "
        f"which an ActivityWatch query cannot carry; their time counts as Uncategorized: "
        + ", ".join(repr(name) for name in skipped)
    )


def _fetch_category_usage(
    client: Any,
    window_bucket: str,
    afk_bucket: str | None,
    timeperiod: tuple[datetime, datetime],
    rules: list[list[Any]] | None = None,
) -> list[CategoryUsage] | None:
    """Fetch time per category using AW's saved categorization rules.

    Uses AW's built-in ``categorize()`` function with rules loaded from the
    ActivityWatch settings API. When the server has no saved classes, or the
    settings fetch fails, the rules fall back to aw-webui's defaults (see
    ``_fetch_category_rules``), so this never queries with an empty rule set.
    Returns None if the query fails, so a caller can tell a lost breakdown from
    an empty one. Pass ``rules`` to query with
    rules the caller already fetched (and whose source it reports).

    The $category field in results is a list like ["Coding", "Python"] or
    ["Uncategorized"]. Events no rule matched still come back as ["Uncategorized"];
    the meaningful_categories filter (top_level != "Uncategorized") is used by the
    display layer to decide whether a category section is worth showing.
    """
    if rules is None:
        rules = _fetch_category_rules()
    query = _canonical_events_query(window_bucket, afk_bucket) + [
        f"events = categorize(events, {_aql_category_rules(rules)});",
        'events = merge_events_by_keys(events, ["$category"]);',
        "events = sort_by_duration(events);",
        "RETURN = events;",
    ]

    results = _run_aw_query(client, query, timeperiod)
    if results is None:
        logger.warning("AW category query failed; the summary has no category breakdown")
        return None

    categories: list[CategoryUsage] = []
    for event in results:
        if not isinstance(event, dict):
            continue
        duration = float(event.get("duration", 0))
        data = event.get("data", {})
        category = data.get("$category", [])
        if not isinstance(category, list):
            category = [str(category)]
        if duration < 1:
            continue
        categories.append(CategoryUsage(category=category, duration=duration))

    return categories


def fetch_aw_activity(start: date, end: date, hostname: str | None = None) -> AWActivity:
    """Fetch ActivityWatch activity data for a date range.

    Queries window watcher data and aggregates time per app.
    Filters out AFK periods when the AFK watcher is available.
    Optionally includes browser domain data from aw-watcher-web.
    Handles the case where AW is not running (returns empty activity).

    Args:
        start: Start date (inclusive)
        end: End date (inclusive)
        hostname: Bucket metadata hostname; defaults to the sole window-data host.

    Returns:
        AWActivity with aggregated app usage data.
    """
    activity = AWActivity(start_date=start, end_date=end, hostname=hostname)

    client = _get_client()
    if client is None:
        logger.debug("aw-client not available")
        return activity

    try:
        client.get_info()
    except Exception:
        logger.debug("ActivityWatch server not available at %s", AW_SERVER)
        return activity

    activity.available = True
    try:
        buckets = client.get_buckets()
    except Exception:
        activity.warnings.append("Could not read ActivityWatch sources; no time tracking data.")
        return activity

    window_sources = [m for m in buckets.values() if m.get("type") == "currentwindow"]
    hosts = sorted({m["hostname"] for m in window_sources if m.get("hostname")})
    if hostname is None:
        if any(not m.get("hostname") for m in window_sources):
            activity.warnings.append(
                "Window sources have missing host metadata; select a known host with --aw-host."
            )
            return activity
        if len(hosts) != 1:
            activity.warnings.append(
                "Multiple window-data hosts; select one with --aw-host: " + ", ".join(hosts)
                if hosts
                else "No window-data host found."
            )
            return activity
        hostname = hosts[0]
    activity.hostname = hostname

    window_bucket = _select_bucket(buckets, hostname, "currentwindow", "window", activity.warnings)
    if window_bucket is None:
        return activity
    afk_bucket = _select_bucket(buckets, hostname, "afkstatus", "AFK", activity.warnings)
    web_bucket = _select_bucket(buckets, hostname, "web.tab.current", "browser", activity.warnings)
    activity.afk_filtered = afk_bucket is not None
    if not activity.afk_filtered:
        activity.warnings.append(
            "Window time is unfiltered; it may include time away from the computer."
        )

    timeperiod = _build_timeperiod(start, end)

    # Fetch app usage (with AFK filtering when available)
    top_apps, total_seconds = _fetch_app_usage(client, window_bucket, afk_bucket, timeperiod)
    if not top_apps:
        activity.available = True
        return activity

    activity.available = True
    activity.top_apps = top_apps
    activity.total_active_seconds = total_seconds

    # Fetch browser domains (optional — only if web watcher is present)
    if web_bucket:
        activity.top_domains = _fetch_browser_domains(
            client, window_bucket, web_bucket, afk_bucket, timeperiod
        )

    # Fetch category breakdown (always fetched; conditionality is in the display layer —
    # unmatched events come back as ["Uncategorized"], and a breakdown with no named
    # category is suppressed by the meaningful_categories filter in
    # format_aw_activity_for_prompt)
    rules, activity.category_source = _fetch_category_rules_with_source()
    activity.known_categories = [tuple(path) for path, _rule in rules]
    skipped_warning = _skipped_rules_warning(rules)
    if skipped_warning:
        activity.warnings.append(skipped_warning)
    categories = _fetch_category_usage(client, window_bucket, afk_bucket, timeperiod, rules=rules)
    if categories is None:
        # The rules were never applied, so don't report them as the categories' source.
        activity.warnings.append(
            "the category query failed, so no category breakdown is shown; "
            f"category rules from {activity.category_source} were not applied"
        )
        activity.category_source = None
    else:
        activity.categories = categories

    return activity


def format_aw_activity_for_prompt(activity: AWActivity) -> str:
    """Format ActivityWatch activity as markdown for LLM prompts.

    Returns empty string if AW was unavailable and preserves source coverage for empty periods.

    When categorization produced named categories (from the user's saved rules or
    aw-webui's defaults), the category breakdown is shown first as a high-level
    summary, followed by the per-app breakdown for detail. Category percentages
    are relative to total categorized time (sum of all category durations), not
    total_active_seconds.
    """
    if not activity.available or (
        not activity.top_apps and not activity.warnings and activity.hostname is None
    ):
        return ""

    lines: list[str] = []
    lines.append("## ActivityWatch — Time Tracking")
    lines.append(f"Period: {activity.start_date.isoformat()} to {activity.end_date.isoformat()}")
    if activity.hostname is not None:
        lines.append(f"Host: {activity.hostname}")
    for warning in activity.warnings:
        lines.append(f"- **Coverage**: {warning}")
    if not activity.top_apps:
        lines.append("No window activity reported.")
        return "\n".join(lines) + "\n"
    total_h = activity.total_active_hours
    time_label = "Total active time" if activity.afk_filtered else "Total window time (unfiltered)"
    lines.append(f"- **{time_label}**: {total_h:.1f}h ({activity.total_active_seconds:.0f}s)")
    lines.append("")

    # Show the category breakdown only when categorization produced a named category.
    # Unmatched events come back as ["Uncategorized"]; if that is all there is, a
    # "Uncategorized: 100%" section says nothing — suppress it.
    # Note: meaningful_categories is used only as a gate (did any rule match?).
    # The display loop below uses activity.categories (all categories, including Uncategorized)
    # so that when real rules are configured, the "Uncategorized" remainder is still shown.
    meaningful_categories = [c for c in activity.categories if c.top_level != "Uncategorized"]
    if meaningful_categories:
        lines.append("### Time by Category")
        # Use category total as denominator — avoids dependency on the separate
        # _fetch_app_usage() total which comes from a different HTTP round-trip.
        category_total = sum(c.duration for c in activity.categories)
        max_cats = 12
        sorted_cats = sorted(activity.categories, key=lambda c: c.duration, reverse=True)
        shown = sorted_cats[:max_cats]
        for cat in shown:
            pct = (cat.duration / category_total * 100) if category_total > 0 else 0
            h = cat.duration / 3600
            lines.append(f"- **{cat.name}**: {h:.1f}h ({pct:.0f}%)")
        if len(sorted_cats) > max_cats:
            omitted = len(sorted_cats) - max_cats
            omitted_h = sum(c.duration for c in sorted_cats[max_cats:]) / 3600
            lines.append(f"- *...{omitted} more categories ({omitted_h:.1f}h not shown)*")
        lines.append("")

    lines.append("### Top Applications")
    for app in activity.top_apps[:15]:  # Top 15 apps
        pct = (
            (app.duration / activity.total_active_seconds * 100)
            if activity.total_active_seconds > 0
            else 0
        )
        h = app.duration / 3600
        lines.append(f"- **{app.app}**: {h:.1f}h ({pct:.0f}%)")

    if activity.top_domains:
        lines.append("")
        lines.append("### Top Websites")
        for domain in activity.top_domains[:10]:  # Top 10 domains
            h = domain.duration / 3600
            if h >= 0.1:
                lines.append(f"- **{domain.domain}**: {h:.1f}h")
            else:
                m = domain.duration / 60
                lines.append(f"- **{domain.domain}**: {m:.0f}min")

    lines.append("")
    return "\n".join(lines)
