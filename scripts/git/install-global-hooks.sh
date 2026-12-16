#!/usr/bin/env bash
# Install the fleet's global git hooks into a stable, non-git location.
#
# Why: core.hooksPath used to point (via symlink) into the gptme-contrib
# *working checkout*, so the globally-active hooks were whatever a concurrent
# session happened to have on disk. A `git checkout` in that repo silently
# changed the hooks for every session and every timer on the container.
#
# This installs from a git *ref* (never the working tree) into
#   $INSTALL_ROOT/dotfiles/.config/git/hooks
# The depth is deliberate: pre-push locates the mass-delete guard with
#   "$SCRIPT_DIR/../../../.."  ->  $INSTALL_ROOT
# and allowed-repos.conf with
#   "$SCRIPT_DIR/../allowed-repos.conf"
# Flattening the layout silently disables the guard (the lookup is `-f`-guarded).
#
# Usage:
#   install-global-hooks.sh [--from-ref REF] [--install-root DIR]
#                           [--workspace DIR] [--ref-namespace NS]
#                           [--pin PATH=REF]... [--session-hook-ref REF]
#                           [--drop-session-hook] [--publish-policy-ref REF]
#                           [--allowed-repos-ref REF]
#                           [--drop-pins] [--activate] [--dry-run]
#
#   --from-ref REF     Source ref in gptme-contrib (default: origin/master).
#                      The contrib repo is $CONTRIB_DIR, else this script's own
#                      repo. Run the installer itself from a ref too, e.g.
#                      git -C "$CONTRIB_DIR" show REF:scripts/git/install-global-hooks.sh
#                      to a temp file: running it from a working checkout brings
#                      back the volatility this script exists to remove.
#   --workspace DIR    The agent workspace that owns the overlays below
#                      (default: $WORKSPACE_DIR, else the git toplevel of the cwd).
#                      Only needed when an overlay is requested or recorded.
#                      Optional DIR/config/git/global-hooks.json chooses overlay
#                      source paths and the ref namespace:
#                        {"ref_namespace": "refs/agent-hooks",
#                         "overlays": {"session_hook": {"source": PATH},
#                                      "publish_policy": {"source": PATH},
#                                      "allowed_repos": {"source": PATH}}}
#                      Validators stay in this script, keyed by overlay kind.
#   --ref-namespace NS Retention refs for installed overlay commits
#                      (default: config ref_namespace, else refs/agent-hooks)
#   --pin PATH=REF     Take one path from a different ref (for a fix that is
#                      merged-pending). Recorded in the manifest as a tracked
#                      deviation so the drift check can nag about it.
#   --drop-pins        Allow a reinstall to discard recorded pins. Without it, a
#                      reinstall that does not re-pass every recorded --pin path
#                      is refused: a pin can be the only copy of a live guard.
#   --session-hook-ref REF  Overlay the workspace's session hook from a committed ref.
#                      Reinstalls preserve its recorded SHA unless overridden
#                      or --drop-session-hook is passed.
#   --drop-session-hook  Do not overlay prepare-commit-msg; contrib's copy is
#                      the live hook. Clears a previously recorded session_hook
#                      from the new manifest. Incompatible with --session-hook-ref.
#   --publish-policy-ref REF  Overlay the workspace's direct-publish.json (the path-scoped
#                      editorial exception read by contrib's hooks) from a
#                      committed ref. Preserved on reinstall like the session hook.
#   --allowed-repos-ref REF  Overlay the workspace's allowed-repos.conf (repos where direct
#                      master commits are allowed) from a committed ref, replacing
#                      contrib's template list. Preserved on reinstall.
#   --activate         Point git config --global core.hooksPath at the install
#   --dry-run          Report what would change, write nothing
set -euo pipefail

WORKSPACE_DIR="${WORKSPACE_DIR:-}"
REF_NAMESPACE=""
INSTALL_ROOT="${INSTALL_ROOT:-$HOME/.local/share/git-hooks}"
FROM_REF="origin/master"
ACTIVATE=0
DRY_RUN=0
PINS=()
SESSION_HOOK_REF=""
DROP_SESSION_HOOK=0
DROP_PINS=0
SESSION_HOOK_PATH="scripts/git/prepare-commit-msg-session-trailer"
SESSION_HOOK_DEST="dotfiles/.config/git/hooks/prepare-commit-msg"
PUBLISH_POLICY_REF=""
PUBLISH_POLICY_PATH="config/git/direct-publish.json"
PUBLISH_POLICY_DEST="dotfiles/.config/git/direct-publish.json"
ALLOWED_REPOS_REF=""
# Default workspace source equals the install path: a workspace whose ~/.config
# is its own dotfiles/.config keeps the list at the same relative path.
ALLOWED_REPOS_PATH="dotfiles/.config/git/allowed-repos.conf"
ALLOWED_REPOS_DEST="dotfiles/.config/git/allowed-repos.conf"
IDENTITIES_DEST="dotfiles/.config/git/allowed-identities.conf"
# This file is deliberately gitignored and belongs to the installing machine.
IDENTITIES_SOURCE="$HOME/.config/git/allowed-identities.conf"

