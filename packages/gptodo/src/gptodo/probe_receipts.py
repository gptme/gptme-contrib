"""Wait-sweep probe receipts, read for ``gptodo show``.

``state/probe-history.jsonl`` is append-only, and ``gptodo browse`` re-runs
``gptodo show`` on every fzf cursor move. Decoding the whole log per preview is
linear in retained history (about 0.13s at 100k receipts and 1.6-2.7s at 1M,
gptme/gptme-contrib#3236), so the latest usable receipt per task is kept in an
incremental index under the user cache directory. Each call decodes only the
bytes appended since the previous call. A rotated or rewritten log, or an
unusable index, falls back to a full scan, so the index is only a cache and
never the source of truth.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO

# Version 2 caches ``next_eligible``; a version-1 index lacks it and rebuilds.
_INDEX_VERSION = 2
# The indexed region's first and last bytes are hashed and compared on reuse.
# An in-place rewrite that keeps the inode and regrows the file would otherwise
# pass the inode/size checks while the indexed prefix no longer exists. The
# head catches truncating rotation (it always drops the oldest lines); the
# tail spans many timestamped receipts, because neighbouring receipts often
# end in byte-identical fields and a short tail can match after a rewrite.
_FINGERPRINT_BYTES = 4096


def _fingerprint(fh: BinaryIO, offset: int) -> str:
    digest = hashlib.sha256()
    fh.seek(0)
    digest.update(fh.read(min(offset, _FINGERPRINT_BYTES)))
    tail_start = max(offset - _FINGERPRINT_BYTES, 0)
    fh.seek(tail_start)
    digest.update(fh.read(offset - tail_start))
    return digest.hexdigest()


@lru_cache(maxsize=1024)
def _normalize_ts(raw: str) -> str | None:
    """ISO timestamp normalized to an aware UTC-offset string, or ``None``.

    Memoized: a wait sweep stamps every receipt it writes with one ``ts``, so
    an index rebuild parses each distinct timestamp once, not once per row.
    """
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.isoformat()


def _parse_receipt(raw: bytes) -> tuple[str, dict[str, Any]] | None:
    """Return ``(task_id, summary)`` for a usable receipt line, else ``None``."""
    # A concurrent writer can leave a partial multibyte sequence; replace
    # undecodable bytes so the read never aborts `gptodo show` with
    # UnicodeDecodeError. Replaced bytes can still form valid JSON, so a
    # record is only accepted when its timestamp parses.
    try:
        rec = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    if not isinstance(rec, dict):
        return None
    task_id = rec.get("task_id")
    if not isinstance(task_id, str):
        return None
    # Validate the timestamp before accepting the row: an unusable `ts` on the
    # newest receipt must not hide an earlier readable one (that is the "the
    # probe never ran" symptom this row fixes).
    ts = _normalize_ts(str(rec.get("ts", "")))
    if ts is None:
        return None
    # Stamped by the wait sweep's writer, which owns the interval policy.
    # Older rows have no field; an unparseable one is dropped, not the row.
    raw_next = rec.get("next_eligible")
    next_eligible = _normalize_ts(raw_next) if isinstance(raw_next, str) else None
    return task_id, {
        "ts": ts,
        "result": rec.get("result"),
        "exit_code": rec.get("exit_code"),
        "source": rec.get("source"),
        "next_eligible": next_eligible,
    }


def _index_path(history: Path) -> Path | None:
    try:
        base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    except (KeyError, RuntimeError):  # no resolvable home: run uncached
        return None
    key = hashlib.sha256(os.fsencode(history.resolve())).hexdigest()[:16]
    return Path(base) / "gptodo" / "probe-receipts" / f"{key}.json"


def _load_index(
    path: Path | None, history: Path, fh: BinaryIO, st: os.stat_result
) -> dict[str, Any]:
    """Return a reusable index for ``history`` or an empty one to rebuild from."""
    empty: dict[str, Any] = {"offset": 0, "latest": {}}
    if path is None:
        return empty
    try:
        index = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(index, dict):
        return empty
    offset = index.get("offset")
    latest = index.get("latest")
    fingerprint = index.get("fingerprint")
    if (
        index.get("version") != _INDEX_VERSION
        or index.get("path") != str(history)
        or index.get("inode") != st.st_ino
        or not isinstance(offset, int)
        or not 0 <= offset <= st.st_size
        or not isinstance(latest, dict)
        or not isinstance(fingerprint, str)
    ):
        return empty
    if any(
        not isinstance(entry, dict) or _normalize_ts(str(entry.get("ts", ""))) is None
        for entry in latest.values()
    ):
        return empty
    if _fingerprint(fh, offset) != fingerprint:
        return empty
    return {"offset": offset, "latest": latest}


def _save_index(path: Path, index: dict[str, Any]) -> None:
    """Best-effort atomic write; an unwritable cache only costs a rescan."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(index, out, separators=(",", ":"))
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except (OSError, TypeError, ValueError):
        pass


