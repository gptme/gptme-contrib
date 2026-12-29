"""Real-Git regressions for #2012's post-divergent-squash materialization.

Publication and local preservation are separate assertions: a successful push
must not resurrect a session's deletion, overwrite a collision, or change its
index. No mocks, installed hooks, user config, or network remotes are involved.
"""

import fcntl
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

# Allows RED verification against `git show HEAD:...` without reverting a live
# implementation being repaired in parallel. Default always tests this checkout.
SAFE_PUSH = Path(
    os.environ.get(
        "TEST_SAFE_PUSH_SCRIPT",
        str(Path(__file__).resolve().parents[1] / "scripts/git/git-safe-push-master"),
    )
)


@dataclass
class Sandbox:
    root: Path
    remote: Path
    local: Path
    upstream: Path
    env: dict[str, str]

    def git(self, cwd: Path, *args: str) -> bytes:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout

    def commit(self, cwd: Path, message: str) -> str:
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-m", message)
        return self.git(cwd, "rev-parse", "HEAD").decode().strip()

    def publish(self) -> subprocess.CompletedProcess[str]:
        """Prove squash publication independently, before examining local files."""
        local_before = self.git(self.local, "rev-parse", "HEAD").decode().strip()
        remote_before = self.git(self.remote, "rev-parse", "main").decode().strip()
        assert local_before != remote_before
        # Each side has one independent commit after their shared baseline.
        self.git(self.local, "fetch", "origin")
        assert self.git(
            self.local,
            "rev-list",
            "--left-right",
            "--count",
            f"{local_before}...{remote_before}",
        ).split() == [b"1", b"1"]
        expected_tree = (
            self.git(
                self.local, "merge-tree", "--write-tree", remote_before, local_before
            )
            .decode()
            .strip()
        )
        result = subprocess.run(
            [str(SAFE_PUSH)],
            cwd=self.local,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        assert result.returncode == 0, diagnostic
        published = self.git(self.remote, "rev-parse", "main").decode().strip()
        assert published not in (local_before, remote_before), diagnostic
        assert (
            self.git(self.remote, "show", "-s", "--format=%P", published)
            .decode()
            .strip()
            == remote_before
        ), diagnostic
        assert (
            self.git(self.remote, "rev-parse", f"{published}^{{tree}}").decode().strip()
            == expected_tree
        ), diagnostic
        assert (
            self.git(self.local, "rev-parse", "HEAD").decode().strip() == published
        ), diagnostic
        assert self.git(self.local, "symbolic-ref", "HEAD") == b"refs/heads/main\n"
        assert self.git(self.remote, "show", "main:local-only") == b"local committed\n"
        # This independent clean update must materialize even if the subject is dirty.
        assert (self.local / "clean-control").read_bytes().replace(
            b"\r\n", b"\n"
        ) == b"upstream control\n"
        assert self.git(self.local, "diff", "HEAD", "--", "clean-control") == b""
        return result


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    # Do not mutate os.environ: sibling tests and the parent agent share it.
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    home = tmp_path / "home"
    home.mkdir()
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / "config"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="file",
        GIT_SAFE_PUSH_LOCK_TIMEOUT="5",
        GIT_SAFE_PUSH_RETRY_SLEEP="0",
    )
    config = {
        "user.name": "Materialization Test",
        "user.email": "test@example.invalid",
        "core.hooksPath": os.devnull,
        "commit.gpgsign": "false",
        "tag.gpgsign": "false",
        "core.autocrlf": "false",
        "core.filemode": "true",
        "core.symlinks": "true",
        "protocol.allow": "never",
        "protocol.file.allow": "always",
    }
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for i, (key, value) in enumerate(config.items()):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    box = Sandbox(
        tmp_path,
        tmp_path / "remote.git",
        tmp_path / "local",
        tmp_path / "upstream",
        env,
    )
    box.git(tmp_path, "init", "--bare", "-b", "main", str(box.remote))
    box.git(tmp_path, "clone", str(box.remote), str(box.upstream))
    return box


def _write(root: Path, name: str, content: bytes = b"base\n") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        for child in path.iterdir():
            _remove(child)
        path.rmdir()
    else:
        path.unlink()


