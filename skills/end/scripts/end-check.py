#!/usr/bin/env python3
"""Session wrap-up gate for the `/end` skill.

Runtime-agnostic (Claude Code, gptme, Codex): stdlib only, reads the harness
from the environment / process tree, and reports whether the session is safe
to close.

Exit codes:
    0  clean   — nothing blocks ending the session
    2  blocked — uncommitted/unpushed work, dirty worktrees, missing journal
    1  error   — could not run the checks (not a git repo, etc.)

The verdict line is the contract the SKILL.md acts on:
    VERDICT: BLOCKED            -> refuse to wrap up, fix the blockers
    VERDICT: CLEAN_LIGHT        -> wrap up and exit the harness
    VERDICT: CLEAN_SUBSTANTIAL  -> wrap up, hand off, stay alive for review
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

HARNESS_BY_ARGV0 = {
    "claude": "claude-code",
    "gptme": "gptme",
    "codex": "codex",
}


# --------------------------------------------------------------------------- #
# Harness / session discovery
# --------------------------------------------------------------------------- #


@dataclass
class Harness:
    name: str = "unknown"
    pid: int | None = None
    cmdline: str = ""
    started_at: datetime | None = None
    session_id: str | None = None


def _read(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _has_proc(pid: int) -> bool:
    return os.path.isdir(f"/proc/{pid}")


def _ps(pid: int, field: str) -> str:
    """One `ps` column for pid: the fallback where there is no /proc (macOS, BSD)."""
    try:
        out = subprocess.run(
            ["ps", "-ww", "-o", f"{field}=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if _has_proc(pid):
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def _proc_ppid(pid: int) -> int | None:
    for line in _read(f"/proc/{pid}/status").splitlines():
        if line.startswith("PPid:"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    value = _ps(pid, "ppid")
    return int(value) if value.isdigit() else None


def _proc_cmdline(pid: int) -> list[str]:
    raw = _read(f"/proc/{pid}/cmdline")
    if raw:
        return [a for a in raw.split("\0") if a]
    return _rejoin_split_paths(_ps(pid, "args").split())


def _rejoin_split_paths(tokens: list[str], reach: int = 8) -> list[str]:
    """`ps` joins argv with spaces: glue back the pieces of a path that had one."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        best, nxt = tokens[i], i + 1
        if "/" in tokens[i]:
            joined = tokens[i]
            for j in range(i + 1, min(len(tokens), i + 1 + reach)):
                joined = f"{joined} {tokens[j]}"
                if os.path.exists(joined):
                    best, nxt = joined, j + 1
        out.append(best)
        i = nxt
    return out


def _proc_tty(pid: int) -> bool | None:
    """Does pid have a controlling terminal? None when it cannot be told."""
    stat = _read(f"/proc/{pid}/stat")
    if stat and ")" in stat:
        try:
            return int(stat.rsplit(")", 1)[1].split()[4]) != 0
        except (IndexError, ValueError):
            return None
    tty = _ps(pid, "tty")
    if not tty:
        return None
    return tty not in ("?", "??", "-")


def _parse_etime(value: str) -> timedelta | None:
    """Parse `ps -o etime=`: [[dd-]hh:]mm:ss."""
    days, _, clock = value.strip().rpartition("-")
    parts = clock.split(":")
    if not 2 <= len(parts) <= 3 or not all(x.isdigit() for x in parts):
        return None
    if days and not days.isdigit():
        return None
    h, m, sec = ([0] * (3 - len(parts))) + [int(x) for x in parts]
    return timedelta(days=int(days or 0), hours=h, minutes=m, seconds=sec)


def _ps_start_time(pid: int) -> datetime | None:
    """Now minus elapsed time: no wall-clock or time-zone reconstruction."""
    elapsed = _parse_etime(_ps(pid, "etime"))
    if elapsed is None:
        return None
    return datetime.now(timezone.utc) - elapsed


def _proc_start_time(pid: int) -> datetime | None:
    """Process start time from /proc/<pid>/stat + /proc/stat btime, else `ps`."""
    stat = _read(f"/proc/{pid}/stat")
    if not stat or ")" not in stat:
        return _ps_start_time(pid)
    # Field 22 (1-based) is starttime, counted after the ")" of comm.
    fields = stat.rsplit(")", 1)[1].split()
    try:
        start_ticks = int(fields[19])
    except (IndexError, ValueError):
        return None
    btime = None
    for line in _read("/proc/stat").splitlines():
        if line.startswith("btime "):
            btime = int(line.split()[1])
            break
    if btime is None:
        return None
    hz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    return datetime.fromtimestamp(btime + start_ticks / hz, tz=timezone.utc)


