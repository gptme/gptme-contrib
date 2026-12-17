"""Match verified Git discoveries to trajectory observations without mutating evidence."""

import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

from .deliverables import build_deliverable_detail, own_session_ids, parse_commit_deliverable
from .github_refs import resolve_repo_from_dir


def foreign_trailer_traj_deliverables(
    traj_deliverables: list[str],
    *,
    session_id: str | None,
    commit_trailers: Mapping[str, Sequence[str]] | None,
    session_aliases: Sequence[str | None] = (),
    repo_candidates: Mapping[str, list[str]],
    trajectory_details: Sequence[Any],
) -> set[str]:
    """Trajectory commit entries whose Git-Session-Id names only other sessions.

    A transcript can print another session's commit (a shared-checkout
    rebase-replay, a serialized commit line from a sibling). An explicit
    foreign trailer outranks having seen the SHA: the commit is that other
    session's work even when replayed under a new SHA (gptme/gptme-contrib#3218).
    Untagged commits and commits without trailer data keep trajectory credit.
    """
    if not session_id or not commit_trailers:
        return set()
    own = own_session_ids(session_id, session_aliases)
    foreign: set[str] = set()
    cache: dict[str, str | None] = {}
    observed = {
        d["value"]: d
        for d in trajectory_details
        if isinstance(d, dict) and isinstance(d.get("value"), str)
    }
    for entry in traj_deliverables:
        if observed.get(entry, {}).get("kind") not in (None, "commit", "merge_commit"):
            continue
        prefix, _ = parse_commit_deliverable(entry)
        if prefix:
            matches = _matching_trailers(
                prefix, observed.get(entry), commit_trailers, repo_candidates, cache
            )
            ids = {
                str(v).strip().lower()
                for sha in matches
                for v in commit_trailers[sha] or []
                if str(v).strip()
            }
            if ids and not (own & ids):
                foreign.add(entry)
    return foreign


_REPO_SLUG_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _detail_repo_allows(
    detail: Mapping[str, Any],
    slug: str,
    resolve_cache: dict[str, str | None],
) -> bool:
    """Whether a detail may take on the discovered commit's repository ``slug``.

    A short SHA prefix alone does not prove the detail is that commit: the
    same object can live in a submodule, fork mirror, or vendored tree. A
    detail with no recorded repository may adopt ``slug``; a detail with one
    may only when it names the same repository — a top-level ``repo`` slug,
    or an ``evidence.repo`` slug or local checkout that resolves to it. An
    unresolvable recorded repository is not a match: a mislabeled repo and
    an unearned provenance upgrade are worse than a missed one.
    """
    recorded = detail.get("repo")
    if not isinstance(recorded, str) or not recorded:
        evidence = detail.get("evidence")
        recorded = evidence.get("repo") if isinstance(evidence, Mapping) else None
    if not isinstance(recorded, str) or not recorded:
        return True
    if not os.path.isabs(recorded) and _REPO_SLUG_RE.fullmatch(recorded):
        resolved: str | None = recorded
    else:
        resolved = resolve_repo_from_dir(recorded, resolve_cache)
    return resolved is not None and resolved.lower() == slug.lower()


def _matching_trailers(
    prefix: str,
    detail: Mapping[str, Any] | None,
    trailers: Mapping[str, Sequence[str]],
    candidates: Mapping[str, list[str]],
    cache: dict[str, str | None],
) -> list[str]:
    """Narrow a prefix by the recorded checkout before filtering foreign commits."""
    matches = [sha for sha in trailers if sha.startswith(prefix)]
    if not detail or len(matches) <= 1:
        return matches
    # Keep trailer-only objects in contention even when the checkout rules
    # out every known repository. A disqualified match cannot vouch for them.
    plausible = [
        sha
        for sha in matches
        if sha not in candidates
        or any(_detail_repo_allows(detail, repo, cache) for repo in candidates[sha])
    ]
    return plausible or matches