def _install(root: Path, name: str, kind: str) -> None:
    path = root / name
    if path.exists() or path.is_symlink():
        _remove(path)
    if kind == "absent":
        return
    if kind == "directory":
        _write(root, name + "/child")
    elif kind in ("symlink", "dangling"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to("target" if kind == "symlink" else "missing-target")
    else:
        _write(root, name, b"upstream\n" if kind == "updated" else b"base\n")
        if kind == "executable":
            path.chmod(0o755)


def _snapshot(box: Sandbox, name: str) -> tuple[bytes, dict]:
    """Capture index entries and lstat disk state, including dangling links/dirs.

    Binary, NUL-delimited index output and Path names preserve spaces/newlines.
    Never hash through a symlink: its link text, not referent bytes, is local state.
    """
    entries = box.git(box.local, "ls-files", "--stage", "-z", "--", name)
    disk: dict[str, tuple[str, str] | tuple[str, int] | tuple[str, int, bytes]] = {}

    def visit(path: Path) -> None:
        mode = path.lstat().st_mode
        relative = str(path.relative_to(box.local))
        if stat.S_ISLNK(mode):
            disk[relative] = ("symlink", os.readlink(path))
        elif stat.S_ISDIR(mode):
            disk[relative] = ("directory", stat.S_IMODE(mode))
            for child in sorted(path.iterdir()):
                visit(child)
        else:
            disk[relative] = ("file", stat.S_IMODE(mode), path.read_bytes())

    path = box.local / name
    if path.exists() or path.is_symlink():
        visit(path)
    return entries, disk


def _prepare(box: Sandbox, name: str, baseline: str, upstream: str) -> None:
    _write(box.upstream, "target")
    _write(box.upstream, "other-target", b"other\n")
    _write(box.upstream, "clean-control", b"old control\n")
    # Makes ignored collision tests real ignored paths, not just untracked files.
    _write(box.upstream, ".gitignore", b"ignored-*\n")
    _install(box.upstream, name, baseline)
    if baseline != "absent":
        box.git(box.upstream, "add", "-f", "--", name)
    box.commit(box.upstream, "baseline")
    box.git(box.upstream, "push", "-u", "origin", "main")
    box.git(box.root, "clone", str(box.remote), str(box.local))
    _write(box.local, "local-only", b"local committed\n")
    box.commit(box.local, "local independent change")
    _install(box.upstream, name, upstream)
    if upstream != "absent":
        # Upstream may legitimately track a path ignored in the local checkout.
        box.git(box.upstream, "add", "-f", "--", name)
    _write(box.upstream, "clean-control", b"upstream control\n")
    box.commit(box.upstream, "upstream independent change")
    assert box.git(
        box.upstream, "diff", "HEAD^", "HEAD", "--", name
    ), "fixture must actually change the subject upstream (including ignored paths)"
    box.git(box.upstream, "push", "origin", "main")


def _dirty(box: Sandbox, name: str, change: str) -> None:
    path = box.local / name
    if change == "deletion":
        path.unlink()
    elif change in (
        "modified",
        "staged-modified",
        "staged-addition",
        "staged-and-unstaged",
    ):
        _write(box.local, name, b"session staged\n")
        if change != "modified":
            box.git(box.local, "add", "--", name)
        if change == "staged-and-unstaged":
            _write(box.local, name, b"session unstaged\n")
    elif change == "staged-deletion":
        box.git(box.local, "rm", "--", name)
    elif change in ("executable", "staged-executable"):
        path.chmod(0o755)
        if change == "staged-executable":
            box.git(box.local, "add", "--", name)
    elif change in ("untracked-file", "ignored-file"):
        _write(box.local, name, b"session collision\n")
    elif change == "staged-file-empty-directory":
        # The index has a file ancestor of an upstream-added descendant, while
        # disk superficially looks safe for writing that descendant. Restore
        # must not silently drop the ancestor's staged entry.
        _write(box.local, name, b"staged ancestor\n")
        box.git(box.local, "add", "--", name)
        path.unlink()
        path.mkdir()
    elif change in ("untracked-directory", "ignored-directory"):
        _install(box.local, name, "directory")
        _write(box.local, name + "/private child\n.txt", b"session private\n")
    elif change.startswith("link-"):
        path.unlink()
        # target contains the exact baseline file bytes: hashing through it is unsafe.
        path.symlink_to(
            {
                "link-same-content": "target",
                "link-different-content": "other-target",
                "link-dangling": "missing-target",
            }[change]
        )
    elif change in ("changed-link", "changed-dangling-link"):
        path.unlink()
        path.symlink_to(
            "other-target" if change == "changed-link" else "another-missing-target"
        )
    elif change.startswith("child-"):
        _dirty(box, name + "/child", change.removeprefix("child-"))
    elif change in ("private-descendant", "staged-descendant"):
        _write(box.local, name + "/private child\n.txt", b"private\n")
        if change == "staged-descendant":
            box.git(box.local, "add", "--", name + "/private child\n.txt")
    elif change == "ignored-descendant":
        _write(box.local, name + "/ignored-private", b"private ignored\n")
        assert box.git(box.local, "check-ignore", "--", name + "/ignored-private")
    elif change == "directory-replaces-file":
        _install(box.local, name, "directory")
        _write(box.local, name + "/child", b"session child\n")
    else:
        raise AssertionError(f"unknown dirty state: {change}")
    if change.startswith("ignored-") and change != "ignored-descendant":
        assert box.git(box.local, "check-ignore", "--", name)


# Each tuple is (initial committed type, upstream replacement, session change).
# A dirty structural boundary is kept intact: a replacement file cannot consume
# a directory containing session work, nor may a new directory unlink a dirty file.
DIRTY_CASES = [
    ("file", "updated", "deletion"),
    ("file", "absent", "modified"),
    ("file", "updated", "modified"),
    ("file", "updated", "staged-modified"),
    ("file", "updated", "staged-and-unstaged"),
    ("file", "updated", "staged-deletion"),
    ("absent", "updated", "staged-addition"),
    ("absent", "updated", "untracked-file"),
    ("absent", "updated", "ignored-file"),
    ("absent", "updated", "untracked-directory"),
    ("absent", "updated", "ignored-directory"),
    ("absent", "directory", "staged-file-empty-directory"),
    ("file", "updated", "executable"),
    ("file", "updated", "staged-executable"),
    ("file", "absent", "executable"),
    ("file", "updated", "link-same-content"),
    ("file", "updated", "link-different-content"),
    ("file", "updated", "link-dangling"),
    ("file", "absent", "link-dangling"),
    ("symlink", "updated", "changed-link"),
    ("dangling", "updated", "changed-dangling-link"),
    ("directory", "updated", "child-modified"),
    ("directory", "updated", "child-staged-modified"),
    ("directory", "updated", "child-deletion"),
    ("directory", "updated", "child-staged-deletion"),
    ("directory", "updated", "staged-descendant"),
    ("directory", "updated", "private-descendant"),
    ("directory", "updated", "ignored-descendant"),
    ("file", "directory", "modified"),
    ("file", "directory", "staged-modified"),
    ("file", "directory", "deletion"),
    ("file", "directory", "directory-replaces-file"),
    ("file", "updated", "directory-replaces-file"),
]


@pytest.mark.parametrize(
    "baseline,upstream,change",
    DIRTY_CASES,
    ids=[f"{a}-to-{b}-{c}" for a, b, c in DIRTY_CASES],
)
def test_squash_preserves_dirty_state(sandbox, baseline, upstream, change):
    name = "ignored-collision" if change.startswith("ignored-") else "subject"
    _prepare(sandbox, name, baseline, upstream)
    _dirty(sandbox, name, change)
    before_index, before_disk = _snapshot(sandbox, name)
    sandbox.publish()
    after_index, after_disk = _snapshot(sandbox, name)
    # Disk first: an index-only assertion must not mask actual lost bytes/type/mode.
    assert after_disk == before_disk, "successful squash clobbered session disk state"
    assert (
        after_index == before_index
    ), "successful squash rewrote session index entries"


CLEAN_CASES = [
    ("absent", "updated"),
    ("file", "updated"),
    ("file", "absent"),
    ("file", "executable"),
    ("executable", "file"),
    ("file", "symlink"),
    ("symlink", "updated"),
    ("symlink", "absent"),
    ("dangling", "updated"),
    ("dangling", "absent"),
    ("file", "directory"),
    ("directory", "updated"),
]


@pytest.mark.parametrize(
    "baseline,upstream", CLEAN_CASES, ids=[f"{a}-to-{b}" for a, b in CLEAN_CASES]
)
def test_squash_materializes_clean_upstream_state(sandbox, baseline, upstream):
    _prepare(sandbox, "subject", baseline, upstream)
    sandbox.publish()
    # Compare actual type/link text/content/mode against the upstream checkout.
    expected = Sandbox(
        sandbox.root, sandbox.remote, sandbox.upstream, sandbox.upstream, sandbox.env
    )
    assert _snapshot(sandbox, "subject") == _snapshot(expected, "subject")
    assert sandbox.git(sandbox.local, "status", "--porcelain=v1", "-z") == b""


@pytest.mark.parametrize(
    "name", ["subject with spaces.txt", "subject\nwith newline.txt"]
)
@pytest.mark.parametrize("change", ["clean", "deletion", "untracked-file"])
def test_squash_materialization_handles_literal_filenames(sandbox, name, change):
    baseline = "absent" if change == "untracked-file" else "file"
    _prepare(sandbox, name, baseline, "updated")
    if change != "clean":
        _dirty(sandbox, name, change)
    before = _snapshot(sandbox, name)
    sandbox.publish()
    if change == "clean":
        assert (sandbox.local / name).read_bytes() == b"upstream\n"
        assert sandbox.git(sandbox.local, "status", "--porcelain=v1", "-z") == b""
    else:
        assert _snapshot(sandbox, name) == before


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_squash_preserves_flagged_index_entries(sandbox, flag):
    _prepare(sandbox, "subject", "file", "updated")
    sandbox.git(sandbox.local, "update-index", flag, "--", "subject")
    before = _snapshot(sandbox, "subject")
    flags = sandbox.git(sandbox.local, "ls-files", "-v", "-z", "--", "subject")
    sandbox.publish()
    assert _snapshot(sandbox, "subject") == before
    assert sandbox.git(sandbox.local, "ls-files", "-v", "-z", "--", "subject") == flags


def test_squash_preserves_normalized_but_byte_different_file(sandbox):
    _prepare(sandbox, "subject", "file", "updated")
    # Git-clean equivalence must not hide a user's distinct disk bytes.
    sandbox.git(sandbox.local, "config", "core.autocrlf", "true")
    # Override the fixture's process-level false setting for this test only.
    for i in range(int(sandbox.env["GIT_CONFIG_COUNT"])):
        if sandbox.env[f"GIT_CONFIG_KEY_{i}"] == "core.autocrlf":
            sandbox.env[f"GIT_CONFIG_VALUE_{i}"] = "true"
    (sandbox.local / "subject").write_bytes(b"base\r\n")
    assert sandbox.git(sandbox.local, "diff", "--", "subject") == b""
    before = _snapshot(sandbox, "subject")
    sandbox.publish()
    assert _snapshot(sandbox, "subject") == before


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling"])
def test_squash_preserves_obstructing_disk_ancestor(sandbox, kind):
    _prepare(sandbox, "subject/child", "absent", "updated")
    _install(sandbox.local, "subject", kind)
    before = _snapshot(sandbox, "subject")
    sandbox.publish()
    assert _snapshot(sandbox, "subject") == before


@pytest.mark.parametrize(
    "name", [":(glob)*", "subject[ab].txt", "--subject", "tab\tname.txt"]
)
def test_squash_uses_literal_restore_pathspec(sandbox, name):
    _prepare(sandbox, name, "file", "updated")
    sandbox.publish()
    assert (sandbox.local / name).read_bytes() == b"upstream\n"
    assert sandbox.git(sandbox.local, "status", "--porcelain=v1", "-z") == b""


def _intercept_first_restore_lock(box: Sandbox, change: str = "none") -> Path:
    """Release the lock only after real restore failed, then expose sibling work.

    The wrapper waits synchronously inside the actual failed git invocation. It
    cannot release early on a slow runner, and production needs no test hook.
    Staging uses real Git on a private index, then atomically publishes it while
    holding index.lock, like the sibling transaction that prevented the restore.
    """
    real_git = shutil.which("git", path=box.env["PATH"])
    assert real_git is not None
    wrapper_dir = box.root / "git-wrapper"
    wrapper_dir.mkdir()
    receipt = box.root / "failed-restore.txt"
    wrapper = wrapper_dir / "git"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        + r"""import os
import pathlib
import shutil
import subprocess
import sys

real_git = os.environ["MATERIALIZE_TEST_REAL_GIT"]
receipt = pathlib.Path(os.environ["MATERIALIZE_TEST_RECEIPT"])
args = sys.argv[1:]
if "restore" not in args or args[-1] != ":(literal)subject" or receipt.exists():
    os.execv(real_git, [real_git, *args])

lock = pathlib.Path(".git/index.lock")
with lock.open("xb"):
    pass
try:
    failed = subprocess.run([real_git, *args], capture_output=True)
    assert failed.returncode != 0 and b"index.lock" in failed.stderr, failed
    receipt.write_bytes(failed.stderr)
    change = os.environ["MATERIALIZE_TEST_CHANGE"]
    subject = pathlib.Path("subject")
    if change in ("disk", "both"):
        subject.write_bytes(b"sibling disk\n")
    if change in ("index", "both"):
        sibling_index = pathlib.Path(".git/sibling-index").resolve()
        shutil.copyfile(".git/index", sibling_index)
        sibling_env = {**os.environ, "GIT_INDEX_FILE": str(sibling_index)}
        if change == "both":
            subprocess.run([real_git, "add", "--", "subject"],
                           env=sibling_env, check=True, capture_output=True)
            subject.write_bytes(b"sibling unstaged\n")
        else:
            oid = subprocess.run([real_git, "hash-object", "-w", "--stdin"],
                                 input=b"sibling staged\n", check=True,
                                 capture_output=True).stdout.decode().strip()
            subprocess.run([real_git, "update-index", "--cacheinfo",
                            f"100644,{oid},subject"], env=sibling_env,
                           check=True, capture_output=True)
        os.replace(sibling_index, ".git/index")
finally:
    lock.unlink()
sys.stdout.buffer.write(failed.stdout)
sys.stderr.buffer.write(failed.stderr)
sys.exit(failed.returncode)
"""
    )
    wrapper.chmod(0o755)
    box.env.update(
        PATH=str(wrapper_dir) + os.pathsep + box.env["PATH"],
        MATERIALIZE_TEST_REAL_GIT=real_git,
        MATERIALIZE_TEST_RECEIPT=str(receipt),
        MATERIALIZE_TEST_CHANGE=change,
    )
    return receipt