def _classify_cmdline(argv: list[str]) -> str | None:
    """Map a process cmdline to a harness name, or None."""
    if not argv:
        return None
    # argv[0] may be an interpreter (node/python); look at the first two args.
    for arg in argv[:2]:
        base = os.path.basename(arg)
        base = re.sub(r"\.(js|py|exe)$", "", base)
        if base in HARNESS_BY_ARGV0:
            return HARNESS_BY_ARGV0[base]
    return None


def find_harness() -> Harness:
    h = Harness()
    env_pid = os.environ.get("CLAUDE_PID")
    if env_pid and env_pid.isdigit() and _pid_alive(int(env_pid)):
        h.name = "claude-code"
        h.pid = int(env_pid)
    else:
        pid: int | None = os.getppid()
        hops = 0
        while pid and pid > 1 and hops < 12:
            kind = _classify_cmdline(_proc_cmdline(pid))
            if kind:
                h.name, h.pid = kind, pid
                break
            pid = _proc_ppid(pid)
            hops += 1
        if h.pid is None:
            # Env-only fallbacks (process tree unavailable, e.g. sandboxed).
            if os.environ.get("CLAUDECODE"):
                h.name = "claude-code"
            elif os.environ.get("GPTME_AGENT_NAME") or os.environ.get("GPTME_LOGS_DIR"):
                h.name = "gptme"
            elif os.environ.get("CODEX_HOME") or os.environ.get("CODEX_SANDBOX"):
                h.name = "codex"
    if h.pid:
        h.cmdline = " ".join(_proc_cmdline(h.pid))[:200]
        h.started_at = _proc_start_time(h.pid)
    h.session_id = (
        os.environ.get("CLAUDE_CODE_SESSION_ID")
        or os.environ.get("CC_SESSION_ID")
        or os.environ.get("GPTME_SESSION_ID")
        or os.environ.get("CODEX_THREAD_ID")
    )
    return h


def parse_since(value: str) -> datetime:
    """Accept ISO-8601 or a relative duration like '90m', '2h', '1d'."""
    m = re.fullmatch(r"(\d+)([smhd])", value.strip())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {
            "s": timedelta(seconds=n),
            "m": timedelta(minutes=n),
            "h": timedelta(hours=n),
            "d": timedelta(days=n),
        }[unit]
        return datetime.now(timezone.utc) - delta
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SystemExit(
            f"error: --since '{value}' is not a valid ISO date or duration (e.g. '90m', '2h', '2026-08-01')"
        )
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------- #
# Git helpers
# --------------------------------------------------------------------------- #


def git(args: list[str], cwd: Path, timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return p.returncode, (p.stdout or "").rstrip("\n")


def repo_root(start: Path) -> Path | None:
    rc, out = git(["rev-parse", "--show-toplevel"], start)
    return Path(out) if rc == 0 and out else None


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.lstat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


_SUBMODULE_CACHE: dict[Path, set[str]] = {}


def _submodule_paths(root: Path) -> set[str]:
    """Submodule paths of a checkout, one git call per repo (cached).

    Never call git per status entry: a worktree with thousands of untracked
    files turned that into minutes.
    """
    key = root.resolve()
    if key not in _SUBMODULE_CACHE:
        rc, out = git(
            [
                "config",
                "--file",
                ".gitmodules",
                "--get-regexp",
                r"^submodule\..*\.path$",
            ],
            root,
        )
        paths = set()
        if rc == 0:
            for line in out.splitlines():
                parts = line.split(None, 1)
                if len(parts) == 2:
                    paths.add(parts[1].strip().rstrip("/"))
        _SUBMODULE_CACHE[key] = paths
    return _SUBMODULE_CACHE[key]


def _is_submodule(root: Path, rel: str) -> bool:
    return rel.rstrip("/") in _submodule_paths(root)


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


@dataclass
class Check:
    name: str
    status: str  # ok | info | warn | block
    summary: str
    items: list[str] = field(default_factory=list)


@dataclass
class Report:
    harness: Harness
    root: Path
    since: datetime | None
    since_source: str
    checks: list[Check] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)
    files_changed: int = 0
    prs: list[dict] = field(default_factory=list)
    verdict: str = ""
    reason: str = ""

    def add(self, c: Check) -> None:
        self.checks.append(c)

    @property
    def blockers(self) -> list[Check]:
        return [c for c in self.checks if c.status == "block"]


