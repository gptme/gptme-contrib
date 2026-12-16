"""Reading the git config a push destination depends on (``git config``,
current branch, ``push.default``, ``remote.<name>.push``/``.mirror``)."""

from __future__ import annotations

import subprocess

from gptme_action_receipts.hooks.shell_text import _UNRESOLVED

# Timeout for subprocess repo-extraction calls (seconds).
_EXTRACT_TIMEOUT = 2.0
_GLOB_CHARS = "$`*?[{~\\"


class _GitUnknown(Exception):
    """A setting the push destination depends on could not be read."""


class _GitConfigExpansion(_GitUnknown):
    """Command config is unknown and may itself turn on force pushing."""


def _git_config(
    git_args: list[str], key: str, *, all_values: bool = False
) -> list[str]:
    """Values of ``key``; [] only when git says it is unset (exit 1). Any other
    failure, a timeout included, raises: it is not evidence the key is unset."""
    try:
        result = subprocess.run(
            ["git", *git_args, "config", "--get-all" if all_values else "--get", key],
            capture_output=True,
            text=True,
            timeout=_EXTRACT_TIMEOUT,
        )
    except Exception as e:
        raise _GitUnknown(f"git config {key}: {type(e).__name__}") from e
    if result.returncode not in (0, 1):
        raise _GitUnknown(f"git config {key}: exit {result.returncode}")
    return [v.strip() for v in result.stdout.splitlines() if v.strip()]


def _current_branch(git_args: list[str]) -> str | None:
    try:
        result = subprocess.run(
            ["git", *git_args, "symbolic-ref", "-q", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=_EXTRACT_TIMEOUT,
        )
    except Exception:
        return None
    name = result.stdout.strip()
    return name if result.returncode == 0 and name else None


def _branch_name(ref: str) -> str:
    """The branch a destination names. A destination that does not start with
    ``refs/`` is matched against the remote's refs, so ``heads/main`` is
    ``refs/heads/main``."""
    for prefix in ("refs/heads/", "heads/"):
        if ref.startswith(prefix):
            return ref[len(prefix) :]
    return ref


def _destination_names(dst: str) -> list[str]:
    """The branch names a push destination can mean. ``heads/x`` is
    ``refs/heads/x`` when the remote has it, else the branch ``heads/x``."""
    names = [_branch_name(dst)]
    if dst.startswith("heads/"):
        names.append(dst)
    return names


def _default_push_remote(git_args: list[str], branch: str | None) -> str:
    """The remote ``git push`` picks when none is named: the branch's
    ``pushRemote``, ``remote.pushDefault``, the branch's remote, then origin."""
    keys = ["remote.pushDefault"]
    if branch:
        keys = [f"branch.{branch}.pushRemote", *keys, f"branch.{branch}.remote"]
    for key in keys:
        if value := _git_config(git_args, key):
            return value[0]
    return "origin"


def _remote_mirrors(git_args: list[str], remote: str) -> bool:
    """``remote.<name>.mirror=true`` makes every push a ``--mirror`` one."""
    value = _git_config(git_args, f"remote.{remote}.mirror")
    return bool(value) and value[0].lower() in ("true", "yes", "on", "1")


def _config_forces_push(git_args: list[str], remote: str | None) -> bool:
    """A refspec-less push that ``remote.<name>.push`` or ``.mirror`` forces."""
    remote = remote or _default_push_remote(git_args, _current_branch(git_args))
    pushes = _git_config(git_args, f"remote.{remote}.push", all_values=True)
    return _remote_mirrors(git_args, remote) or any(p.startswith("+") for p in pushes)


def _default_push_destinations(
    git_args: list[str] | None, remote: str | None, unresolved: str
) -> list[str]:
    """Branches a push with no refspec updates: the current branch, or what
    ``push.default`` and ``remote.<name>.push`` say instead."""
    if git_args is None:
        return [unresolved]
    branch = _current_branch(git_args)
    remote = remote or _default_push_remote(git_args, branch)
    if _remote_mirrors(git_args, remote):
        return [_UNRESOLVED.format(f"remote.{remote}.mirror")]
    if _git_config(git_args, f"remote.{remote}.push", all_values=True):
        return [_UNRESOLVED.format(f"remote.{remote}.push refspec")]
    if branch is None:
        return [_UNRESOLVED.format("current branch (detached HEAD or not a repo)")]
    mode = (_git_config(git_args, "push.default") or ["simple"])[0].lower()
    if mode == "matching":
        return [_UNRESOLVED.format("push.default=matching")]
    if mode in ("upstream", "tracking"):
        merge = _git_config(git_args, f"branch.{branch}.merge")
        if not merge:
            return [_UNRESOLVED.format(f"no upstream for {branch}")]
        return [_branch_name(merge[0])]
    return [branch]


def _upstream_destinations(git_args: list[str] | None, branch: str) -> list[str]:
    """The branch ``push.default=upstream`` sends a bare ``<branch>`` to."""
    if git_args is None or any(c in branch for c in _GLOB_CHARS):
        return []
    mode = (_git_config(git_args, "push.default") or ["simple"])[0].lower()
    if mode not in ("upstream", "tracking"):
        return []
    merge = _git_config(git_args, f"branch.{branch}.merge")
    return [_branch_name(merge[0])] if merge else []
