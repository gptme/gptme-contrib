"""Codex rollouts compressed as ``.jsonl.zst``.

Codex CLI compresses older rollouts, so discovery, the transcript reader and
session identity must treat them like the plain file.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
import zstandard as zstd
from click.testing import CliRunner

from gptme_sessions import archive, archived_rows, session_index
from gptme_sessions.cli import cli
from gptme_sessions.discovery import (
    discover_codex_sessions,
    extract_project,
    extract_session_name,
)
from gptme_sessions.record import SessionRecord
from gptme_sessions.session_index import build_index, open_reader
from gptme_sessions.store import SessionStore
from gptme_sessions.trajectory import parse_trajectory
from gptme_sessions.transcript import read_transcript

# --- compressed Codex rollouts (.jsonl.zst) ---


def _write_zst(path: Path, text: str) -> None:
    path.write_bytes(zstd.ZstdCompressor().compress(text.encode()))


def _codex_rollout_text(session_id: str = "01a078c0-2ff3-7080-a370-221c9c968dae") -> str:
    rows = [
        {
            "timestamp": "2026-03-05T10:00:00Z",
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": "/tmp/project", "originator": "codex_cli"},
        },
        {
            "timestamp": "2026-03-05T10:00:01Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "hello compressed"},
        },
    ]
    return "".join(json.dumps(r) + "\n" for r in rows)


def test_discover_codex_sessions_finds_compressed_rollouts(tmp_path: Path) -> None:
    """Codex compresses older rollouts as .jsonl.zst; discovery must see them."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    plain = day / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl"
    plain.write_text(_codex_rollout_text())
    compressed = day / "rollout-2026-03-04T10-00-00-0bb178c0-2ff3-7080-a370-221c9c968dae.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())

    result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert plain in result
    assert compressed in result


def test_discover_codex_sessions_reports_skipped_without_decompressor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With no decompressor, say how many compressed sessions were skipped."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    compressed = day / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())

    monkeypatch.setattr("gptme_sessions.discovery.decompressor_available", lambda: False)
    with caplog.at_level("WARNING", logger="gptme_sessions.discovery"):
        result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert result == []
    assert any("Skipped 1 compressed Codex rollout" in r.getMessage() for r in caplog.records)


def test_skipped_warning_ignores_compressed_copies_with_a_plain_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A compressed copy next to a plain one is still discovered, so it is not 'skipped'."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    both = "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae"
    only_zst = "rollout-2026-03-05T11-00-00-0bb178c0-2ff3-7080-a370-221c9c968dae"
    plain = day / f"{both}.jsonl"
    plain.write_text(_codex_rollout_text())
    _write_zst(day / f"{both}.jsonl.zst", _codex_rollout_text())
    _write_zst(
        day / f"{only_zst}.jsonl.zst",
        _codex_rollout_text("0bb178c0-2ff3-7080-a370-221c9c968dae"),
    )

    monkeypatch.setattr("gptme_sessions.discovery.decompressor_available", lambda: False)
    with caplog.at_level("WARNING", logger="gptme_sessions.discovery"):
        result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert result == [plain]
    assert any("Skipped 1 compressed Codex rollout" in r.getMessage() for r in caplog.records)