def _touched_this_session(path: Path, since: datetime | None) -> bool:
    if since is None:
        return True
    mt = _mtime(path)
    return mt is None or mt >= since


def _in_scope(rel: str, scope: list[str] | None) -> bool:
    """True when `rel` is under one of the scope paths (or no scope given)."""
    if scope is None:
        return True
    if not scope:
        return False
    rel_n = rel.rstrip("/")
    for sp in scope:
        sp_n = sp.rstrip("/")
        if (
            sp_n == "."
            or rel_n == sp_n
            or rel_n.startswith(sp_n + "/")
            or sp_n.startswith(rel_n + "/")
        ):
            return True
    return False


def _dirty_entries(
    root: Path,
    since: datetime | None,
    scope: list[str] | None = None,
    *,
    ignore_submodules: bool = False,
) -> tuple[list[str], list[str], list[str], str | None]:
    """Classify `git status` entries: (this-session, older, submodules, error).

    With `scope`, only entries under those repo-relative paths can count as
    this session's; everything else is "older/other" regardless of mtime.
    This is the escape hatch for shared worktrees where parallel sessions
    share the same time window.
    """
    status_args = [
        "-c",
        "core.preloadIndex=false",
        "status",
        "--porcelain",
        "--untracked-files=normal",
        "-z",
    ]
    if ignore_submodules:
        status_args.append("--ignore-submodules=all")
    rc, out = git(status_args, root)
    if rc != 0:
        return [], [], [], out
    entries = [e for e in out.split("\0") if e]
    mine: list[str] = []
    others: list[str] = []
    submods: list[str] = []
    i = 0
    while i < len(entries):
        e = entries[i]
        code, rel = e[:2], e[3:]
        if code[0] == "R" or code[1] == "R":  # rename: next entry is the source
            i += 1
        i += 1
        if not ignore_submodules and _is_submodule(root, rel):
            submods.append(rel)
            continue
        label = f"{code.strip() or '??'} {rel}"
        # A staged index change (explicit `git add`) counts as "mine" regardless of
        # file mtime, because the staging act itself is the session-time touch.
        has_index_change = code[0] not in (" ", "?")
        if _in_scope(rel, scope) and (
            has_index_change or _touched_this_session(root / rel, since)
        ):
            mine.append(label)
        else:
            others.append(label)
    return mine, others, submods, None


def check_dirty(rep: Report, scope: list[str] | None = None) -> None:
    mine, others, submods, err = _dirty_entries(rep.root, rep.since, scope)
    if err is not None:
        rep.add(Check("uncommitted", "warn", "git status failed", [err]))
        return
    if mine:
        rep.add(
            Check(
                "uncommitted",
                "block",
                f"{len(mine)} uncommitted change(s) touched this session",
                mine[:40],
            )
        )
    else:
        rep.add(Check("uncommitted", "ok", "no uncommitted changes from this session"))
    if others:
        rep.add(
            Check(
                "uncommitted-other",
                "info",
                f"{len(others)} dirty path(s) not attributed to this session"
                + (" (outside --paths)" if scope else " (older / other sessions)"),
                others[:15],
            )
        )
    if submods:
        rep.add(Check("submodules", "info", "submodule pointer(s) differ", submods))


