"""A reboot or a killed run must not cost a full re-read or a manual repair."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from gptme_sessions import session_index, source_stat
from gptme_sessions.session_index import (
    INDEX_VERSION,
    SessionIndexError,
    build_index,
    indexed_fingerprints,
    search_index,
    source_fingerprint,
)


def _log(tmp_path: Path, word: str = "zeppelin") -> Path:
    log = tmp_path / "logs" / "2026-12-18-test" / "conversation.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        json.dumps({"role": "user", "content": word, "timestamp": "2026-12-18T00:00:00+00:00"})
        + "\n"
    )
    return log


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    seen: list[Path] = []
    real = session_index.read_transcript
    monkeypatch.setattr(session_index, "read_transcript", lambda p: (seen.append(p), real(p))[1])
    return seen


def _renumber_device(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every later stat in the index report another device number."""
    monkeypatch.setattr(source_stat, "_stat_id", lambda st: f"{st.st_dev + 1}:{st.st_ino}")


@pytest.mark.parametrize("companion", [False, True])
def test_new_device_number_alone_is_not_a_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reads: list[Path], companion: bool
) -> None:
    log = _log(tmp_path)
    if companion:
        full = tmp_path / "full.jsonl"
        full.write_text("{}\n")
        monkeypatch.setattr(source_stat, "native_full_companion", lambda _: full)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    reads.clear()

    _renumber_device(monkeypatch)
    stats = build_index(db, paths=[log])

    assert (stats.indexed, stats.unchanged, reads) == (0, 1, [])
    # The row now carries the new identity, so receipts and scoped reads work.
    current = source_fingerprint(log)
    assert indexed_fingerprints(db) == {str(log): current}
    assert search_index("zeppelin", path=db, sources={log: current}).results


@pytest.mark.parametrize("change", ["inode", "mtime", "size"])
def test_real_change_under_a_new_device_number_is_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reads: list[Path], change: str
) -> None:
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    reads.clear()
    before = log.stat()
    if change == "inode":
        tmp = log.with_name("tmp")
        shutil.copyfile(log, tmp)
        os.replace(tmp, log)
    elif change == "size":
        with log.open("a") as fh:
            fh.write("\n")
    mtime = before.st_mtime_ns + (1_000_000_000 if change == "mtime" else 0)
    os.utime(log, ns=(before.st_atime_ns, mtime))

    _renumber_device(monkeypatch)
    assert build_index(db, paths=[log]).indexed == 1
    assert reads == [log]


