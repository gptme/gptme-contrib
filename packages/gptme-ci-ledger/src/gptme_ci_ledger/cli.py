"""``gptme-ci-ledger collect | report | note-prs``."""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import collect, github, measure
from .config import Config, load
from .store import connect


def note_text(row: dict, limit: float) -> str:
    modules = "\n".join(
        f"- `{name}`: {seconds:.0f} s more" for name, seconds in row["modules"].items()
    )
    tests = "\n".join(f"- `{test}`" for test in row["tests"])
    return (
        f"This pull request adds about {row['seconds']:.0f} seconds of test time to every "
        f"full run (the limit for a note is {limit:.0f}). Measured in the merge queue "
        "against the usual time of the 14 days before.\n\n"
        f"{modules}\n" + (f"\nSlowest tests there:\n{tests}\n" if tests else "")
    )


def note_prs(db: sqlite3.Connection, config: Config, now: datetime, post: bool) -> int:
    """Write once on each pull request that made the full run slower."""
    limit = config.limits["slower_seconds"]
    failed = 0
    for repo in config.repos:
        if "slower_tests" not in repo.guards:
            continue
        slower = measure.slower_tests(db, repo, now)
        for pr, row in (slower or {"prs": {}})["prs"].items():
            if row["seconds"] <= limit:
                continue
            if db.execute(
                "SELECT 1 FROM notes WHERE repo = ? AND pr = ?", (repo.name, pr)
            ).fetchone():
                continue
            text = note_text(row, limit)
            print(f"{repo.name}#{pr}\n{text}")
            if not post:
                continue
            command = ["gh", "pr", "comment", str(pr), "--repo", repo.name]
            if subprocess.run([*command, "--body", text], timeout=60).returncode:
                failed = 1
                continue
            db.execute("INSERT INTO notes VALUES (?, ?)", (repo.name, pr))
            db.commit()
    return failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gptme-ci-ledger", description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("collect", help="read new runs from GitHub")
    p.add_argument("--hours", type=float, default=12, help="list runs this far back")
    p.add_argument("--jobs", type=int, default=40, help="runs to read per repository")
    p.add_argument("--repo", help="only this repository")
    p = sub.add_parser("report", help="the numbers and guards as JSON")
    p.add_argument("--out", type=Path, help="write there instead of to stdout")
    p = sub.add_parser("note-prs", help="comment on PRs that made the tests slower")
    p.add_argument("--post", action="store_true", help="post; otherwise only print")
    args = parser.parse_args(argv)

    config = load(args.config)
    now = datetime.now(timezone.utc)
    db = connect(args.db)
    if args.command == "note-prs":
        return note_prs(db, config, now, args.post)
    if args.command == "report":
        text = measure.to_json(measure.report(db, config, now))
        if args.out is None:
            print(text, end="")
            return 0
        temporary = args.out.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(args.out)
        return 0

    failed = 0
    for repo in config.repos:
        if args.repo and repo.name != args.repo:
            continue
        try:
            collect.collect(db, repo, now, timedelta(hours=args.hours), args.jobs)
        except github.ApiError as exc:
            # One repository out of reach must not stop the others.
            print(f"ERROR: {repo.name}: {exc}", file=sys.stderr)
            db.rollback()
            failed = 1
    return failed


if __name__ == "__main__":
    sys.exit(main())