def check_commits(rep: Report, scope: list[str] | None = None) -> None:
    """Attribute commits to this session: by explicit --paths scope or by session tag.

    The time window only bounds the candidate pool. It never attributes a commit
    by itself, so a sibling's commit in a shared repo is not claimed. A known
    session id with no matching tag claims nothing outside --paths.
    """
    if rep.since is None:
        rep.add(
            Check(
                "commits", "info", "session start unknown — commit attribution skipped"
            )
        )
        return
    since_iso = rep.since.isoformat()
    rc, out = git(
        ["log", f"--since={since_iso}", "--format=%H%x1f%s%x1f%b%x1e"],
        rep.root,
    )
    if rc != 0:
        rep.add(Check("commits", "warn", "git log failed", [out]))
        return

    sid = rep.harness.session_id
    owned: list[tuple[str, str]] = []
    for r in out.split("\x1e"):
        parts = r.strip("\n").split("\x1f")
        if len(parts) < 2:
            continue
        sha, subject = parts[0].strip(), parts[1]
        body = parts[2] if len(parts) > 2 else ""
        tagged = sid is not None and bool(sid) and sid[:8] in body
        # Scoped ownership is determined from the actual first-parent diff below.
        # Path-limited git log can simplify away merges importing old work.
        is_owned = bool(scope) or tagged
        if is_owned:
            owned.append((sha, subject))
    # Count unique files across each owned commit's own diff (never the
    # oldest-to-newest span, which would include sibling commits in between).
    # --root covers the root commit; -z keeps filenames with spaces intact.
    # Merges count changes against the first parent, not every parent's history.
    files: set[str] = set()
    attributed: list[tuple[str, str]] = []
    for sha, subject in owned:
        rc, names = git(
            [
                "diff-tree",
                "--root",
                "--diff-merges=first-parent",
                "--no-commit-id",
                "--name-only",
                "-r",
                "-z",
                sha,
            ],
            rep.root,
        )
        if rc != 0:
            rep.add(Check("commits", "warn", "git diff-tree failed", [names]))
            return
        scoped_files = {n for n in names.split("\0") if n and _in_scope(n, scope)}
        if not scope or scoped_files:
            attributed.append((sha, subject))
            files.update(scoped_files)
    rep.commits = [f"{sha[:7]} {subject}" for sha, subject in attributed]
    rep.files_changed = len(files)
    rep.add(
        Check(
            "commits",
            "info",
            f"{len(attributed)} commit(s) attributed to this session"
            + (" (touching --paths)" if scope else ""),
            rep.commits[:20],
        )
    )


def _newest_commit_date(cwd: Path, rev_range: list[str]) -> datetime | None:
    rc, out = git(["log", *rev_range, "--format=%cI", "-n", "50"], cwd)
    if rc != 0:
        return None
    newest = None
    for line in out.splitlines():
        try:
            dt = datetime.fromisoformat(line.strip())
        except ValueError:
            continue
        if newest is None or dt > newest:
            newest = dt
    return newest


def check_unpushed(
    rep: Report, cwd: Path, label: str, scope: list[str] | None = None
) -> tuple[Check, datetime | None]:
    """Returns the check plus the newest unpushed commit date (None if nothing unpushed).

    With `scope`, only unpushed commits touching those paths block; the rest
    are listed as info (another session's commits in a shared worktree).
    """
    rc, up = git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], cwd)
    if rc != 0:
        base_args = ["rev-list", "--count", "HEAD", "--not", "--remotes"]
        scoped_args = [*base_args, "--", *scope] if scope else base_args
        rc2, cnt = git(scoped_args, cwd)
        n = int(cnt) if rc2 == 0 and cnt.isdigit() else 0
        if n:
            newest = _newest_commit_date(cwd, ["HEAD", "--not", "--remotes"])
            return (
                Check(
                    label,
                    "block",
                    f"branch has no upstream and {n} commit(s) not on any remote",
                    ["publish it: git push -u origin HEAD"],
                ),
                newest,
            )
        return Check(label, "ok", "no upstream, nothing unpublished"), None
    rc, out = git(["log", "@{u}..HEAD", "--format=%h %s"], cwd)
    lines = [ln for ln in out.splitlines() if ln.strip()] if rc == 0 else []
    if lines and scope:
        rc, scoped = git(["log", "@{u}..HEAD", "--format=%h %s", "--", *scope], cwd)
        mine = [ln for ln in scoped.splitlines() if ln.strip()] if rc == 0 else []
        if not mine:
            return (
                Check(
                    label,
                    "info",
                    f"{len(lines)} unpushed commit(s) on {up}, none touching --paths (other sessions)",
                    lines[:10],
                ),
                None,
            )
        lines = mine
    if lines:
        newest = _newest_commit_date(cwd, ["@{u}..HEAD"])
        return (
            Check(
                label, "block", f"{len(lines)} commit(s) not pushed to {up}", lines[:20]
            ),
            newest,
        )
    return Check(label, "ok", f"in sync with {up}"), None