# Paths taken from the source ref, relative to the contrib repo root.
# Keep the guard script here: pre-push falls back to it outside our repos.
# The worktree push guard needs its stdlib-only package beside it: the guard
# imports it from <root>/packages/gptme-coordination/src and fails open
# (silently) when it is missing.
SOURCE_PATHS=(
    "dotfiles/.config/git/hooks"
    "dotfiles/.config/git/allowed-repos.conf"
    "scripts/git/guard-mass-delete.sh"
    "scripts/git/direct-publish-policy.py"
    "scripts/hooks/worktree-push-guard"
    # pre-push passes silently without it, leaving armed gptme PRs exposed.
    "scripts/hooks/disarm_auto_merge.py"
    "packages/gptme-coordination/src/gptme_coordination"
)
HOOKS_SUBDIR="dotfiles/.config/git/hooks"

while [ $# -gt 0 ]; do
    case "$1" in
        --from-ref) FROM_REF="$2"; shift 2 ;;
        --workspace) WORKSPACE_DIR="${2:?--workspace requires DIR}"; shift 2 ;;
        --ref-namespace) REF_NAMESPACE="${2:?--ref-namespace requires NS}"; shift 2 ;;
        --install-root) INSTALL_ROOT="$2"; shift 2 ;;
        --pin) PINS+=("$2"); shift 2 ;;
        --session-hook-ref) SESSION_HOOK_REF="${2:?--session-hook-ref requires REF}"; shift 2 ;;
        --drop-session-hook) DROP_SESSION_HOOK=1; shift ;;
        --drop-pins) DROP_PINS=1; shift ;;
        --publish-policy-ref) PUBLISH_POLICY_REF="${2:?--publish-policy-ref requires REF}"; shift 2 ;;
        --activate) ACTIVATE=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        --allowed-repos-ref) ALLOWED_REPOS_REF="${2:?--allowed-repos-ref requires REF}"; shift 2 ;;
        -h|--help) sed -n '2,/^set -euo pipefail$/p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

# Absolute and lexically normal (symlinks kept): the walk-up check compares the
# hooks' logical `cd ../../../..` against this path literally.
INSTALL_ROOT="$(python3 -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$INSTALL_ROOT")"

log() { printf '%s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

# Keep recorded-overlay reads, the tree exchange and retention refs in one
# transaction across installers. The lock lives beside (not inside) the tree.
mkdir -p "$(dirname "$INSTALL_ROOT")"
exec 9>"$INSTALL_ROOT.lock"
flock -n 9 || die "another installer holds $INSTALL_ROOT.lock (requires flock; macOS: brew install flock)"

if [ -z "${CONTRIB_DIR:-}" ]; then
    CONTRIB_DIR="$(git -C "$(dirname "$(realpath "$0")")" rev-parse --show-toplevel 2>/dev/null)" \
        || die "cannot find the gptme-contrib repo: set CONTRIB_DIR"
fi
# .git is a file, not a directory, in a submodule checkout.
[ -e "$CONTRIB_DIR/.git" ] || die "not a git repo: $CONTRIB_DIR"
if [ -z "$WORKSPACE_DIR" ]; then
    WORKSPACE_DIR="$(git rev-parse --show-toplevel 2>/dev/null || true)"
fi
if [ -n "$WORKSPACE_DIR" ]; then
    WORKSPACE_DIR="$(git -C "$WORKSPACE_DIR" rev-parse --show-toplevel)" \
        || die "--workspace is not a git repo: $WORKSPACE_DIR"
fi

# Overlay source paths and the ref namespace come from the workspace config, so
# the code holds no agent-specific path. Destinations are fixed by the hooks.
WORKSPACE_CONFIG="${WORKSPACE_DIR:+$WORKSPACE_DIR/config/git/global-hooks.json}"
if [ -n "$WORKSPACE_CONFIG" ] && [ -f "$WORKSPACE_CONFIG" ]; then
    config_values="$(python3 - "$WORKSPACE_CONFIG" <<'PY'
import json
import sys

config = json.load(open(sys.argv[1]))
if not isinstance(config, dict):
    raise SystemExit("config must be a JSON object")
overlays = config.get("overlays") or {}
unknown = set(overlays) - {"session_hook", "publish_policy", "allowed_repos"}
if unknown:
    raise SystemExit(f"unknown overlay kind(s): {sorted(unknown)}")
values = [config.get("ref_namespace", "")]
for kind in ("session_hook", "publish_policy", "allowed_repos"):
    values.append((overlays.get(kind) or {}).get("source", ""))
for value in values:
    if not isinstance(value, str) or "\n" in value or value.startswith("/") or ".." in value.split("/"):
        raise SystemExit(f"invalid config value: {value!r}")
# Trailing sentinel: $(...) would strip empty last values and read would hit EOF.
print("\n".join([*values, "."]))
PY
)" || die "invalid $WORKSPACE_CONFIG"
    {
        read -r cfg_ns; read -r cfg_session; read -r cfg_policy; read -r cfg_allowed
    } <<< "$config_values"
    [ -n "$REF_NAMESPACE" ] || REF_NAMESPACE="$cfg_ns"
    [ -z "$cfg_session" ] || SESSION_HOOK_PATH="$cfg_session"
    [ -z "$cfg_policy" ] || PUBLISH_POLICY_PATH="$cfg_policy"
    [ -z "$cfg_allowed" ] || ALLOWED_REPOS_PATH="$cfg_allowed"
