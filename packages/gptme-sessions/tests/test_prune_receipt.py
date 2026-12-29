"""``prune --receipt``: remove only what an outside receipt vouches for (gptme/gptme-contrib#3690)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import archive, prune, session_index
from gptme_sessions.cli import cli
from gptme_sessions.prune import prune_by_receipt, read_receipt
from gptme_sessions.session_index import build_index

DAY = 86400


def _transcript(root: Path, name: str, text: str) -> Path:
    path = root / name / "conversation.jsonl"
    path.parent.mkdir(parents=True)
    row = {"role": "user", "content": text, "timestamp": "2026-03-01T10:00:00+00:00"}
    path.write_text(json.dumps(row) + "\n")
    old = time.time() - 30 * DAY
    os.utime(path, (old, old))
    return path.resolve()


def _receipt(tmp: Path, *files: Path) -> Path:
    out = tmp / "receipt.json"
    entries = [
        {
            "path": str(f),
            "size": f.stat().st_size,
            "sha256": hashlib.sha256(f.read_bytes()).hexdigest(),
        }
        for f in files
    ]
    out.write_text(json.dumps({"version": 1, "files": entries}))
    return out


def _turns(index: Path) -> list[tuple]:
    with closing(session_index.open_reader(index)) as conn:
        return conn.execute("SELECT citation, text FROM turns ORDER BY citation").fetchall()


@pytest.fixture
def paths(tmp_path: Path) -> list[Path]:
    return [_transcript(tmp_path / "logs", n, f"find the {n}") for n in ("zebra", "gnu")]


@pytest.fixture
def index(tmp_path: Path, paths: list[Path]) -> Path:
    build_index(tmp_path / "index.db", paths=paths)
    return tmp_path / "index.db"


def test_only_listed_files_go_and_rows_survive_a_rebuild(
    tmp_path: Path, paths: list[Path], index: Path, allocated_bytes
) -> None:
    before = _turns(index)
    receipt = _receipt(tmp_path, paths[0])
    (blocks,) = allocated_bytes([paths[0]])

    dry = prune_by_receipt(receipt, index=index)
    assert (dry.sessions, dry.files, dry.freed_bytes) == (1, 1, blocks)
    assert all(p.exists() for p in paths)

    result = prune_by_receipt(receipt, index=index, apply=True)

    assert (result.sessions, result.files, result.freed_bytes) == (1, 1, blocks)
    assert [p.exists() for p in paths] == [False, True]
    build_index(index, paths=paths[1:])
    build_index(index, paths=paths[1:], rebuild=True)
    assert _turns(index) == before


def test_a_transcript_written_recently_stays_and_a_quiet_one_goes(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    """A backup may list a session that is still running (seal has the same cutoff)."""
    now = time.time()
    os.utime(paths[0], (now - 3600, now - 3600))  # an hour old: the harness may still append
    build_index(index, paths=paths)
    receipt = _receipt(tmp_path, *paths)
    env = {"GPTME_SESSIONS_INDEX": str(index)}

    result = CliRunner().invoke(cli, ["prune", "--receipt", str(receipt), "--apply"], env=env)

    assert result.exit_code == 0, result.output
    assert "1 kept" in result.output and "may still be running" in result.output
    assert [p.exists() for p in paths] == [True, False]
    build_index(index, paths=paths[:1])
    with closing(session_index.open_reader(index)) as conn:
        assert conn.execute(
            "SELECT archived_at FROM sessions WHERE path = ?", (str(paths[0]),)
        ).fetchone() == (None,)

    now_ok = CliRunner().invoke(
        cli, ["prune", "--receipt", str(receipt), "--older-than", "0", "--apply"], env=env
    )
    assert now_ok.exit_code == 0, now_ok.output
    assert not paths[0].exists()


def test_the_age_check_covers_the_agy_companion(tmp_path: Path) -> None:
    files, index = _agy_pair(tmp_path)
    now = time.time()
    os.utime(files[1], (now - 60, now - 60))  # full log written a minute ago
    build_index(index, paths=files[:1])
    result = prune_by_receipt(_receipt(tmp_path, *files), index=index, apply=True)
    assert all(f.exists() for f in files)
    assert "may still be running" in result.kept[str(files[0])]


def test_mismatch_and_foreign_files_stay(tmp_path: Path, paths: list[Path], index: Path) -> None:
    foreign = tmp_path / "notes.txt"
    foreign.write_text("mine")
    receipt = _receipt(tmp_path, *paths, foreign)
    data = json.loads(receipt.read_text())
    data["files"][0]["sha256"] = "0" * 64
    data["files"][1]["size"] += 1
    receipt.write_text(json.dumps(data))

    result = prune_by_receipt(receipt, index=index, apply=True)

    assert (result.files, len(result.kept)) == (0, 3)
    assert foreign.exists() and all(p.exists() for p in paths)


def test_a_transcript_newer_than_the_index_stays(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    with paths[0].open("a") as f:
        f.write('{"role":"user","content":"later"}\n')
    receipt = _receipt(tmp_path, paths[0])

    result = prune_by_receipt(receipt, index=index, apply=True)

    assert "run 'gptme-sessions index' first" in result.kept[str(paths[0])]
    assert paths[0].exists()


def test_a_listed_bundle_goes_and_its_archived_sessions_stay(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    before = _turns(index)
    out = tmp_path / "bundles"
    (bundle,) = archive.seal(paths, out, older_than_days=7).bundles
    receipt = _receipt(tmp_path, bundle, *paths)

    result = prune_by_receipt(receipt, index=index, apply=True)

    assert (result.sessions, result.bundles, result.files, result.kept) == (2, 1, 3, {})
    assert [
        p.name.removeprefix(bundle.name[: -len(archive.BUNDLE_SUFFIX)]) for p in out.iterdir()
    ] == [".manifest.json.removed"]
    build_index(index, paths=[], rebuild=True, archives=[out])
    assert _turns(index) == before


def test_removing_a_bundle_first_archives_what_only_it_vouches_for(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    """A transcript deleted by hand, with no index run before the bundle goes."""
    before = _turns(index)
    (bundle,) = archive.seal(paths, tmp_path / "bundles", older_than_days=7).bundles
    paths[0].unlink()

    prune_by_receipt(_receipt(tmp_path, bundle), index=index, apply=True)

    assert not bundle.exists()
    build_index(index, paths=paths[1:], rebuild=True)
    assert _turns(index) == before


def test_a_removed_bundle_no_longer_vouches_for_transcripts_still_on_disk(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    """Else they are never sealed again and, once deleted, stay unverified for good."""
    before = _turns(index)
    out = tmp_path / "bundles"
    (bundle,) = archive.seal(paths, out, older_than_days=7).bundles
    receipt = _receipt(tmp_path, bundle)  # the bundle only; both transcripts stay

    result = prune_by_receipt(receipt, index=index, apply=True)

    assert (result.sessions, result.bundles, result.kept) == (0, 1, {})
    assert not bundle.exists() and all(p.exists() for p in paths)
    assert archive.load_sealed([out]) == {}
    assert archive.sealed_versions(out) == set()
    sealed_again = archive.seal(paths, out, older_than_days=7)
    assert (sealed_again.sealed, sealed_again.already_sealed) == (2, 0)

    paths[0].unlink()
    stats = build_index(index, paths=paths[1:], rebuild=True, archives=[out])
    assert (stats.archived, stats.unverified) == (1, 0)
    assert _turns(index) == before


def test_an_archive_dir_whose_bundles_were_all_removed_is_not_an_unmounted_drive(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    """A retired manifest shows the directory is mounted, so a plain deletion still drops."""
    out = tmp_path / "out"
    (bundle,) = archive.seal(paths[:1], out, older_than_days=7).bundles
    prune_by_receipt(_receipt(tmp_path, bundle), index=index, apply=True)
    assert not list(out.glob(f"*{archive.MANIFEST_SUFFIX}"))
    paths[1].unlink()  # never sealed

    stats = build_index(index, paths=paths[:1], archives=[out])

    assert stats.removed == 1


def test_the_manifest_is_set_aside_before_the_bundle_is_unlinked(
    tmp_path: Path, paths: list[Path], index: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash between the two leaves a bundle nothing vouches for, not the reverse."""
    out = tmp_path / "bundles"
    (bundle,) = archive.seal(paths, out, older_than_days=7).bundles
    manifest = out / (bundle.name[: -len(archive.BUNDLE_SUFFIX)] + archive.MANIFEST_SUFFIX)
    seen: list[bool] = []
    real = prune._remove

    def check_then_remove(plan: prune._Plan, result: prune.PruneResult) -> None:
        seen.append(manifest.exists())
        real(plan, result)

    monkeypatch.setattr(prune, "_remove", check_then_remove)
    prune_by_receipt(_receipt(tmp_path, bundle), index=index, apply=True)

    assert seen == [False] and not bundle.exists()