def test_squash_waits_out_a_transient_index_lock(sandbox):
    """One proven lock failure must not strand an upstream-added file."""
    _prepare(sandbox, "subject", "absent", "updated")
    receipt = _intercept_first_restore_lock(sandbox)
    sandbox.publish()
    assert b"index.lock" in receipt.read_bytes()
    assert (sandbox.local / "subject").read_bytes() == b"upstream\n"
    assert sandbox.git(sandbox.local, "status", "--porcelain=v1", "-z") == b""


@pytest.mark.parametrize("change", ["disk", "index", "both"])
def test_retry_preserves_sibling_changes_after_failed_restore(sandbox, change):
    """A failed attempt does not authorize retrying against stale clean state."""
    _prepare(sandbox, "subject", "file", "updated")
    receipt = _intercept_first_restore_lock(sandbox, change)
    result = sandbox.publish()
    assert b"index.lock" in receipt.read_bytes()
    expected_disk = {
        "disk": b"sibling disk\n",
        "index": b"base\n",
        "both": b"sibling unstaged\n",
    }[change]
    expected_index = {
        "disk": b"base\n",
        "index": b"sibling staged\n",
        "both": b"sibling disk\n",
    }[change]
    assert (sandbox.local / "subject").read_bytes() == expected_disk
    assert sandbox.git(sandbox.local, "show", ":subject") == expected_index
    marker = (sandbox.local / ".git" / "gsc-unreconciled.tsv").read_text()
    assert any(line.split("\t")[0] == "subject" for line in marker.splitlines())
    assert "1 locally changed/unsupported skipped, 0 failed" in result.stdout


