#!/usr/bin/env python3
"""Detect divergence between the intended global git hooks and the active ones.

The failure this exists for: core.hooksPath pointed into the gptme-contrib
*working checkout*, so a `git checkout` in an unrelated session silently changed
the hooks for every session and timer on the container. Nothing failed loudly.
Pairs with install-global-hooks.sh, which records the manifest this reads.

Workspace overlays (session hook, publish policy, allowed repos) are checked
against the immutable workspace commit recorded at install. The workspace is
--workspace, else $WORKSPACE_DIR, else the git toplevel of the cwd; its optional
config/git/global-hooks.json names the overlay source paths.

Findings, worst first:
  CRITICAL  hooks are served from inside a git working tree (the original bug)
  CRITICAL  an installed hook's content no longer matches the manifest
  WARN      a hook is active but absent from the manifest
  WARN      the install is stale vs the contrib ref it came from (default origin/master)
  WARN      the install ref no longer resolves (then compared against origin/master)
  WARN      a pin is still in place (its fix is not on origin/master yet),
            or is no longer needed (it is)
  WARN      an active hook exists nowhere in git

Exit: 0 clean, 1 warnings, 2 critical.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

# Set by main(); module defaults let tests and importers point them elsewhere.
WORKSPACE_DIR: Path | None = None
CONTRIB_DIR = Path(__file__).resolve().parents[2]
WORKSPACE_CONFIG = "config/git/global-hooks.json"
DEFAULT_INSTALL_ROOT = Path.home() / ".local/share/git-hooks"
HOOKS_SUBDIR = "dotfiles/.config/git/hooks"
MASTER_REF = "origin/master"
SESSION_HOOK_DEST = f"{HOOKS_SUBDIR}/prepare-commit-msg"
PUBLISH_POLICY_DEST = "dotfiles/.config/git/direct-publish.json"
ALLOWED_REPOS_DEST = "dotfiles/.config/git/allowed-repos.conf"
# Manifest key -> (default workspace source path, installed path, label). The
# defaults match install-global-hooks.sh; the workspace config can override the
# source. Overlays are checked against their recorded commit, not contrib master.
DEFAULT_OVERLAYS = {
    "session_hook": (
        "scripts/git/prepare-commit-msg-session-trailer",
        SESSION_HOOK_DEST,
        "session hook",
    ),
    "publish_policy": (
        "config/git/direct-publish.json",
        PUBLISH_POLICY_DEST,
        "publish policy",
    ),
    "allowed_repos": (ALLOWED_REPOS_DEST, ALLOWED_REPOS_DEST, "allowed repos"),
}
# Hooks that must exist in the *active* hooksPath even if contrib's
# source tree does not ship them. Missing prepare-commit-msg silently
# zeros Git-Session-Id coverage (idea #1010, 0/3711 trailers in 7d).
EXPECTED_HOOKS = ("prepare-commit-msg",)
# Directories the installer extracts whole: a file added upstream under one of
# them is installable even though no manifest entry names it yet.
SOURCE_DIRS = (
    HOOKS_SUBDIR,
    "packages/gptme-coordination/src/gptme_coordination",
)
# Guards the hooks run by path; they are skipped silently when not executable.
EXECUTABLE_GUARDS = (
    "scripts/hooks/worktree-push-guard",
    "scripts/hooks/disarm_auto_merge.py",
)


def workspace_config_problem() -> str | None:
    """Why the workspace's overlay config cannot be used, or None if it is fine."""
    if WORKSPACE_DIR is None:
        return None
    config_path = WORKSPACE_DIR / WORKSPACE_CONFIG
    if not config_path.is_file():
        return None
    try:
        configured = (
            json.loads(config_path.read_text(encoding="utf-8")).get("overlays") or {}
        )
    except (OSError, ValueError, AttributeError) as exc:
        return f"{config_path} is unreadable or not a JSON object: {exc}"
    if not isinstance(configured, dict) or not all(
        isinstance(v, dict) for v in configured.values()
    ):
        return f"{config_path}: 'overlays' must map names to objects"
    return None


