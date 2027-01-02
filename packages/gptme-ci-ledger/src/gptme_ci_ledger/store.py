"""The ledger: one SQLite file with runs, pull requests, failures and test times."""

from __future__ import annotations

import sqlite3
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    repo TEXT NOT NULL,
    id INTEGER NOT NULL,
    workflow TEXT NOT NULL,
    stage TEXT NOT NULL,          -- draft, pr, queue, master, nightly, deploy, other
    event TEXT NOT NULL,
    pr INTEGER,
    head_sha TEXT NOT NULL,
    tree TEXT,
    status TEXT NOT NULL,
    conclusion TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    created TEXT NOT NULL,
    completed TEXT NOT NULL,
    minutes REAL,                 -- runner minutes of all attempts; NULL: not read
    tests_read INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, id)
);
CREATE INDEX IF NOT EXISTS runs_created ON runs (repo, created);
CREATE TABLE IF NOT EXISTS prs (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    head_repo TEXT,
    branch TEXT NOT NULL,
    created TEXT NOT NULL,
    merged TEXT,
    drafts TEXT NOT NULL,         -- JSON: [[time, is_draft], ...], oldest first
    PRIMARY KEY (repo, number)
);
CREATE INDEX IF NOT EXISTS prs_branch ON prs (repo, branch);
CREATE TABLE IF NOT EXISTS failures (
    repo TEXT NOT NULL,
    run INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    test TEXT NOT NULL,
    -- 1: the test was not in the PR's own green run; 0: it was; NULL: unknown;
    -- -1: the code that run tested didn't have the test yet
    left_out INTEGER,
    PRIMARY KEY (repo, run, attempt, test)
);
-- How the jobs of a read run ended. Runs read before this table existed have no row.
CREATE TABLE IF NOT EXISTS job_ends (
    repo TEXT NOT NULL,
    run INTEGER NOT NULL,
    ok INTEGER NOT NULL,
    failed INTEGER NOT NULL,
    cancelled INTEGER NOT NULL,
    skipped INTEGER NOT NULL,
    PRIMARY KEY (repo, run)
);
-- Every execution of every job of a read run. Runs read before this table existed have
-- no row: which shards and runners they had is unknown until they are read again.
CREATE TABLE IF NOT EXISTS run_jobs (
    repo TEXT NOT NULL,
    run INTEGER NOT NULL,
    id INTEGER NOT NULL,
    name TEXT NOT NULL,
    runner TEXT NOT NULL,         -- the labels it asked for, as "a,b"
    conclusion TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    created TEXT,
    started TEXT,                 -- NULL: it never got a runner
    completed TEXT,
    PRIMARY KEY (repo, run, id)
) WITHOUT ROWID;
-- The junit artifacts a run had when its test times were read.
CREATE TABLE IF NOT EXISTS run_reports (
    repo TEXT NOT NULL,
    run INTEGER NOT NULL,
    artifact TEXT NOT NULL,
    tests INTEGER,                -- NULL: expired before it was read
    PRIMARY KEY (repo, run, artifact)
) WITHOUT ROWID;
-- The version (git blob) of the workflow file a run used.
CREATE TABLE IF NOT EXISTS run_workflow (
    repo TEXT NOT NULL,
    run INTEGER NOT NULL,
    blob TEXT NOT NULL,
    PRIMARY KEY (repo, run)
) WITHOUT ROWID;
-- Whole test modules, and single tests of a second or more (name has "::").
CREATE TABLE IF NOT EXISTS test_times (
    repo TEXT NOT NULL,
    run INTEGER NOT NULL,
    name TEXT NOT NULL,
    seconds REAL NOT NULL,
    PRIMARY KEY (repo, run, name)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS budgets (
    repo TEXT PRIMARY KEY,
    minutes REAL NOT NULL
);
-- Up to this time every run was listed, without a gap.
CREATE TABLE IF NOT EXISTS collected (
    repo TEXT PRIMARY KEY,
    at TEXT NOT NULL
);
-- How each attempt of a run ended. `runs` keeps only the last one.
CREATE TABLE IF NOT EXISTS attempts (
    repo TEXT NOT NULL,
    run INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    conclusion TEXT NOT NULL,
    completed TEXT NOT NULL,
    PRIMARY KEY (repo, run, attempt)
) WITHOUT ROWID;
-- What GitHub's timeline says about a pull request: queued, dequeued (detail: why) and
-- approved (detail: the commit). `read`: its timeline was read, so nothing is missing.
CREATE TABLE IF NOT EXISTS pr_events (
    repo TEXT NOT NULL,
    pr INTEGER NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    PRIMARY KEY (repo, pr, at, kind, detail)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS notes (
    repo TEXT NOT NULL,
    pr INTEGER NOT NULL,
    PRIMARY KEY (repo, pr)
);
"""


def connect(path: Path | str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(_SCHEMA)
    return db