def test_squash_reports_phantom_deletions_when_the_lock_never_clears(sandbox):
    """When restore cannot win, say so loudly and durably instead of silently."""
    _prepare(sandbox, "subject", "absent", "updated")
    lock = sandbox.local / ".git" / "index.lock"
    lock.write_bytes(b"")
    env = {**sandbox.env, "GIT_SAFE_PUSH_MATERIALIZE_BUDGET_SECONDS": "1"}
    try:
        result = subprocess.run(
            [str(SAFE_PUSH)],
            cwd=sandbox.local,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        lock.unlink(missing_ok=True)
    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 0, diagnostic  # publication itself succeeded
    assert "missing from both the index and the worktree" in result.stderr, diagnostic
    assert "  subject\n" in result.stderr, diagnostic
    marker = (sandbox.local / ".git" / "gsc-unreconciled.tsv").read_text()
    assert "subject\t" in marker, marker
    # The path is in HEAD but absent from disk: exactly the "D " signature.
    assert not (sandbox.local / "subject").exists()


def _signal_parent(
    box: Sandbox, signame: str, nth: int = 1, command: str = "restore"
) -> None:
    """Signal the process that ran git COMMAND once its nth call has finished."""
    real_git = shutil.which("git", path=box.env["PATH"])
    assert real_git is not None
    wrapper_dir = box.root / "git-wrapper"
    wrapper_dir.mkdir()
    wrapper = wrapper_dir / "git"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, signal, subprocess, sys\n"
        f"rc = subprocess.run([{real_git!r}, *sys.argv[1:]]).returncode\n"
        f"sent = pathlib.Path({str(box.root / 'signal-sent')!r})\n"
        f"if sys.argv[1:2] == [{command!r}]:\n"
        "    count = len(sent.read_text()) + 1 if sent.exists() else 1\n"
        "    sent.write_text('x' * count)\n"
        f"    if count == {nth}:\n"
        f"        os.kill(os.getppid(), signal.{signame})\n"
        "sys.exit(rc)\n"
    )
    wrapper.chmod(0o755)
    box.env["PATH"] = f"{wrapper_dir}{os.pathsep}{box.env['PATH']}"