def test_a_bundle_that_cannot_be_removed_gets_its_manifest_back(
    tmp_path: Path, paths: list[Path], index: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "bundles"
    (bundle,) = archive.seal(paths, out, older_than_days=7).bundles
    manifest = out / (bundle.name[: -len(archive.BUNDLE_SUFFIX)] + archive.MANIFEST_SUFFIX)
    real_unlink = os.unlink

    def deny_bundle(path: str, *a: object, **kw: object) -> None:
        if str(path) == str(bundle):
            raise PermissionError(13, "Permission denied")
        real_unlink(path, *a, **kw)

    monkeypatch.setattr(os, "unlink", deny_bundle)
    result = prune_by_receipt(_receipt(tmp_path, bundle), index=index, apply=True)

    assert result.bundles == 0 and bundle.exists() and manifest.exists()
    assert "cannot remove" in result.kept[str(bundle)]


def test_a_bundle_whose_manifest_cannot_be_set_aside_stays(
    tmp_path: Path, paths: list[Path], index: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "bundles"
    (bundle,) = archive.seal(paths, out, older_than_days=7).bundles
    real_rename = os.rename

    def deny(src: str, dst: str, *a: object, **kw: object) -> None:
        if str(src).endswith(archive.MANIFEST_SUFFIX):
            raise PermissionError(13, "Permission denied")
        real_rename(src, dst, *a, **kw)

    monkeypatch.setattr(os, "rename", deny)
    result = prune_by_receipt(_receipt(tmp_path, bundle), index=index, apply=True)

    assert result.bundles == 0 and bundle.exists()
    assert "cannot retire its manifest" in result.kept[str(bundle)]


def test_a_kept_agy_transcript_still_reports_its_listed_companion(tmp_path: Path) -> None:
    files, index = _agy_pair(tmp_path)
    receipt = _receipt(tmp_path, *files)
    with files[0].open("a") as f:  # appended since the last index run
        f.write("{}\n")

    result = prune_by_receipt(receipt, index=index, apply=True)

    assert all(f.exists() for f in files)
    assert set(result.kept) == {str(f) for f in files}


def test_a_listed_copy_that_is_not_a_session_blocks_by_its_own_reason(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    copies = tmp_path / "copies"
    copies.mkdir()
    os.link(paths[0], copies / "x")
    receipt = _receipt(tmp_path, paths[0], copies / "x")

    result = prune_by_receipt(receipt, index=index, link_dirs=[copies], apply=True)

    assert "listed in the receipt" in result.kept[str(paths[0])]
    assert paths[0].exists() and (copies / "x").exists()


def test_a_foreign_tarball_with_a_json_sibling_is_kept_not_fatal(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    """Another tool's ``foo.tar.xz`` + ``foo.manifest.json`` must not abort ``--apply``."""
    foreign = tmp_path / "other" / "foo.tar.xz"
    foreign.parent.mkdir()
    foreign.write_bytes(b"not one of ours")
    (foreign.parent / "foo.manifest.json").write_text('{"files": []}')
    receipt = _receipt(tmp_path, foreign, paths[0])

    dry = prune_by_receipt(receipt, index=index)
    result = prune_by_receipt(receipt, index=index, apply=True)

    assert (dry.bundles, dry.sessions) == (0, 1)
    assert (result.bundles, result.sessions) == (0, 1)
    assert (
        "neither an indexed transcript nor a sealed bundle" in result.kept[str(foreign.resolve())]
    )
    assert foreign.exists() and not paths[0].exists()


def test_a_bundle_whose_manifest_names_another_hash_is_kept(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    (bundle,) = archive.seal(paths, tmp_path / "bundles", older_than_days=7).bundles
    manifest = bundle.with_name(
        bundle.name[: -len(archive.BUNDLE_SUFFIX)] + archive.MANIFEST_SUFFIX
    )
    manifest.chmod(0o600)
    data = json.loads(manifest.read_text())
    data["bundle_sha256"] = "0" * 64
    manifest.write_text(json.dumps(data))

    result = prune_by_receipt(_receipt(tmp_path, bundle), index=index, apply=True)

    assert result.bundles == 0 and bundle.exists()


def test_hard_links_must_all_be_known(tmp_path: Path, paths: list[Path], index: Path) -> None:
    copies = tmp_path / "copies"
    copies.mkdir()
    os.link(paths[0], copies / "x")
    receipt = _receipt(tmp_path, paths[0])

    kept = prune_by_receipt(receipt, index=index, apply=True).kept
    assert "--link-dir" in kept[str(paths[0])]
    result = prune_by_receipt(receipt, index=index, link_dirs=[copies], apply=True)
    assert result.files == 2
    assert not list(copies.iterdir())


def test_agy_companion_must_be_listed_too(tmp_path: Path) -> None:
    logs = tmp_path / "abc" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    row = {
        "step_index": 0,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-03-01T10:00:00Z",
        "content": "find the zebra",
    }
    files = [logs / "transcript.jsonl", logs / "transcript_full.jsonl"]
    for f in files:
        f.write_text(json.dumps(row) + "\n")
        os.utime(f, (time.time() - 30 * DAY,) * 2)
    index = tmp_path / "index.db"
    build_index(index, paths=files[:1])

    result = prune_by_receipt(_receipt(tmp_path, files[0]), index=index, apply=True)
    assert "companion" in result.kept[str(files[0])]
    result = prune_by_receipt(_receipt(tmp_path, *files), index=index, apply=True)
    assert (result.sessions, result.files, result.kept) == (1, 2, {})


def _agy_pair(tmp_path: Path) -> tuple[list[Path], Path]:
    logs = tmp_path / "abc" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    row = {
        "step_index": 0,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-03-01T10:00:00Z",
        "content": "find the zebra",
    }
    files = [logs / "transcript.jsonl", logs / "transcript_full.jsonl"]
    for f in files:
        f.write_text(json.dumps(row) + "\n")
        os.utime(f, (time.time() - 30 * DAY,) * 2)
    index = tmp_path / "index.db"
    build_index(index, paths=files[:1])
    return files, index


def test_agy_transcript_that_changed_keeps_its_companion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files, index = _agy_pair(tmp_path)
    receipt = _receipt(tmp_path, *files)
    real = prune._remove

    def append_then_remove(plan: prune._Plan, result: prune.PruneResult) -> None:
        with files[0].open("a") as f:  # agy appends a step while the prune runs
            f.write("{}\n")
        real(plan, result)

    monkeypatch.setattr(prune, "_remove", append_then_remove)
    result = prune_by_receipt(receipt, index=index, apply=True)

    assert all(f.exists() for f in files)
    assert (result.files, result.sessions) == (0, 0)
    assert set(result.kept) == {str(f) for f in files}
    with closing(session_index.open_reader(index)) as conn:
        assert conn.execute("SELECT path FROM sessions WHERE archived_at IS NULL").fetchall()


def test_agy_transcript_that_cannot_go_keeps_its_companion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files, index = _agy_pair(tmp_path)
    real_unlink = os.unlink

    def deny_transcript(path: str, *a: object, **kw: object) -> None:
        if str(path) == str(files[0]):
            raise PermissionError(13, "Permission denied")
        real_unlink(path, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(prune.os, "unlink", deny_transcript)
    result = prune_by_receipt(_receipt(tmp_path, *files), index=index, apply=True)
    monkeypatch.undo()

    assert all(f.exists() for f in files)
    assert result.kept[str(files[0])] == "cannot remove: Permission denied"
    assert "earlier file" in result.kept[str(files[1])]


def test_a_bundle_manifest_is_not_a_receipt(tmp_path: Path, paths: list[Path]) -> None:
    """gptme-sessions wrote it, so it proves no copy outside this host."""
    archive.seal(paths, tmp_path / "out", older_than_days=7)
    (manifest,) = (tmp_path / "out").glob(f"*{archive.MANIFEST_SUFFIX}")
    with pytest.raises(archive.ArchiveError, match="unusable receipt"):
        read_receipt(manifest)


@pytest.mark.parametrize(
    "entry",
    [
        {"path": "relative.jsonl", "size": 1, "sha256": "0" * 64},
        {"path": "/x", "size": "1", "sha256": "0" * 64},
        {"path": "/x", "size": 1, "sha256": "abc"},
        {"path": "/x", "size": 1},
        "/x",
    ],
)
def test_malformed_entries_reject_the_whole_receipt(tmp_path: Path, entry: object) -> None:
    receipt = tmp_path / "r.json"
    receipt.write_text(json.dumps({"version": 1, "files": [entry]}))
    with pytest.raises(archive.ArchiveError, match="unusable receipt"):
        read_receipt(receipt)


def test_cli_needs_exactly_one_proof(tmp_path: Path, paths: list[Path], index: Path) -> None:
    env = {"GPTME_SESSIONS_INDEX": str(index)}
    none = CliRunner().invoke(cli, ["prune", "--apply"], env=env)
    assert none.exit_code == 2
    bundles = tmp_path / "bundles"
    (bundle,) = archive.seal(paths, bundles, older_than_days=7).bundles
    aged = CliRunner().invoke(
        cli, ["prune", "--local-bundle", str(bundle), "--older-than", "30", "--apply"], env=env
    )
    assert aged.exit_code == 2 and "only to --receipt" in aged.output
    assert all(p.exists() for p in paths)
    receipt = _receipt(tmp_path, paths[0])
    dry = CliRunner().invoke(cli, ["prune", "--receipt", str(receipt)], env=env)
    assert dry.exit_code == 0, dry.output
    assert "would remove 1 files of 1 sessions" in dry.output
    assert paths[0].exists()


def test_a_bundle_is_not_removed_while_a_seal_run_holds_its_directory(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    (bundle,) = archive.seal(paths, tmp_path / "bundles", older_than_days=7).bundles
    receipt = _receipt(tmp_path, bundle)

    with archive._seal_lock(bundle.parent):  # what `seal --out` holds while it writes
        with pytest.raises(archive.ArchiveError, match="another seal run"):
            prune_by_receipt(receipt, index=index, apply=True)

    assert bundle.exists()
    assert prune_by_receipt(receipt, index=index, apply=True).bundles == 1


def test_a_listed_symlink_does_not_vouch_for_its_target(
    tmp_path: Path, paths: list[Path], index: Path
) -> None:
    link = tmp_path / "link.jsonl"
    link.symlink_to(paths[0])

    result = prune_by_receipt(_receipt(tmp_path, link), index=index, apply=True)

    assert (result.sessions, result.files) == (0, 0)
    assert "symlink" in result.kept[str(link)]
    assert paths[0].exists() and link.is_symlink()


def test_no_hard_link_goes_when_one_directory_is_not_writable(
    tmp_path: Path, paths: list[Path], index: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copies = tmp_path / "copies"  # sorts before logs/
    copies.mkdir()
    link = copies / "a.jsonl"
    os.link(paths[0], link)
    build_index(index, paths=paths)
    real_access = os.access

    def deny_logs(path: str, mode: int) -> bool:  # os.access itself, so root runs it too
        return str(path) != str(paths[0].parent) and real_access(path, mode)

    monkeypatch.setattr(prune.os, "access", deny_logs)
    result = prune_by_receipt(
        _receipt(tmp_path, paths[0]), index=index, link_dirs=[copies], apply=True
    )

    assert (result.sessions, result.files, result.freed_bytes) == (0, 0, 0)
    assert "not writable" in result.kept[str(paths[0])]
    assert paths[0].exists() and link.exists()


def test_an_agy_companion_that_appeared_after_indexing_blocks_a_bundle_prune(
    tmp_path: Path,
) -> None:
    files, index = _agy_pair(tmp_path)
    full = files[1].read_bytes()
    files[1].unlink()
    build_index(index, paths=files[:1])
    files[1].write_bytes(full)
    os.utime(files[1], (time.time() - 30 * DAY,) * 2)
    (bundle,) = archive.seal(files, tmp_path / "bundles", older_than_days=7).bundles

    result = prune.prune_local_bundles([bundle], index=index, apply=True)

    assert result.sessions == 0
    assert "since it was indexed" in result.kept[str(files[0])]
    assert all(f.exists() for f in files)


def test_a_transcript_written_while_others_are_removed_stays(
    tmp_path: Path, paths: list[Path], index: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long prune must not delete the new turns of a session resumed meanwhile."""
    receipt = _receipt(tmp_path, *paths)
    real_unlink = os.unlink
    removed: list[str] = []

    def resume_the_other(path: str | Path, *a: object, **kw: object) -> None:
        if not removed and Path(path) in paths:
            other = next(p for p in paths if p != Path(path))
            with open(other, "a", encoding="utf-8") as f:
                f.write('{"role": "user", "content": "one more thing"}\n')
        removed.append(str(path))
        real_unlink(path, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(prune.os, "unlink", resume_the_other)

    result = prune_by_receipt(receipt, index=index, apply=True)

    (kept,) = [p for p in paths if p.exists()]
    assert "one more thing" in kept.read_text()
    assert (result.sessions, result.files) == (1, 1)
    assert result.kept == {str(kept): "changed while pruning"}
    with closing(session_index.open_reader(index)) as conn:
        archived = "SELECT path FROM sessions WHERE archived_at IS NOT NULL"
        assert str(kept) not in {p for (p,) in conn.execute(archived)}


@pytest.mark.parametrize("version", [True, 1.0, "1", None])
def test_only_the_integer_version_is_a_receipt(
    tmp_path: Path, paths: list[Path], version: object
) -> None:
    receipt = _receipt(tmp_path, *paths)
    receipt.write_text(json.dumps({**json.loads(receipt.read_text()), "version": version}))
    with pytest.raises(archive.ArchiveError, match="unsupported receipt version"):
        read_receipt(receipt)


def test_a_full_index_disk_is_a_plain_error_and_removes_nothing(
    tmp_path: Path, paths: list[Path], index: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = _receipt(tmp_path, *paths)

    def full(*_: object) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(prune, "_mark_gone", full)
    result = CliRunner().invoke(
        cli,
        ["prune", "--receipt", str(receipt), "--apply"],
        env={"GPTME_SESSIONS_INDEX": str(index)},
    )

    assert result.exit_code == 1
    assert "Error: database or disk is full" in result.output
    assert all(p.exists() for p in paths)