def test_skipped_warning_ignores_a_plain_copy_in_another_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A compressed copy in an archive root whose plain copy sits in the live root is not lost."""
    live, archive = tmp_path / "live", tmp_path / "archive"
    stem = "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae"
    plain = live / "2026" / "03" / "05" / f"{stem}.jsonl"
    plain.parent.mkdir(parents=True)
    plain.write_text(_codex_rollout_text())
    archived = archive / "2026" / "03" / "05" / f"{stem}.jsonl.zst"
    archived.parent.mkdir(parents=True)
    _write_zst(archived, _codex_rollout_text())

    monkeypatch.setattr("gptme_sessions.discovery._get_codex_sessions_dir", lambda: live)
    monkeypatch.setattr("gptme_sessions.discovery.configured_roots", lambda _h: [archive])
    monkeypatch.setattr("gptme_sessions.discovery.decompressor_available", lambda: False)
    with caplog.at_level("WARNING", logger="gptme_sessions.discovery"):
        result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5))
    assert result == [plain]
    assert not any("Skipped" in r.getMessage() for r in caplog.records)


def test_explicit_roots_dedup_a_plain_and_compressed_copy_across_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """discover_harness_sessions with roots=[live, archive] matches copies across roots."""
    from gptme_sessions.discovery import discover_harness_sessions

    live, archive = tmp_path / "live", tmp_path / "archive"
    stem = "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae"
    plain = live / "2026" / "03" / "05" / f"{stem}.jsonl"
    plain.parent.mkdir(parents=True)
    plain.write_text(_codex_rollout_text())
    archived = archive / "2026" / "03" / "05" / f"{stem}.jsonl.zst"
    archived.parent.mkdir(parents=True)
    _write_zst(archived, _codex_rollout_text())

    for available in (False, True):
        monkeypatch.setattr(
            "gptme_sessions.discovery.decompressor_available", lambda a=available: a
        )
        caplog.clear()
        with caplog.at_level("WARNING", logger="gptme_sessions.discovery"):
            result = discover_harness_sessions(
                "codex", date(2026, 3, 5), date(2026, 3, 5), [live, archive]
            )
        assert result == [plain]
        assert not any("Skipped" in r.getMessage() for r in caplog.records)
    assert discover_harness_sessions("codex", date(2026, 3, 5), date(2026, 3, 5), []) == []


def test_plain_copies_of_one_session_in_two_roots_are_both_kept(tmp_path: Path) -> None:
    """Only a compressed copy is dropped for a plain sibling; two plain files stay."""
    from gptme_sessions.discovery import discover_harness_sessions

    stem = "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae"
    paths = []
    for root in ("live", "archive"):
        path = tmp_path / root / "2026" / "03" / "05" / f"{stem}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(_codex_rollout_text())
        paths.append(path)
    result = discover_harness_sessions(
        "codex", date(2026, 3, 5), date(2026, 3, 5), [tmp_path / "live", tmp_path / "archive"]
    )
    assert sorted(result) == sorted(paths)


def test_compressed_rollout_keeps_session_name_and_transcript(tmp_path: Path) -> None:
    """A rollout compressed from .jsonl stays one session with the same content."""
    stem = "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae"
    plain = tmp_path / f"{stem}.jsonl"
    plain.write_text(_codex_rollout_text())
    compressed = tmp_path / f"{stem}.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())

    assert extract_session_name("codex", plain) == extract_session_name("codex", compressed)
    assert extract_session_name("codex", compressed) == "01a078c0"

    plain_t = read_transcript(plain)
    compressed_t = read_transcript(compressed)
    assert compressed_t.session_id == plain_t.session_id
    assert compressed_t.harness == plain_t.harness
    assert [m.content for m in compressed_t.messages] == [m.content for m in plain_t.messages]
    assert any("hello compressed" in m.content for m in compressed_t.messages)


def test_first_event_cwd_reads_compressed_rollout(tmp_path: Path) -> None:
    """Project attribution works for a compressed rollout."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    compressed = day / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())

    assert extract_project("codex", compressed) == "/tmp/project"