def test_killed_materialization_leaves_marker_rows(sandbox):
    """SIGKILL cannot be handled, so the rows must exist before the first restore.

    ErikBjare/bob#2653: 60 of 66 files kept their old content under the new HEAD with
    no marker, and the next commit of one of them reverted the merge.
    """
    _prepare(sandbox, "subject", "file", "updated")
    _signal_parent(sandbox, "SIGKILL")
    sandbox.publish()
    assert (sandbox.root / "signal-sent").exists()
    # "clean-control" sorts first and was restored; "subject" was never reached.
    assert (sandbox.local / "clean-control").read_bytes() == b"upstream control\n"
    assert (sandbox.local / "subject").read_bytes() == b"base\n"
    marker = (sandbox.local / ".git" / "gsc-unreconciled.tsv").read_text()
    assert "subject" in [line.split("\t")[0] for line in marker.splitlines()]


@pytest.mark.parametrize("command", ["update-ref", "restore"])
@pytest.mark.parametrize("signame", ["SIGTERM", "SIGHUP"])
def test_materialization_finishes_when_the_session_closes(sandbox, signame, command):
    _prepare(sandbox, "subject", "file", "updated")
    _signal_parent(sandbox, signame, command=command)
    sandbox.publish()
    assert (sandbox.root / "signal-sent").exists()
    assert (sandbox.local / "subject").read_bytes() == b"upstream\n"
    assert sandbox.git(sandbox.local, "status", "--porcelain=v1", "-z") == b""
    assert not (sandbox.local / ".git" / "gsc-unreconciled.tsv").exists()


