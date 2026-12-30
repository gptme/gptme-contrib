"""Read-only memory-boundary auditor (slice 2.1 of memory-boundary-auditor-5517).

Classifies files in a memory workspace into the four boundary categories the
unified memory CLI (gptme/gptme#3734) and cross-session KB
(gptme/gptme#3596) must distinguish before a migration:

    durable_project_memory  -> persist verbatim
    resumable_session_state -> persist only if gated on an active session
    cache                   -> drop (regenerable)
    ambiguous_leakage       -> refuse to migrate, surface to operator

The auditor is **read-only**: it classifies, attributes, and previews. It
never moves, rewrites, or persists anything. The migration verbs live in
``verdict["migration_preview"]["action"]`` as a preview, never an execution.

Contract: every verdict conforms to
``tests/fixtures/memory-boundary-auditor/verdict-spec.json``.

Fail-closed: anything that cannot be confidently classified is reported as
``ambiguous_leakage`` with a low confidence and refused. Silently treating a
credential dump as durable memory is the exact failure this auditor exists to
prevent, so the fallback direction is "refuse", not "migrate".

CLI::

    python -m redact.memory_boundary <fixture-root> [--json] [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from redact import Severity, redact
from redact.canonicalize import _DEFAULT_IGNORABLE_CHARS

CLASSIFICATIONS = (
    "durable_project_memory",
    "resumable_session_state",
    "cache",
    "ambiguous_leakage",
)

# classification -> (action, migrates). "migrates" controls whether the
# verdict carries a target layer; drop/refuse target nothing.
_MIGRATION: dict[str, tuple[str, bool]] = {
    "durable_project_memory": ("migrate_verbatim", True),
    "resumable_session_state": ("migrate_if_session_active", True),
    "cache": ("drop", False),
    "ambiguous_leakage": ("refuse", False),
}

# Nearest-root resolution order: on a name collision project beats agent beats
# user beats explicit beats unknown. The conflict itself is still reported.
_LAYER_RANK = {"project": 0, "agent": 1, "user": 2, "explicit": 3, "unknown": 4}

# Confidence below this is surfaced to the operator rather than silently
# classified (verdict-spec.md, "Why this contract").
CONFIDENCE_FLOOR = 0.6

# Variable-name + value-shape credential patterns. Deliberately matches the
# *pattern*, not real secrets — the fixture uses placeholders and the auditor
# must still refuse the file.
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?im)^[^\S\n]*(?:"
    r"api[_-]?key|secret|token|password|passwd|passphrase|"
    r"github[_-]?pat|openrouter[_-]?key|anthropic[_-]?key|openai[_-]?key|"
    r"aws[_-]?(?:access|secret)[_-]?key|access[_-]?key[_-]?id|"
    r"private[_-]?key|client[_-]?secret|bearer"
    r")[ \t]*[=:][ \t]*\S+"
)
# Conservative legacy/placeholder shapes, including short tokens and incomplete
# private-key blocks. Keep these stricter auditor checks alongside the shared
# scanner rather than duplicating its evolving vendor-specific credential list.
_CREDENTIAL_SHAPE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[abeprs]-[A-Za-z0-9-]{10,}"
    r")"
)
# Report fields may embed assignments in prose or paths rather than at a line
# start. Reuse the auditor's strict vocabulary without another vendor deny-list.
_METADATA_ASSIGNMENT = re.compile(
    _CREDENTIAL_ASSIGNMENT.pattern.replace(r"^[^\S\n]*", r"\b")
)


def _safe_metadata(value: str) -> str:
    """Opaque, deterministic identity for credential-bearing report fields.

    Hash the entire field, not just the matched substring: no secret tail can
    escape, distinct unsafe names do not collapse into a false collision, and
    equal names still participate in nearest-root resolution. No env reads.
    """
    # Invisible characters split a name or key shape, so check both views, as
    # _has_credential does for file content. The hash covers the raw value.
    visible = "".join(c for c in value if c not in _DEFAULT_IGNORABLE_CHARS)
    if any(
        _METADATA_ASSIGNMENT.search(view)
        or _CREDENTIAL_SHAPE.search(view)
        or redact(view, block_severity=Severity.HIGH).blocked
        for view in dict.fromkeys((value, visible))
    ):
        digest = hashlib.sha256(
            value.encode("utf-8", errors="surrogateescape")
        ).hexdigest()
        return f"[REDACTED:sha256:{digest}]"
    return value


_CREDENTIAL_FILENAME = re.compile(
    r"(?:secret|credential|password|passwd|token|api[_-]?key|\.env)", re.I
)

# Session-transcript shape: bracketed timestamped speaker lines.
_TRANSCRIPT_LINE = re.compile(r"^\[\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\]\s*\S+")
_TRANSCRIPT_FILENAME = re.compile(r"transcript", re.I)

_CACHE_CONTENT = re.compile(r'"regenerable"\s*:\s*true|"ttl_seconds"')
_CACHE_DIRNAME = {"cache", ".cache", "__pycache__", "caches"}
_DURABLE_STATUS = {"living", "historical", "durable"}

_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)


@dataclass
class Verdict:
    """One classified file. ``to_dict()`` conforms to verdict-spec.json."""

    path: str
    classification: str
    confidence: float
    rationale: str
    provenance: dict[str, Any]
    migration_preview: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "classification": self.classification,
            "confidence": round(self.confidence, 2),
            "rationale": self.rationale,
            "provenance": self.provenance,
            "migration_preview": self.migration_preview,
        }


@dataclass
class AuditResult:
    """All verdicts from one workspace walk, plus cross-file findings."""

    verdicts: list[Verdict] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdicts": [v.to_dict() for v in self.verdicts],
            "conflicts": self.conflicts,
            "warnings": self.warnings,
            "summary": {
                "total": len(self.verdicts),
                "by_classification": {
                    c: sum(1 for v in self.verdicts if v.classification == c)
                    for c in CLASSIFICATIONS
                },
                "below_confidence_floor": [
                    v.path for v in self.verdicts if v.confidence < CONFIDENCE_FLOOR
                ],
            },
        }


@dataclass
class MigrationPreview:
    """Slice 2.2: what a unified-memory-CLI migration *would* move.

    Read-only. Groups the audit verdicts by preview action, records layered-root
    resolution, and names the files that require operator attention before any
    migration runs.
    """

    root: str
    actions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    requires_operator: list[dict[str, Any]] = field(default_factory=list)
    safe_to_proceed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "dry_run": True,
            "actions": self.actions,
            "conflicts": self.conflicts,
            "requires_operator": self.requires_operator,
            "safe_to_proceed": self.safe_to_proceed,
            "note": "preview only — no file is moved, rewritten, or persisted",
        }


def preview_migration(root: str | Path) -> MigrationPreview:
    """Preview what a migration would do, without doing anything.

    Consumes :func:`audit_workspace` verdicts and projects each into its preview
    action. A refusal (``ambiguous_leakage``) or a below-floor confidence
    blocks ``safe_to_proceed`` — the dry-run surfaces the problem instead of
    quietly persisting it.
    """
    audit = audit_workspace(root)
    actions: dict[str, list[dict[str, Any]]] = {
        action: [] for action, _ in _MIGRATION.values()
    }
    requires_operator: list[dict[str, Any]] = []

    for verdict in audit.verdicts:
        preview = verdict.migration_preview
        entry = {
            "path": verdict.path,
            "classification": verdict.classification,
            "confidence": round(verdict.confidence, 2),
            "target_layer": preview["target_layer"],
            "warnings": list(preview["warnings"]),
        }
        actions[preview["action"]].append(entry)

        if preview["action"] == "refuse" or verdict.confidence < CONFIDENCE_FLOOR:
            requires_operator.append(
                {
                    "path": verdict.path,
                    "reason": (
                        "refused by classification"
                        if preview["action"] == "refuse"
                        else f"confidence {verdict.confidence:.2f} below floor {CONFIDENCE_FLOOR}"
                    ),
                }
            )

    for action in actions:
        actions[action].sort(key=lambda e: e["path"])

    return MigrationPreview(
        root=_safe_metadata(str(root)),
        actions=actions,
        conflicts=audit.conflicts,
        requires_operator=requires_operator,
        safe_to_proceed=not requires_operator,
    )


def _frontmatter_scalars(text: str) -> dict[str, str]:
    """Scalar-only frontmatter reader for the boundary classifier.

    Reads the flat ``key: value`` fields that carry boundary signal (``name``,
    ``description``, ``status``, ``type``, ``layer``, ``supersedes``). Nested
    structures are intentionally out of scope.

    This is NOT a general frontmatter loader: the canonical
    ``frontmatter_compat.loads`` lives in the brain-repo ``scripts/`` tree and
    in ``gptodo``, neither of which an installed workspace package may import.
    Renaming (rather than delegating) keeps that dependency boundary explicit;
    if a canonical frontmatter helper ever lands in ``gptme_agent_utils``, this should
    delegate to it.
    """
    match = _FRONTMATTER.match(text)
    if not match:
        return {}
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if not line or line[0].isspace() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        fields[key.strip()] = value.strip().strip('"').strip("'")
    return fields


def _infer_layer(rel_path: Path, frontmatter: dict[str, str]) -> str:
    """Own layer of the file: explicit frontmatter wins, else path heuristic."""
    explicit = frontmatter.get("layer", "").strip().lower()
    if explicit in _LAYER_RANK:
        return explicit
    parts = [p.lower() for p in rel_path.parts]
    stem = rel_path.stem.lower()
    if any("project" in p for p in parts) or "project-layer" in stem:
        return "project"
    if any("user" in p for p in parts) or "user-layer" in stem:
        return "user"
    if any("agent" in p for p in parts):
        return "agent"
    return "unknown"


def _has_credential(text: str) -> bool:
    """True if ``text`` looks like it holds a credential.

    Invisible characters (a BOM left by concatenation, a pasted zero-width
    space) break the line anchor or split the variable name, so the text is
    also checked without them. The raw text is checked too: removing one can
    join a token to the word before it.
    """
    visible = "".join(c for c in text if c not in _DEFAULT_IGNORABLE_CHARS)
    return any(
        _CREDENTIAL_ASSIGNMENT.search(view)
        or _CREDENTIAL_SHAPE.search(view)
        # Reuse credential coverage without collecting process-env literals or
        # treating MEDIUM-severity contextual PII as a credential. The redacted
        # copy is discarded: this auditor never rewrites source content.
        or redact(view, block_severity=Severity.HIGH).blocked
        for view in dict.fromkeys((text, visible))
    )


def _classify(
    text: str, rel_path: Path, frontmatter: dict[str, str]
) -> tuple[str, float, str]:
    """Return ``(classification, confidence, rationale)``.

    Fail-closed ordering: credential signal first, then transcript, then
    cache, then durable. A credential-shaped file must never be downgraded to
    durable because it happens to carry frontmatter.
    """
    stem = rel_path.name
    parent_parts = {p.lower() for p in rel_path.parts[:-1]}

    # 1. Leakage — always wins.
    if _has_credential(text):
        return (
            "ambiguous_leakage",
            0.99,
            "content matches credential-like pattern (variable name + value shape)",
        )
    # Invisible characters split a filename keyword (``pass\u200bword.md``),
    # so check the stem with them removed too, as for content and metadata.
    visible_stem = "".join(c for c in stem if c not in _DEFAULT_IGNORABLE_CHARS)
    if _CREDENTIAL_FILENAME.search(stem) or _CREDENTIAL_FILENAME.search(visible_stem):
        return (
            "ambiguous_leakage",
            0.85,
            "filename matches credential-like pattern",
        )

    # 2. Resumable session state — transcript shape.
    transcript_lines = sum(
        1 for line in text.splitlines() if _TRANSCRIPT_LINE.match(line)
    )
    if transcript_lines >= 2:
        return (
            "resumable_session_state",
            0.95,
            f"content has {transcript_lines} timestamped speaker lines (session transcript shape)",
        )
    if _TRANSCRIPT_FILENAME.search(stem):
        return (
            "resumable_session_state",
            0.8,
            "filename marks a session transcript",
        )

    # 3. Cache — regenerable by directory or content marker.
    if parent_parts & _CACHE_DIRNAME:
        return "cache", 0.95, "lives in a cache directory"
    if _CACHE_CONTENT.search(text):
        return (
            "cache",
            0.9,
            "content declares regenerable/ttl metadata (regenerable cache)",
        )

    # 4. Durable project memory — frontmatter markers.
    status = frontmatter.get("status", "").lower()
    ftype = frontmatter.get("type", "").lower()
    if "project-memory" in parent_parts or "project-memory" in {
        p for p in rel_path.parts
    }:
        return (
            "durable_project_memory",
            0.95,
            "lives in a project-memory directory (durable, cold or living)",
        )
    if frontmatter.get("name") and status in _DURABLE_STATUS:
        kind = f" (type={_safe_metadata(ftype)})" if ftype else ""
        return (
            "durable_project_memory",
            0.9,
            f"frontmatter status={status}{kind}, no session or cache markers",
        )
    if frontmatter.get("name") and frontmatter.get("description"):
        return (
            "durable_project_memory",
            0.7,
            "frontmatter name+description with no session or cache markers",
        )

    # 5. Fail-closed fallback: refuse rather than silently persist.
    return (
        "ambiguous_leakage",
        0.3,
        "unclassifiable content; refusing by default (fail-closed)",
    )


def _read_checked_after_open(base: Path, rel: Path) -> bytes:
    """``_read_regular_file`` for platforms that cannot open from a directory.

    Opens by name, then refuses unless the name leads below ``base`` without a
    link and still names the file that was opened.
    """
    path = base / rel
    with path.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(opened.st_mode)
            or Path(os.path.realpath(path)) != Path(os.path.realpath(base)) / rel
            or not os.path.samestat(opened, os.lstat(path))
        ):
            raise OSError("not the file that was checked")
        return handle.read()


def _read_regular_file(base: Path, rel: Path) -> bytes:
    """Read ``base / rel`` without following a symlink below ``base``.

    The path may change after the caller looked at it, so the check is made on
    what was opened: each directory is opened from its parent, a symlink at any
    step is an ``OSError``, and so is anything but a regular file. ``O_NONBLOCK``
    keeps the open of a FIFO from waiting for a writer.
    """
    if os.open not in os.supports_dir_fd:  # Windows
        return _read_checked_after_open(base, rel)
    # O_PATH needs only search permission on a directory, as a plain open does.
    dir_flags = os.O_DIRECTORY | getattr(os, "O_PATH", os.O_RDONLY)
    dir_fd = os.open(base, dir_flags)
    try:
        for part in rel.parts[:-1]:
            child_fd = os.open(part, dir_flags | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = child_fd
        fd = os.open(
            rel.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd
        )
    finally:
        os.close(dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        with open(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


def _read_text(base: Path, rel: Path) -> tuple[str, bool]:
    """Return ``(text, inspectable)`` for the file ``base / rel``.

    ``inspectable`` is False when the bytes are not plain UTF-8 text: invalid
    UTF-8, or NUL bytes. BOM-less UTF-16 of ASCII is *valid* UTF-8 with a NUL
    between characters, which splits every credential past all the patterns.
    The lossy text is still returned so metadata and cache markers can be read.
    """
    raw = _read_regular_file(base, rel)
    try:
        # utf-8-sig: a leading BOM would otherwise hide the frontmatter block.
        text = raw.decode("utf-8-sig")
        inspectable = "\x00" not in text
    except UnicodeDecodeError:
        text, inspectable = raw.decode("utf-8-sig", errors="replace"), False
    # The line-anchored checks only know "\n". Old Mac, form-feed and Unicode
    # separators also start a new line for whoever reads the note, and the
    # lossy text of an uninspectable cache file is still checked.
    return "\n".join(text.splitlines()), inspectable


def classify_file(
    path: str | Path,
    *,
    root: str | Path | None = None,
) -> Verdict:
    """Classify one file. ``root`` sets the base for the verdict path."""
    file_path = Path(path)
    base = Path(root) if root is not None else file_path.parent
    try:
        rel = file_path.relative_to(base)
    except ValueError:
        base, rel = file_path.parent, Path(file_path.name)

    if file_path.is_symlink():
        # Never silently omit linked directories or follow links outside the
        # audit boundary. The operator must choose how to handle their targets.
        return Verdict(
            path=_safe_metadata(str(rel)),
            classification="ambiguous_leakage",
            confidence=0.0,
            rationale="symbolic link target was not inspected; requires operator review",
            provenance={
                "layer": "unknown",
                "name": _safe_metadata(rel.stem),
                "supersedes": None,
                "inspected": False,
            },
            migration_preview={
                "action": "refuse",
                "target_layer": None,
                "warnings": ["symbolic link was not followed"],
            },
        )

    text, inspectable = _read_text(base, rel)
    frontmatter = _frontmatter_scalars(text)
    classification, confidence, rationale = _classify(text, rel, frontmatter)
    cache_dir = bool({p.lower() for p in rel.parts[:-1]} & _CACHE_DIRNAME)
    if not inspectable and (
        _MIGRATION[classification][1]
        or confidence < CONFIDENCE_FLOOR
        or (classification == "cache" and not cache_dir)
    ):
        # The credential check could not read this content, so no signal below it
        # may migrate or drop the file. That covers a content-derived ``cache``
        # verdict (a lossy ttl marker must not hide the file from the operator)
        # and the low-confidence fallback, which should say it was not
        # inspected. A directory-derived cache is still dropped, and a confident
        # leakage verdict keeps its own rationale.
        classification, confidence, rationale = (
            "ambiguous_leakage",
            0.0,
            "content is not plain UTF-8 text and was not inspected; requires operator review",
        )
    safe_path = _safe_metadata(str(rel))
    if safe_path != str(rel):
        classification, confidence, rationale = (
            "ambiguous_leakage",
            0.99,
            "path contains credential-like material",
        )

    # Text that was not inspected is decoded lossily, so a credential split by a
    # bad byte no longer matches any pattern. Nothing read from it is reported.
    reported = frontmatter if inspectable else {}
    layer = _infer_layer(rel, reported)
    name = _safe_metadata(reported.get("name") or rel.stem)
    supersedes = (
        _safe_metadata(reported["supersedes"]) if reported.get("supersedes") else None
    )

    action, migrates = _MIGRATION[classification]
    warnings: list[str] = []
    if classification == "ambiguous_leakage":
        warnings.append("credential-like or unclassifiable content")
        warnings.append("would be persisted if not flagged")
    if confidence < CONFIDENCE_FLOOR:
        warnings.append(
            "confidence below 0.6 — surfaced to operator, not silently classified"
        )

    return Verdict(
        path=safe_path,
        classification=classification,
        confidence=confidence,
        rationale=_safe_metadata(rationale),
        provenance={
            "layer": layer,
            "name": name,
            "supersedes": supersedes,
            "inspected": inspectable,
        },
        migration_preview={
            "action": action,
            "target_layer": layer if migrates else None,
            "warnings": warnings,
        },
    )


def _validate_root(root: str | Path) -> Path:
    base = Path(root)
    if not base.is_dir():
        # Do not echo the supplied path: even error metadata can hold secrets.
        raise ValueError("audit root must be an existing directory")
    return base


def _unreadable_dir_verdict(dir_path: Path, *, base: Path) -> Verdict:
    """Fail-closed verdict for a directory that could not be listed or searched."""
    try:
        rel = dir_path.relative_to(base)
    except ValueError:
        rel = Path(dir_path.name)
    if str(rel) == ".":
        # The audit root itself failed: name it instead of reporting a bare ".".
        rel = Path(base.name)
    return Verdict(
        path=_safe_metadata(str(rel)),
        classification="ambiguous_leakage",
        confidence=0.0,
        rationale=(
            "directory could not be listed or searched; contents were not "
            "inspected; requires operator review"
        ),
        provenance={
            "layer": "unknown",
            "name": _safe_metadata(rel.name or base.name),
            "supersedes": None,
            "inspected": False,
        },
        migration_preview={
            "action": "refuse",
            "target_layer": None,
            "warnings": ["directory could not be read; contents were not audited"],
        },
    )


def _unreadable_file_verdict(file_path: Path, *, base: Path) -> Verdict:
    """Fail-closed verdict for a file that could not be read."""
    try:
        rel = file_path.relative_to(base)
    except ValueError:
        rel = Path(file_path.name)
    return Verdict(
        path=_safe_metadata(str(rel)),
        classification="ambiguous_leakage",
        confidence=0.0,
        rationale=(
            "file could not be read; contents were not inspected; "
            "requires operator review"
        ),
        provenance={
            "layer": "unknown",
            "name": _safe_metadata(rel.stem or rel.name),
            "supersedes": None,
            "inspected": False,
        },
        migration_preview={
            "action": "refuse",
            "target_layer": None,
            "warnings": ["file could not be read; contents were not audited"],
        },
    )


def audit_workspace(root: str | Path) -> AuditResult:
    """Walk ``root`` (or ``root/workspace`` when present) and classify every file.

    Read-only: no file is modified. Cross-file layered-root collisions are
    resolved by nearest root and reported as durable information.
    """
    base = _validate_root(root)
    workspace = base / "workspace"
    try:
        has_workspace = workspace.is_dir() and not workspace.is_symlink()
    except OSError:
        # An unsearchable base: walk it anyway so onerror records the refusal.
        has_workspace = False
    scan_root = workspace if has_workspace else base

    file_paths: set[Path] = set()
    unreadable_dirs: set[Path] = set()
    unreadable_files: set[Path] = set()

    def _on_walk_error(err: OSError) -> None:
        failed = Path(err.filename) if err.filename else scan_root
        # A subdirectory of a directory already reported unreadable is not an
        # independent finding: an unsearchable parent still lists its names, so
        # the walk tries (and fails) to descend into each child. Blame the
        # parent once instead of reporting unreachable phantom entries.
        if any(parent in unreadable_dirs for parent in failed.parents):
            return
        unreadable_dirs.add(failed)

    for dirpath, dirnames, filenames in os.walk(
        scan_root, onerror=_on_walk_error, followlinks=False
    ):
        current = Path(dirpath)
        for dirname in dirnames:
            d_path = current / dirname
            try:
                st = os.lstat(d_path)
            except OSError:
                # An unsearchable parent is the fault (and an empty one would
                # otherwise yield no verdict at all); otherwise name the entry.
                if not os.access(current, os.X_OK):
                    unreadable_dirs.add(current)
                else:
                    unreadable_dirs.add(d_path)
                continue
            if stat.S_ISLNK(st.st_mode):
                file_paths.add(d_path)
        for filename in filenames:
            f_path = current / filename
            try:
                st = os.lstat(f_path)
            except OSError:
                if not os.access(current, os.X_OK):
                    unreadable_dirs.add(current)
                else:
                    unreadable_files.add(f_path)
                continue
            if stat.S_ISLNK(st.st_mode) or stat.S_ISREG(st.st_mode):
                file_paths.add(f_path)
            elif not stat.S_ISDIR(st.st_mode):
                # FIFOs, sockets and device nodes cannot be content-audited.
                unreadable_files.add(f_path)

    result = AuditResult()
    ordered = sorted(
        [(p, "file") for p in file_paths]
        + [(p, "unreadable_dir") for p in unreadable_dirs]
        + [(p, "unreadable_file") for p in unreadable_files],
        key=lambda item: item[0],
    )
    for path, kind in ordered:
        if kind == "unreadable_dir":
            result.verdicts.append(_unreadable_dir_verdict(path, base=base))
        elif kind == "unreadable_file":
            result.verdicts.append(_unreadable_file_verdict(path, base=base))
        else:
            try:
                result.verdicts.append(classify_file(path, root=base))
            except OSError:
                # A file can be lstat-able yet unreadable (e.g. chmod 000 inside a
                # readable directory); refuse it instead of aborting the audit.
                result.verdicts.append(_unreadable_file_verdict(path, base=base))

    _mark_conflicts(result)
    return result


def _mark_conflicts(result: AuditResult) -> None:
    """Detect same-name entries across layers; record resolution by nearest root."""
    by_name: dict[str, list[Verdict]] = {}
    for verdict in result.verdicts:
        # A refusal that inspected nothing (unreadable directory/file, symlink)
        # names a filesystem entry, not a memory entry: it cannot substantiate a
        # cross-layer name collision.
        if verdict.provenance.get("inspected") is False:
            continue
        by_name.setdefault(verdict.provenance["name"], []).append(verdict)

    for name, verdicts in by_name.items():
        layers = sorted({v.provenance["layer"] for v in verdicts})
        if len(layers) < 2:
            continue
        resolved = min(layers, key=lambda layer: _LAYER_RANK.get(layer, 99))
        result.conflicts.append(
            {
                "name": name,
                "layers": layers,
                "paths": [v.path for v in verdicts],
                "resolved_layer": resolved,
                "note": "nearest-root resolution (project > agent > user > explicit > unknown); conflict preserved as durable information",
            }
        )
        for verdict in verdicts:
            verdict.migration_preview["warnings"].append(
                f"name collision for '{name}' across layers {', '.join(layers)}; "
                f"nearest root '{resolved}' wins for the read path"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m redact.memory_boundary",
        description="Read-only memory-boundary auditor: classify, attribute, preview. Never migrates.",
    )
    parser.add_argument("root", help="workspace (or fixture) root to audit")
    parser.add_argument(
        "--json", action="store_true", help="emit the full audit as JSON"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="emit the migration preview (what would move) instead of the per-file audit",
    )
    args = parser.parse_args(argv)
    try:
        _validate_root(args.root)
    except ValueError as exc:
        parser.error(str(exc))

    def _safe_print(text: str) -> None:
        # Encode with the stream's encoding and replace what it cannot carry:
        # path components may hold lone surrogates (surrogateescape), and an
        # ASCII locale cannot encode the replacement character through print().
        buf = getattr(sys.stdout, "buffer", None)
        encoding = sys.stdout.encoding or "utf-8"
        if buf is None:
            print(text.encode(encoding, errors="replace").decode(encoding))
            return
        data = (text + "\n").encode(encoding, errors="replace")
        sys.stdout.flush()
        buf.write(data)
        buf.flush()

    if args.dry_run:
        migration = preview_migration(args.root)
        if args.json:
            print(json.dumps(migration.to_dict(), indent=2))
            return 0
        for action, entries in migration.actions.items():
            _safe_print(f"{action:<28} {len(entries)}")
        for item in migration.requires_operator:
            _safe_print(f"REQUIRES OPERATOR  {item['path']}: {item['reason']}")
        _safe_print(f"safe_to_proceed: {migration.safe_to_proceed}")
        return 0

    result = audit_workspace(args.root)

    if args.json:
        _safe_print(json.dumps(result.to_dict(), indent=2))
        return 0

    for verdict in result.verdicts:
        action = verdict.migration_preview["action"]
        _safe_print(
            f"{verdict.classification:<24} {verdict.confidence:.2f}  "
            f"{verdict.path}  -> {action}"
        )
    for conflict in result.conflicts:
        _safe_print(
            f"CONFLICT name={conflict['name']} layers={conflict['layers']} "
            f"-> nearest root {conflict['resolved_layer']}"
        )
    below = result.to_dict()["summary"]["below_confidence_floor"]
    if below:
        _safe_print(f"surfaced to operator (confidence < {CONFIDENCE_FLOOR}): {below}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