def _inspect_worktree(rep: Report, wt: Path) -> tuple[str | None, str | None]:
    """Inspect one linked worktree, returning (blocked_msg, info_msg)."""
    if not wt.exists():
        return None, f"{wt} (missing on disk — `git worktree prune`)"
    # Display the checkout path, not a gitdir (submodule main checkouts list as .git/modules/...)
    rc, top = git(["rev-parse", "--show-toplevel"], wt)
    shown = top if rc == 0 and top else str(wt)
    mine, others, _, err = _dirty_entries(wt, rep.since, ignore_submodules=True)
    if err is not None:
        return None, f"{shown}: git status failed"
    unpushed, newest = check_unpushed(rep, wt, "worktree")
    unpushed_recent = unpushed.status == "block" and (
        rep.since is None or newest is None or newest >= rep.since
    )
    recent_problems: list[str] = []
    old_problems: list[str] = []
    if mine:
        recent_problems.append(f"{len(mine)} uncommitted change(s)")
    elif others:
        old_problems.append(f"{len(others)} uncommitted change(s)")
    if unpushed.status == "block":
        (recent_problems if unpushed_recent else old_problems).append(unpushed.summary)
    if recent_problems:
        return f"{shown}: {', '.join(recent_problems)}", None
    if old_problems:
        return None, f"{shown}: {', '.join(old_problems)} (older than this session)"
    return None, None


def check_worktrees(
    rep: Report, declared: list[Path] | None = None, footprint_given: bool = False
) -> None:
    """With a declared footprint (--paths), only declared worktrees can block."""
    declared_set = {d.resolve() for d in (declared or [])}
    rc, out = git(["worktree", "list", "--porcelain"], rep.root)
    if rc != 0:
        return
    paths: list[Path] = []
    for block in out.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("worktree "):
                p = Path(line[len("worktree ") :])
                if p.resolve() != rep.root.resolve():
                    paths.append(p)
    # An undeclared worktree can't block, so its state isn't worth the git calls.
    # Say that it wasn't looked at: it may be one the session forgot to declare.
    skipped = 0
    if footprint_given:
        inspected = [p for p in paths if p.resolve() in declared_set or not p.exists()]
        skipped = len(paths) - len(inspected)
        paths = inspected
    not_checked = f"{skipped} not in --paths, not checked"
    note = f" ({not_checked})" if skipped else ""
    with ThreadPoolExecutor(max_workers=2) as ex:
        results = list(ex.map(lambda wt: _inspect_worktree(rep, wt), paths))
    blocked = [b for b, _ in results if b is not None]
    infos = [info for _, info in results if info is not None]
    if blocked:
        rep.add(
            Check(
                "worktrees",
                "block",
                f"{len(blocked)} worktree(s) with unsaved work from this session{note}",
                blocked,
            )
        )
    elif infos:
        summary = f"other worktrees with leftover state{note}"
        rep.add(Check("worktrees", "info", summary, infos))
    elif paths:
        summary = f"{len(paths)} linked worktree(s), all clean{note}"
        rep.add(Check("worktrees", "ok", summary))
    elif skipped:
        rep.add(Check("worktrees", "info", f"linked worktrees: {not_checked}"))


def check_journal(rep: Report) -> None:
    jdir = rep.root / "journal"
    if not jdir.is_dir():
        return
    today = datetime.now().strftime("%Y-%m-%d")
    today_dir = jdir / today
    recent = []
    if today_dir.is_dir():
        for f in today_dir.glob("*.md"):
            if _touched_this_session(f, rep.since):
                recent.append(str(f.relative_to(rep.root)))
    did_work = bool(rep.commits) or any(
        c.name == "uncommitted" and c.status == "block" for c in rep.checks
    )
    if recent:
        rep.add(Check("journal", "ok", "journal entry written this session", recent))
    elif did_work:
        rep.add(
            Check(
                "journal",
                "block",
                f"work happened this session but no journal entry in journal/{today}/",
                [f"write journal/{today}/<session-file>.md before ending"],
            )
        )
    else:
        rep.add(
            Check("journal", "info", "no journal entry (no attributed work either)")
        )


PR_URL_RE = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)"
)


def pr_url(value: str) -> str:
    """argparse type for --pr: only a GitHub pull request URL is accepted."""
    value = value.strip()
    if not PR_URL_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"not a GitHub PR URL (https://github.com/OWNER/REPO/pull/NUMBER): {value!r}"
        )
    return value


