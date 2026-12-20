"""Aggregate parsed disposition replies without losing per-thread provenance."""

from __future__ import annotations

from collections.abc import Iterable, Mapping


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
        fp = str(stamp["fp"])
        roots = dict(out.get(fp, {}).get("by_root", {}))
        root = comment.get("in_reply_to_id")
        bound_stamp = {**stamp, "root_comment_id": root}
        bound_stamp.pop("by_root", None)
        if isinstance(root, int) and not isinstance(root, bool):
            roots[str(root)] = bound_stamp
        out[fp] = {**bound_stamp, "by_root": roots}
    return out
