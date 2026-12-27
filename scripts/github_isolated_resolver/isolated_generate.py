"""Isolated generation step for the isolated resolver.

Runs the agent argv in a minimal-root bubblewrap sandbox: read-only /usr only,
cleared environment plus an explicit allowlist, private HOME/tmp/proc, all
namespaces unshared (no network, no host PIDs), and one writable workspace.
When the sandbox's first process exits, the PID namespace ends and every
background child dies with it.

The trusted side then copies the workspace into a fresh Git repository built
from a pristine export. The copy never follows symlinks and refuses FIFOs,
devices and sockets. The only output is a machine status plus a patch, which the
publisher must still pass through ``patch_gate``. No ``.git``, hooks, worktree
or shell command crosses the boundary: the agent workspace has no ``.git`` at all.

There is no network. Provider access goes only through a host Unix socket the
launcher binds under ``/run/`` (the ``llm_proxy`` socket), optionally fronted by
the read-only loopback forwarder for SDKs that need a TCP base URL.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

MAX_FILE_BYTES = 2_000_000
MAX_ENTRIES = 20_000
FORWARDER = Path(__file__).resolve().parent / "loopback_forward.py"
FORWARDER_INSIDE = "/opt/isolated-resolver/loopback_forward.py"


class GenerationError(RuntimeError):
    """The workspace could not be turned into a patch safely."""


@dataclass(frozen=True)
class GenerationResult:
    status: str  # "changed" | "no-change" | "agent-failed" | "timeout"
    exit_code: int | None
    patch: str


def _sandbox_argv(
    workspace: Path,
    argv: list[str],
    env: dict[str, str],
    sockets: dict[str, str] | None = None,
    forward: tuple[int, str] | None = None,
    disable_userns: bool = True,
) -> list[str]:
    if forward is not None and forward[1] not in (sockets or {}).values():
        raise GenerationError("forward target must be a bound socket")
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise GenerationError("bwrap unavailable: no uncontained fallback")
    cmd = [
        bwrap,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
    ]
    if disable_userns:
        # No nested user namespaces for the agent. Matters on runners where the
        # AppArmor userns restriction had to be relaxed for bwrap to start.
        cmd += ["--unshare-user", "--disable-userns"]
    for link in ("bin", "lib", "lib64", "sbin"):
        target = Path("/") / link
        if target.is_symlink():
            cmd += ["--symlink", os.readlink(target), f"/{link}"]
        elif target.is_dir():
            cmd += ["--ro-bind", str(target), f"/{link}"]
    cmd += [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/home/agent",
        "--bind",
        str(workspace),
        "/workspace",
        "--chdir",
        "/workspace",
        "--setenv",
        "HOME",
        "/home/agent",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
    ]
    for host, inside in sorted((sockets or {}).items()):
        try:
            mode = os.lstat(host).st_mode
        except OSError:
            raise GenerationError(f"socket to bind is missing: {host}") from None
        if not stat.S_ISSOCK(mode) or not inside.startswith("/run/"):
            raise GenerationError("only a host Unix socket may be bound, under /run/")
        cmd += ["--bind", host, inside]
    if forward is not None:
        port, inside = forward
        cmd += ["--ro-bind", str(FORWARDER), FORWARDER_INSIDE]
        argv = [
            "/usr/bin/python3",
            "-I",
            FORWARDER_INSIDE,
            str(port),
            inside,
            "--",
            *argv,
        ]
    for key, value in sorted(env.items()):
        cmd += ["--setenv", key, value]
    return [*cmd, "--", *argv]


def _walk_error(err: OSError) -> NoReturn:
    raise GenerationError(f"unreadable workspace entry: {err.filename}") from err


def _copy_untrusted(src: Path, dst: Path) -> None:
    """Copy agent output as data: lstat only, never follow links, refuse specials."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(
        src, followlinks=False, onerror=_walk_error
    ):
        rel = Path(dirpath).relative_to(src)
        for name in sorted(dirnames + filenames):
            count += 1
            if count > MAX_ENTRIES:
                raise GenerationError("too many workspace entries")
            path, out = Path(dirpath) / name, dst / rel / name
            if name.casefold().rstrip(" .") == ".git":
                raise GenerationError(f"git metadata in workspace: {rel / name}")
            try:
                st = os.lstat(path)
            except OSError as err:
                _walk_error(err)
            if stat.S_ISLNK(st.st_mode):
                os.symlink(os.readlink(path), out)  # patch_gate refuses it later
            elif stat.S_ISDIR(st.st_mode):
                out.mkdir()
            elif stat.S_ISREG(st.st_mode):
                if st.st_size > MAX_FILE_BYTES:
                    raise GenerationError(f"file too large: {rel / name}")
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                except OSError as err:
                    _walk_error(err)
                with os.fdopen(fd, "rb") as fh:
                    out.write_bytes(fh.read(MAX_FILE_BYTES + 1))
                os.chmod(out, 0o755 if st.st_mode & 0o111 else 0o644)
            else:
                raise GenerationError(f"special file in workspace: {rel / name}")
        dirnames[:] = [d for d in dirnames if not os.path.islink(Path(dirpath) / d)]