def test_one_copy_per_session_when_both_forms_exist(tmp_path: Path) -> None:
    """Codex can leave X.jsonl and X.jsonl.zst side by side; report one session."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    stem = "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae"
    plain = day / f"{stem}.jsonl"
    plain.write_text(_codex_rollout_text())
    compressed = day / f"{stem}.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())
    os.utime(plain, (1_700_000_000, 1_700_000_000))
    os.utime(compressed, (1_700_000_100, 1_700_000_100))

    result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert result == [plain]

    # The plain rollout still wins when mtimes are equal.
    os.utime(compressed, (1_700_000_000, 1_700_000_000))
    result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert result == [plain]


def test_session_start_comes_from_compressed_rollout(tmp_path: Path) -> None:
    """A compressed rollout keeps its recorded start time, not a placeholder."""
    from gptme_sessions.discovery import _quick_datetime_from_jsonl

    compressed = (
        tmp_path / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl.zst"
    )
    _write_zst(compressed, _codex_rollout_text())

    started = _quick_datetime_from_jsonl(compressed)
    assert started is not None
    assert started.isoformat() == "2026-03-05T10:00:00+00:00"


@pytest.fixture(params=["python", "cli"])
def decompressor_backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "cli":
        if shutil.which("zstd") is None:
            pytest.skip("zstd CLI not installed")
        monkeypatch.setitem(sys.modules, "zstandard", None)
    return request.param


def test_compressed_transcript_from_supplied_bytes(
    tmp_path: Path, decompressor_backend: str
) -> None:
    """Sealed members supply the original bytes with a now-missing source path."""
    compressed = tmp_path / "rollout-2026-03-05T10-00-00-example.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())
    expected = read_transcript(compressed)
    data = compressed.read_bytes()
    mtime_ns = compressed.stat().st_mtime_ns
    compressed.unlink()

    restored = read_transcript(compressed, data=data, mtime_ns=mtime_ns)
    assert restored.harness == expected.harness == "codex"
    assert restored.session_id == expected.session_id
    assert restored.messages == expected.messages


def test_discovery_ignores_newer_incomplete_compressed_copy(
    tmp_path: Path, decompressor_backend: str
) -> None:
    """Compaction must not hide a complete rollout behind a newer partial frame."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    plain = day / "rollout-2026-03-05T10-00-00-example.jsonl"
    plain.write_text(_codex_rollout_text())
    compressed = plain.with_suffix(".jsonl.zst")
    frame = zstd.ZstdCompressor().compress(plain.read_bytes())
    compressed.write_bytes(frame[: len(frame) // 2])
    os.utime(plain, (1_700_000_000, 1_700_000_000))
    os.utime(compressed, (1_700_000_100, 1_700_000_100))

    paths = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert paths == [plain]
    assert read_transcript(paths[0]).messages == read_transcript(plain).messages


def test_multiframe_transcript_is_complete(tmp_path: Path, decompressor_backend: str) -> None:
    """Every message survives concatenated frames via disk and supplied source bytes."""
    from gptme_sessions.compressed import open_session_text

    raw = _codex_rollout_text().encode()
    plain = tmp_path / "rollout-2026-03-05T10-00-00-example.jsonl"
    plain.write_bytes(raw)
    compressed = plain.with_suffix(".jsonl.zst")
    compressor = zstd.ZstdCompressor()
    frames = b"".join(compressor.compress(line) for line in raw.splitlines(keepends=True))
    compressed.write_bytes(frames)
    expected = read_transcript(plain)
    actual = read_transcript(compressed)
    assert actual.messages == expected.messages
    assert actual.session_id == expected.session_id
    with open_session_text(compressed) as source:
        assert source.read() == raw.decode()
    compressed.unlink()
    assert read_transcript(compressed, data=frames, mtime_ns=1).messages == expected.messages


@pytest.mark.parametrize("compressed", [False, True])
def test_timestamp_read_does_not_expand_whole_rollout(
    tmp_path: Path, compressed: bool, decompressor_backend: str
) -> None:
    """Metadata extraction must stop at the timestamp, even with a large tail."""
    import tracemalloc

    from gptme_sessions.discovery import _quick_datetime_from_jsonl

    path = tmp_path / ("rollout.jsonl.zst" if compressed else "rollout.jsonl")
    text = _codex_rollout_text() + ('{"padding":"' + "x" * 1024 + '"}\n') * 32768
    if compressed:
        _write_zst(path, text)
    else:
        path.write_text(text)
    del text

    tracemalloc.start()
    try:
        started = _quick_datetime_from_jsonl(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert started is not None
    assert started.isoformat() == "2026-03-05T10:00:00+00:00"
    assert peak < 4 * 1024 * 1024


def test_streamed_reads(tmp_path: Path, decompressor_backend: str) -> None:
    from gptme_sessions.compressed import open_session_text, read_session_head

    path = tmp_path / "rollout.jsonl.zst"
    text = _codex_rollout_text() + "é" * 100000
    _write_zst(path, text)
    assert read_session_head(path, 10) == text.encode()[:10]
    with open_session_text(path) as source:
        assert source.read() == text


def test_project_header_spanning_frames(tmp_path: Path, decompressor_backend: str) -> None:
    from gptme_sessions.compressed import read_session_head

    header = {"type": "session_meta", "payload": {"cwd": "/tmp/project", "padding": "x" * 300000}}
    raw = (json.dumps(header) + "\n").encode()
    plain = tmp_path / "rollout.jsonl"
    plain.write_bytes(raw)
    compressed = tmp_path / "rollout.jsonl.zst"
    compressor = zstd.ZstdCompressor()
    compressed.write_bytes(compressor.compress(raw[:100]) + compressor.compress(raw[100:]))
    for path in (plain, compressed):
        assert extract_project("codex", path) == "/tmp/project"
        assert read_session_head(path, 1024 * 1024) == raw


def test_invalid_compressed_text_is_reported(tmp_path: Path, decompressor_backend: str) -> None:
    from gptme_sessions.compressed import open_session_text

    path = tmp_path / "rollout.jsonl.zst"
    path.write_bytes(b"not a zstd frame")
    with pytest.raises(RuntimeError):
        with open_session_text(path) as source:
            source.read()


@pytest.mark.parametrize("bad_checksum", [False, True])
def test_unreadable_compressed_metadata_is_skipped(
    tmp_path: Path, decompressor_backend: str, bad_checksum: bool
) -> None:
    from gptme_sessions.discovery import session_datetime_from_path

    path = tmp_path / "rollout.jsonl.zst"
    if bad_checksum:
        frame = zstd.ZstdCompressor(write_checksum=True).compress(_codex_rollout_text().encode())
        path.write_bytes(frame[:-1] + bytes([frame[-1] ^ 1]))
    else:
        path.write_bytes(b"not a zstd frame")
    assert session_datetime_from_path("codex", path) is None
    assert extract_project("codex", path) is None


def test_extra_dirs_are_scanned_without_a_codex_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """extra_dirs add roots to the default ones instead of being ignored."""
    live, extra = tmp_path / "live", tmp_path / "extra"
    path = (
        extra
        / "2026"
        / "03"
        / "05"
        / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl"
    )
    path.parent.mkdir(parents=True)
    path.write_text(_codex_rollout_text())
    live.mkdir()
    monkeypatch.setattr("gptme_sessions.discovery._get_codex_sessions_dir", lambda: live)
    monkeypatch.setattr("gptme_sessions.discovery.configured_roots", lambda _h: [])
    result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), extra_dirs=[extra])
    assert result == [path]


def _sealed_then_compressed(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Index and seal a plain rollout, then let Codex replace it by a compressed one."""
    index, bundles = tmp_path / "index.db", tmp_path / "bundles"
    plain = tmp_path / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl"
    plain.write_text(_codex_rollout_text())
    build_index(index, paths=[plain])
    archive.seal([plain], bundles, older_than_days=0)
    compressed = plain.with_name(plain.name + ".zst")
    _write_zst(compressed, plain.read_text())
    plain.unlink()
    return index, bundles, compressed


def _indexed(index: Path) -> list[tuple[str, bool]]:
    with closing(sqlite3.connect(index)) as conn:
        rows = conn.execute("SELECT path, archived_at FROM sessions ORDER BY path").fetchall()
    return [(Path(path).suffix, mark is not None) for path, mark in rows]


def _citations(index: Path) -> list[str]:
    with closing(open_reader(index)) as conn:
        return [c for (c,) in conn.execute("SELECT citation FROM turns ORDER BY citation")]


@pytest.mark.parametrize("rebuild", [False, True])
def test_sealed_rollout_stays_one_session_once_compressed(tmp_path: Path, rebuild: bool) -> None:
    """The bundle still holds the plain file, so its row was kept beside the new one."""
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    before = _citations(index)
    assert before

    stats = build_index(index, paths=[compressed], archives=[bundles], rebuild=rebuild)

    assert _indexed(index) == [(".zst", False)]
    assert _citations(index) == before
    assert (stats.archived, stats.removed) == (0, 1)

    # Once the compressed file is sealed and gone too, it is still one session.
    archive.seal([compressed], bundles, older_than_days=0)
    compressed.unlink()
    build_index(index, paths=[], archives=[bundles])
    assert _indexed(index) == [(".zst", True)]
    assert _citations(index) == before


def test_archived_rollout_stays_while_its_compressed_copy_is_unreadable(tmp_path: Path) -> None:
    """The archived rows may be the last readable copy."""
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    before = _citations(index)
    good = compressed.read_bytes()
    compressed.write_bytes(b"not zstd")

    build_index(index, paths=[compressed], archives=[bundles])
    assert (".jsonl", True) in _indexed(index)
    assert _citations(index) == before

    compressed.write_bytes(good)
    build_index(index, paths=[compressed], archives=[bundles])
    assert _indexed(index) == [(".zst", False)]
    assert _citations(index) == before


def test_replaced_rollout_with_a_damaged_bundle_is_counted_once(tmp_path: Path) -> None:
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    (bundle,) = bundles.glob("*.tar.xz")
    bundle.chmod(0o600)
    bundle.write_bytes(b"damaged")

    stats = build_index(index, paths=[compressed], archives=[bundles])

    assert _indexed(index) == [(".zst", False)]
    assert (stats.archived, stats.unverified, stats.removed) == (0, 0, 1)


def test_two_archived_forms_of_one_rollout_become_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An index from before the fix can hold both, with neither file on disk."""
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    before = _citations(index)
    with monkeypatch.context() as unfixed:
        unfixed.setattr(archived_rows, "replaced_since", lambda conn: [])
        build_index(index, paths=[compressed], archives=[bundles])
        archive.seal([compressed], bundles, older_than_days=0)
        compressed.unlink()
        build_index(index, paths=[], archives=[bundles])
    assert _indexed(index) == [(".jsonl", True), (".zst", True)]

    build_index(index, paths=[], archives=[bundles])
    assert _indexed(index) == [(".zst", True)]
    assert _citations(index) == before


def _sql(index: Path, statement: str) -> list[tuple]:
    with closing(sqlite3.connect(index)) as conn, conn:
        return conn.execute(statement).fetchall()


def test_replacing_an_archived_rollout_keeps_what_only_its_row_knew(tmp_path: Path) -> None:
    """Outcome and cost come from the ledger, a bare ``gh`` command's repo from its directory."""
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    _sql(index, "UPDATE sessions SET outcome = 'productive', cost_usd = 1.5, project = '/work/app'")
    ref = "INSERT INTO session_refs (session_key, seq, kind, action, number, repo)"
    _sql(index, f"{ref} SELECT key, 0, 'pr', 'create', 7, 'owner/app' FROM sessions")
    indexed = session_index._index_file

    def without_the_directory(conn, path, *args, **kwargs):
        """Read the file as today, when the command's directory is gone."""
        ok = indexed(conn, path, *args, **kwargs)
        conn.execute(
            f"{ref} SELECT key, 0, 'pr', 'create', 7, NULL FROM sessions WHERE path = ?",
            (str(path),),
        )
        return ok

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session_index, "_index_file", without_the_directory)
        build_index(index, paths=[compressed], archives=[bundles])

    assert _indexed(index) == [(".zst", False)]
    assert _sql(index, "SELECT outcome, cost_usd, project FROM sessions") == [
        ("productive", 1.5, "/work/app")
    ]
    assert _sql(index, "SELECT number, repo FROM session_refs") == [(7, "owner/app")]


def test_a_record_that_names_the_plain_rollout_joins_the_compressed_one(tmp_path: Path) -> None:
    """The record was written before Codex compressed the file, sealed or not."""
    index, _, compressed = _sealed_then_compressed(tmp_path)
    record = SessionRecord(trajectory_path=str(compressed.with_suffix("")), outcome="productive")

    build_index(index, paths=[compressed], records=[record])

    assert _sql(index, "SELECT record_id, outcome FROM sessions") == [
        (record.session_id, "productive")
    ]


def test_a_record_that_names_the_compressed_rollout_wins(tmp_path: Path) -> None:
    index, _, compressed = _sealed_then_compressed(tmp_path)
    exact = SessionRecord(trajectory_path=str(compressed), outcome="productive")
    plain = SessionRecord(trajectory_path=str(compressed.with_suffix("")), outcome="noop")

    for records in ([exact, plain], [plain, exact]):
        build_index(index, paths=[compressed], records=records)
        assert _sql(index, "SELECT record_id FROM sessions") == [(exact.session_id,)]


def test_sync_keeps_one_record_when_codex_compresses_a_rollout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, ledger = tmp_path / "codex", tmp_path / "ledger"
    plain = (
        home / "2026/03/05/rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl"
    )
    plain.parent.mkdir(parents=True)
    plain.write_text(_codex_rollout_text())
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(home))
    command = ["--sessions-dir", str(ledger), "sync", "--harness", "codex", "--since", "all"]
    command.append("--signals")

    def sync() -> SessionRecord:
        result = CliRunner().invoke(cli, command)
        assert result.exit_code == 0, result.output
        assert "extraction failed" not in result.output
        (record,) = SessionStore(sessions_dir=ledger).load_all()
        return record

    first = sync()
    compressed = plain.with_name(plain.name + ".zst")
    _write_zst(compressed, plain.read_text())
    plain.unlink()
    second = sync()

    assert second.session_id == first.session_id
    assert second.trajectory_path == str(compressed.resolve())
    assert (second.outcome, second.duration_seconds) == (first.outcome, first.duration_seconds)
    assert sync().to_dict() == second.to_dict()

    # Resuming the session makes Codex write the plain file again.
    plain.write_text(_codex_rollout_text())
    compressed.unlink()
    resumed = sync()
    assert resumed.session_id == first.session_id
    assert resumed.trajectory_path == str(plain.resolve())


