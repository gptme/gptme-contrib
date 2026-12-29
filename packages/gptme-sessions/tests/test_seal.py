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
from gptme_sessions import archive_cli, session_index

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
        # full transcript text: read-only for the owner and nobody else
        assert stat.S_IMODE(written.stat().st_mode) == 0o400
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert not list(out.glob(".*"))


def test_seal_skips_already_sealed_transcripts(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    out = tmp_path / "bundles"
    archive.seal([old], out, older_than_days=7)

    again = archive.seal([old], out, older_than_days=7)

    assert (again.sealed, again.already_sealed, again.bundles) == (0, 1, [])
    assert len(list(out.glob(f"*{archive.BUNDLE_SUFFIX}"))) == 1


def test_seal_reseals_a_transcript_copied_back_under_a_new_inode(tmp_path: Path) -> None:
    """``rsync -a`` or a restore keeps path, size and mtime but not the inode, and
    the index only archives rows for a member with the inode it indexed."""
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    out = tmp_path / "bundles"
    archive.seal([old], out, older_than_days=7)
    st = old.stat()
    copy = old.with_name("copy")
    copy.write_bytes(old.read_bytes())
    os.utime(copy, ns=(st.st_atime_ns, st.st_mtime_ns))
    copy.replace(old)  # same path, size and mtime; a different inode
    assert old.stat().st_ino != st.st_ino

    again = archive.seal([old], out, older_than_days=7)

    assert (again.sealed, again.already_sealed) == (1, 0)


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


def test_seal_leaves_out_a_file_written_after_the_recency_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    other = _transcript(tmp_path / "logs", "b", b"y\n", 10)
    real_read = archive._read

    def resumed_before_read(path: Path, cutoff_ns: int):  # type: ignore[no-untyped-def]
        if path == old:  # the session resumes after the stat passed the cutoff
            path.write_bytes(b"x\nmore\n")
        return real_read(path, cutoff_ns)

    monkeypatch.setattr(archive, "_read", resumed_before_read)
    result = archive.seal([old, other], tmp_path / "out", older_than_days=7)

    assert (result.sealed, result.changed) == (1, 1)
    sealed = {
        m["path"]
        for m in json.loads(next((tmp_path / "out").glob("*.manifest.json")).read_text())["members"]
    }
    assert sealed == {str(other.resolve())}


def test_read_member_reads_back_from_a_tar(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b"hello\n", 10)
    result = archive.seal([old], tmp_path / "out", older_than_days=7)
    with tarfile.open(result.bundles[0], "r:xz") as tar:
        assert [m.name for m in tar.getmembers()] == ["000000-conversation.jsonl"]


def test_seal_cli_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    out = tmp_path / "out"
    seen: list[dict[str, list[Path]]] = []

    def fake_discover(days: object, roots: dict[str, list[Path]], **_: object) -> list[Path]:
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


def test_seal_again_after_a_sealed_transcript_is_appended_to(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b"turn 1\n", 10)
    out = tmp_path / "out"
    archive.seal([old], out, older_than_days=7)
    old.write_bytes(b"turn 1\nturn 2\n")
    when = time.time() - 9 * DAY
    os.utime(old, (when, when))

    result = archive.seal([old], out, older_than_days=7)

    assert (result.sealed, result.already_sealed, len(result.bundles)) == (1, 0, 1)
    assert (
        archive.read_member(result.bundles[0], "000000-conversation.jsonl") == b"turn 1\nturn 2\n"
    )
    assert archive.seal([old], out, older_than_days=7).already_sealed == 1


def test_seal_removes_the_bundle_when_the_manifest_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    out = tmp_path / "out"

    def full_disk(path: Path, text: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(archive, "_write_synced", full_disk)
    with pytest.raises(OSError):
        archive.seal([old], out, older_than_days=7)

    assert list(out.iterdir()) == []
    monkeypatch.undo()
    assert archive.seal([old], out, older_than_days=7).sealed == 1


def _agy_session(root: Path, age_days: float, full_age_days: float) -> tuple[Path, Path]:
    logs = root / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    compact = logs / "transcript.jsonl"
    full = logs / "transcript_full.jsonl"
    compact.write_bytes(b'{"step_index": 0, "truncated_fields": ["content"]}\n')
    full.write_bytes(b'{"step_index": 0, "content": "the whole thing"}\n')
    for path, age in ((compact, age_days), (full, full_age_days)):
        when = time.time() - age * DAY
        os.utime(path, (when, when))
    return compact, full


def test_seal_bundles_the_agy_full_companion_with_the_compact_log(tmp_path: Path) -> None:
    compact, full = _agy_session(tmp_path / "agy", 10, 10)
    out = tmp_path / "out"

    result = archive.seal([compact], out, older_than_days=7)

    assert result.sealed == 2
    (manifest,) = out.glob(f"*{archive.MANIFEST_SUFFIX}")
    sealed = {m.path: m for m in archive.read_manifest(manifest)}
    assert set(sealed) == {str(compact.resolve()), str(full.resolve())}
    assert (
        archive.read_member(result.bundles[0], sealed[str(full.resolve())].arcname)
        == full.read_bytes()
    )


def test_seal_waits_for_a_recent_agy_companion(tmp_path: Path) -> None:
    compact, _full = _agy_session(tmp_path / "agy", 10, 0)

    result = archive.seal([compact], tmp_path / "out", older_than_days=7)

    assert (result.sealed, result.too_recent, result.bundles) == (0, 2, [])


def test_seal_cli_reports_an_unwritable_out_dir_without_a_traceback(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")

    def discover(days: object, roots: dict[str, list[Path]], **_: object) -> list[Path]:
        return [old]

    cli_module = archive_cli
    original = cli_module.session_index.discover_paths
    cli_module.session_index.discover_paths = discover  # type: ignore[assignment]
    try:
        run = CliRunner().invoke(archive_cli.seal_command, ["--out", str(blocker / "out")])
    finally:
        cli_module.session_index.discover_paths = original  # type: ignore[assignment]

    assert run.exit_code == 1
    assert "Error:" in run.output
    assert run.exception is None or isinstance(run.exception, SystemExit)


def _sealed_sets(out: Path) -> list[set[str]]:
    manifests = sorted(out.glob(f"*{archive.MANIFEST_SUFFIX}"))
    return [{m.path for m in archive.read_manifest(p)} for p in manifests]


def test_seal_never_splits_an_agy_session_over_two_bundles(tmp_path: Path) -> None:
    sessions = [_agy_session(tmp_path / name, 10, 10) for name in ("a", "b")]
    size = sessions[0][0].stat().st_size

    archive.seal(
        [c for c, _ in sessions], tmp_path / "out", older_than_days=7, max_bundle_bytes=size
    )

    assert _sealed_sets(tmp_path / "out") == [{str(f.resolve()) for f in s} for s in sessions]


def test_seal_leaves_out_both_agy_files_when_one_is_recent_or_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recent, _ = _agy_session(tmp_path / "recent", 0, 10)
    result = archive.seal([recent], tmp_path / "out", older_than_days=7)
    assert (result.sealed, result.too_recent) == (0, 2)

    compact, _ = _agy_session(tmp_path / "changing", 10, 10)
    real = archive._read
    monkeypatch.setattr(
        archive,
        "_read",
        lambda p, cutoff_ns: None if p.name == "transcript.jsonl" else real(p, cutoff_ns),
    )
    result = archive.seal([compact], tmp_path / "out", older_than_days=7)
    assert (result.sealed, result.changed) == (0, 2)
    assert _sealed_sets(tmp_path / "out") == []


def test_seal_reseals_the_pair_when_only_the_companion_changed(tmp_path: Path) -> None:
    compact, full = _agy_session(tmp_path / "agy", 10, 10)
    out = tmp_path / "out"
    archive.seal([compact], out, older_than_days=7)
    full.write_bytes(full.read_bytes() + b"{}\n")
    when = time.time() - 9 * DAY
    os.utime(full, (when, when))

    assert archive.seal([compact], out, older_than_days=7).sealed == 2
    assert len(_sealed_sets(out)) == 2


def test_seal_clears_what_a_killed_run_left(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    out = tmp_path / "out"
    out.mkdir()
    (out / ".sessions-20260101T000000000000Z.tar.xz.tmp").write_bytes(b"half")
    (out / ".sessions-20260101T000000000000Z.manifest.json.tmp").write_bytes(b"{")

    assert archive.seal([old], out, older_than_days=7).sealed == 1

    assert not list(out.glob(".*.tmp"))


def test_two_seal_runs_do_not_share_a_directory(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    out = tmp_path / "out"
    out.mkdir()
    with archive._seal_lock(out), pytest.raises(archive.ArchiveError, match="another seal run"):
        archive.seal([old], out, older_than_days=7)


def test_seal_temp_files_are_owner_only_in_a_permissive_existing_out_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A world-traversable --out must not expose transcript text while it is being written."""
    old = _transcript(tmp_path / "logs", "a", b'{"role":"user"}\n', 10)
    out = tmp_path / "bundles"
    out.mkdir(mode=0o755)
    out.chmod(0o755)
    seen: list[int] = []
    real_fsync = os.fsync

    def spying_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode):  # skip the directory fsync
            seen.append(stat.S_IMODE(st.st_mode))
        real_fsync(fd)

    monkeypatch.setattr(archive.os, "fsync", spying_fsync)
    old_umask = os.umask(0)  # the worst case: nothing masked off
    try:
        archive.seal([old], out, older_than_days=7)
    finally:
        os.umask(old_umask)

    assert seen, "no temp file was fsynced"
    assert all(mode & 0o077 == 0 for mode in seen), [oct(m) for m in seen]


@pytest.mark.parametrize("text", ["[]", "null", '"x"', "42"])
def test_read_manifest_wraps_valid_json_that_is_not_an_object(tmp_path: Path, text: str) -> None:
    manifest = tmp_path / f"x{archive.MANIFEST_SUFFIX}"
    manifest.write_text(text)
    with pytest.raises(archive.ArchiveError, match="unreadable manifest"):
        archive.read_manifest(manifest)


def test_read_member_reports_a_damaged_bundle_as_an_archive_error(tmp_path: Path) -> None:
    old = _transcript(tmp_path / "logs", "a", os.urandom(200_000), 10)
    (bundle,) = archive.seal([old], tmp_path / "out", older_than_days=7).bundles
    data = bundle.read_bytes()
    middle = len(data) // 2
    damaged = tmp_path / "damaged.tar.xz"
    for content in (data[:middle], data[:middle] + b"\0" * 64 + data[middle + 64 :]):
        damaged.write_bytes(content)
        with pytest.raises(archive.ArchiveError, match="cannot read"):
            archive.read_member(damaged, "000000-conversation.jsonl")


def test_seal_goes_on_past_a_session_it_cannot_examine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fine = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    compact, full = _agy_session(tmp_path / "agy", 10, 10)
    real_stat = Path.stat

    def denied(self: Path, **kwargs: bool) -> os.stat_result:
        # As for a companion linked into a directory without search permission.
        if self == full:
            raise PermissionError(13, "Permission denied")
        return real_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    result = archive.seal([compact, fine], tmp_path / "out", older_than_days=7)

    assert (result.sealed, result.unreadable) == (1, 1)
    assert _sealed_sets(tmp_path / "out") == [{str(fine.resolve())}]


def test_seal_goes_on_past_a_symlink_loop(tmp_path: Path) -> None:
    fine = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    loop = tmp_path / "loop.jsonl"
    loop.symlink_to(loop)

    result = archive.seal([loop, fine], tmp_path / "out", older_than_days=7)

    assert (result.sealed, result.unreadable) == (1, 1)


def test_seal_keeps_a_transcript_whose_companion_links_back_to_it(tmp_path: Path) -> None:
    compact, full = _agy_session(tmp_path / "agy", 10, 10)
    full.unlink()
    full.symlink_to(compact)

    archive.seal([compact], tmp_path / "out", older_than_days=7)

    assert _sealed_sets(tmp_path / "out") == [{str(compact.resolve())}]


def test_seal_counts_a_session_with_an_unreadable_file_as_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compact, full = _agy_session(tmp_path / "agy", 10, 10)
    real_read = archive._read

    def read(path: Path, cutoff_ns: int) -> object:
        return PermissionError(13, "denied") if path == full else real_read(path, cutoff_ns)

    monkeypatch.setattr(archive, "_read", read)
    result = archive.seal([compact], tmp_path / "out", older_than_days=7)

    assert (result.sealed, result.unreadable, result.changed) == (0, 2, 0)


def test_seal_cli_dry_run_names_no_bundle_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _transcript(tmp_path / "logs", "a", b"x\n", 10)
    monkeypatch.setattr(archive_cli.session_index, "discover_paths", lambda *_, **__: [old])
    args = ["--out", str(tmp_path / "out")]

    dry = CliRunner().invoke(archive_cli.seal_command, [*args, "--dry-run"])
    real = CliRunner().invoke(archive_cli.seal_command, args)

    assert dry.output.startswith("would seal 1 transcripts (0.0 MiB); 0 already sealed")
    assert real.output.startswith("sealed 1 transcripts (0.0 MiB) into 1 bundles; ")


@pytest.mark.parametrize("days", ["nan", "inf", "1e308"])
def test_older_than_must_be_a_finite_number(tmp_path: Path, days: str) -> None:
    receipt = tmp_path / "receipt.json"
    receipt.write_text("{}")
    for command, args in (
        (archive_cli.seal_command, ["--out", str(tmp_path / "out")]),
        (archive_cli.prune_command, ["--receipt", str(receipt)]),
    ):
        run = CliRunner().invoke(command, [*args, "--older-than", days])
        assert run.exit_code == 2, run.output
        assert "not a finite number of days" in run.output


def _old(path: Path, body: bytes = b"x\n", age_days: float = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    when = time.time() - age_days * DAY
    os.utime(path, (when, when))
    return path


def _sealed(out: Path, key: str) -> set[str]:
    manifests = sorted(out.glob(f"*{archive.MANIFEST_SUFFIX}"))
    return {m.path for manifest in manifests for m in archive.read_manifest(manifest, key)}


def test_seal_takes_a_claude_sessions_own_directory(tmp_path: Path) -> None:
    project = tmp_path.resolve() / "projects" / "-home-me"
    main = _old(project / "s1.jsonl")
    beside = {
        _old(project / "s1" / "subagents" / "agent-a.jsonl", b"child\n"),
        _old(project / "s1" / "subagents" / "workflows" / "wf_1" / "agent-b.jsonl"),
        _old(project / "s1" / "tool-results" / "r.txt"),
    }
    # Neither another session's files nor the project's memory belong to s1.
    _old(project / "s2" / "subagents" / "agent-c.jsonl")
    _old(project / "memory" / "MEMORY.md")
    out = tmp_path / "bundles"

    result = archive.seal([main], out, older_than_days=7)

    assert _sealed(out, "members") == {str(main)}
    assert _sealed(out, "session_files") == {str(p) for p in beside}
    assert (result.sealed, result.session_files.sealed) == (1, 3)
    assert result.sealed_bytes == main.stat().st_size
    (manifest,) = out.glob(f"*{archive.MANIFEST_SUFFIX}")
    child = next(m for m in archive.read_manifest(manifest, "session_files") if "agent-a" in m.path)
    assert archive.read_member(result.bundles[0], child.arcname) == b"child\n"
    # The index looks transcripts up here; side files would only cost it memory.
    assert set(archive.load_sealed([out])) == {str(main)}


def test_seal_takes_a_gptme_session_directory_but_no_workspace(tmp_path: Path) -> None:
    logs = tmp_path.resolve() / "logs"
    main = _old(logs / "2026-03-01-talk" / "conversation.jsonl")
    beside = {
        _old(logs / "2026-03-01-talk" / "config.toml"),
        _old(logs / "2026-03-01-talk" / "branches" / "b.jsonl"),
    }
    _old(logs / "2026-03-01-talk" / "workspace" / "repo.txt")
    _old(logs / "2026-03-02-other" / "config.toml")
    outside = _old(tmp_path / "outside" / "secret.txt")
    (logs / "2026-03-01-talk" / "files").symlink_to(outside.parent)
    (logs / "2026-03-01-talk" / "link.txt").symlink_to(outside)

    archive.seal([main], tmp_path / "bundles", older_than_days=7)

    assert _sealed(tmp_path / "bundles", "session_files") == {str(p) for p in beside}


def test_seal_adds_side_files_to_an_older_archive_without_repeating_transcripts(
    tmp_path: Path,
) -> None:
    project = tmp_path.resolve() / "projects" / "p"
    main = _old(project / "s1.jsonl")
    out = tmp_path / "bundles"
    archive.seal([main], out, older_than_days=7)
    # As written before side files were sealed.
    (manifest,) = out.glob(f"*{archive.MANIFEST_SUFFIX}")
    data = json.loads(manifest.read_text())
    del data["session_files"]
    manifest.chmod(0o600)
    manifest.write_text(json.dumps(data))
    child = _old(project / "s1" / "subagents" / "agent-a.jsonl")
    recent = _old(project / "s1" / "subagents" / "agent-b.jsonl", age_days=0)

    result = archive.seal([main], out, older_than_days=7)

    assert (result.sealed, result.already_sealed, result.too_recent) == (0, 1, 0)
    files = result.session_files
    assert (files.sealed, files.already_sealed, files.too_recent) == (1, 0, 1)
    assert _sealed(out, "session_files") == {str(child)}
    assert recent.exists()
    again = archive.seal([main], out, older_than_days=7)
    assert (again.already_sealed, again.session_files.already_sealed) == (1, 1)
    assert again.bundles == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_seal_reports_a_session_directory_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = _old(tmp_path.resolve() / "projects" / "p" / "s1.jsonl")
    without_dir = _old(tmp_path.resolve() / "projects" / "p" / "s2.jsonl")
    hidden = _old(main.with_suffix("") / "subagents" / "agent-a.jsonl").parent
    hidden.chmod(0)
    monkeypatch.setattr(
        archive_cli.session_index, "discover_paths", lambda *_, **__: [main, without_dir]
    )
    try:
        result = CliRunner().invoke(archive_cli.seal_command, ["--out", str(tmp_path / "out")])
    finally:
        hidden.chmod(0o700)
    assert "sealed 2 transcripts" in result.output
    assert "sealed 0 files kept with them" in result.output
    assert "1 unreadable" in result.output


def test_seal_command_includes_eval_runs_that_the_index_leaves_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = tmp_path.resolve() / "logs"
    work = _old(logs / "my-run" / "conversation.jsonl")
    evals = _old(logs / "2026-03-01-gptme-evals-hello" / "conversation.jsonl")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "none"))
    monkeypatch.setenv("CODEX_SESSIONS_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("COPILOT_STATE_DIR", str(tmp_path / "none"))
    for name, args in (("default", []), ("root", ["--root", f"gptme={logs}"])):
        monkeypatch.setenv("GPTME_LOGS_DIR", str(logs if name == "default" else tmp_path / "none"))
        out = tmp_path / name
        result = CliRunner().invoke(archive_cli.seal_command, ["--out", str(out), *args])
        assert result.exit_code == 0, result.output
        assert _sealed(out, "members") == {str(work), str(evals)}, name
    monkeypatch.setenv("GPTME_LOGS_DIR", str(logs))
    assert session_index.discover_paths() == [work]
