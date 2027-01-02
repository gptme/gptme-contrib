"""Git probes used by source discovery."""

import os
import subprocess
from collections.abc import Iterable
from pathlib import Path


def _may_be_in_git_worktree(directory: Path) -> bool:
    """False only when no git work tree can contain ``directory``.

    A stat-only pre-check, so a non-git tree costs no subprocess: without a
    ``.git`` entry (a directory, or the file a linked worktree or submodule
    uses) in ``directory`` or any ancestor, git has nothing to discover.
    ``GIT_DIR``/``GIT_WORK_TREE`` point git elsewhere, so then git decides.
    The physical path is walked because git sees the resolved working
    directory, not the symlink the caller passed.
    """
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        return True
    current = Path(os.path.realpath(directory))
    for candidate in (current, *current.parents):
        if os.path.lexists(candidate / ".git"):
            return True
    return False


def _git_worktree_prefix(directory: Path) -> str | None:
    """Path of ``directory`` relative to its work-tree top level, or ``None``.

    ``None`` means ``directory`` is not inside a git work tree or git could not
    answer. The prefix is ``""`` at the top level and ``packages/foo/`` in a
    subdirectory.

    ``directory/.git`` is only a directory at a repository root. A package
    subdirectory has no ``.git``, and a linked worktree or submodule stores
    ``.git`` as a file, so the presence test alone fell back to ``rglob`` and
    indexed gitignored files there (gptme/gptme-contrib#3406). Asking git
    covers all of those layouts, as the RAG indexer already does. One
    ``rev-parse`` answers both questions, so discovery pays one probe for them
    instead of two (gptme/gptme-contrib#3486).
    """
    if not _may_be_in_git_worktree(directory):
        return None
    try:
        # Read bytes and ``fsdecode`` the prefix: a non-UTF-8 directory name
        # below the repo root made the strict text decode raise
        # ``UnicodeDecodeError``, which no caller catches, so indexing that
        # directory failed instead of falling back to ``rglob``
        # (gptme/gptme-contrib#3582). ``_git_source_files`` already does this.
        result = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree", "--show-prefix"],
            cwd=directory,
            capture_output=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        # OSError: git missing, ``directory`` is a file, or it is unreadable.
        return None
    lines = os.fsdecode(result.stdout).splitlines()
    if result.returncode != 0 or not lines or lines[0].strip() != "true":
        return None
    return lines[1].strip() if len(lines) > 1 else ""


def _is_git_ignored(directory: Path, prefix: str) -> bool | None:
    """Whether the ignore rules match ``directory`` itself.

    ``prefix`` is ``directory``'s work-tree prefix from
    ``_git_worktree_prefix``.

    Returns ``True``/``False`` for a definitive answer and ``None`` when git
    could not answer (error exit, timeout, missing binary). ``check-ignore``
    exits 0 for "ignored", 1 for "not ignored", and 128 on a fatal error;
    collapsing 128 into "not ignored" would route an errored probe into the
    ``git ls-files`` fast path instead of the ``rglob`` fallback.

    ``--no-index`` matters: without it a force-added file inside the directory
    makes git report the directory as not ignored.

    The work-tree root is never ignored: its repo-relative path is empty, which
    a bare ``*`` rule matches, so an allowlist ``.gitignore`` (``*`` plus
    negations) reported the root as ignored and discovery fell back to
    ``rglob`` over the whole tree.

    A path with an empty basename has the same problem one level down: ``.``
    normalises to ``pkg/`` for a subdirectory, so the allowlist ``*`` in
    ``pkg/.gitignore`` matched ``pkg`` itself. Querying the absolute path makes
    git resolve it to ``pkg`` (non-empty) and match only the rules that apply
    to the directory, not the ones inside it. The path is resolved: through a
    symlink it lies outside the repository, git exits 128, and discovery fell
    back to ``rglob`` over ignored files.
    """
    if prefix == "":
        return False
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", os.path.realpath(directory)],
            cwd=directory,
            capture_output=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def _local_gitignore_reincludes(base: str) -> bool:
    """True if ``base/.gitignore`` re-includes a path with a ``!`` negation.

    A ``*`` rule plus a negation is an allowlist, not a directory that ignores
    its contents: the negated path is unignored whether or not it exists yet.
    Judging from the children that happen to be present would index the ignored
    ones until the negated file is created. ``!.gitignore`` only keeps the
    ignore file itself visible and says nothing about sources, so it does not
    count. Read failures answer ``False`` (not an allowlist).
    """
    try:
        text = (Path(base) / ".gitignore").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("\\!"):
            continue
        if line.startswith("!"):
            if line in ("!.gitignore", "!/.gitignore"):
                continue
            return True
    return False