def test_compressed_rollout_parses_like_the_plain_one(tmp_path: Path) -> None:
    """Signal extraction reads through ``parse_trajectory``."""
    plain, compressed = tmp_path / "rollout-a.jsonl", tmp_path / "rollout-a.jsonl.zst"
    plain.write_text(_codex_rollout_text())
    _write_zst(compressed, plain.read_text())
    assert parse_trajectory(compressed) == parse_trajectory(plain) != []


def test_a_shorter_compressed_copy_does_not_replace_the_archived_rollout(tmp_path: Path) -> None:
    """Compression cut off between two frames leaves a file that still reads without error."""
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    full = compressed.read_bytes()
    _write_zst(compressed, _codex_rollout_text().splitlines(keepends=True)[0])

    build_index(index, paths=[compressed], archives=[bundles])
    assert (".jsonl", True) in _indexed(index)
    assert _sql(index, "SELECT count(*) FROM turns WHERE text LIKE '%hello compressed%'") == [(1,)]

    compressed.write_bytes(full)
    build_index(index, paths=[compressed], archives=[bundles])
    assert _indexed(index) == [(".zst", False)]


def test_compressed_rollout_that_vanishes_unsealed_falls_back_to_the_sealed_plain_one(
    tmp_path: Path,
) -> None:
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    build_index(index, paths=[compressed], archives=[bundles])
    before = _citations(index)
    compressed.unlink()

    stats = build_index(index, paths=[], archives=[bundles])
    assert _indexed(index) == [(".jsonl", True)]
    assert _citations(index) == before
    assert (stats.archived, stats.removed) == (1, 0)

    # The bundle can be read for it again, also by a later rebuild.
    build_index(index, paths=[], archives=[bundles], rebuild=True)
    assert _indexed(index) == [(".jsonl", True)]
    assert _citations(index) == before


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("damage", ["missing", "garbage"])
def test_unverified_compressed_rollout_does_not_fall_back_to_older_plain_archive(
    tmp_path: Path, rebuild: bool, damage: str
) -> None:
    """A partial --archive list must not discard the only readable newer turns."""
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    lines = _codex_rollout_text().splitlines(keepends=True)
    _write_zst(compressed, "".join([*lines, lines[-1]]))
    build_index(index, paths=[compressed], archives=[bundles])
    assert _indexed(index) == [(".zst", False)]  # replaced_since removed the old plain row
    before = _citations(index)
    assert len(before) == 2
    fingerprint = _sql(index, "SELECT path, size, mtime_ns, file_id FROM files")
    other = tmp_path / "compressed-bundles"
    assert archive.seal([compressed], other, older_than_days=0).sealed == 1
    compressed.unlink()
    (bundle,) = other.glob("*.tar.xz")
    good = bundle.read_bytes()
    bundle.unlink()
    if damage == "garbage":
        bundle.write_bytes(b"not an xz stream")

    stats = build_index(index, paths=[], archives=[bundles, other])
    assert (stats.unverified, stats.removed) == (1, 0)
    assert _sql(index, "SELECT archived_at LIKE 'unverified:%' FROM sessions") == [(1,)]

    for _ in range(2):
        stats = build_index(index, paths=[], archives=[bundles], rebuild=rebuild)
        assert (stats.archived, stats.unverified, stats.removed) == (0, 1, 0)
        assert _indexed(index) == [(".zst", True)]
        assert _citations(index) == before
        assert _sql(index, "SELECT path, size, mtime_ns, file_id FROM files") == fingerprint
    build_index(index, paths=[])  # plain cron index keeps the rows too
    assert _citations(index) == before

    bundle.write_bytes(good)
    stats = build_index(index, paths=[], archives=[bundles, other])
    assert (stats.archived, stats.unverified, stats.removed) == (1, 0, 0)
    assert _indexed(index) == [(".zst", True)]
    assert _citations(index) == before
    assert _sql(index, "SELECT archived_at LIKE 'unverified:%' FROM sessions") == [(0,)]