fi
REF_NAMESPACE="${REF_NAMESPACE:-refs/agent-hooks}"
case "$REF_NAMESPACE" in
    refs/*) git check-ref-format "$REF_NAMESPACE/x" || die "invalid ref namespace: $REF_NAMESPACE" ;;
    *) die "ref namespace must start with refs/: $REF_NAMESPACE" ;;
esac
git -C "$CONTRIB_DIR" rev-parse --verify --quiet "$FROM_REF^{commit}" >/dev/null \
    || die "no such ref in $CONTRIB_DIR: $FROM_REF"
SOURCE_SHA="$(git -C "$CONTRIB_DIR" rev-parse "$FROM_REF")"

[ "$DROP_SESSION_HOOK" -eq 0 ] || [ -z "$SESSION_HOOK_REF" ] \
    || die "cannot combine --drop-session-hook with --session-hook-ref"

# Keep the tracked workspace overlays across upgrades and repair reinstalls. Resolve
# refs once, before staging, so an advancing branch cannot change the payload.
# --drop-session-hook skips restore so contrib's prepare-commit-msg stays live.
recorded_overlay_sha() {  # KEY SOURCE_PATH LABEL
    python3 - "$INSTALL_ROOT/manifest.json" "$1" "$3" "$WORKSPACE_DIR" "$2" <<'PY'
import json
import sys

manifest = json.load(open(sys.argv[1]))
key, label = sys.argv[2], sys.argv[3]
overlay = manifest.get(key)
if overlay is not None:
    if (overlay.get("source_repo"), overlay.get("source_path")) != tuple(sys.argv[4:]):
        raise SystemExit(f"recorded {label} must come from this workspace and its configured source path")
    sha = overlay.get("source_sha", "")
    if len(sha) not in (40, 64) or any(c not in "0123456789abcdef" for c in sha):
        raise SystemExit(f"recorded {label} has no immutable commit SHA")
    print(sha)
PY
}
# A pinned file can carry a guard that exists on no source ref. Reinstalling
# from --from-ref alone would silently replace it, and the drift watch would then
# snapshot the unguarded copy as known-good.
if [ -f "$INSTALL_ROOT/manifest.json" ] && [ "$DROP_PINS" -eq 0 ]; then
    recorded_pins=$(python3 -c 'import json, sys; print("\n".join(json.load(open(sys.argv[1])).get("pins") or []))' \
        "$INSTALL_ROOT/manifest.json") || die "cannot read recorded pins from $INSTALL_ROOT/manifest.json"
    while IFS= read -r recorded; do
        [ -n "$recorded" ] || continue
        kept=0
        for pin in "${PINS[@]+"${PINS[@]}"}"; do
            [ "${pin%%=*}" != "${recorded%%=*}" ] || kept=1
        done
        [ "$kept" -eq 1 ] \
            || die "reinstall would drop recorded pin $recorded — re-pass it with --pin, or pass --drop-pins if the replacement is verified"
    done <<< "$recorded_pins"
fi
# Dropping deletes the retention ref $REF_NAMESPACE/session-trailer in
# WORKSPACE_DIR: both must match the recorded overlay, or the real ref is orphaned.
if [ -f "$INSTALL_ROOT/manifest.json" ] && [ "$DROP_SESSION_HOOK" -eq 1 ]; then
    recorded=$(python3 -c 'import json, sys
hook = json.load(open(sys.argv[1])).get("session_hook") or {}
print(hook.get("source_repo", ""))
print(hook.get("ref_namespace", ""))' "$INSTALL_ROOT/manifest.json") \
        || die "cannot read the recorded session hook from $INSTALL_ROOT/manifest.json"
    # Manifests written before ref_namespace was recorded print one line; the
    # second read then hits EOF, which must not trip set -e.
    { IFS= read -r recorded_repo || true; IFS= read -r recorded_ns || true; } <<< "$recorded"
    [ -z "$recorded_repo" ] || [ "$recorded_repo" = "$WORKSPACE_DIR" ] \
        || die "recorded session hook comes from $recorded_repo, not ${WORKSPACE_DIR:-(no workspace)}: pass --workspace $recorded_repo"
    [ -z "$recorded_ns" ] || [ "$recorded_ns" = "$REF_NAMESPACE" ] \
        || die "recorded session hook retention ref is under $recorded_ns, not $REF_NAMESPACE: pass --ref-namespace $recorded_ns"
fi
if [ -f "$INSTALL_ROOT/manifest.json" ]; then
    if [ "$DROP_SESSION_HOOK" -eq 0 ] && [ -z "$SESSION_HOOK_REF" ]; then
        SESSION_HOOK_REF=$(recorded_overlay_sha session_hook "$SESSION_HOOK_PATH" "session hook")
    fi
    if [ -z "$PUBLISH_POLICY_REF" ]; then
        PUBLISH_POLICY_REF=$(recorded_overlay_sha publish_policy "$PUBLISH_POLICY_PATH" "publish policy")
    fi
    if [ -z "$ALLOWED_REPOS_REF" ]; then
        ALLOWED_REPOS_REF=$(recorded_overlay_sha allowed_repos "$ALLOWED_REPOS_PATH" "allowed repos")
    fi
fi
if [ -n "$SESSION_HOOK_REF$PUBLISH_POLICY_REF$ALLOWED_REPOS_REF" ] && [ -z "$WORKSPACE_DIR" ]; then
    die "an overlay needs a workspace: pass --workspace DIR"
fi
SESSION_HOOK_SHA=""
if [ -n "$SESSION_HOOK_REF" ]; then
    SESSION_HOOK_SHA="$(git -C "$WORKSPACE_DIR" rev-parse --verify --end-of-options "$SESSION_HOOK_REF^{commit}")" \
        || die "no such session hook commit: $SESSION_HOOK_REF"
    [ "$(git -C "$WORKSPACE_DIR" ls-tree "$SESSION_HOOK_SHA" -- "$SESSION_HOOK_PATH" | awk '{print $1}')" = "100755" ] \
        || die "session hook must be a committed executable file: $SESSION_HOOK_PATH"
    for pin in "${PINS[@]+"${PINS[@]}"}"; do
        [ "${pin%%=*}" != "$SESSION_HOOK_DEST" ] \
            || die "cannot combine a session hook overlay with a pin for $SESSION_HOOK_DEST"
    done
fi
PUBLISH_POLICY_SHA=""
if [ -n "$PUBLISH_POLICY_REF" ]; then
    PUBLISH_POLICY_SHA="$(git -C "$WORKSPACE_DIR" rev-parse --verify --end-of-options "$PUBLISH_POLICY_REF^{commit}")" \
        || die "no such publish policy commit: $PUBLISH_POLICY_REF"
    [ "$(git -C "$WORKSPACE_DIR" ls-tree "$PUBLISH_POLICY_SHA" -- "$PUBLISH_POLICY_PATH" | awk '{print $1}')" = "100644" ] \
        || die "publish policy must be a committed regular file: $PUBLISH_POLICY_PATH"
    git -C "$WORKSPACE_DIR" show "$PUBLISH_POLICY_SHA:$PUBLISH_POLICY_PATH" \
        | python3 -c 'import json, sys; c = json.load(sys.stdin); assert isinstance(c.get("repositories"), list)' \
        || die "publish policy is not a direct-publish.json with a repositories list"
    for pin in "${PINS[@]+"${PINS[@]}"}"; do
        [ "${pin%%=*}" != "$PUBLISH_POLICY_DEST" ] \
            || die "cannot combine a publish policy overlay with a pin for $PUBLISH_POLICY_DEST"
    done
fi
ALLOWED_REPOS_SHA=""
if [ -n "$ALLOWED_REPOS_REF" ]; then
    ALLOWED_REPOS_SHA="$(git -C "$WORKSPACE_DIR" rev-parse --verify --end-of-options "$ALLOWED_REPOS_REF^{commit}")" \
        || die "no such allowed repos commit: $ALLOWED_REPOS_REF"
    case "$(git -C "$WORKSPACE_DIR" ls-tree "$ALLOWED_REPOS_SHA" -- "$ALLOWED_REPOS_PATH" | awk '{print $1}')" in
        100644|100755) ;;
        *) die "allowed repos must be a committed regular file: $ALLOWED_REPOS_PATH" ;;
    esac
    # The hooks source this file and fail closed on an empty list; refuse to
    # install one that would block every direct commit (or stop the hook early).
    # Judge by output, not exit status: an `exit 0` in the file must not pass.
    allowed_count="$(git -C "$WORKSPACE_DIR" show "$ALLOWED_REPOS_SHA:$ALLOWED_REPOS_PATH" \
        | bash -c 'set +e; source /dev/stdin; echo "${#ALLOWED_PATTERNS[@]}"' 2>/dev/null || true)"
    [ "${allowed_count:-0}" -gt 0 ] 2>/dev/null \
        || die "allowed repos is not an allowed-repos.conf with a non-empty ALLOWED_PATTERNS"
    for pin in "${PINS[@]+"${PINS[@]}"}"; do
        [ "${pin%%=*}" != "$ALLOWED_REPOS_DEST" ] \
            || die "cannot combine an allowed repos overlay with a pin for $ALLOWED_REPOS_DEST"
    done
fi

# The currently-active hooks, so we can detect hooks that exist only on disk.
ACTIVE_HOOKS_DIR="$(git config --global --path --get core.hooksPath || true)"

STAGE="$(mktemp -d "${TMPDIR:-/tmp}/global-hooks-install.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT

# --- 1. Extract the source ref into a staging tree (never the working tree) ---
for p in "${SOURCE_PATHS[@]}"; do
    git -C "$CONTRIB_DIR" rev-parse --verify --quiet "$SOURCE_SHA:$p" >/dev/null \
        || die "$FROM_REF ($SOURCE_SHA) does not contain $p"
    mkdir -p "$STAGE/$(dirname "$p")"
    git -C "$CONTRIB_DIR" archive "$SOURCE_SHA" "$p" | tar -x -C "$STAGE"
done

# A symlink extracted from the source would make every redirection below (pins,
# overlays, config copies) write through it to a file outside the staging tree,
# and a later failure cannot undo that. Refuse before any write.
link="$(find "$STAGE" -type l -print -quit)"
[ -z "$link" ] || die "source tree contains a symlink: ${link#"$STAGE"/}"

# --- 2. Apply explicit pins (a fix that is not on the source ref yet) ---
for pin in "${PINS[@]+"${PINS[@]}"}"; do
    pin_path="${pin%%=*}"
    pin_ref="${pin#*=}"
    [ "$pin_path" != "$pin" ] || die "--pin needs PATH=REF, got: $pin"
    # Resolve once: a ref that advances between show and ls-tree would pair
    # one commit's bytes with another commit's mode.
    pin_sha="$(git -C "$CONTRIB_DIR" rev-parse --verify --quiet --end-of-options "$pin_ref^{commit}")" \
        || die "no such pin ref: $pin_ref"
    git -C "$CONTRIB_DIR" rev-parse --verify --quiet "$pin_sha:$pin_path" >/dev/null \
        || die "pin ref $pin_ref has no $pin_path"
    mkdir -p "$STAGE/$(dirname "$pin_path")"
    git -C "$CONTRIB_DIR" show "$pin_sha:$pin_path" > "$STAGE/$pin_path"
    # git show drops the mode, and the redirection keeps the extracted file's
    # bits: apply the pinned blob's mode explicitly in both directions.
    mode="$(git -C "$CONTRIB_DIR" ls-tree "$pin_sha" -- "$pin_path" | awk '{print $1}')"
    if [ "$mode" = "100755" ]; then
        chmod 755 "$STAGE/$pin_path"
    else
        chmod 644 "$STAGE/$pin_path"
    fi
    log "pinned $pin_path <- $pin_ref"
done

# Overlays are the only paths sourced from the workspace, always at the resolved SHA.
if [ -n "$SESSION_HOOK_SHA" ]; then
    git -C "$WORKSPACE_DIR" show "$SESSION_HOOK_SHA:$SESSION_HOOK_PATH" > "$STAGE/$SESSION_HOOK_DEST"
    chmod +x "$STAGE/$SESSION_HOOK_DEST"
    log "session hook <- $WORKSPACE_DIR@$SESSION_HOOK_SHA:$SESSION_HOOK_PATH"
fi
if [ -n "$PUBLISH_POLICY_SHA" ]; then
    git -C "$WORKSPACE_DIR" show "$PUBLISH_POLICY_SHA:$PUBLISH_POLICY_PATH" > "$STAGE/$PUBLISH_POLICY_DEST"
    log "publish policy <- $WORKSPACE_DIR@$PUBLISH_POLICY_SHA:$PUBLISH_POLICY_PATH"
fi
if [ -n "$ALLOWED_REPOS_SHA" ]; then
    git -C "$WORKSPACE_DIR" show "$ALLOWED_REPOS_SHA:$ALLOWED_REPOS_PATH" > "$STAGE/$ALLOWED_REPOS_DEST"
    chmod 644 "$STAGE/$ALLOWED_REPOS_DEST"
    log "allowed repos <- $WORKSPACE_DIR@$ALLOWED_REPOS_SHA:$ALLOWED_REPOS_PATH"
fi

# Preserve the machine's explicit identity policy, never a ref's template.
if [ -f "$IDENTITIES_SOURCE" ]; then
    cp "$IDENTITIES_SOURCE" "$STAGE/$IDENTITIES_DEST"
    chmod 644 "$STAGE/$IDENTITIES_DEST"
fi
# Match the hooks' default allowlist and fail-closed config semantics. Use the
# global identity: a workspace-local override does not represent every repo.
INSTALL_EMAIL="$(git config --global user.email || true)"
# The built-in default lives in the staged pre-commit hook; read it from there
# so the installer cannot drift from, or hard-code, any one agent's identity.
IDENTITY_DEFAULTS="$(sed -n '/^[[:space:]]*IDENTITY_ALLOWLIST=($/,/^[[:space:]]*)$/p' \
    "$STAGE/$HOOKS_SUBDIR/pre-commit" | grep -o '"[^"]*"' | tr -d '"' || true)"
[ -n "$IDENTITY_DEFAULTS" ] || die "cannot read the built-in identity allowlist from the staged pre-commit hook"
identity_ok="$(bash -c '
    IDENTITY_ALLOWLIST=()
    while IFS= read -r line; do IDENTITY_ALLOWLIST+=("$line"); done <<< "$3"
    if [ -f "$1" ]; then
        source "$1" || exit 1
    fi
    for allowed in "${IDENTITY_ALLOWLIST[@]}"; do
        if [ -n "$2" ] && [ "$allowed" = "$2" ]; then
            printf "identity-ok"
            exit 0
        fi
    done
    exit 1
' bash "$STAGE/$IDENTITIES_DEST" "$INSTALL_EMAIL" "$IDENTITY_DEFAULTS" 2>/dev/null || true)"
[ "$identity_ok" = "identity-ok" ] \
    || die "global git identity '$INSTALL_EMAIL' is not allowed; configure $IDENTITIES_SOURCE before installing"

# --- 3. Carry over hooks that are live but absent from the source ref ---
# Dropping these would silently disable a guard, which is the same failure class
# this script exists to fix. Preserve them, but record them as unversioned so
# the drift check keeps nagging until they are committed upstream.
UNVERSIONED=()
# When the active hooks dir is our own previous install, files the manifest
# records as installed from a ref or pin are not "live only on disk": they are
# absent from this stage because the ref dropped them or --drop-pins ended the
# pin. Carrying them over would resurrect them forever and mislabel them.
PREVIOUS_INSTALLED=""
if [ -n "$ACTIVE_HOOKS_DIR" ] && [ -d "$ACTIVE_HOOKS_DIR" ] \
    && [ -f "$INSTALL_ROOT/manifest.json" ] \
    && [ "$(cd "$ACTIVE_HOOKS_DIR" && pwd -P)" = "$(cd "$INSTALL_ROOT/$HOOKS_SUBDIR" 2>/dev/null && pwd -P)" ]; then
    PREVIOUS_INSTALLED=$(python3 - "$INSTALL_ROOT/manifest.json" "$HOOKS_SUBDIR" <<'PY'
import json
import sys

manifest = json.load(open(sys.argv[1]))
prefix = sys.argv[2].rstrip("/") + "/"
carried = set(manifest.get("unversioned") or [])
for rel in manifest.get("files") or {}:
    name = rel[len(prefix):] if rel.startswith(prefix) else ""
    if name and "/" not in name and name not in carried:
        print(name)
PY
    ) || die "cannot read installed hooks from $INSTALL_ROOT/manifest.json"
fi
if [ -n "$ACTIVE_HOOKS_DIR" ] && [ -d "$ACTIVE_HOOKS_DIR" ]; then
    while IFS= read -r -d '' live; do
        name="$(basename "$live")"
        if grep -qxF -- "$name" <<< "$PREVIOUS_INSTALLED"; then
            continue
        fi
        if [ ! -x "$live" ]; then
            # git never runs a non-executable hook, so dropping it disables nothing.
            log "skipping non-executable file in the active hooks dir: $name"
            continue
        fi
        if [ ! -e "$STAGE/$HOOKS_SUBDIR/$name" ]; then
            cp -p "$live" "$STAGE/$HOOKS_SUBDIR/$name"
            UNVERSIONED+=("$name")
            log "WARNING: $name is active but not in $FROM_REF — preserved as unversioned"
        fi
        # -L: the active hooks dir is often itself a symlink.
    done < <(find -L "$ACTIVE_HOOKS_DIR" -maxdepth 1 -type f -print0)
fi

# --- 4. Manifest: what we installed, from where, and every hash ---
MANIFEST="$STAGE/manifest.json"
python3 - "$STAGE" "$FROM_REF" "$SOURCE_SHA" "$INSTALL_ROOT" "${#PINS[@]}" \
    "${PINS[@]+"${PINS[@]}"}" "${UNVERSIONED[@]+"${UNVERSIONED[@]}"}" <<'PY'
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

stage, ref, sha, root, count, *items = sys.argv[1:]
base = Path(stage)
manifest = {
    "source_repo": "gptme/gptme-contrib",
    "source_ref": ref,
    "source_sha": sha,
    "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "install_root": root,
    "pins": items[:int(count)],
    "unversioned": items[int(count):],
    "files": {
        str(path.relative_to(base)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(base.rglob("*")) if path.is_file()
    },
}
(base / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
PY

record_overlay() {  # KEY SOURCE_PATH REF SHA
    python3 - "$MANIFEST" "$1" "$WORKSPACE_DIR" "$2" "$3" "$4" "$REF_NAMESPACE" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
manifest = json.loads(path.read_text())
manifest[sys.argv[2]] = dict(zip(
    ("source_repo", "source_path", "source_ref", "source_sha", "ref_namespace"),
    sys.argv[3:],
))
path.write_text(json.dumps(manifest, indent=2) + "\n")
PY
}
if [ -n "$SESSION_HOOK_SHA" ]; then
    record_overlay session_hook "$SESSION_HOOK_PATH" "$SESSION_HOOK_REF" "$SESSION_HOOK_SHA"
fi
if [ -n "$PUBLISH_POLICY_SHA" ]; then
    record_overlay publish_policy "$PUBLISH_POLICY_PATH" "$PUBLISH_POLICY_REF" "$PUBLISH_POLICY_SHA"
fi
if [ -n "$ALLOWED_REPOS_SHA" ]; then
    record_overlay allowed_repos "$ALLOWED_REPOS_PATH" "$ALLOWED_REPOS_REF" "$ALLOWED_REPOS_SHA"
fi

if [ -f "$STAGE/$IDENTITIES_DEST" ]; then
    python3 - "$MANIFEST" "$IDENTITIES_SOURCE" "$IDENTITIES_DEST" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
manifest = json.loads(path.read_text())
manifest["machine_local"] = {sys.argv[3]: sys.argv[2]}
path.write_text(json.dumps(manifest, indent=2) + "\n")
PY
fi

if [ "$DRY_RUN" -eq 1 ]; then
    log "--- dry run: would install to $INSTALL_ROOT ---"
    cat "$MANIFEST"
    exit 0
fi

# --- 5. Verify the built tree BEFORE it goes live ---
# core.hooksPath may already point here from an earlier --activate, so a tree
# that fails verification must never replace the known-good install. Build it
# beside the target (same parent, same depth) and check the walk-up the hooks
# actually perform. `cd` is logical by default, so a symlinked path resolves to
# the wrong root; this is the check that catches a silently skipped guard.
NEW="$INSTALL_ROOT.new.$$"

# Retention refs move before the swap so a ref that cannot be created fails with
# the live tree intact. If anything later fails, put each one back: the live
# manifest still records the old SHA, which must stay reachable.
SWAPPED=0
RETENTION_UNDO=()
cleanup() {
    local entry ref old
    rm -rf "$STAGE" "$NEW"
    if [ "$SWAPPED" -eq 0 ]; then
        for entry in "${RETENTION_UNDO[@]+"${RETENTION_UNDO[@]}"}"; do
            ref="${entry%%|*}"
            old="${entry#*|}"
            if [ -n "$old" ]; then
                git -C "$WORKSPACE_DIR" update-ref "$ref" "$old" >/dev/null 2>&1 || true
            else
                git -C "$WORKSPACE_DIR" update-ref -d "$ref" >/dev/null 2>&1 || true
            fi
        done
    fi
}
trap cleanup EXIT
rm -rf "$NEW"
mkdir -p "$(dirname "$INSTALL_ROOT")"
cp -a "$STAGE" "$NEW"
verify_tree() {  # ROOT
    local root="$1" hooks resolved
    hooks="$root/$HOOKS_SUBDIR"
    resolved="$(cd "$hooks/../../../.." && pwd)"
    [ "$resolved" = "$root" ] \
        || die "walk-up check failed: hooks resolve contrib root to '$resolved', expected '$root'"
    [ -f "$resolved/scripts/git/guard-mass-delete.sh" ] \
        || die "mass-delete guard not reachable from installed hooks"
    [ -f "$hooks/../allowed-repos.conf" ] \
        || die "allowed-repos.conf not reachable from installed hooks"
    # git silently skips a hook without the execute bit, which disables that
    # enforcement everywhere hooksPath applies (e.g. a source commit that
    # changed a hook from mode 100755 to 100644).
    local hook link
    # A symlink would make globally active enforcement depend on a file outside
    # the installed (hashed) tree.
    link="$(find "$root" -type l -print -quit)"
    [ -z "$link" ] || die "installed tree contains a symlink (not hash-verified): ${link#"$root"/}"
    while IFS= read -r -d '' hook; do
        [ -x "$hook" ] || die "hook is not executable (git would skip it): ${hook#"$root"/}"
    done < <(find "$hooks" -maxdepth 1 -type f -print0)
    [ -x "$resolved/scripts/hooks/worktree-push-guard" ] \
        || die "worktree push guard not reachable from installed hooks"
    [ -x "$resolved/scripts/hooks/disarm_auto_merge.py" ] \
        || die "auto-merge disarm not reachable from installed hooks"
    [ -f "$resolved/scripts/git/direct-publish-policy.py" ] \
        || die "direct-publish policy checker not reachable from installed hooks"
    python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import gptme_coordination.worktree_guard' \
        "$resolved/packages/gptme-coordination/src" \
        || die "worktree push guard package not importable from installed hooks"
}
verify_tree "$NEW"
log "verified: guards + allowed-repos.conf reachable via the hooks' own path walk"

# Retention refs keep each overlay commit alive even if its branch is squashed.
retain() {  # REF SHA   (empty SHA deletes)
    local ref="$1" sha="$2" old
    old="$(git -C "$WORKSPACE_DIR" rev-parse --verify --quiet "$ref" || true)"
    if [ -n "$sha" ]; then
        git -C "$WORKSPACE_DIR" update-ref "$ref" "$sha"
    else
        git -C "$WORKSPACE_DIR" update-ref -d "$ref" >/dev/null 2>&1 || true
    fi
    RETENTION_UNDO+=("$ref|$old")
}
if [ -n "$SESSION_HOOK_SHA" ]; then
    retain "$REF_NAMESPACE/session-trailer" "$SESSION_HOOK_SHA"
elif [ "$DROP_SESSION_HOOK" -eq 1 ] && [ -n "$WORKSPACE_DIR" ]; then
    retain "$REF_NAMESPACE/session-trailer" ""
fi
if [ -n "$PUBLISH_POLICY_SHA" ]; then
    retain "$REF_NAMESPACE/direct-publish" "$PUBLISH_POLICY_SHA"
fi
if [ -n "$ALLOWED_REPOS_SHA" ]; then
    retain "$REF_NAMESPACE/allowed-repos" "$ALLOWED_REPOS_SHA"
fi

# --- 6. Atomic swap, then keep the installed sources reachable ---
# Replacing a nonempty directory with two mv calls leaves hooksPath missing
# between calls (and permanently if the second fails). Exchange directories in
# one filesystem operation; unsupported platforms fail with the live tree intact.
python3 - "$NEW" "$INSTALL_ROOT" <<'PY'
import ctypes
import os
import sys

new, target = map(os.fsencode, sys.argv[1:])
if not os.path.lexists(target):
    os.rename(new, target)
else:
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux"):
        swap = libc.renameat2
        swap.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = swap(-100, new, -100, target, 2)  # RENAME_EXCHANGE
    elif sys.platform == "darwin":
        swap = libc.renamex_np
        swap.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = swap(new, target, 2)  # RENAME_SWAP
    else:
        raise SystemExit("atomic directory exchange unsupported; live install unchanged")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
# The old tree now occupies NEW and is removed by the EXIT trap.
PY
SWAPPED=1
log "installed $FROM_REF ($SOURCE_SHA) -> $INSTALL_ROOT"
HOOKS_DIR="$INSTALL_ROOT/$HOOKS_SUBDIR"

if [ "$ACTIVATE" -eq 1 ]; then
    git config --global core.hooksPath "$HOOKS_DIR"
    log "activated: core.hooksPath = $HOOKS_DIR"
else
    log "not activated (pass --activate). Current: ${ACTIVE_HOOKS_DIR:-<unset>}"
fi
