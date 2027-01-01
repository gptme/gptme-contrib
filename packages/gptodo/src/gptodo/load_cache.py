"""On-disk (mtime_ns, size, ctime_ns)-keyed metadata cache for ``load_tasks``."""

from __future__ import annotations

import hashlib
import os
import pickle
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from gptodo.utils import TaskInfo

CACHE_VERSION = 1
CacheEntry = tuple[int, int, int, "TaskInfo", bool, list[str]]
CacheMap = dict[str, CacheEntry]


def cache_path_for(tasks_dir: Path, recursive: bool) -> Path:
    cache_root = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "gptodo"
    key_material = f"{tasks_dir.resolve()}:{int(recursive)}".encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()[:16]
    return cache_root / f"load-tasks-v{CACHE_VERSION}-{digest}.pkl"


def read_cache(cache_path: Path) -> CacheMap:
    try:
        st = cache_path.stat()
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return {}
        data = cache_path.read_bytes()
        payload = pickle.loads(data)
        if (
            isinstance(payload, dict)
            and payload.get("version") == CACHE_VERSION
            and isinstance(payload.get("entries"), dict)
        ):
            return cast(CacheMap, payload["entries"])
    except Exception:
        return {}
    return {}


def write_cache(cache_path: Path, entries: CacheMap) -> None:
    tmp_name: str | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": CACHE_VERSION, "entries": entries}
        with tempfile.NamedTemporaryFile(
            dir=cache_path.parent,
            prefix=".load-tasks-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            pickle.dump(payload, tmp, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp_name, cache_path)
    except OSError:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
