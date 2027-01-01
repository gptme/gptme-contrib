"""Read-only schema introspection for the session index."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any


def describe(
    path: Path | None = None, samples: int = 2, *, allow_older: bool = False
) -> list[dict[str, Any]]:
    """Tables, columns, row counts and sample rows, for writing queries."""
    from . import launch_index, session_index

    out: list[dict[str, Any]] = []
    with closing(session_index.open_reader(path, allow_older=allow_older)) as conn:
        for name in session_index.PUBLIC_TABLES:
            columns = [
                {"name": row[1], "type": row[2] or ""}
                for row in conn.execute(f"PRAGMA table_info({name})")
            ]
            if not columns:  # absent from a readable older index
                stored = session_index._stored_version(conn) or 0
                if name == "launches" and stored >= launch_index.SINCE_VERSION:
                    raise session_index.IndexMissing(
                        "the session index is missing its launches table; "
                        "run 'gptme-sessions index'"
                    )
                continue
            entry: dict[str, Any] = {"table": name, "columns": columns}
            # The FTS table mirrors turns; counting or sampling it says nothing new.
            if name != "turns_fts":
                source = "turn_rows" if name == "turns" else name
                entry["rows"] = conn.execute(f"SELECT count(*) FROM {source}").fetchone()[0]  # noqa: S608
                cur = conn.execute(f"SELECT * FROM {name} LIMIT ?", (samples,))  # noqa: S608
                names = [c[0] for c in cur.description]
                entry["samples"] = [dict(zip(names, row)) for row in cur]
            out.append(entry)
    return out