def _contents_ignored(directory: Path, prefix: str) -> bool:
    """Whether ``directory`` ignores its own contents.

    A self-ignoring directory (a ``.gitignore`` containing ``*``, as ``.venv``,
    ``.pytest_cache`` and ``.ruff_cache`` ship) is not reported ignored by
    ``_is_git_ignored``: its rules apply to the contents, not the directory.
    Its children are, so discovery should treat it like an ignored directory.

    "Every child happens to be ignored" is not enough. A parent rule such as
    ``gen/*.py`` ignores a ``gen/`` directory's sources without the directory
    ignoring itself, and there the empty git listing must stay authoritative;
    otherwise indexing would flip with unrelated non-source siblings. So the
    answer is yes only when the rule that decides every child lives in
    ``directory/.gitignore``, which ``prefix`` (``directory`` relative to the
    work-tree top level) names. An allowlist ``.gitignore`` (``*`` plus
    negations) keeps some children unignored and is unaffected. Any probe
    failure answers ``False``.

    The directory's own ``.gitignore`` is not a child here: it is not a source,
    and a ``*`` rule that re-includes it (``!.gitignore``) says nothing about
    the contents. Counting it made ``*`` and ``*`` plus ``!.gitignore`` behave
    differently for the same directory.

    A negation other than ``!.gitignore`` makes the directory an allowlist, so
    the answer is no even when every child present is ignored: the negated path
    is unignored whether or not it exists yet.

    The children present are not evidence on their own. A local ``*.py`` rule
    ignores every child in a directory holding one ``generated.py``, yet it
    excludes Python files only and an unignored sibling would flip the answer.
    Two probe names that do not exist are checked alongside the children, so the
    answer describes the directory's rules rather than its current contents.
    """
    base = os.path.realpath(directory)
    try:
        names = [n for n in os.listdir(base) if n != ".gitignore"]
    except OSError:
        return False
    if not names or _local_gitignore_reincludes(base):
        return False
    names += [
        p for p in ("__codegraph_probe__", "__codegraph_probe__.py") if p not in names
    ]
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-v", "-z", "--stdin", "--no-index"],
            cwd=base,
            input=b"".join(os.fsencode(os.path.join(base, n)) + b"\0" for n in names),
            capture_output=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    if result.returncode != 0:
        return False
    # -v -z emits four NUL-terminated fields per match: source, line, pattern,
    # pathname. The source is relative to the work-tree top level, so a rule
    # from the directory's own .gitignore is ``<prefix>.gitignore``.
    # ``check-ignore`` reports only the rule that decides each path, so this is
    # the winning rule even when a parent also matches.
    expected = os.fsencode(prefix + ".gitignore")
    fields = [f for f in result.stdout.split(b"\0") if f]
    if len(fields) != 4 * len(names):  # not every child matched
        return False
    # ``--no-index`` also reports a negated pattern (``!keep.py``) as a match,
    # and that says the opposite of ignored.
    if any(pattern.startswith(b"!") for pattern in fields[2::4]):
        return False
    return all(source == expected for source in fields[0::4])


def _git_source_files(directory: Path, extensions: Iterable[str]) -> set[str] | None:
    """Source files git knows under ``directory``, or ``None`` on probe failure.

    ``None`` means git could not answer (error exit, timeout, missing binary);
    the caller must fall back to ``rglob`` rather than read it as "no files".

    -z: NUL-separated, unquoted paths (non-ASCII names stay intact).
    --cached --recurse-submodules: tracked files, descending into populated
      submodules. git lists a submodule as a single gitlink, so without the
      recursion its sources would be missing. git refuses
      --recurse-submodules together with --others, hence the second call.
    --others --exclude-standard: new files not yet added.
    """
    listed: set[str] = set()
    for mode in (
        ("--cached", "--recurse-submodules"),
        ("--others", "--exclude-standard"),
    ):
        try:
            result = subprocess.run(
                [
                    "git",
                    "ls-files",
                    "-z",
                    *mode,
                    "--",
                    *(f"*{ext}" for ext in extensions),
                ],
                cwd=directory,
                capture_output=True,
                timeout=15,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if result.returncode != 0:
            return None
        # Raw bytes: os.fsdecode maps names that are not valid in the
        # filesystem encoding to the same str Path/os.listdir would.
        listed |= {os.fsdecode(p) for p in result.stdout.split(b"\0") if p}
    # ``--others`` never descends into a submodule, so an untracked source
    # file inside a populated one is invisible to the listing above; ask each
    # submodule work tree itself. Tracked submodule files are already covered
    # by ``--recurse-submodules``, so the union only adds the untracked ones.
    for sub in _git_submodule_dirs(directory):
        nested = _git_source_files(sub, extensions)
        if nested is None:
            continue
        prefix = sub.relative_to(directory).as_posix()
        listed |= {f"{prefix}/{name}" for name in nested}
    return listed


def _git_submodule_dirs(directory: Path) -> list[Path]:
    """Populated submodule directories directly under ``directory``."""
    try:
        result = subprocess.run(
            ["git", "ls-files", "--stage", "-z"],
            cwd=directory,
            capture_output=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if result.returncode != 0:
        return []
    dirs = []
    for entry in result.stdout.split(b"\0"):
        meta, _, path = entry.partition(b"\t")
        # Mode 160000 is a gitlink: the submodule's recorded commit.
        if not path or not meta.startswith(b"160000 "):
            continue
        sub = directory / os.fsdecode(path)
        # Without its own ``.git`` it was never fetched: git would answer for the
        # parent repository there and list the folder itself, without end.
        if (sub / ".git").exists():
            dirs.append(sub)
    return dirs