def project_repo_commits(
    details: list[dict[str, Any]],
    discoveries: Mapping[str, list[str]],
    trailers: Mapping[str, Sequence[str]] | None,
    candidates: Mapping[str, list[str]],
) -> list[dict[str, Any]]:
    """Return resolved products while preserving unrelated checkout evidence."""
    cache: dict[str, str | None] = {}
    observations: dict[str, list[dict[str, Any]]] = {}
    projected: list[dict[str, Any] | str] = []
    caller = {"source": "caller", "validation": "git_session_id_trailer"}

    def owned(detail: dict[str, Any], sha: str, repos: list[str]) -> dict[str, Any]:
        result = {**detail, "sha": sha, "provenance_class": "session_trailer_owned"}
        if len(repos) == 1:
            result["repo"] = repos[0]
        else:
            result["repo_candidates"] = repos
        return result

    for detail in details:
        value = detail["value"]
        if detail.get("kind") not in (None, "commit", "merge_commit"):
            projected.append(detail)
            continue
        prefix = detail.get("sha") or parse_commit_deliverable(value)[0]
        if not isinstance(prefix, str) or not prefix:
            projected.append(detail)
            continue
        prefix = prefix.lower()
        matches = {}
        for sha, repos in discoveries.items():
            if sha.startswith(prefix):
                allowed = [r for r in repos if _detail_repo_allows(detail, r, cache)]
                if allowed:
                    matches[sha] = allowed
        if len(matches) > 1:
            # Several distinct commits share the prefix. Keep each full SHA
            # below, leaving the ambiguous observation in raw signals only.
            continue
        if len(matches) == 1:
            sha, repos = next(iter(matches.items()))
            # Filtering foreign discoveries must not make an ambiguous
            # prefix appear unique. A full SHA remains independently owned.
            if len(prefix) < 40 and any(
                other not in discoveries
                for other in _matching_trailers(prefix, detail, trailers or {}, candidates, cache)
            ):
                continue
            evidence = detail.get("evidence")
            if (
                value == sha
                and isinstance(evidence, Mapping)
                and evidence.get("source") == "caller"
            ):
                # Emit standalone discoveries after resolving all observations.
                continue
            if sha not in observations:
                projected.append(sha)
            observations.setdefault(sha, []).append(owned(detail, sha, repos))
            continue
        projected.append(detail)

    # A standalone discovery can share a bare SHA with an unrelated checkout
    # or a filename. Reserve retained values before synthesizing any labels.
    retained = {d["value"] for d in projected if isinstance(d, dict)}

    def discovery(sha: str) -> dict[str, Any]:
        repos = discoveries[sha]
        value = sha
        if value in retained:
            label = repos[0] if len(repos) == 1 else "trailer-owned"
            value = f"{label} ({sha})"
            index = 2
            while value in retained:
                value = f"{label} #{index} ({sha})"
                index += 1
        raw = build_deliverable_detail(
            value, provenance_class="session_trailer_owned", evidence=caller, kind="commit"
        )
        return owned(raw, sha, repos)

    def resolve(sha: str) -> dict[str, Any]:
        # A later block can identify a checkout or contradict an earlier block.
        # Avoid selecting one mirror just because it happened to appear first.
        entries = observations[sha]
        specific = [d for d in entries if d.get("repo")]
        if len({d["repo"] for d in specific}) > 1:
            return discovery(sha)
        return min(specific or entries, key=lambda d: d["value"])

    result = [resolve(d) if isinstance(d, str) else d for d in projected]
    result.extend(discovery(sha) for sha in discoveries if sha not in observations)
    return result


def _sha_abbrevs_match(left: str, right: str) -> bool:
    """True when two hex prefixes can name the same commit (git abbrev lengths)."""
    if not left or not right:
        return False
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    return longer.startswith(shorter)