def _interrupt_checkpoint(db: Path, write) -> None:
    """Leave *db* as a process killed during a WAL checkpoint would.

    A checkpoint copies pages in page order, so page 1 (which holds the new
    database size) lands before the pages that extend the file.
    """
    crashed = db.with_name("crashed.db")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        write(conn)
        conn.commit()
        shutil.copyfile(db, crashed)
        wal = Path(f"{db}-wal").read_bytes()
    page_size = int.from_bytes(wal[8:12], "big")
    page_one = None
    for offset in range(32, len(wal), 24 + page_size):
        if int.from_bytes(wal[offset : offset + 4], "big") == 1:
            page_one = wal[offset + 24 : offset + 24 + page_size]
    assert page_one is not None
    with crashed.open("r+b") as fh:
        fh.write(page_one)
    for suffix in ("-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)
    os.replace(crashed, db)
    Path(f"{db}-wal").write_bytes(wal)
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        with pytest.raises(sqlite3.DatabaseError, match="malformed"):
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()


def test_run_killed_during_checkpoint_is_recovered_by_the_next(
    tmp_path: Path, reads: list[Path]
) -> None:
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    reads.clear()
    _interrupt_checkpoint(
        db,
        lambda conn: conn.executemany(
            "INSERT INTO meta VALUES (?, ?)", [(f"k{i}", "x" * 500) for i in range(200)]
        ),
    )

    stats = build_index(db, paths=[log])

    assert (stats.unchanged, reads) == (1, [])
    assert search_index("zeppelin", path=db).results
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM meta WHERE key LIKE 'k%'").fetchone() == (200,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_torn_meta_page_is_recovered_from_the_wal(tmp_path: Path, reads: list[Path]) -> None:
    """A torn page under ``meta`` reads as version None, not as an exception."""
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    reads.clear()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'meta'").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        conn.execute("INSERT INTO meta VALUES ('k', 'v')")
        conn.commit()
        torn = tmp_path / "torn.db"
        shutil.copyfile(db, torn)
        wal = Path(f"{db}-wal").read_bytes()
    with torn.open("r+b") as fh:
        fh.seek((root - 1) * page_size)
        fh.write(b"\0" * page_size)
    for suffix in ("-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)
    os.replace(torn, db)
    Path(f"{db}-wal").write_bytes(wal)
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        assert session_index._stored_version(conn) is None  # the torn state under test
        assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] > 0

    stats = build_index(db, paths=[log])

    assert (stats.unchanged, reads) == (1, [])
    assert search_index("zeppelin", path=db).results


def test_garbled_version_payload_is_recovered_from_the_wal(
    tmp_path: Path, reads: list[Path]
) -> None:
    """A torn ``meta`` page that still parses but holds ``x`` as the version."""
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    reads.clear()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO meta VALUES ('k', 'v')")
        conn.commit()
        torn = tmp_path / "torn.db"
        shutil.copyfile(db, torn)
        wal = Path(f"{db}-wal").read_bytes()
    garbled = str(INDEX_VERSION).encode()
    data = torn.read_bytes()
    marker = b"version" + garbled
    assert data.count(marker) == 1
    torn.write_bytes(data.replace(marker, b"version" + b"x" * len(garbled)))
    for suffix in ("-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)
    os.replace(torn, db)
    Path(f"{db}-wal").write_bytes(wal)
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        assert session_index._stored_version(conn) is None  # was a ValueError

    stats = build_index(db, paths=[log])

    assert (stats.unchanged, reads) == (1, [])
    assert search_index("zeppelin", path=db).results


def test_unreadable_probe_directory_does_not_stop_indexing(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads 0700 directories")
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    locked = tmp_path / ".index.db.probe-locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        assert build_index(db, paths=[log]).unchanged == 1
    finally:
        locked.chmod(0o700)


def test_index_directory_that_cannot_be_listed_does_not_stop_indexing(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root lists 0300 directories")
    log = _log(tmp_path)
    home = tmp_path / "idx"
    home.mkdir()
    db = home / "index.db"
    build_index(db, paths=[log])
    home.chmod(0o300)
    try:
        assert build_index(db, paths=[log]).unchanged == 1
    finally:
        home.chmod(0o700)


def test_probe_that_cannot_copy_is_not_reported_as_unrecognizable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])

    def no_space(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(session_index, "_probe_index", no_space)
    with pytest.raises(SessionIndexError, match="could not inspect") as err:
        build_index(db, paths=[log])
    assert "not a recognizable" not in str(err.value)


def test_probe_directory_left_by_a_killed_run_is_removed(tmp_path: Path) -> None:
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    stale = tmp_path / ".index.db.probe-abc123"
    stale.mkdir()
    (stale / session_index._PROBE_MARKER).touch()
    shutil.copyfile(db, stale / "index.db")
    empty = tmp_path / ".index.db.probe-killedearly"
    empty.mkdir()
    bystander = tmp_path / ".probe-unrelated"
    bystander.mkdir()

    build_index(db, paths=[log])

    assert not stale.exists()
    assert not empty.exists()
    assert bystander.exists()


def test_probe_sweep_keeps_a_directory_holding_other_files(tmp_path: Path) -> None:
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    backup = tmp_path / ".index.db.probe-backup"
    backup.mkdir()
    (backup / "notes.txt").write_text("keep")

    build_index(db, paths=[log])

    assert (backup / "notes.txt").read_text() == "keep"


def test_probe_sweep_keeps_a_user_backup_copy_of_the_index(tmp_path: Path) -> None:
    """A directory that merely looks like a probe (right name, only our file names)."""
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    build_index(db, paths=[log])
    backup = tmp_path / ".index.db.probe-backup"
    backup.mkdir()
    shutil.copyfile(db, backup / "index.db")

    build_index(db, paths=[log])

    assert (backup / "index.db").exists()


def test_probe_sweep_matches_the_index_name_literally(tmp_path: Path) -> None:
    log = _log(tmp_path)
    db = tmp_path / "index[1].db"
    build_index(db, paths=[log])
    own = tmp_path / ".index[1].db.probe-abc"
    other = tmp_path / ".index1.db.probe-abc"
    own.mkdir()
    (own / session_index._PROBE_MARKER).touch()
    other.mkdir()
    (other / session_index._PROBE_MARKER).touch()

    build_index(db, paths=[log])

    assert not own.exists()
    assert other.exists()


@pytest.mark.parametrize("rebuild", [False, True])
def test_unrelated_wal_database_is_still_refused_and_kept(tmp_path: Path, rebuild: bool) -> None:
    log = _log(tmp_path)
    db = tmp_path / "index.db"

    def write(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE precious (value TEXT)")
        conn.executemany("INSERT INTO precious VALUES (?)", [("x" * 500,)] * 200)

    _interrupt_checkpoint(db, write)
    files = (db, Path(f"{db}-wal"))
    before = [f.read_bytes() for f in files]
    listing = sorted(p.name for p in tmp_path.iterdir() if p.suffix != ".lock")

    with pytest.raises(SessionIndexError, match="refusing to overwrite"):
        build_index(db, paths=[log], rebuild=rebuild)
    assert [f.read_bytes() for f in files] == before
    # No -shm created beside the unrelated database, no scratch directory left.
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix != ".lock") == listing


def test_source_vanishing_mid_run_does_not_stop_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone, kept = _log(tmp_path / "a"), _log(tmp_path / "b")
    db = tmp_path / "index.db"
    build_index(db, paths=[gone, kept])
    for log in (gone, kept):
        with log.open("a") as fh:
            fh.write("\n")
    real = session_index._source_identity

    def vanish(source: Path) -> str:
        identity = real(source)
        if source == gone:
            source.unlink()
        return identity

    monkeypatch.setattr(session_index, "_source_identity", vanish)
    stats = build_index(db, paths=[gone, kept])
    assert (stats.failed, stats.indexed) == (1, 1)


def test_index_path_that_cannot_be_opened_names_the_setting(tmp_path: Path) -> None:
    log = _log(tmp_path)
    db = tmp_path / "index.db"
    db.mkdir()
    with pytest.raises(SessionIndexError, match="refusing to overwrite") as info:
        build_index(db, paths=[log])
    assert session_index.INDEX_ENV in str(info.value)
    assert "free disk space" not in str(info.value)
