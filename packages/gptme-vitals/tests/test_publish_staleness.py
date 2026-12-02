"""Age-aware loading: a page whose emitter died must not stay healthy."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from gptme_vitals.cli import run_build
from gptme_vitals.envelope import ENVELOPE_SCHEMA, PageEnvelope, Status, utcnow_rfc3339
from gptme_vitals.publish import (
    MAX_CLOCK_SKEW,
    STALE_AFTER_INTERVALS,
    PublishError,
    check_roots,
    load_envelope,
    load_envelopes,
    mark_stale,
    publish_page,
    summary_path,
)
from gptme_vitals.routes import DashboardRoute, RefreshCadence, RouteKind, RouteRegistry
from gptme_vitals.timers import CALENDAR

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
SCHEDULED = [c for c in RefreshCadence if c.interval is not None]
UNSCHEDULED = [RefreshCadence.MANUAL, RefreshCadence.N_A]


def _route(slug: str = "p", **kw: object) -> DashboardRoute:
    base: dict[str, object] = dict(
        slug=slug,
        label=slug.title(),
        href=f"/{slug}/",
        kind=RouteKind.STATIC,
        section="d",
        cadence=RefreshCadence.HOURLY,
        description=slug,
        output_path=f"{slug}/index.html",
        summary_source=f"{slug}/summary.json",
    )
    base.update(kw)
    return DashboardRoute(**base)  # type: ignore[arg-type]


def _stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _env(
    generated_at: str, status: Status = Status.HEALTHY, slug: str = "p"
) -> PageEnvelope:
    return PageEnvelope(
        slug=slug, status=status, headline="h", generated_at=generated_at
    )


def _store(root: Path, route: DashboardRoute, **fields: object) -> Path:
    path = summary_path(route, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": ENVELOPE_SCHEMA,
        "slug": route.slug,
        "status": "healthy",
        "headline": "h",
        **fields,
    }
    path.write_text(json.dumps(payload))
    return path


def test_every_scheduled_cadence_has_an_interval() -> None:
    assert set(SCHEDULED) == set(CALENDAR)
    assert set(SCHEDULED) | set(UNSCHEDULED) == set(RefreshCadence)


@pytest.mark.parametrize("cadence", SCHEDULED)
def test_stale_only_past_the_cadence_threshold(cadence: RefreshCadence) -> None:
    assert cadence.interval is not None
    limit = STALE_AFTER_INTERVALS * cadence.interval
    route = _route(cadence=cadence)
    second = timedelta(seconds=1)
    at = mark_stale(_env(_stamp(NOW - limit)), route, now=NOW)
    past = mark_stale(_env(_stamp(NOW - limit - second)), route, now=NOW)
    assert (at.status, past.status) == (Status.HEALTHY, Status.STALE)


@pytest.mark.parametrize("cadence", UNSCHEDULED)
def test_unscheduled_routes_never_age(cadence: RefreshCadence) -> None:
    env = _env(_stamp(NOW - timedelta(days=400)))
    assert mark_stale(env, _route(cadence=cadence), now=NOW) is env


@pytest.mark.parametrize("cadence", [RefreshCadence.HOURLY, *UNSCHEDULED])
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "yesterday",
        "2026-12-02",
        "2026-12-02T12:00:00",
        "2026-13-45T99:00:00Z",
        "0001-01-01T00:00:00+14:00",
    ],
)
def test_unusable_timestamp_fails_closed(cadence: RefreshCadence, bad: str) -> None:
    marked = mark_stale(_env(bad), _route(cadence=cadence), now=NOW)
    assert marked.status is Status.STALE


@pytest.mark.parametrize("cadence", [RefreshCadence.HOURLY, *UNSCHEDULED])
def test_future_timestamp_fails_closed_beyond_clock_skew(
    cadence: RefreshCadence,
) -> None:
    route = _route(cadence=cadence)
    ok = mark_stale(_env(_stamp(NOW + MAX_CLOCK_SKEW)), route, now=NOW)
    bad = mark_stale(
        _env(_stamp(NOW + MAX_CLOCK_SKEW + timedelta(seconds=1))), route, now=NOW
    )
    assert (ok.status, bad.status) == (Status.HEALTHY, Status.STALE)


def test_non_utc_offsets_are_compared_as_instants() -> None:
    route = _route(cadence=RefreshCadence.FIVE_MIN)
    fresh = _env("2026-12-02T13:59:00+02:00")
    old = _env("2026-12-02T13:30:00+02:00")
    assert mark_stale(fresh, route, now=NOW).status is Status.HEALTHY
    assert mark_stale(old, route, now=NOW).status is Status.STALE


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (Status.DOWN, Status.DOWN),
        (Status.DEGRADED, Status.DEGRADED),
        (Status.STALE, Status.STALE),
        (Status.HEALTHY, Status.STALE),
        (Status.UNKNOWN, Status.STALE),
        (Status.NO_DATA, Status.STALE),
    ],
)
def test_age_never_improves_a_status(status: Status, expected: Status) -> None:
    env = _env(_stamp(NOW - timedelta(days=1)), status)
    assert mark_stale(env, _route(), now=NOW).status is expected


def test_only_the_status_changes() -> None:
    env = PageEnvelope(
        slug="p",
        status=Status.HEALTHY,
        headline="h",
        generated_at=_stamp(NOW - timedelta(days=1)),
        lines=("a", "b"),
        detail={"d": 1},
        core={"calls": 3},
    )
    marked = mark_stale(env, _route(), now=NOW)
    assert {**marked.to_private(), "status": "healthy"} == env.to_private()


def test_naive_now_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        mark_stale(_env(_stamp(NOW)), _route(), now=datetime(2026, 12, 2))


def test_load_envelopes_marks_by_route_and_leaves_files_alone(tmp_path: Path) -> None:
    fast = _route("fast", cadence=RefreshCadence.FIVE_MIN)
    slow = _route("slow", cadence=RefreshCadence.HOURLY)
    registry = RouteRegistry((fast, slow))
    stamp = _stamp(NOW - timedelta(minutes=30))
    private, public = tmp_path / "private", tmp_path / "public"
    for slug in ("fast", "slow"):
        publish_page(
            registry,
            _env(stamp, slug=slug),
            private_root=private,
            public_root=public,
        )
    before = summary_path(fast, private).read_bytes()
    loaded = {e.slug: e.status for e in load_envelopes(registry, private, now=NOW)}
    assert loaded == {"fast": Status.STALE, "slow": Status.HEALTHY}
    assert summary_path(fast, private).read_bytes() == before
    raw = load_envelope(fast, private)
    assert raw is not None and raw.status is Status.HEALTHY


@pytest.mark.parametrize("fields", [{}, {"generated_at": None}, {"generated_at": 1}])
def test_missing_timestamp_loads_as_stale(
    tmp_path: Path, fields: dict[str, object]
) -> None:
    route = _route()
    _store(tmp_path, route, **fields)
    direct = load_envelope(route, tmp_path)
    assert direct is not None and direct.status is Status.STALE
    (loaded,) = load_envelopes(RouteRegistry((route,)), tmp_path)
    assert loaded.status is Status.STALE


def test_missing_timestamp_keeps_a_worse_status(tmp_path: Path) -> None:
    route = _route()
    _store(tmp_path, route, status="down")
    (loaded,) = load_envelopes(RouteRegistry((route,)), tmp_path)
    assert loaded.status is Status.DOWN


def test_dead_emitter_turns_stale_in_portal_and_core(tmp_path: Path) -> None:
    registry = RouteRegistry(
        (
            _route("live", core_dimension="activity", is_headline=True),
            _route("dead", core_dimension="services"),
        ),
        portal=_route(
            "portal", href="/", output_path="index.html", summary_source=None
        ),
    )
    private, public = tmp_path / "private", tmp_path / "public"

    def build(pages: tuple[str, ...], dead_at: str) -> dict[str, dict[str, object]]:
        code = run_build(
            registry,
            {
                "live": lambda: _env(utcnow_rfc3339(), slug="live"),
                "dead": lambda: _env(dead_at, slug="dead"),
            },
            pages=pages,
            private_root=private,
            public_root=public,
            agent="a",
            base_url="https://x.example/",
            out=lambda _line: None,
        )
        assert code == 0
        core: dict[str, dict[str, object]] = json.loads(
            (public / "core.json").read_text()
        )
        return core

    assert build((), utcnow_rfc3339())["services"]["status"] == "healthy"
    assert ">stale<" not in (public / "index.html").read_text()
    # The "dead" emitter stops; only "live" keeps building.
    stored = summary_path(registry.routes[1], private)
    data = json.loads(stored.read_text())
    data["generated_at"] = _stamp(datetime.now(timezone.utc) - timedelta(hours=4))
    stored.write_text(json.dumps(data))
    core = build(("live",), "unused")
    assert core["services"]["status"] == core["status"] == "stale"
    assert core["activity"]["status"] == "healthy"
    for page in ("index.html", "dead/index.html"):
        assert ">stale<" in (public / page).read_text()


def test_any_symlink_in_the_served_tree_is_refused(tmp_path: Path) -> None:
    """The rule the ``check_roots`` docstring states, asset symlinks included."""
    private, public = tmp_path / "private", tmp_path / "public"
    (public / "assets").mkdir(parents=True)
    shared = public / "assets" / "shared.css"
    shared.write_text("body {}")
    check_roots(private, public)
    for link, target in (
        (public / "inside.css", shared),
        (public / "outside.css", tmp_path / "elsewhere.css"),  # dangling
        (public / "linked-dir", public / "assets"),
    ):
        link.symlink_to(target)
        with pytest.raises(PublishError, match="contains a symlink"):
            check_roots(private, public)
        link.unlink()
    alias = tmp_path / "www"
    alias.symlink_to(public)
    check_roots(private, alias)