def check_prs(rep: Report, urls: list[str], timeout: int = 20) -> None:
    """Check only the PRs this session declared with --pr. Nothing is inferred.

    Each declared URL is looked up on its own (no account or date search), so
    unrelated PRs are never listed. A failed or malformed lookup warns rather
    than allowing an unchecked declared PR to produce CLEAN_LIGHT.
    """
    declared = list(dict.fromkeys(urls))
    if not declared:
        rep.add(Check("prs", "info", "no session-owned PRs declared (use --pr URL)"))
        return
    if not shutil.which("gh"):
        rep.add(
            Check("prs", "warn", "gh not installed — declared PRs unchecked", declared)
        )
        return
    prs: list[dict] = []
    red: list[str] = []
    listing: list[str] = []
    failed: list[str] = []
    for url in declared:
        m = PR_URL_RE.fullmatch(url)
        if m is None:
            failed.append(f"{url}: not a GitHub PR URL")
            continue
        label = f"{m.group(1)}/{m.group(2)}#{int(m.group(3))}"
        try:
            p = subprocess.run(
                [
                    "gh",
                    "pr",
                    "view",
                    url,
                    "--json",
                    "url,title,number,headRefName",
                ],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            failed.append(f"{label}: gh pr view failed ({type(e).__name__})")
            continue
        if p.returncode != 0:
            failed.append(f"{label}: gh pr view failed (auth or not found?)")
            continue
        try:
            meta = json.loads(p.stdout or "{}")
        except json.JSONDecodeError:
            meta = None
        if not isinstance(meta, dict):
            failed.append(f"{label}: unexpected gh output")
            continue
        title = str(meta.get("title") or "")
        pr = {
            "url": url,
            "number": int(m.group(3)),
            "title": title,
            "headRefName": str(meta.get("headRefName") or ""),
        }
        prs.append(pr)
        listing.append(f"{label} {title} — {url}")
        try:
            c = subprocess.run(
                ["gh", "pr", "checks", url],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if c.returncode != 0 and "fail" in (c.stdout + c.stderr).lower():
                red.append(f"{label}: failing checks")
        except (OSError, subprocess.TimeoutExpired):
            pass
    rep.prs = prs
    if red:
        rep.add(
            Check(
                "prs",
                "warn",
                f"{len(red)} declared PR(s) with failing CI",
                red + listing + failed,
            )
        )
    elif prs:
        rep.add(
            Check(
                "prs",
                "warn" if failed else "info",
                f"{len(prs)} session-owned PR(s) declared"
                + (f", {len(failed)} lookup(s) failed" if failed else ""),
                listing + failed,
            )
        )
    else:
        rep.add(
            Check(
                "prs",
                "warn",
                f"could not look up {len(failed)} declared PR(s)",
                failed,
            )
        )


# --------------------------------------------------------------------------- #
# Verdict + rendering
# --------------------------------------------------------------------------- #


def decide(rep: Report, light_commits: int, light_files: int) -> None:
    if rep.blockers:
        rep.verdict = "BLOCKED"
        rep.reason = "; ".join(c.summary for c in rep.blockers)
        return
    substantial = (
        len(rep.commits) > light_commits
        or rep.files_changed > light_files
        or bool(rep.prs)
        or any(
            c.name == "worktrees" and c.status in ("warn", "block") for c in rep.checks
        )
        or any(c.status == "warn" for c in rep.checks)
    )
    if substantial:
        rep.verdict = "CLEAN_SUBSTANTIAL"
        rep.reason = (
            f"{len(rep.commits)} commit(s), {rep.files_changed} file(s), "
            f"{len(rep.prs)} PR(s) — worth a human look before closing"
        )
    else:
        rep.verdict = "CLEAN_LIGHT"
        rep.reason = f"{len(rep.commits)} commit(s), {rep.files_changed} file(s), nothing pending"


STATUS_ICON = {"ok": "✅", "info": "ℹ️ ", "warn": "⚠️ ", "block": "❌"}


def render(rep: Report) -> str:
    h = rep.harness
    lines = [
        f"# /end check — {rep.root}",
        f"harness: {h.name}" + (f" (pid {h.pid})" if h.pid else ""),
        f"session start: {rep.since.isoformat(timespec='seconds') if rep.since else 'unknown'}"
        f" [{rep.since_source}]",
        "",
    ]
    for c in rep.checks:
        lines.append(f"{STATUS_ICON.get(c.status, '•')} {c.name}: {c.summary}")
        for it in c.items:
            lines.append(f"      - {it}")
    lines.append("")
    lines.append(f"VERDICT: {rep.verdict} — {rep.reason}")
    if rep.verdict == "BLOCKED":
        lines.append("→ Do NOT wrap up. Fix the ❌ items, then re-run this check.")
    elif rep.verdict == "CLEAN_LIGHT":
        lines.append(
            "→ Write the closing summary, then exit the harness (scripts/end-exit.py)."
        )
    else:
        lines.append(
            "→ Write the closing summary + hand-off and STAY ALIVE for review."
        )
    return "\n".join(lines)


def to_json(rep: Report) -> dict:
    return {
        "root": str(rep.root),
        "harness": {
            "name": rep.harness.name,
            "pid": rep.harness.pid,
            "session_id": rep.harness.session_id,
            "started_at": rep.harness.started_at.isoformat()
            if rep.harness.started_at
            else None,
        },
        "since": rep.since.isoformat() if rep.since else None,
        "since_source": rep.since_source,
        "checks": [
            {"name": c.name, "status": c.status, "summary": c.summary, "items": c.items}
            for c in rep.checks
        ],
        "commits": rep.commits,
        "files_changed": rep.files_changed,
        "prs": rep.prs,
        "verdict": rep.verdict,
        "reason": rep.reason,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--workspace", type=Path, default=Path.cwd(), help="any path inside the repo"
    )
    ap.add_argument(
        "--since",
        help="session start: ISO-8601 or relative (90m, 2h). Default: harness process start",
    )
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--no-prs", action="store_true", help="skip the gh PR check")
    ap.add_argument(
        "--pr",
        action="append",
        type=pr_url,
        metavar="URL",
        help="a PR this session owns: https://github.com/OWNER/REPO/pull/NUMBER "
        "(repeatable). Only declared PRs are checked; nothing is inferred from the "
        "account or the time window",
    )
    ap.add_argument(
        "--paths",
        nargs="+",
        metavar="PATH",
        help="this session's footprint: repo-relative paths it touched and absolute paths of "
        "linked worktrees it created. Only dirt/commits under them and only declared "
        "worktrees can block (shared worktrees: parallel sessions share the time window)",
    )
    ap.add_argument(
        "--light-commits",
        type=int,
        default=2,
        help="max commits for CLEAN_LIGHT (default 2)",
    )
    ap.add_argument(
        "--light-files",
        type=int,
        default=10,
        help="max files changed for CLEAN_LIGHT (default 10)",
    )
    args = ap.parse_args(argv)

    root = repo_root(args.workspace)
    if root is None:
        print(
            f"error: {args.workspace} is not inside a git repository", file=sys.stderr
        )
        return 1

    harness = find_harness()
    if args.since:
        since, source = parse_since(args.since), "--since"
    elif harness.started_at:
        since, source = harness.started_at, f"{harness.name} process start"
    else:
        since, source = None, "unknown (all dirty files count as this session's)"

    rep = Report(harness=harness, root=root, since=since, since_source=source)
    scope: list[str] | None = None
    declared_worktrees: list[Path] = []
    if args.paths:
        scope = []
        for raw in args.paths:
            pth = Path(raw)
            if pth.is_absolute():
                try:
                    pth = pth.resolve().relative_to(root.resolve())
                except ValueError:
                    declared_worktrees.append(
                        pth
                    )  # a linked worktree this session owns
                    continue
            scope.append(pth.as_posix())
    check_dirty(rep, scope)
    check_commits(rep, scope)
    rep.add(check_unpushed(rep, root, "unpushed", scope)[0])
    check_worktrees(rep, declared_worktrees, footprint_given=bool(args.paths))
    check_journal(rep)
    if not args.no_prs:
        check_prs(rep, args.pr or [])
    decide(rep, args.light_commits, args.light_files)

    if args.json:
        print(json.dumps(to_json(rep), indent=2))
    else:
        print(render(rep))
    return 2 if rep.verdict == "BLOCKED" else 0


if __name__ == "__main__":
    sys.exit(main())