def test_git_restore_inherits_blocked_term_and_hup(sandbox):
    # Git installs its own TERM/HUP handler once it holds index.lock, whatever
    # disposition it inherited, so a group-wide signal would make `git restore` fail.
    # Only a blocked signal survives that: it stays pending until the process exits.
    _prepare(sandbox, "subject", "file", "updated")
    real_git = shutil.which("git", path=sandbox.env["PATH"])
    assert real_git is not None
    wrapper_dir = sandbox.root / "git-wrapper"
    wrapper_dir.mkdir()
    wrapper = wrapper_dir / "git"
    seen = sandbox.root / "blocked-in-restore"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys\n"
        "if sys.argv[1:2] == ['restore']:\n"
        "    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, set())\n"
        f"    open({str(seen)!r}, 'a').write(\n"
        "        f'{int(signal.SIGTERM in blocked)}{int(signal.SIGHUP in blocked)}\\n')\n"
        f"os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])\n"
    )
    wrapper.chmod(0o755)
    sandbox.env["PATH"] = f"{wrapper_dir}{os.pathsep}{sandbox.env['PATH']}"
    sandbox.publish()
    assert (sandbox.local / "subject").read_bytes() == b"upstream\n"
    assert seen.read_text().split() == ["11"] * len(seen.read_text().split())
    assert seen.read_text().strip()


