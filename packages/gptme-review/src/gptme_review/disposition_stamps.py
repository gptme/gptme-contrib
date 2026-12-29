"""Aggregate parsed disposition replies without losing per-thread provenance."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime


def collect_dispositions(
    stamps: Iterable[tuple[Mapping[str, object], dict]],
) -> dict[str, dict]:
    """Keep the latest payload per fingerprint and the latest per reply root.

    REST reply metadata binds a stamp to its thread, not its payload. Retain
    every root's stamp so a later historical collision cannot overwrite the
    current thread's proof. Parsing and marker namespaces belong to the caller.
    """
    out: dict[str, dict] = {}
    for comment, stamp in stamps:
        if stamp.get("reason") == "other":
            continue  # no decision; retain an earlier closing disposition
        fp = str(stamp["fp"])
        roots = dict(out.get(fp, {}).get("by_root", {}))
        root = comment.get("in_reply_to_id")
        bound_stamp = {
            **stamp,
            "root_comment_id": root,
            "created_at": comment.get("created_at"),
        }
        bound_stamp.pop("by_root", None)
        if isinstance(root, int) and not isinstance(root, bool):
            roots[str(root)] = bound_stamp
        out[fp] = {**bound_stamp, "by_root": roots}
    return out


def disposition_after(stamp: Mapping[str, object], completed_at: object) -> bool:
    """Only a REST reply newer than this pass can clear a re-raised finding."""

    def timestamp(value: object) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else None

    reply = timestamp(stamp.get("created_at"))
    completed = timestamp(completed_at)
    return reply is not None and completed is not None and reply > completed