def _refuse_control_bytes(patch: str) -> None:
    """Refuse what ``patch_gate`` always refuses, while the file can still be named.

    Hunk lines start with a space, ``+``, ``-`` or a backslash, so a line that
    starts with ``diff --git`` is always a real header.
    """
    for section in re.split(r"^(?=diff --git )", patch, flags=re.MULTILINE):
        if "\r" in section or "\x00" in section:
            header = section.split("\n", 1)[0]
            raise GenerationError(
                f"patch has CR or NUL bytes (CRLF file?), cannot publish: {header}"
            )


def _git(root: Path, home: Path, *args: str) -> bytes:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "LC_ALL": "C",
        "GIT_AUTHOR_NAME": "gen",
        "GIT_AUTHOR_EMAIL": "gen@invalid",
        "GIT_COMMITTER_NAME": "gen",
        "GIT_COMMITTER_EMAIL": "gen@invalid",
    }
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args]
    return subprocess.run(
        cmd, cwd=root, env=env, capture_output=True, check=True
    ).stdout


def run_generation(
    pristine: Path,
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 600,
    sockets: dict[str, str] | None = None,
    forward: tuple[int, str] | None = None,
    disable_userns: bool = True,
) -> GenerationResult:
    """``pristine`` is a trusted plain export (no ``.git``) of the base tree.

    ``sockets`` maps host Unix sockets to paths under ``/run/`` in the sandbox.
    ``forward=(port, inside)`` starts the trusted loopback forwarder first, so
    ``http://127.0.0.1:port`` inside reaches the bound socket ``inside``.
    ``disable_userns`` forbids nested user namespaces; it needs a writable
    ``/proc/sys/user`` in the new namespace, which some containers lack.
    """
    if (Path(pristine) / ".git").exists():
        raise GenerationError("pristine export must not contain .git")
    with tempfile.TemporaryDirectory(prefix="isolated-resolver-gen-") as tmp_name:
        tmp = Path(tmp_name)
        workspace = tmp / "workspace"
        shutil.copytree(pristine, workspace, symlinks=True)
        try:
            proc = subprocess.run(
                _sandbox_argv(
                    workspace, argv, env or {}, sockets, forward, disable_userns
                ),
                env={},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
            code: int | None = proc.returncode
        except subprocess.TimeoutExpired:
            return GenerationResult("timeout", None, "")
        if code != 0:
            return GenerationResult("agent-failed", code, "")
        repo, home = tmp / "diff", tmp / "home"
        home.mkdir()
        shutil.copytree(pristine, repo, symlinks=True)
        _git(repo, home, "init", "-q")
        # the export holds blobs as stored, so no attribute may reinterpret them as
        # working-tree bytes (working-tree-encoding, filters, eol); this file outranks
        # the tree's own .gitattributes
        (repo / ".git" / "info").mkdir(exist_ok=True)
        (repo / ".git" / "info" / "attributes").write_text(
            "* -text -eol -ident -filter -working-tree-encoding\n",
            encoding="utf-8",
        )
        # -f: the export is the tracked tree, so a tracked file that .gitignore also
        # matches must still be in the baseline, or edits to it read as no-change
        _git(repo, home, "add", "-A", "-f")
        _git(repo, home, "commit", "-q", "--allow-empty", "-m", "base")
        for entry in repo.iterdir():
            if entry.name != ".git":
                shutil.rmtree(
                    entry
                ) if entry.is_dir() and not entry.is_symlink() else entry.unlink()
        _copy_untrusted(workspace, repo)
        _git(repo, home, "add", "-A")
        raw_patch = _git(
            repo,
            home,
            "diff",
            "--cached",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            "--binary",
        )
        try:
            patch = raw_patch.decode("utf-8")
        except UnicodeDecodeError:
            raise GenerationError("patch is not valid UTF-8 text") from None
        _refuse_control_bytes(patch)
        return GenerationResult("changed" if patch else "no-change", code, patch)
