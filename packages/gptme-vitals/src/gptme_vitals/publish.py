"""Write page envelopes into a private root and a public (served) root.

Route-level filtering cannot protect the data files in a served tree: a page's
``summary.json`` is a file in the HTTP root whether or not the nav links to it.
So the split is made at write time, by construction:

* the **private root** receives every page's :meth:`PageEnvelope.to_private`
  (including ``detail``), and is the only place ``detail`` is ever written;
* the **public root** receives :meth:`PageEnvelope.to_public` for ``PUBLIC``
  routes only, and nothing at all for ``PRIVATE`` ones.

The two roots must not overlap, or the private root would be reachable through
the public one. A partial rebuild re-reads the other pages from the **private** root, so a
private page that feeds a dimension counts the same whether it was rebuilt this
run or not. Only ``status``/``page_status``/``headline``/``lines``/``core`` (and the
slug and ``generated_at``) are read back;
``detail`` is dropped on load, and ``core.json`` is derived from ``core`` alone.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from gptme_vitals.envelope import ENVELOPE_SCHEMA, PageEnvelope, Status
from gptme_vitals.routes import DashboardRoute, RouteRegistry


class PublishError(ValueError):
    """An envelope cannot be written without breaking the private/public split."""


def check_roots(private_root: Path, public_root: Path) -> None:
    """Require disjoint roots and a served tree without symlink aliases.

    Raises :class:`PublishError` when the resolved roots overlap, or when
    ``public_root`` contains **any** symlink: to a file or a directory, dangling
    or not, and even when its target is inside the served tree. Copy shared
    assets (stylesheets, scripts, images) into the public root instead of
    symlinking them. ``public_root`` itself may be a symlink; nothing below it
    may be.
    """
    private, public = private_root.resolve(), public_root.resolve()
    if (
        private == public
        or private.is_relative_to(public)
        or public.is_relative_to(private)
    ):
        raise PublishError(
            f"private root {private} and public root {public} overlap; "
            "detail would be reachable through the served tree"
        )

    # An unrelated served alias can expose private data even when no output
    # path traverses it. Reject all aliases, including dangling links that a
    # later private write could populate. Do not follow directory links.
    def scan_error(exc: OSError) -> None:
        raise PublishError(f"cannot inspect served tree {public}: {exc}") from exc

    try:
        public.stat()
    except FileNotFoundError:
        return  # A first build has no served tree to inspect yet.
    for directory, dirs, files in os.walk(public, onerror=scan_error):
        for name in (*dirs, *files):
            entry = Path(directory) / name
            if entry.is_symlink():
                raise PublishError(f"served tree contains a symlink: {entry}")


def _relative_inside(slug: str, source: str, root: Path, what: str) -> Path:
    rel = PurePosixPath(source)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise PublishError(
            f"route {slug!r}: {what} {source!r} must be a relative path inside the root"
        )
    target = root.joinpath(*rel.parts)
    # Even an in-root directory symlink can alias another output or the lock
    # inode. Reject directory aliases instead of maintaining a second set of
    # filesystem-dependent collision keys. A symlink used as the root is fine.
    parent = root
    for part in rel.parts[:-1]:
        parent /= part
        if parent.is_symlink():
            raise PublishError(
                f"route {slug!r}: {what} {source!r} passes through a symlink"
            )
    if not target.parent.resolve().is_relative_to(root.resolve()):
        raise PublishError(
            f"route {slug!r}: {what} {source!r} resolves outside {root} "
            "through a symlink"
        )
    return target


def summary_path(route: DashboardRoute, root: Path) -> Path:
    """Where ``route``'s envelope lives under ``root``.

    Raises :class:`PublishError` for a route with no ``summary_source`` or one
    that would escape ``root``.
    """
    if route.summary_source is None:
        raise PublishError(f"route {route.slug!r} has no summary_source")
    return _relative_inside(route.slug, route.summary_source, root, "summary_source")


def revoke_public_route(route: DashboardRoute, root: Path) -> None:
    """Remove registered files and historical envelopes owned by a private route.

    Envelopes identify their owner independently of the current registry path,
    so removing or renaming summary_source cannot strand a served summary.
    """
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_bytes())
        except (ValueError, UnicodeError, RecursionError):
            continue
        if (
            isinstance(data, dict)
            and data.get("schema") == ENVELOPE_SCHEMA
            and data.get("slug") == route.slug
        ):
            path.unlink()
    for what, source in (
        ("summary_source", route.summary_source),
        ("output_path", route.output_path),
    ):
        if source is not None:
            _relative_inside(route.slug, source, root, what).unlink(missing_ok=True)


def portal_path(registry: RouteRegistry, root: Path) -> Path | None:
    """Where the portal page is written, or ``None`` if the registry has none."""
    portal = registry.portal
    if portal is None or portal.output_path is None:
        return None
    return _relative_inside(portal.slug, portal.output_path, root, "output_path")


#: Files the build derives into the public root; no page may write to them.
RESERVED_PUBLIC_FILES = ("core.json", "headline.json")
LOCK_NAME = ".gptme-vitals.lock"


def check_outputs(registry: RouteRegistry) -> None:
    """Raise if outputs share a file or use an output file as a directory.

    Covers summary sources, the portal page, the derived ``core.json`` and
    ``headline.json``, and other routes' ``output_path`` values. Compared
    case-insensitively so a case-insensitive filesystem cannot merge two paths
    that look distinct here. A shared path would otherwise make the later write
    silently replace the earlier page, which the loader then counts as blind.
    """
    owners: dict[tuple[str, ...], list[tuple[str, str]]] = {}

    def claim(kind: str, owner: str, path: str | None) -> None:
        if path is None:
            return
        key = tuple(part.casefold() for part in PurePosixPath(path).parts)
        owners.setdefault(key, []).append((kind, owner))

    claim("build lock", LOCK_NAME, LOCK_NAME)
    for name in RESERVED_PUBLIC_FILES:
        claim("derived file", name, name)
    portal = registry.portal
    if portal is not None:
        claim("portal output_path", portal.slug, portal.output_path)
        claim("summary_source", portal.slug, portal.summary_source)
    for route in registry.routes:
        claim("summary_source", route.slug, route.summary_source)
        claim("output_path", route.slug, route.output_path)
    for key, claims in owners.items():
        for length in range(1, len(key)):
            ancestor = key[:length]
            if ancestor in owners:
                raise PublishError(
                    f"{'/'.join(ancestor)} is an output file and an ancestor "
                    f"of output {'/'.join(key)}"
                )
        # Plain output_path/output_path repeats are the registry's own business.
        if len(claims) > 1 and any(kind != "output_path" for kind, _ in claims):
            who = ", ".join(f"{kind} of {owner!r}" for kind, owner in claims)
            raise PublishError(
                f"{'/'.join(key)} is written by more than one output: {who}"
            )


def _make_public_parents(directory: Path) -> None:
    """Make new served directories traversable, preserving existing permissions."""
    if directory.is_dir():
        return
    _make_public_parents(directory.parent)
    try:
        directory.mkdir()
    except FileExistsError:
        if not directory.is_dir():
            raise
    else:
        directory.chmod(0o755)


def _atomic_write(path: Path, content: str | bytes, *, mode: int) -> None:
    if mode & 0o044:
        _make_public_parents(path.parent)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(
                content.encode("utf-8") if isinstance(content, str) else content
            )
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    """Atomically write ``content`` to ``path`` (parents created)."""
    _atomic_write(path, content, mode=mode)


def write_private_html(
    pages: Mapping[str, str], *, private_root: Path, public_root: Path
) -> tuple[Path, ...]:
    """Write offline views outside the served root, atomically per file at 0600.

    Check every output before writing any file. As with core/headline output,
    callers must serialize concurrent writers; the set is not one transaction.
    """
    check_roots(private_root, public_root)
    targets = tuple(
        _relative_inside("private", name, private_root, "page path") for name in pages
    )
    for target in targets:
        if target.is_symlink() or target.is_dir():
            raise PublishError("private page output contains a symlink or directory")
    for target, content in zip(targets, pages.values()):
        write_text(target, content, mode=0o600)
    return targets


def publish_page(
    registry: RouteRegistry,
    envelope: PageEnvelope,
    *,
    private_root: str | Path,
    public_root: str | Path,
) -> list[Path]:
    """Write ``envelope`` to the roots its route's visibility allows.

    Returns the paths written (private first). The private copy is mode 0600;
    the public copy is world-readable like the rest of the served tree.
    """
    private, public = Path(private_root), Path(public_root)
    check_roots(private, public)
    check_outputs(registry)
    route = registry.get_by_slug(envelope.slug)
    if route is None:
        raise PublishError(f"envelope for unregistered slug {envelope.slug!r}")
    written: list[Path] = []
    if not route.is_public:
        # A route that used to be public may have a served copy; leaving it would
        # keep its headline, lines and core reachable at the old URL.
        revoke_public_route(route, public)
    target = summary_path(route, private)
    # Resolve and serialize both destinations before changing either file.
    public_target = summary_path(route, public) if route.is_public else None
    private_content = json.dumps(envelope.to_private(), indent=2) + "\n"
    public_content = json.dumps(envelope.to_public(), indent=2) + "\n"
    previous = target.read_bytes() if target.exists() else None
    _atomic_write(target, private_content, mode=0o600)
    written.append(target)
    if public_target is not None:
        try:
            _atomic_write(public_target, public_content, mode=0o644)
        except Exception:
            # Derivation reloads private files, so a failed served write must
            # not leave a newer private observation feeding shared outputs.
            if previous is None:
                target.unlink()
            else:
                _atomic_write(target, previous, mode=0o600)
            raise
        written.append(public_target)
    return written


def load_envelope(route: DashboardRoute, root: str | Path) -> PageEnvelope | None:
    """Read ``route``'s stored envelope back from ``root``, or ``None`` if unusable.

    A missing, unparsable or wrongly-shaped file is a blind page, not an error:
    ``derive_core`` counts it in ``pages_unknown`` instead of reading it as
    healthy. A file carrying an unrecognised status is also blind rather than
    raising, so one corrupt page cannot stop every other page being rebuilt.
    ``detail`` is never loaded.

    The stored status is returned whatever its age; :func:`load_envelopes` adds
    the age check. The exception is a missing or non-string ``generated_at``,
    which can never be age-checked: it loads as ``""`` and is marked stale here.
    """
    try:
        path = summary_path(route, Path(root))
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, PublishError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("schema") != ENVELOPE_SCHEMA:
        return None
    if data.get("slug") != route.slug:
        return None
    lines = data.get("lines", [])
    if not isinstance(lines, list):
        return None
    core = data.get("core")
    if core is not None and not isinstance(core, dict):
        return None
    stamp = data.get("generated_at")
    try:
        envelope = PageEnvelope(
            slug=route.slug,
            status=data["status"],
            headline=data["headline"],
            generated_at=stamp if isinstance(stamp, str) else "",
            lines=tuple(lines),
            core=core,
            page_status=data.get("page_status"),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return envelope if isinstance(stamp, str) else _as_stale(envelope)


#: An envelope older than this many refresh intervals is stale. Three allows one
#: missed run plus a slow one before a page is called stale.
STALE_AFTER_INTERVALS = 3

#: Clock skew tolerated before a future ``generated_at`` counts as unusable.
#: Same allowance as ``fleet_view``.
MAX_CLOCK_SKEW = timedelta(seconds=60)

#: Statuses ranked worse than stale; age must not make a page look better.
_WORSE_THAN_STALE = (Status.DOWN, Status.DEGRADED)


def _as_stale(envelope: PageEnvelope) -> PageEnvelope:
    if envelope.status in _WORSE_THAN_STALE:
        return envelope
    return replace(envelope, status=Status.STALE)


def _parse_timestamp(value: str) -> datetime | None:
    """``value`` as an aware UTC datetime, or ``None`` if it names no instant."""
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.utcoffset() is None:
            return None
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def mark_stale(
    envelope: PageEnvelope, route: DashboardRoute, *, now: datetime | None = None
) -> PageEnvelope:
    """``envelope`` with status ``stale`` when its age exceeds ``route``'s cadence.

    Stale means older than :data:`STALE_AFTER_INTERVALS` refresh intervals. A
    timestamp that is unparsable, has no timezone, or is more than
    :data:`MAX_CLOCK_SKEW` in the future proves no age, so it is stale too,
    whatever the cadence. ``manual`` and ``n/a`` routes have no interval and so
    never become stale by age. ``down`` and ``degraded`` are kept: they rank
    worse than ``stale``. Nothing but the status changes.
    """
    now = datetime.now(timezone.utc) if now is None else now
    if now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    stamp = _parse_timestamp(envelope.generated_at)
    if stamp is None:
        return _as_stale(envelope)
    age = now - stamp
    interval = route.cadence.interval
    if age < -MAX_CLOCK_SKEW or (
        interval is not None and age > STALE_AFTER_INTERVALS * interval
    ):
        return _as_stale(envelope)
    return envelope


def load_envelopes(
    registry: RouteRegistry,
    root: str | Path,
    *,
    exclude: Iterable[str] = (),
    now: datetime | None = None,
) -> list[PageEnvelope]:
    """Every usable stored envelope under ``root``, minus the slugs in ``exclude``.

    Each is passed through :func:`mark_stale`, so a page whose emitter died
    stops reading as healthy. The stored files are not changed.
    """
    skip = set(exclude)
    now = datetime.now(timezone.utc) if now is None else now
    loaded: list[PageEnvelope] = []
    for route in registry.envelope_routes():
        if route.slug in skip:
            continue
        envelope = load_envelope(route, root)
        if envelope is not None:
            loaded.append(mark_stale(envelope, route, now=now))
    return loaded