def test_marker_is_written_only_under_its_own_lock(sandbox):
    # Linked worktrees have their own push.lock and commit.lock but share the marker,
    # so a settle in one must not read-modify-write while another publisher appends.
    _prepare(sandbox, "subject", "file", "updated")
    marker = sandbox.local / ".git" / "gsc-unreconciled.tsv"
    attempted = sandbox.root / "marker-lock-attempted"
    injection = sandbox.root / "injection"
    injection.mkdir()
    # Observe the real blocking flock call, not elapsed time before publish has
    # even fetched. No production-only synchronization hook is needed.
    (injection / "sitecustomize.py").write_text(
        "import fcntl, os, pathlib\n"
        "original_flock = fcntl.flock\n"
        "def observed_flock(fd, operation):\n"
        f"    lock = {str(marker) + '.lock'!r}\n"
        "    if operation == fcntl.LOCK_EX and os.path.exists(lock):\n"
        "        number = fd.fileno() if hasattr(fd, 'fileno') else fd\n"
        "        actual, expected = os.fstat(number), os.stat(lock)\n"
        "        if (actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino):\n"
        f"            pathlib.Path({str(attempted)!r}).touch()\n"
        "    return original_flock(fd, operation)\n"
        "fcntl.flock = observed_flock\n"
    )
    sandbox.env["PYTHONPATH"] = str(injection)
    appeared = []
    with open(str(marker) + ".lock", "ab") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)

        def release_later() -> None:
            deadline = time.monotonic() + 15
            while not attempted.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            if attempted.exists():
                deadline = time.monotonic() + 0.2
                while time.monotonic() < deadline:
                    appeared.append(marker.exists())
                    time.sleep(0.01)
            fcntl.flock(handle, fcntl.LOCK_UN)

        releaser = threading.Thread(target=release_later)
        releaser.start()
        try:
            sandbox.publish()
        finally:
            releaser.join()
    assert attempted.exists(), "publisher never attempted the marker lock"
    assert appeared and not any(appeared)
    assert (sandbox.local / "subject").read_bytes() == b"upstream\n"
    assert not marker.exists()


@pytest.mark.parametrize("nth", [1, 2])
def test_ctrl_c_clears_the_rows_of_restored_files(sandbox, nth):
    _prepare(sandbox, "subject", "file", "updated")
    # The wrapper sends SIGINT after git restore succeeds, before Python records
    # that success. Even this interrupted root must have its marker cleared.
    _signal_parent(sandbox, "SIGINT", nth=nth)
    sandbox.publish()
    marker = sandbox.local / ".git" / "gsc-unreconciled.tsv"
    if nth == 1:
        assert marker.exists()
        assert [line.split("\t")[0] for line in marker.read_text().splitlines()] == [
            "subject"
        ]
        assert (sandbox.local / "subject").read_bytes() == b"base\n"
    else:
        assert not marker.exists()
        assert (sandbox.local / "subject").read_bytes() == b"upstream\n"


