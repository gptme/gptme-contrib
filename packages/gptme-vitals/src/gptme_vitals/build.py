"""Derive ``core.json`` and ``headline.json`` from page envelopes.

Today an agent hand-builds ``core.json`` as a second contract beside its pages.
Here it is *derived*: each route declares the fixed ``core_dimension`` it feeds,
and the dimension is the rollup of its pages' statuses plus their allowlisted
``core`` projections. ``detail`` never takes part, so the derived file is safe to
pull across agents by construction rather than by a filter someone must remember.

The output uses the package's ``fleet`` helpers for the two fleet envelopes.
Page status validation and blind-page accounting remain stricter than the legacy
hand-built envelope API.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from gptme_vitals.envelope import (
    PageEnvelope,
    Status,
    roll_up_envelopes,
    utcnow_rfc3339,
)
from gptme_vitals.fleet import CORE_SCHEMA as CORE_SCHEMA
from gptme_vitals.fleet import HEADLINE_SCHEMA as HEADLINE_SCHEMA
from gptme_vitals.fleet import make_core, make_headline
from gptme_vitals.routes import DashboardRoute, RouteRegistry

#: Keys the rollup computes. A page's ``core`` projection may not set them, or a
#: page could overwrite the derived status the whole design exists to compute.
RESERVED_DIMENSION_KEYS = frozenset({"status", "pages_total", "pages_unknown"})

#: Root fields of ``core@1``. A dimension named after one would overwrite it
#: when the dimensions are merged in, leaving a file that breaks the format.
RESERVED_ROOT_KEYS = frozenset({"schema", "agent", "generated_at", "status"})


class BuildError(ValueError):
    """The envelopes and registry cannot be turned into a valid core/headline."""


def headline_link(
    route: DashboardRoute, base_url: str | None, *, portal_href: str = "/"
) -> str:
    """Resolve the headline route's link to the absolute URL ``headline.json`` carries.

    The fleet view may be served on a different host, so a relative ``href`` needs
    the producing agent's absolute HTTP(S) ``base_url``. An envelope-only route has
    no page, so its headline links ``portal_href``, where its card is. Raises
    :class:`BuildError` when no absolute HTTP(S) link results.
    """
    href = route.href if route.href is not None else portal_href
    try:
        if route.is_external:
            destination = urlsplit(href)
            if destination.scheme not in {"http", "https"} or not destination.hostname:
                raise BuildError(
                    f"headline route {route.slug!r} needs an absolute HTTP(S) link"
                )
        if base_url is not None:
            base = urlsplit(base_url)
            if base.scheme not in {"http", "https"} or not base.hostname:
                raise BuildError("base_url must be an absolute HTTP(S) URL")
        link = urljoin(base_url or "", href)
        parsed = urlsplit(link)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise BuildError(
                f"headline route {route.slug!r} needs an absolute HTTP(S) link; "
                "supply base_url for relative routes"
            )
    except ValueError as exc:
        raise BuildError(f"headline requires an absolute HTTP(S) URL: {exc}") from exc
    return link


def _dimension_source_timestamp(pages: Iterable[PageEnvelope | None]) -> str | None:
    """Oldest contributing observation, or unknown if any source age is unknown.

    An existing projection can name evidence older than its page envelope. Keep
    that age too, rather than making an old observation fresh when rerendered.
    """
    oldest: tuple[datetime, str] | None = None
    for page in pages:
        if page is None:
            return None
        values = [page.generated_at]
        if page.core and "source_timestamp" in page.core:
            values.append(page.core["source_timestamp"])
        for value in values:
            if not isinstance(value, str):
                return None
            try:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
            if stamp.tzinfo is None or stamp.utcoffset() is None:
                return None
            if oldest is None or stamp < oldest[0]:
                oldest = stamp, value
    return oldest[1] if oldest is not None else None


def derive_core(
    registry: RouteRegistry,
    envelopes: Iterable[PageEnvelope],
    *,
    agent: str,
    generated_at: str | None = None,
    base_url: str | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Return ``(core, headline)`` derived from ``envelopes``.

    A route that declares a ``core_dimension`` but emitted no envelope is a blind
    page: it counts toward ``pages_total`` and ``pages_unknown`` and cannot
    contribute a status, so a dimension never reads healthier than its evidence.
    Raises :class:`BuildError` for an envelope no route owns, two envelopes for
    one slug, a ``core`` projection that sets a reserved key or collides with a
    sibling page's key, or a headline route whose page emitted nothing.
    Relative headline links require an absolute HTTP(S) ``base_url`` for the
    producing agent: the fleet view may be served on a different host. Public
    ``lines[0]`` supplies the optional subtitle; private ``detail`` never does.
    """
    generated_at = generated_at or utcnow_rfc3339()
    by_slug: dict[str, PageEnvelope] = {}
    for env in envelopes:
        if env.slug in by_slug:
            raise BuildError(f"two envelopes for slug {env.slug!r}")
        if registry.get_by_slug(env.slug) is None:
            raise BuildError(f"envelope for unregistered slug {env.slug!r}")
        by_slug[env.slug] = env

    for name in registry.core_dimensions():
        if name in RESERVED_ROOT_KEYS:
            raise BuildError(
                f"core_dimension {name!r} collides with a core@1 root field"
            )

    dimensions: dict[str, dict[str, object]] = {}
    statuses: list[PageEnvelope] = []
    for name, routes in registry.core_dimensions().items():
        pages = [
            by_slug.get(r.slug)
            or PageEnvelope(
                slug=r.slug,
                status=Status.NO_DATA,
                headline="no envelope emitted",
                generated_at=generated_at,
            )
            for r in routes
        ]
        projection: dict[str, object] = {}
        owners: dict[str, str] = {}
        for page in pages:
            for key, value in (page.core or {}).items():
                if key == "source_timestamp":
                    # Provenance is combined below, not an ordinary projection
                    # key that must have a single owner within the dimension.
                    continue
                if key in RESERVED_DIMENSION_KEYS:
                    raise BuildError(
                        f"{page.slug}: core key {key!r} is computed by the rollup"
                    )
                if key in owners:
                    raise BuildError(
                        f"core key {key!r} in dimension {name!r} set by both "
                        f"{owners[key]!r} and {page.slug!r}"
                    )
                owners[key] = page.slug
                projection[key] = value
        rollup = roll_up_envelopes(pages)
        # Computed fields are written last so nothing above can shadow them.
        dimensions[name] = {
            **projection,
            "status": str(rollup.status),
            "pages_total": rollup.pages_total,
            "pages_unknown": rollup.pages_unknown,
            "source_timestamp": _dimension_source_timestamp(
                by_slug.get(route.slug) for route in routes
            ),
        }
        statuses.append(
            PageEnvelope(
                slug=name,
                status=rollup.status,
                headline="",
                generated_at=generated_at,
            )
        )

    # Status of the whole: worst rankable dimension; all-blind (or no dimensions)
    # is unknown, never healthy.
    overall = roll_up_envelopes(statuses).status
    core = make_core(
        agent, status=str(overall), generated_at=generated_at, **dimensions
    )

    route = registry.headline_route()
    if not route.is_public:
        # headline.json copies the page's headline text, label and link into a
        # file other agents pull; a private page promised to stay out of that.
        raise BuildError(f"headline route {route.slug!r} is private")
    headline_page = by_slug.get(route.slug)
    if headline_page is None:
        raise BuildError(
            f"headline route {route.slug!r} emitted no envelope; "
            "headline.json would be undefined"
        )
    link = headline_link(route, base_url, portal_href=registry.portal_href)
    headline = make_headline(
        agent,
        route.label,
        headline_page.headline,
        status=str(headline_page.status),
        generated_at=generated_at,
        link=link,
        detail=(headline_page.lines[0] or None) if headline_page.lines else None,
    )
    return core, headline


def _atomic_write(path: Path, content: str) -> None:
    """Write via a unique temp file in the same directory, then rename over ``path``.

    A fixed temp name would let two builds into one directory rename each
    other's half-written file.
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
        # mkstemp is 0600; core.json and headline.json are meant to be pulled
        # by other agents and read by the web server, which may be another user.
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def write_core_files(
    vitals_dir: str | Path, core: dict[str, object], headline: dict[str, object]
) -> None:
    """Replace each JSON file atomically, not the pair as one transaction.

    Concurrent builders must serialize their read/derive/write cycle (the build
    CLI holds a lock). Readers can see different generations between the two
    replacements; neither individual file is ever partially written.
    """
    out = Path(vitals_dir)
    out.mkdir(parents=True, exist_ok=True)
    _atomic_write(out / "core.json", json.dumps(core, indent=2) + "\n")
    _atomic_write(out / "headline.json", json.dumps(headline, indent=2) + "\n")