def _exclusion_predicate(excluded: Sequence[str]):
    """Match a deliverable value against persisted ownership exclusions.

    Keyed by the parsed commit identity as well as the display string:
    re-extraction after the source grew can render the same commit with a
    different abbreviation or message text, which exact equality would miss.
    Abbreviation length is not identity — ``def4567`` and ``def4567890`` are
    the same prefix at git's default 7-char vs a stored 10-char form.
    """
    dropped = set(excluded)
    dropped_prefixes = {
        prefix for entry in dropped if (prefix := parse_commit_deliverable(entry)[0])
    }

    def is_dropped(value: Any) -> bool:
        if value in dropped:
            return True
        if not isinstance(value, str):
            return False
        prefix, _ = parse_commit_deliverable(value)
        if not prefix:
            return False
        return any(_sha_abbrevs_match(prefix, dropped) for dropped in dropped_prefixes)

    return is_dropped


def strip_excluded_deliverables(excluded: Sequence[str], result: dict[str, Any]) -> dict[str, Any]:
    """Drop deliverables a prior ``post_session`` rejected as another session's.

    ``sync`` only sees the raw trajectory, which carries no ``Git-Session-Id``
    trailer data; the exclusion stored on the record is the only evidence that
    the commit belongs to a sibling session. Re-extraction must not credit it
    again, and productivity and grade must be recomputed from what remains
    (gptme-contrib#3334).
    """
    if not excluded:
        return result
    is_dropped = _exclusion_predicate(excluded)
    filtered = dict(result)
    for field in ("deliverables", "git_commits"):
        values = filtered.get(field)
        if isinstance(values, list):
            filtered[field] = [value for value in values if not is_dropped(value)]
    details = filtered.get("deliverable_details")
    if isinstance(details, list):
        filtered["deliverable_details"] = [
            detail
            for detail in details
            if not (isinstance(detail, dict) and is_dropped(detail.get("value")))
        ]
    from .signals import grade_signals, infer_category, is_productive

    filtered["productive"] = is_productive(filtered)
    # The category was voted on the unfiltered commit list; re-derive it, or
    # a noop record whose only commits were the sibling's keeps a "code" label.
    filtered["inferred_category"] = infer_category(filtered)
    # The grade must reflect the reduced signal set too, or analytics still
    # credit the sibling's commit at full weight.
    filtered["grade"] = round(
        grade_signals(filtered, category=filtered.get("inferred_category")), 4
    )
    return filtered


def prune_excluded_deliverables(record: Any) -> bool:
    """Remove stored deliverables a persisted ownership exclusion covers.

    A record imported before the exclusion was persisted can still carry the
    sibling session's commit in ``deliverables``. Filtering the re-extracted
    result alone leaves it there: the backfill only fills gaps, and the refresh
    merge only appends. Returns whether the record changed.
    """
    excluded = getattr(record, "foreign_deliverables", None)
    if not excluded:
        return False
    is_dropped = _exclusion_predicate(excluded)
    changed = False
    kept = [value for value in record.deliverables if not is_dropped(value)]
    if kept != record.deliverables:
        record.deliverables = kept
        changed = True
    kept_details = [
        detail
        for detail in record.deliverable_details
        if not (isinstance(detail, dict) and is_dropped(detail.get("value")))
    ]
    if kept_details != record.deliverable_details:
        record.deliverable_details = kept_details
        changed = True
    return changed


def lift_foreign_exclusions(record: Any, values: Sequence[str]) -> bool:
    """Drop ownership exclusions that an explicit operator deliverable covers.

    ``annotate --add-deliverable`` is an operator override of the ``post_session``
    ownership call. Without lifting the exclusion, the next sync or regrade
    prunes the deliverable again. Returns whether the record changed.
    """
    excluded = list(getattr(record, "foreign_deliverables", None) or [])
    kept = [
        entry for entry in excluded if not any(_exclusion_predicate([entry])(v) for v in values)
    ]
    if kept == excluded:
        return False
    record.foreign_deliverables = kept
    return True