def test_fallback_shows_what_the_bundle_holds(tmp_path: Path) -> None:
    """Resumed after sealing, then compressed and deleted: the later turns have no source left."""
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    sealed_only = _citations(index)
    lines = _codex_rollout_text().splitlines(keepends=True)
    _write_zst(compressed, "".join([*lines, lines[-1]]))
    build_index(index, paths=[compressed], archives=[bundles])
    assert len(_citations(index)) > len(sealed_only)
    _sql(index, "UPDATE sessions SET outcome = 'productive', project = '/work/app'")
    compressed.unlink()

    build_index(index, paths=[], archives=[bundles])
    assert _indexed(index) == [(".jsonl", True)]
    assert _citations(index) == sealed_only
    assert _sql(index, "SELECT outcome, project FROM sessions") == [("productive", "/work/app")]

    build_index(index, paths=[], archives=[bundles], rebuild=True)
    assert _citations(index) == sealed_only


def test_a_record_that_names_the_compressed_rollout_joins_the_sealed_plain_one(
    tmp_path: Path,
) -> None:
    """``sync`` moved the record to the compressed file, which then vanished unsealed."""
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    record = SessionRecord(trajectory_path=str(compressed), outcome="productive")
    build_index(index, paths=[compressed], archives=[bundles], records=[record])
    compressed.unlink()

    build_index(index, paths=[], archives=[bundles], records=[record])

    assert _indexed(index) == [(".jsonl", True)]
    assert _sql(index, "SELECT record_id, outcome FROM sessions") == [
        (record.session_id, "productive")
    ]


def test_a_sealed_compressed_rollout_stays_one_session_once_resumed(tmp_path: Path) -> None:
    """To append to a compressed rollout, Codex writes the plain file again and drops the other."""
    index, bundles, compressed = _sealed_then_compressed(tmp_path)
    build_index(index, paths=[compressed], archives=[bundles])
    _sql(index, "UPDATE sessions SET outcome = 'productive'")
    archive.seal([compressed], bundles, older_than_days=0)
    compressed.unlink()
    plain = compressed.with_suffix("")
    lines = _codex_rollout_text().splitlines(keepends=True)
    plain.write_text("".join([*lines, lines[-1]]))

    for _ in range(2):
        build_index(index, paths=[plain], archives=[bundles])
        assert _indexed(index) == [(".jsonl", False)]
        assert _sql(index, "SELECT turn_count, outcome FROM sessions") == [(2, "productive")]