def _latest_receipt(history: Path, task_name: str) -> dict[str, Any] | None:
    history = history.resolve()
    index_path = _index_path(history)
    with history.open("rb") as fh:
        st = os.fstat(fh.fileno())
        before_fingerprint = _fingerprint(fh, st.st_size)
        index = _load_index(index_path, history, fh, st)
        offset: int = index["offset"]
        latest: dict[str, Any] = index["latest"]
        start_offset = offset
        fh.seek(offset)
        tail: dict[str, Any] | None = None
        for raw in fh:
            if not raw.endswith(b"\n"):
                # Unterminated last line: a writer may still be appending it.
                # Use it for this answer, but leave it outside the index so
                # the completed line is decoded once it lands.
                parsed = _parse_receipt(raw)
                if parsed and parsed[0] == task_name:
                    tail = parsed[1]
                break
            offset += len(raw)
            parsed = _parse_receipt(raw)
            if parsed:
                latest[parsed[0]] = parsed[1]
        if index_path is not None and (offset != start_offset or not index_path.exists()):
            fingerprint = _fingerprint(fh, offset)
            # Never pair receipts scanned before an in-place rotation with
            # a fingerprint read after it. Even an ordinary concurrent append
            # defers publication; the next preview safely retries the scan.
            after = os.fstat(fh.fileno())
            if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) == (
                st.st_size,
                st.st_mtime_ns,
                st.st_ctime_ns,
            ) and _fingerprint(fh, st.st_size) == before_fingerprint:
                _save_index(
                    index_path,
                    {
                        "version": _INDEX_VERSION,
                        "path": str(history),
                        "inode": st.st_ino,
                        "offset": offset,
                        "fingerprint": fingerprint,
                        "latest": latest,
                    },
                )
    if tail is not None:
        return tail
    entry = latest.get(task_name)
    return entry if isinstance(entry, dict) else None


def last_probe_check(repo_root: Path, task_name: str) -> str | None:
    """Latest wait-sweep probe receipt for a task, from ``state/probe-history.jsonl``.

    Workspaces whose wait sweep records probe evaluations there get a
    "Last probe" row (when, result, source, and when the sweep may next
    evaluate it if the receipt says); others see nothing.
    """
    history = repo_root / "state" / "probe-history.jsonl"
    if not history.is_file():
        return None
    try:
        last = _latest_receipt(history, task_name)
    except OSError:
        return None
    if last is None:
        return None
    try:
        ts = datetime.fromisoformat(str(last.get("ts")))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    minutes = max(int((now - ts).total_seconds() // 60), 0)
    age = f"{minutes}m" if minutes < 120 else f"{minutes // 60}h"
    exit_code = last.get("exit_code")
    if last.get("result"):
        result = last["result"]
    elif exit_code is not None:
        result = "pass" if exit_code == 0 else "fail"
    else:
        # A receipt that recorded neither result nor exit code must not be
        # rendered to readers as a failure.
        result = "unknown"
    source = last.get("source") or "shell"
    exit_suffix = f", exit {exit_code}" if exit_code is not None else ""
    row = f"{age} ago: {result} ({source}{exit_suffix})"
    raw_next = last.get("next_eligible")
    next_at = _normalize_ts(raw_next) if isinstance(raw_next, str) else None
    if next_at is not None:
        when = datetime.fromisoformat(next_at)
        # Same wording as the decision packet's waiting rows.
        try:
            row += (
                ", next tick" if when <= now else f", next {when.astimezone(timezone.utc):%H:%MZ}"
            )
        except OverflowError:
            # A parseable offset can put UTC beyond datetime.max; keep the receipt.
            pass
    return row
