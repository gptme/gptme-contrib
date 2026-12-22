"""Sealing finished transcripts into bundles (gptme/gptme-contrib#3690, step 1)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tarfile
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import archive
from gptme_sessions import archive_cli

DAY = 86400


def _transcript(root: Path, name: str, body: bytes, age_days: float) -> Path:
    path = root / name / "conversation.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(body)
    when = time.time() - age_days * DAY
    os.utime(path, (when, when))
    return path


def test_seal_packs_old_transcripts_and_deletes_nothing(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b'{"role":"user"}\n', 10)
    new = _transcript(tmp_path / "logs", "b", b'{"role":"user","x":1}\n', 0)
    out = tmp_path / "bundles"

    result = archive.seal([old, new], out, older_than_days=7)

    assert (result.sealed, result.too_recent, len(result.bundles)) == (1, 1, 1)
    assert old.exists() and new.exists()
    bundle = result.bundles[0]
    (manifest,) = out.glob(f"*{archive.MANIFEST_SUFFIX}")
    (member,) = archive.read_manifest(manifest)
    assert member.path == str(old.resolve())
    assert member.sha256 == hashlib.sha256(old.read_bytes()).hexdigest()
    assert member.ino == old.stat().st_ino
    assert archive.read_member(bundle, member.arcname) == old.read_bytes()
    data = json.loads(manifest.read_text())
    assert data["bundle"] == bundle.name
    assert data["bundle_sha256"] == hashlib.sha256(bundle.read_bytes()).hexdigest()
    for written in (bundle, manifest):
        assert not written.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    assert not list(out.glob(".*"))


def test_seal_skips_already_sealed_transcripts(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    out = tmp_path / "bundles"
    archive.seal([old], out, older_than_days=7)

    again = archive.seal([old], out, older_than_days=7)

    assert (again.sealed, again.already_sealed, again.bundles) == (0, 1, [])
    assert len(list(out.glob(f"*{archive.BUNDLE_SUFFIX}"))) == 1


def test_seal_splits_bundles_at_the_size_cap(tmp_path: Path) -> None:
    paths = [_transcript(tmp_path / "logs", n, b"y" * 600, 10) for n in "abc"]

    result = archive.seal(paths, tmp_path / "out", older_than_days=1, max_bundle_bytes=1000)

    assert result.sealed == 3
    assert len(result.bundles) == 3
    members = [
        m
        for manifest in (tmp_path / "out").glob(f"*{archive.MANIFEST_SUFFIX}")
        for m in archive.read_manifest(manifest)
    ]
    assert sorted(m.path for m in members) == sorted(str(p.resolve()) for p in paths)


def test_seal_dry_run_writes_nothing(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    out = tmp_path / "out"

    result = archive.seal([old], out, older_than_days=7, dry_run=True)

    assert (result.sealed, result.bundles) == (1, [])
    assert not out.exists()


def test_seal_leaves_out_a_file_that_changes_while_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    real_fstat = os.fstat
    calls = {"n": 0}

    def growing_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        calls["n"] += 1
        if calls["n"] == 2:
            fields = list(st)
            fields[stat.ST_SIZE] += 1
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(archive.os, "fstat", growing_fstat)
    result = archive.seal([old], tmp_path / "out", older_than_days=7)

    assert (result.sealed, result.changed, result.bundles) == (0, 1, [])
    assert not list((tmp_path / "out").iterdir())


def test_read_member_reads_back_from_a_tar(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b"hello\n", 10)
    result = archive.seal([old], tmp_path / "out", older_than_days=7)
    with tarfile.open(result.bundles[0], "r:xz") as tar:
        assert [m.name for m in tar.getmembers()] == ["000000-conversation.jsonl"]


def test_seal_cli_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    out = tmp_path / "out"
    seen: list[dict[str, list[Path]]] = []

    def fake_discover(days: object, roots: dict[str, list[Path]]) -> list[Path]:
        # Never scan the host's real transcript roots from a test.
        seen.append(roots)
        return [old]

    monkeypatch.setattr(archive_cli.session_index, "discover_paths", fake_discover)
    run = CliRunner().invoke(
        archive_cli.seal_command,
        ["--out", str(out), "--root", f"gptme={tmp_path / 'logs'}", "--json"],
    )

    assert run.exit_code == 0, run.output
    data = json.loads(run.output)
    assert data["sealed"] == 1
    assert len(data["bundles"]) == 1
    assert [list(r) for r in seen] == [["gptme"]]