def test_ctrl_c_stops_between_failed_index_lock_retries(sandbox):
    """A deferred Ctrl-C must not wait out the retry budget of a failed restore.

    gptme/gptme-contrib#4115: the deferral that records a successful restore before
    honoring SIGINT enclosed the whole retry loop, so under sustained index.lock
    contention Ctrl-C waited for GIT_SAFE_PUSH_MATERIALIZE_BUDGET_SECONDS.
    """
    _prepare(sandbox, "subject", "file", "updated")
    # Signal the publisher after its first restore, which fails on the held lock.
    _signal_parent(sandbox, "SIGINT", nth=1)
    lock = sandbox.local / ".git" / "index.lock"
    lock.write_bytes(b"")
    env = {**sandbox.env, "GIT_SAFE_PUSH_MATERIALIZE_BUDGET_SECONDS": "120"}
    started = time.monotonic()
    try:
        result = subprocess.run(
            [str(SAFE_PUSH)],
            cwd=sandbox.local,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        lock.unlink(missing_ok=True)
    elapsed = time.monotonic() - started
    diagnostic = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.returncode == 0, diagnostic  # publication itself succeeded
    assert elapsed < 30, f"took {elapsed:.1f}s\n{diagnostic}"
    assert "KeyboardInterrupt" in result.stderr, diagnostic
    # Stopped before a second attempt; it did not retry until the deadline.
    assert (sandbox.root / "signal-sent").read_text() == "x", diagnostic
    # Neither root was restored, so both keep their unreconciled rows.
    marker = (sandbox.local / ".git" / "gsc-unreconciled.tsv").read_text()
    assert sorted(line.split("\t")[0] for line in marker.splitlines()) == [
        "clean-control",
        "subject",
    ]
    assert (sandbox.local / "subject").read_bytes() == b"base\n"


@pytest.mark.parametrize("name", ["subject", "subject\nwith newline.txt"])
def test_clean_run_keeps_only_older_marker_rows(sandbox, name):
    _prepare(sandbox, name, "file", "updated")
    marker = sandbox.local / ".git" / "gsc-unreconciled.tsv"
    marker.write_text("elsewhere\told\tnew\n")
    sandbox.publish()
    assert marker.read_text() == "elsewhere\told\tnew\n"


def test_row_of_a_skipped_name_that_ends_like_a_restored_one_survives(sandbox):
    name = "x\nclean-control"
    _prepare(sandbox, name, "file", "updated")
    before = sandbox.git(sandbox.local, "rev-parse", "HEAD").decode().strip()
    (sandbox.local / name).write_bytes(b"session edit\n")
    sandbox.publish()
    after = sandbox.git(sandbox.local, "rev-parse", "HEAD").decode().strip()
    assert (sandbox.local / name).read_bytes() == b"session edit\n"
    marker = (sandbox.local / ".git" / "gsc-unreconciled.tsv").read_text()
    assert marker == f"{name}\t{before}\t{after}\n"


def test_concurrent_append_survives_settlement(sandbox):
    """Another worktree's complete block stays intact when this run settles."""
    _prepare(sandbox, "subject", "file", "updated")
    real_git = shutil.which("git", path=sandbox.env["PATH"])
    assert real_git is not None
    marker = sandbox.local / ".git" / "gsc-unreconciled.tsv"
    wrapper_dir = sandbox.root / "git-wrapper"
    wrapper_dir.mkdir()
    wrapper = wrapper_dir / "git"
    # A separate process appends under the shared lock after the last restore,
    # while the materializer's original block is still pending settlement.
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import fcntl, pathlib, subprocess, sys\n"
        f"rc = subprocess.run([{real_git!r}, *sys.argv[1:]]).returncode\n"
        "if sys.argv[1:2] == ['restore'] and sys.argv[-1] == ':(literal)subject':\n"
        f"    marker = pathlib.Path({str(marker)!r})\n"
        "    with open(str(marker) + '.lock', 'ab') as lock:\n"
        "        fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "        assert b'subject\\t' in marker.read_bytes()\n"
        "        with marker.open('ab') as handle:\n"
        "            handle.write(b'other-worktree\\tbefore\\tafter\\n')\n"
        "sys.exit(rc)\n"
    )
    wrapper.chmod(0o755)
    sandbox.env["PATH"] = f"{wrapper_dir}{os.pathsep}{sandbox.env['PATH']}"
    sandbox.publish()
    assert marker.read_bytes() == b"other-worktree\tbefore\tafter\n"
    assert (sandbox.local / "subject").read_bytes() == b"upstream\n"


def test_failed_marker_replace_cleans_temporary_file(sandbox):
    _prepare(sandbox, "subject", "file", "updated")
    marker = sandbox.local / ".git" / "gsc-unreconciled.tsv"
    marker.write_bytes(b"older\tbefore\tafter\n")
    injection = sandbox.root / "injection"
    injection.mkdir()
    # Inject an actual filesystem failure into the running materializer, not a
    # reimplementation of its marker code. Other os.replace calls are unchanged.
    (injection / "sitecustomize.py").write_text(
        "import os\n"
        "original_replace = os.replace\n"
        "def fail_marker_replace(src, dst, *args, **kwargs):\n"
        f"    if os.path.abspath(dst) == {str(marker)!r}:\n"
        "        raise OSError('injected marker replace failure')\n"
        "    return original_replace(src, dst, *args, **kwargs)\n"
        "os.replace = fail_marker_replace\n"
    )
    sandbox.env["PYTHONPATH"] = str(injection)
    result = sandbox.publish()
    assert "injected marker replace failure" in result.stderr
    assert marker.read_bytes().startswith(b"older\tbefore\tafter\n")
    assert not Path(str(marker) + ".tmp").exists()