def overlays() -> dict[str, tuple[str, str, str]]:
    """Overlay table with source paths from the workspace config, if any.

    An unusable config falls back to the defaults; check() reports it as a finding.
    """
    table = dict(DEFAULT_OVERLAYS)
    if WORKSPACE_DIR is None or workspace_config_problem():
        return table
    config_path = WORKSPACE_DIR / WORKSPACE_CONFIG
    if not config_path.is_file():
        return table
    configured = (
        json.loads(config_path.read_text(encoding="utf-8")).get("overlays") or {}
    )
    for key, (default, dest, label) in DEFAULT_OVERLAYS.items():
        source = (configured.get(key) or {}).get("source") or default
        table[key] = (source if isinstance(source, str) else default, dest, label)
    return table


def missing_expected_hooks(hooks_dir: Path) -> list[str]:
    """Return expected hook names that are not files in *hooks_dir*."""
    return [name for name in EXPECTED_HOOKS if not (hooks_dir / name).is_file()]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(repo: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return out.stdout


def blob_sha256(repo: Path, spec: str) -> str | None:
    """sha256 of a blob's raw bytes, matching the installer's sha256sum.

    Decoding as text would translate CR bytes and crash on non-UTF-8 content.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "show", spec],
            capture_output=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return hashlib.sha256(out.stdout).hexdigest()


def enclosing_worktree(path: Path) -> Path | None:
    """Return the git working tree containing path, if any.

    Resolves symlinks first: the whole point is that the *physical* location
    may sit inside a repo even when the configured path looks inert.
    """
    resolved = path.resolve()
    for parent in [resolved, *resolved.parents]:
        if (parent / ".git").exists():
            # Only a repo that ignores the path is inert. Untracked, non-ignored
            # files are still removed by `git stash -u` / `git clean`, and
            # overwritten by `git checkout -f` onto a branch that tracks them.
            # Residual risk, accepted: an ignored path can still be overwritten by
            # `git checkout -f` onto a branch that tracks it. Flagging every
            # ignored path would make a $HOME dotfiles repo a permanent CRITICAL.
            # check-ignore exits 0 only for an ignored, untracked path; an error
            # (128) fails closed.
            ignored = subprocess.run(
                ["git", "-C", str(parent), "check-ignore", "-q", "--", str(resolved)],
                capture_output=True,
            )
            return None if ignored.returncode == 0 else parent
    return None


def overlay_provenance(manifest: dict, key: str) -> str | None:
    """Validate a workspace overlay against its committed source, never a working file."""
    source_path, dest, label = overlays()[key]
    overlay = manifest[key]
    if not isinstance(overlay, dict):
        return f"{label} provenance is malformed"
    if WORKSPACE_DIR is None:
        return f"{label} is installed but no workspace was given to verify it"
    if (overlay.get("source_repo"), overlay.get("source_path")) != (
        str(WORKSPACE_DIR),
        source_path,
    ):
        return f"{label} provenance does not name this workspace's configured source"
    sha = overlay.get("source_sha", "")
    if (
        not isinstance(sha, str)
        or len(sha) not in (40, 64)
        or any(c not in "0123456789abcdef" for c in sha)
    ):
        return f"{label} provenance has no immutable commit SHA"
    commit = git(WORKSPACE_DIR, "rev-parse", "--verify", f"{sha}^{{commit}}")
    if commit is None or commit.strip() != sha:
        return f"{label} source commit is unavailable: {sha}"
    blob_hash = blob_sha256(WORKSPACE_DIR, f"{sha}:{source_path}")
    if blob_hash is None:
        return f"{label} source is missing at {sha}:{source_path}"
    if blob_hash != manifest.get("files", {}).get(dest):
        return f"{label} manifest hash differs from the recorded immutable source"
    return None


def check(install_root: Path) -> tuple[list[tuple[str, str]], dict]:
    findings: list[tuple[str, str]] = []
    info: dict = {}

    configured = (
        git(Path.cwd(), "config", "--global", "--path", "--get", "core.hooksPath") or ""
    ).strip()
    info["core_hooksPath"] = configured
    if not configured:
        findings.append(
            ("CRITICAL", "core.hooksPath is unset — no global hooks are active")
        )
        return findings, info

    hooks_dir = Path(configured)
    if not hooks_dir.is_dir():
        findings.append(("CRITICAL", f"core.hooksPath does not exist: {configured}"))
        return findings, info

    if hooks_dir.resolve() != (install_root / HOOKS_SUBDIR).resolve():
        findings.append(
            (
                "CRITICAL",
                f"core.hooksPath names a different install than {install_root}",
            )
        )

    for name in missing_expected_hooks(hooks_dir):
        findings.append(
            (
                "WARN",
                f"expected hook {name} is missing from the active hooksPath — "
                f"repo-local .git/hooks/{name} is shadowed and Git-Session-Id "
                f"trailers go dark (idea #1010)",
            )
        )

    # 1. The root cause: hooks served out of a live working tree.
    # Check the whole install root too: the hooks import the package and guards
    # installed beside hooks_dir, so an enclosing repo that tracks those but
    # ignores hooks_dir still changes the fleet's hooks.
    wt = enclosing_worktree(hooks_dir) or enclosing_worktree(install_root)
    info["enclosing_worktree"] = str(wt) if wt else None
    if wt is not None:
        findings.append(
            (
                "CRITICAL",
                f"hooks are served from inside the git working tree {wt} — a checkout, "
                f"restore or stash there silently changes the fleet's hooks",
            )
        )

    # 2. The hooks' own path walk must still reach the guard.
    contrib_root = (hooks_dir / "../../../..").resolve()
    if not (contrib_root / "scripts/git/guard-mass-delete.sh").is_file():
        findings.append(
            (
                "CRITICAL",
                f"mass-delete guard unreachable: pre-push resolves its root to {contrib_root}, "
                f"which has no scripts/git/guard-mass-delete.sh (the lookup is -f guarded, "
                f"so the guard is skipped with no error)",
            )
        )
    push_guard = contrib_root / "scripts/hooks/worktree-push-guard"
    if not (push_guard.is_file() and os.access(push_guard, os.X_OK)):
        findings.append(
            (
                "WARN",
                f"worktree push guard unreachable: {contrib_root} has no "
                f"scripts/hooks/worktree-push-guard, so pushes skip branch claims "
                f"silently (reinstall with scripts/git/install-global-hooks.sh)",
            )
        )
    if not (hooks_dir / "../allowed-repos.conf").is_file():
        findings.append(
            ("WARN", "allowed-repos.conf unreachable from the active hooks dir")
        )

    manifest_path = install_root / "manifest.json"
    if not manifest_path.is_file():
        findings.append(
            (
                "WARN",
                f"no manifest at {manifest_path} — the active hooks were not installed by "
                f"install-global-hooks.sh, so their intended content is unknown",
            )
        )
        return findings, info

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        findings.append(("CRITICAL", f"cannot read install manifest: {exc}"))
        return findings, info
    if not isinstance(manifest, dict):
        findings.append(("CRITICAL", "install manifest is not a JSON object"))
        return findings, info
    info["manifest"] = {
        k: manifest.get(k)
        for k in (
            "source_ref",
            "source_sha",
            "installed_at",
            "pins",
            "unversioned",
            "session_hook",
            "publish_policy",
            "allowed_repos",
        )
    }

    # 3. Tampering: installed content vs what we recorded installing.
    for rel, expected in manifest.get("files", {}).items():
        f = install_root / rel
        if any((install_root / d).is_symlink() for d in [*Path(rel).parents][:-1]):
            findings.append(
                (
                    "CRITICAL",
                    f"a directory above an installed file is a symlink: {rel}",
                )
            )
        elif f.is_symlink():
            findings.append(
                (
                    "CRITICAL",
                    f"installed file is a symlink, so its content is not the hashed "
                    f"install: {rel}",
                )
            )
        elif not f.is_file():
            findings.append(("CRITICAL", f"installed file is missing: {rel}"))
        elif (
            rel.startswith(HOOKS_SUBDIR + "/") or rel in EXECUTABLE_GUARDS
        ) and not os.access(f, os.X_OK):
            findings.append(("CRITICAL", f"installed hook is not executable: {rel}"))
        elif sha256(f) != expected:
            findings.append(
                ("CRITICAL", f"installed file modified since install: {rel}")
            )

    # Machine-local identity policy is not a contrib blob. Compare its source
    # separately while still checking the installed bytes against the manifest.
    identities_dest = "dotfiles/.config/git/allowed-identities.conf"
    local_identities = Path.home() / ".config/git/allowed-identities.conf"
    machine_local = manifest.get("machine_local", {})
    if local_identities.is_file() and identities_dest not in machine_local:
        findings.append(
            ("WARN", "machine-local allowed-identities.conf was not installed")
        )
    for rel, source in machine_local.items():
        local = Path(source)
        if not local.is_file() or sha256(local) != manifest.get("files", {}).get(rel):
            findings.append(
                (
                    "WARN",
                    f"machine-local config changed: {source} — re-run the installer",
                )
            )

    # 4. Active hooks the manifest never recorded.
    known = {
        Path(r).name for r in manifest.get("files", {}) if r.startswith(HOOKS_SUBDIR)
    }
    for live in sorted(p for p in hooks_dir.iterdir() if p.is_file()):
        if live.name not in known:
            findings.append(("WARN", f"active hook not in the manifest: {live.name}"))

    # 5. Staleness vs upstream, per file — a bumped submodule is not enough.
    raw_pins = manifest.get("pins") or []
    pins = [p for p in raw_pins if isinstance(p, str) and "=" in p]
    if not isinstance(raw_pins, list) or len(pins) != len(raw_pins):
        findings.append(("CRITICAL", "install manifest has malformed pins"))
    pinned = {p.split("=", 1)[0] for p in pins}
    unversioned = set(manifest.get("unversioned", []))
    overlay_dests = set()
    config_problem = workspace_config_problem()
    if config_problem:
        findings.append(("WARN", f"workspace overlay config ignored: {config_problem}"))
    table = overlays()
    for key, (_, dest, _) in table.items():
        if key in manifest:
            overlay_dests.add(dest)
            problem = overlay_provenance(manifest, key)
            if problem:
                findings.append(("WARN", problem))
    # A workspace's committed allowlist is the policy; contrib ships a template.
    committed_allowlist = (
        blob_sha256(WORKSPACE_DIR, f"HEAD:{table['allowed_repos'][0]}")
        if WORKSPACE_DIR is not None
        else None
    )
    installed_allowlist = manifest.get("files", {}).get(ALLOWED_REPOS_DEST)
    if (
        committed_allowlist is not None
        and installed_allowlist is not None
        and committed_allowlist != installed_allowlist
    ):
        findings.append(
            (
                "WARN",
                "installed allowed-repos.conf differs from the workspace's committed list — "
                "reinstall with install-global-hooks.sh --allowed-repos-ref HEAD",
            )
        )
    # Compare against the ref the install came from, not always master. A
    # value git would parse as an option falls back to the default, as does a
    # ref that no longer resolves (a deleted install branch): otherwise every
    # installed file would read as removed upstream.
    source_ref = manifest.get("source_ref")
    if not isinstance(source_ref, str) or not source_ref or source_ref.startswith("-"):
        source_ref = MASTER_REF
    elif source_ref != MASTER_REF and not git(
        CONTRIB_DIR, "rev-parse", "--verify", "--quiet", f"{source_ref}^{{commit}}"
    ):
        findings.append(
            (
                "WARN",
                f"install source ref {source_ref} no longer resolves in contrib — "
                f"comparing against {MASTER_REF}; re-run the installer",
            )
        )
        source_ref = MASTER_REF
    for rel, installed_hash in manifest.get("files", {}).items():
        if rel in overlay_dests or rel in machine_local:
            continue
        if rel in pinned or Path(rel).name in unversioned:
            continue
        blob_hash = blob_sha256(CONTRIB_DIR, f"{source_ref}:{rel}")
        if blob_hash is None:
            findings.append(
                (
                    "WARN",
                    f"{rel} is installed but no longer exists on contrib {source_ref}",
                )
            )
            continue
        if blob_hash != installed_hash:
            findings.append(
                (
                    "WARN",
                    f"stale vs contrib {source_ref}: {rel} — re-run the installer",
                )
            )

    # Additions: the loop above only visits files already recorded, so a hook or
    # module that upstream added since the install would otherwise pass clean.
    installed_files = manifest.get("files", {})
    for source_dir in SOURCE_DIRS:
        listing = subprocess.run(
            [
                "git",
                "-C",
                str(CONTRIB_DIR),
                "ls-tree",
                "-r",
                "-z",
                "--name-only",
                source_ref,
                "--",
                source_dir,
            ],
            capture_output=True,
            text=True,
            errors="surrogateescape",
        )
        if listing.returncode != 0:
            continue
        for rel in filter(None, listing.stdout.split("\0")):
            if rel not in installed_files and rel not in overlay_dests:
                findings.append(
                    (
                        "WARN",
                        f"added on contrib {source_ref} but not installed: {rel} — re-run the installer",
                    )
                )

    # 6. Deviations we chose, which should not become permanent. A pin waits
    # for its fix to land upstream, so it is checked against master, never the
    # install ref: a tag or SHA install would otherwise keep every pin forever.
    for pin in pins:
        rel, ref = pin.split("=", 1)
        blob_hash = blob_sha256(CONTRIB_DIR, f"{MASTER_REF}:{rel}")
        installed = manifest["files"].get(rel)
        if blob_hash is not None and blob_hash == installed:
            findings.append(
                (
                    "WARN",
                    f"pin no longer needed — {MASTER_REF} now matches: {rel} (drop --pin {pin}"
                    + (
                        ")"
                        if source_ref == MASTER_REF
                        else f" and reinstall from {MASTER_REF}, not {source_ref}: "
                        f"{source_ref} lacks the fix, so reinstalling from it reverts the hook)"
                    ),
                )
            )
        else:
            findings.append(
                (
                    "WARN",
                    f"pinned to unmerged {ref}: {rel} — remove once it lands on master",
                )
            )

    for name in manifest.get("unversioned", []):
        findings.append(
            (
                "WARN",
                f"active hook exists nowhere in git: {name} — commit it to gptme-contrib "
                f"or it will be lost on the next clean install",
            )
        )

    return findings, info


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--install-root", type=Path, default=DEFAULT_INSTALL_ROOT)
    ap.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="workspace that owns the overlays (default: $WORKSPACE_DIR, else the cwd's git toplevel)",
    )
    ap.add_argument(
        "--contrib-dir",
        type=Path,
        default=None,
        help="gptme-contrib repo to compare against (default: $CONTRIB_DIR, else this script's repo)",
    )
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    global WORKSPACE_DIR, CONTRIB_DIR
    workspace = args.workspace or os.environ.get("WORKSPACE_DIR")
    if workspace is None:
        toplevel = git(Path.cwd(), "rev-parse", "--show-toplevel")
        workspace = toplevel.strip() if toplevel else None
    if workspace:
        toplevel = git(Path(workspace), "rev-parse", "--show-toplevel")
        if not toplevel:
            ap.error(f"workspace is not a git repo: {workspace}")
        WORKSPACE_DIR = Path(toplevel.strip()).resolve()
    else:
        WORKSPACE_DIR = None
    contrib = args.contrib_dir or os.environ.get("CONTRIB_DIR")
    if contrib:
        CONTRIB_DIR = Path(contrib).resolve()

    try:
        findings, info = check(args.install_root)
    except Exception as exc:  # exit 1 means "warnings"; a crash must not read as that
        findings = [("CRITICAL", f"drift check crashed: {type(exc).__name__}: {exc}")]
        info = {}
    critical = [f for f in findings if f[0] == "CRITICAL"]

    if args.json:
        print(
            json.dumps(
                {
                    "ok": not findings,
                    "critical": len(critical),
                    "warnings": len(findings) - len(critical),
                    "findings": [
                        {"level": lvl, "message": msg} for lvl, msg in findings
                    ],
                    "info": info,
                },
                indent=2,
            )
        )
    elif not findings:
        print(f"✓ global git hooks clean — {info.get('core_hooksPath')}")
        m = info.get("manifest", {})
        if m:
            print(
                f"  installed from {m.get('source_ref')} @ {str(m.get('source_sha'))[:12]} on {m.get('installed_at')}"
            )
            for key, (_, _, label) in overlays().items():
                overlay = m.get(key)
                if overlay:
                    print(
                        f"  {label} from {overlay['source_repo']} "
                        f"@ {overlay['source_sha']}:{overlay['source_path']}"
                    )
    else:
        print(
            f"global git hooks: {len(critical)} critical, {len(findings) - len(critical)} warning(s)"
        )
        print(f"  core.hooksPath = {info.get('core_hooksPath')}")
        for lvl, msg in sorted(findings, key=lambda f: f[0] != "CRITICAL"):
            print(f"  [{lvl}] {msg}")

    return 2 if critical else (1 if findings else 0)


if __name__ == "__main__":
    sys.exit(main())
