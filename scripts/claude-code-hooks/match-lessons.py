#!/usr/bin/env python3
"""Match gptme-style lessons against conversation context and inject relevant ones.

Claude Code hook for two events:
- UserPromptSubmit: matches against user's prompt text
- PreToolUse: matches against tool input (file paths, commands, search patterns)
  AND recent transcript context (tool outputs, assistant responses)

Matching (scan, keyword/wildcard, session_categories, BM25) is delegated to
``gptme_rag.lesson_matcher``. This file is the harness wrapper: workspace
discovery, Thompson sampling, holdout/dropout,
session dedup, trajectory logging, and the Claude Code I/O envelope.
Keyworded memories use the shared ``gptme.memory.match`` API and the same
injection bounds, without lesson BM25 or skill-name matching.

Already-injected lessons are tracked via a session state file to avoid duplicates.

Injected lesson text is bounded by byte budgets: MATCH_LESSONS_EVENT_BYTES
(default 8000 per event) and MATCH_LESSONS_SESSION_BYTES (default 24000 per
session); 0 disables either. Whole lessons are kept in priority order; lessons
that do not fit are skipped and stay eligible for later events.

## Installation

Register in `.claude/settings.json`. Prefer the workspace venv interpreter
(this hook re-execs into `.venv/bin/python3` if invoked as system python3):

    "$CLAUDE_PROJECT_DIR/.venv/bin/python3" "$CLAUDE_PROJECT_DIR/.claude/hooks/match-lessons.py"

Install gptme-rag in that venv. Run with --self-check (no stdin required)
for a non-zero exit if the matcher import or lesson-directory resolution fails.
Normal hook calls remain fail-open, with dependency_missing receipts on import
failure rather than reporting an ordinary no_match. Budget timeouts keep their
hook_budget_timeout reason and annotate dependency_missing: true on import failure.
Independent keyword-memory matching continues, and receipts measure any context
it emits.

The hook auto-discovers your workspace root (the directory containing gptme.toml)
and reads lesson dirs from [lessons] dirs in that config file.

State directories (Thompson sampling, trajectories) are stored
under workspace/state/ and created automatically on first use.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Re-exec under the workspace venv BEFORE any other import. Claude Code invokes
# this hook as system `python3`, which does not have gptme-rag, and every import
# paid before the execv is paid twice.
# Tests import this module (not as __main__) and already run under the venv.
if __name__ == "__main__":
    _reexec_flag = "MATCH_LESSONS_VENV_REEXEC"
    if os.environ.get(_reexec_flag) != "1":
        _here = Path(__file__).resolve()
        _ws: Path | None = None
        for _p in [_here.parent, *_here.parents]:
            if (_p / "gptme.toml").exists():
                _ws = _p
                break
        if _ws is None:
            for _p in [Path.cwd(), *Path.cwd().parents]:
                if (_p / "gptme.toml").exists():
                    _ws = _p
                    break
        _venv_root = (_ws / ".venv") if _ws is not None else None
        _venv_py = (_venv_root / "bin" / "python3") if _venv_root is not None else None
        # Compare sys.prefix, not sys.executable: .venv/bin/python3 is often a
        # symlink to system python3, so resolve() would skip the re-exec and
        # the hook would run without gptme-rag on sys.path.
        _already_in_venv = (
            _venv_root is not None
            and Path(sys.prefix).resolve() == _venv_root.resolve()
        )
        if (
            _venv_py is not None
            and _venv_py.is_file()
            and os.access(_venv_py, os.X_OK)
            and not _already_in_venv
        ):
            os.environ[_reexec_flag] = "1"
            os.execv(str(_venv_py), [str(_venv_py), *sys.argv])

import json
import math
import re
import signal
import time
from collections import deque
from collections.abc import Collection
from contextlib import contextmanager, nullcontext
from typing import Any

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]  # Unavailable on native Windows.


TRIVIAL_PROBE_PROMPTS = {"hello", "hi", "ping", "pong", "test"}
_STDIN_CACHE: str | None = None


def _is_trivial_probe_prompt(prompt: str) -> bool:
    normalized = " ".join(prompt.lower().split()).strip(" .!?")
    return normalized in TRIVIAL_PROBE_PROMPTS


def _trivial_user_prompt_event(raw: str) -> str | None:
    try:
        hook_input = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if not isinstance(hook_input, dict):
        return None
    event_type = str(hook_input.get("hook_event_name", "UserPromptSubmit"))
    if event_type != "UserPromptSubmit":
        return None
    prompt = str(hook_input.get("prompt", "") or "")
    return event_type if _is_trivial_probe_prompt(prompt) else None


# --- Emission receipts -------------------------------------------------------
# One versioned row per hook invocation that reached an output decision, written
# AFTER the stdout write+flush succeeded. ``bytes`` is the UTF-8 length of the
# exact final ``additionalContext`` string (0 for measured-empty outputs). Raw
# text is never logged. Sibling file so legacy per-document consumers of
# ``cc-session-*-lessons.jsonl`` never see aggregate rows. Emission is not proof
# the harness delivered the context. Defined before the trivial fast path so it
# can receipt before loading the remaining wrapper code below.
RECEIPT_VERSION = 1

# Extra fields merged into every receipt this process writes. ``main`` sets the
# prompt-window line counts here so a receipt shows whether prompt-time matching
# ran on the whole prompt or only on its novel lines.
_RECEIPT_FIELDS: dict = {}


def _get_lesson_receipts_file(session_id: str) -> Path:
    """Path of the emission-receipt JSONL: /tmp/cc-session-{id}-lessons-receipts.jsonl."""
    tmpdir = Path(os.environ.get("TMPDIR", "/tmp"))
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", session_id)
    return tmpdir / f"cc-session-{safe_id}-lessons-receipts.jsonl"


def _write_emission_receipt(
    session_id: str,
    hook_point: str,
    context_bytes: int,
    outcome: str,
    reason: str = "",
    event_id: str | None = None,
) -> dict | None:
    """Append one receipt. Fail-open: a logging failure never affects the hook."""
    import uuid

    try:
        record = {
            "record_type": "emission_receipt",
            "receipt_version": RECEIPT_VERSION,
            "event_id": event_id or uuid.uuid4().hex,
            "session_id": session_id,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "hook": hook_point,
            "outcome": outcome,
            "bytes": context_bytes,
        }
        if reason:
            record["reason"] = reason
        for key, value in _RECEIPT_FIELDS.items():
            record.setdefault(key, value)
        with open(_get_lesson_receipts_file(session_id), "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        return record
    except Exception:
        return None  # Never fail the hook for logging


def _emit_context(
    event_type: str,
    session_id: str,
    context: str,
    *,
    precision_items: list[dict] | None = None,
    intent: str = "",
) -> None:
    """Write the additionalContext payload, then receipt its exact byte size."""
    import uuid

    result = {
        "hookSpecificOutput": {
            "hookEventName": event_type,
            "additionalContext": context,
        }
    }
    # Matching is complete. Do not let SIGALRM interrupt a JSON write or later
    # bookkeeping and make the timeout handler append a second response.
    _disarm_hook_budget()
    json.dump(result, sys.stdout)
    sys.stdout.flush()
    receipt = _write_emission_receipt(
        session_id,
        event_type,
        len(context.encode("utf-8")),
        "emitted",
        reason="dependency_missing" if not _GPTME_RAG_AVAILABLE else "",
    )
    # Raw text is opt-in, private, and tied to this successful final receipt.
    # Missing enrollment/intent/telemetry is unknown precision, never zero.
    private_dir = os.environ.get("BOB_LESSON_PRECISION_DIR", "")
    enrollment_dir = os.environ.get("BOB_LESSON_ENROLLMENT_REHEARSAL_DIR", "")
    if private_dir and enrollment_dir and receipt and precision_items and intent:
        try:
            from context.lesson_precision import record_items

            run_id = os.environ.get("BOB_SESSION_ID", "")
            if str(uuid.UUID(run_id)) != run_id:
                return
            enrollment = json.loads(
                (Path(enrollment_dir) / f"{run_id}.json").read_text(encoding="utf-8")
            )
            if (
                enrollment.get("runtime") != "claude-code"
                or enrollment.get("run_id") != run_id
            ):
                return
            record_items(
                Path(private_dir), enrollment, receipt, intent, precision_items
            )
        except Exception:
            pass  # Private measurement failure must not change hook output.


def _emit_empty_fast(event_name: str, session_id: str | None = None) -> None:
    if event_name == "UserPromptSubmit":
        json.dump({"hookSpecificOutput": {"hookEventName": event_name}}, sys.stdout)
        sys.stdout.flush()
        if session_id:
            _write_emission_receipt(session_id, event_name, 0, "empty", "trivial_probe")


def _session_id_of(raw: str) -> str | None:
    try:
        sid = json.loads(raw).get("session_id")
    except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
        return None
    return sid if isinstance(sid, str) and sid else None


try:
    # Copied hooks need the sibling helper too; check before the probe shortcut.
    _HOOK_DIR = str(Path(__file__).resolve().parent)
    if _HOOK_DIR not in sys.path:
        sys.path.insert(0, _HOOK_DIR)
    from shell_match_text import strip_quoted_spans as _strip_quoted_spans
    from transcript_window import message_tool_results as _message_tool_results
    from transcript_window import select_window as _select_window

    _SHELL_MATCH_AVAILABLE = True
except ImportError:
    _SHELL_MATCH_AVAILABLE = False

try:  # Optional sibling: without it every match renders in full (the default).
    import lesson_pointer as _lp
except ImportError:
    _lp = None  # type: ignore[assignment]


def pointer_mode() -> bool:
    """True when ``CONTEXT_RENDER_MODE=pointer`` and the helper is installed."""
    return _lp is not None and _lp.pointer_mode()


try:
    if not _SHELL_MATCH_AVAILABLE:
        raise ImportError("copy shell_match_text.py and transcript_window.py alongside")
    from gptme_rag.lesson_matcher import (
        BM25_MIN_RAW as _BM25_MIN_RAW,
    )
    from gptme_rag.lesson_matcher import (
        effective_status,
        extract_frontmatter,
        filter_by_harness,
        filter_by_repo,
        filter_by_session_category,
        keyword_to_regex,
        match_keyword,
        scan_lessons,
    )
    from gptme_rag.lesson_matcher import (
        score_lessons as _upstream_score_lessons,
    )

    _GPTME_RAG_AVAILABLE = True
    _GPTME_RAG_IMPORT_ERROR = ""
except ImportError as exc:
    _GPTME_RAG_AVAILABLE = False
    _GPTME_RAG_IMPORT_ERROR = str(exc)
    _BM25_MIN_RAW = 40.0

    def effective_status(fm: dict[Any, Any]) -> str:
        return str(fm.get("metadata", {}).get("status") or fm.get("status") or "active")

    def extract_frontmatter(content: str) -> tuple[dict[str, Any], str]:
        return {}, content

    def filter_by_harness(
        lessons: list[dict[str, Any]], harness: str
    ) -> list[dict[str, Any]]:
        return lessons

    def filter_by_session_category(
        lessons: list[dict[str, Any]], category: str | None
    ) -> list[dict[str, Any]]:
        return lessons

    def filter_by_repo(
        lessons: list[dict[str, Any]], current_repo: str | None
    ) -> list[dict[str, Any]]:
        return lessons

    def keyword_to_regex(keyword: str) -> re.Pattern[str] | None:
        return None

    def match_keyword(keyword: str, text_lower: str) -> bool:
        return False

    def scan_lessons(lesson_dirs: list[Path]) -> list[dict[str, Any]]:
        return []

    def _upstream_score_lessons(
        lessons: list[dict[str, Any]],
        prompt: str,
        max_results: int = 10,
        *,
        use_bm25: bool = True,
        bm25_min_z: float | None = None,
        skill_bm25_min_z: float | None = None,
        skill_bm25_exempt_paths: Collection[str] = (),
    ) -> list[dict[str, Any]]:
        return []


def _warn_dependency_missing() -> None:
    print(
        "Warning: dependency_missing: cannot import hook dependencies "
        f"(shell_match_text, transcript_window, gptme_rag.lesson_matcher) with "
        f"{sys.executable}: "
        f"{_GPTME_RAG_IMPORT_ERROR}. Install gptme-rag in the workspace venv, "
        "use its interpreter, and copy the hook's helper modules alongside it.",
        file=sys.stderr,
    )


if __name__ == "__main__" and "--self-check" not in sys.argv[1:]:
    try:
        _STDIN_CACHE = sys.stdin.read()
    except OSError:
        _STDIN_CACHE = ""
    # Check dependency health even for probes; otherwise a broken installation
    # can still emit apparently healthy trivial_probe receipts indefinitely.
    if _GPTME_RAG_AVAILABLE:
        _trivial_event = _trivial_user_prompt_event(_STDIN_CACHE)
        if _trivial_event:
            _emit_empty_fast(_trivial_event, _session_id_of(_STDIN_CACHE))
            sys.exit(0)


# PreToolUse throttle: minimum seconds between lesson matches
PRETOOL_COOLDOWN_SECONDS = 15
# Thompson sampling: weight of posterior mean in final score (additive).
# Retired to 0 (ErikBjare/bob#2057): the lesson posterior is trained on an
# unvalidated session grade and penalises lessons that fire in hard sessions.
# ts_score is still recorded per result for audit; it no longer moves ranking.
TS_WEIGHT = 0.0
# Maximum lessons to inject per PreToolUse event
MAX_PRETOOL_LESSONS = 3
# Maximum lessons to inject per UserPromptSubmit event
MAX_PROMPT_LESSONS = 5
# Hard internal budget. The harness timeout DISCARDS hook output; we must
# finish (or degrade to empty) before that happens. 8s leaves headroom under
# the 10s documented timeout and the 30s currently configured in settings.
HOOK_BUDGET_SECONDS = float(os.environ.get("MATCH_LESSONS_HOOK_BUDGET", "8.0"))
# State directory for cross-invocation dedup (in /tmp, not workspace)
STATE_DIR = Path(os.environ.get("TMPDIR", "/tmp")) / "claude-lesson-match"

# Fixed-prompt window. An autonomous launcher sends the same boilerplate prompt
# on every run, and every run is a new session, so per-session dedup can never
# see the repeat: the same handful of documents gets re-injected on every run
# (measured 2026-11-13: 5 distinct documents, 3 of them in 14-15 of 20 runs,
# mean 29 KB per invocation). A prompt hash matched within the last
# MATCH_LESSONS_PROMPT_REPEAT_WINDOW prompt events for *this workspace* skips
# prompt-time matching, so an unchanged prompt injects at most once per window;
# PreToolUse and task-text matching are untouched, and `0` disables the window.
#
# Real launcher prompts are not byte-identical: a few lines carry the session
# label, UUIDs, journal basename or a deadline time (measured 2026-11-14: 22/22
# distinct hashes over ~329-line prompts differing in 14-28 lines). So the window
# works per *line*, after normalizing id-like tokens: prompt-time matching sees
# only lines not already seen within the window, and a prompt whose every line
# was seen is skipped as ``fixed_prompt_repeat``.
DEFAULT_PROMPT_REPEAT_WINDOW = 20
PROMPT_REPEAT_WINDOW_ENV = "MATCH_LESSONS_PROMPT_REPEAT_WINDOW"

# Byte budgets for injected lesson text. The lesson caps above bound the
# *count* of documents but not their size; workspaces with large lesson corpora
# were measured injecting 40-75 KB of lessons per session. Budgets count UTF-8
# bytes of the final ``additionalContext`` string. Whole lessons are kept
# first-fit in priority order and never cut; a lesson that does not fit is not
# marked injected, so a later event may still inject it. ``0`` disables a budget.
DEFAULT_EVENT_BYTE_BUDGET = 8000
DEFAULT_SESSION_BYTE_BUDGET = 24000
EVENT_BYTE_BUDGET_ENV = "MATCH_LESSONS_EVENT_BYTES"
SESSION_BYTE_BUDGET_ENV = "MATCH_LESSONS_SESSION_BYTES"

# Production advisory-skill defaults after the skill-injection-dial-v1 readout.
MAX_PROMPT_SKILLS = 2
MAX_PRETOOL_SKILLS = 1
SKILL_BM25_MIN_Z = 5.0


def _skill_bm25_supported() -> bool:
    """Only pass skill thresholds when the shared matcher supports exemptions."""
    import inspect

    return _GPTME_RAG_AVAILABLE and {
        "skill_bm25_min_z",
        "skill_bm25_exempt_paths",
    }.issubset(inspect.signature(_upstream_score_lessons).parameters)


def _bm25_min_z_supported() -> bool:
    """Whether the upstream score_lessons accepts the bm25_min_z override."""
    import inspect

    return (
        _GPTME_RAG_AVAILABLE
        and "bm25_min_z" in inspect.signature(_upstream_score_lessons).parameters
    )


def apply_skill_cap(matches: list[dict], cap: int | None) -> list[dict]:
    """Limit new advisory skills, never ordinary lessons, memories or guards."""
    if cap is None:
        return matches
    remaining = max(cap, 0)
    kept = []
    for item in matches:
        advisory = (
            item.get("is_skill") and _classify_lesson(item["path"])[0] != "exempt"
        )
        if not advisory:
            kept.append(item)
        elif remaining:
            kept.append(item)
            remaining -= 1
    return kept


# --- Workspace discovery (all state paths derived from here) ---

_workspace: Path | None = None


def find_workspace() -> Path:
    """Find the workspace root (where gptme.toml lives).

    Walks up from the script location, then falls back to cwd.
    Works correctly whether the script lives in .claude/hooks/ (inside the
    workspace) or in gptme-contrib/scripts/claude-code-hooks/ (linked from
    an agent workspace).
    """
    script_dir = Path(__file__).resolve().parent
    for p in [script_dir, *script_dir.parents]:
        if (p / "gptme.toml").exists():
            return p
    # Also try cwd (useful when invoked from workspace root)
    for p in [Path.cwd(), *Path.cwd().parents]:
        if (p / "gptme.toml").exists():
            return p
    # Fallback: current working directory
    return Path.cwd()


def get_workspace() -> Path:
    """Return cached workspace root."""
    global _workspace
    if _workspace is None:
        _workspace = find_workspace()
    return _workspace


def _ts_state_dir() -> Path:
    """Thompson sampling state directory (workspace-relative)."""
    return get_workspace() / "state" / "lesson-thompson"


def _trajectory_log_dir() -> Path:
    """Trajectory log directory (workspace-relative)."""
    return get_workspace() / "state" / "lesson-trajectories"


# --- Lesson policy manifest (Stage 1 shadow logging) ---

_policy_manifest_cache: dict | None = None


def _policy_manifest_path() -> Path:
    """Return path to lesson-policy manifest."""
    return get_workspace() / "state" / "lesson-policy" / "manifest.yaml"


def _load_policy_manifest() -> dict:
    """Load and cache the lesson-policy manifest (YAML).

    Returns dict with keys: version, updated_at, validated_core, exempt, holdout_population.
    On load failure or missing file, returns a safe default (all lessons in holdout).
    """
    global _policy_manifest_cache
    if _policy_manifest_cache is not None:
        return _policy_manifest_cache

    manifest_path = _policy_manifest_path()
    if not manifest_path.exists():
        # Manifest not yet created (Stage 0 not run) — default all to holdout
        _policy_manifest_cache = {
            "version": 1,
            "updated_at": "",
            "validated_core": [],
            "exempt": [],
            "holdout_population": ["*"],  # sentinel: treat all lessons as holdout
        }
        return _policy_manifest_cache

    try:
        import yaml

        with open(manifest_path, encoding="utf-8") as f:
            _loaded = yaml.safe_load(f)
        manifest = _loaded if isinstance(_loaded, dict) else {}
    except ImportError:
        # YAML library unavailable — log once and return safe default
        print(
            f"Warning: yaml not available; lesson-policy manifest at {manifest_path} ignored",
            file=sys.stderr,
        )
        manifest = {
            "version": 1,
            "updated_at": "",
            "validated_core": [],
            "exempt": [],
            "holdout_population": ["*"],  # sentinel: treat all lessons as holdout
        }
    except Exception as e:
        # Parse error or file read failure — return safe default
        print(
            f"Warning: failed to load lesson-policy manifest: {e}",
            file=sys.stderr,
        )
        manifest = {
            "version": 1,
            "updated_at": "",
            "validated_core": [],
            "exempt": [],
            "holdout_population": ["*"],  # sentinel: treat all lessons as holdout
        }

    _policy_manifest_cache = manifest
    return manifest


def _classify_lesson(lesson_path: str) -> tuple[str, int]:
    """Classify a lesson by its path against the policy manifest.

    Args:
        lesson_path: e.g. "lessons/patterns/persistent-learning.md"

    Returns:
        (policy_class, policy_version) where policy_class is one of:
        - "validated_core": high-ROI, recommended for all sessions
        - "exempt": safety/retention policy, exempt from dropout
        - "holdout": under evaluation (default)
        - "unknown": lesson not in manifest (created after manifest timestamp)
    """
    manifest = _load_policy_manifest()
    policy_version = manifest.get("version", 1)

    # Normalize lesson_path to the key format used in manifest.
    # lesson_path may be absolute (/home/bob/bob/lessons/X/Y.md), relative
    # (lessons/X/Y.md), or dot-relative (./lessons/X/Y.md).
    # Note: the manifest format only indexes lessons under the 'lessons/'
    # directory. Paths under other configured lesson directories (e.g.
    # 'skills/') cannot be resolved to a manifest key and will always
    # produce "unknown" (or "holdout" if the "*" sentinel is present).
    path_str = str(lesson_path).replace("\\", "/")
    if "/lessons/" in path_str:
        key = path_str.split("/lessons/", 1)[1]
    else:
        # Strip any leading ./ before checking for lessons/ prefix
        stripped = path_str.lstrip("./")
        if stripped.startswith("lessons/"):
            key = stripped[len("lessons/") :]
        else:
            # Path is not under a 'lessons/' directory — cannot be resolved
            # to a manifest key. Apply the "*" sentinel if present (the
            # missing-manifest fallback that classifies all lessons as
            # holdout), otherwise "unknown" is the correct result.
            holdout_pop = manifest.get("holdout_population", [])
            if "*" in holdout_pop:
                return "holdout", policy_version
            return "unknown", policy_version
    key = key.replace(".md", "").strip("/")

    for category in ["validated_core", "exempt"]:
        if key in manifest.get(category, []):
            return category, policy_version

    # "*" sentinel means all lessons fall into holdout (manifest missing/unavailable).
    # For a present manifest that simply lacks holdout_population, default to [] so
    # unlisted lessons are classified as "unknown", not spuriously as "holdout".
    holdout_pop = manifest.get("holdout_population", [])
    if "*" in holdout_pop or key in holdout_pop:
        return "holdout", policy_version

    # Not found in manifest — unknown (created after manifest timestamp)
    return "unknown", policy_version


# --- Lesson loading ---


def load_lesson_dirs(workspace: Path) -> list[Path]:
    """Read lesson dirs from gptme.toml [lessons] dirs."""
    toml_path = workspace / "gptme.toml"
    if not toml_path.exists():
        return [workspace / "lessons"]

    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ImportError:
            # tomllib/tomli unavailable — warn and fall back to default lessons dir.
            # Configured dirs in gptme.toml [lessons] dirs are silently ignored.
            # Fix: install tomli (Python < 3.11) or upgrade to Python 3.11+.
            print(
                "Warning: tomllib/tomli not available; gptme.toml [lessons] dirs ignored,"
                " using default './lessons' only.",
                file=sys.stderr,
            )
            return [workspace / "lessons"]

    with open(toml_path, "rb") as f:
        cfg = tomllib.load(f)

    dirs = cfg.get("lessons", {}).get("dirs", ["lessons"])
    return [workspace / d for d in dirs]


def detect_harness() -> str:
    """Detect the current runtime harness for lesson applicability filters."""
    if os.environ.get("CLAUDECODE"):
        return "claude-code"
    if os.environ.get("CODEX") or os.environ.get("CODEX_INSTALLED"):
        return "codex"
    return "gptme"


def detect_session_category() -> str | None:
    """Detect the current session category from environment variables.

    Autonomous sessions set CASCADE_CATEGORY via autonomous-run.sh.
    Other run types may set GRADE_CATEGORY or WORKER_CATEGORY.
    Returns lowercase category string, or None if unknown.
    """
    for var in (
        "CASCADE_CATEGORY",
        "CASCADE_EXECUTION_CATEGORY",
        "GRADE_CATEGORY",
        "WORKER_CATEGORY",
    ):
        val = os.environ.get(var, "").strip()
        if val:
            return val.lower()
    return None


def includes_gated_lessons(category: str | None) -> bool:
    """Whether lessons with ``session_categories`` may match without a category."""
    setting = os.environ.get("MATCH_LESSONS_UNKNOWN_CATEGORY", "")
    return category is None and setting.strip().lower() == "include"


# --- Thompson sampling ---


def load_ts_means(lesson_paths: list[str]) -> dict[str, float]:
    """Load Thompson sampling posterior means for scored lesson re-ranking.

    Returns dict mapping lesson_path → posterior mean effectiveness [0, 1].
    Uses deterministic expected value (alpha / (alpha + beta)) for stable ranking.

    Confounding correction: lessons marked confounded=true get a floor of 0.5.
    These lessons fire in inherently hard sessions (CI failures, conflicts, blocked
    tasks), so low E[p] reflects session difficulty, not lesson quality.
    """
    state_file = _ts_state_dir() / "bandit-state.json"
    if not state_file.exists():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        arms = data.get("arms", {})
        means: dict[str, float] = {}
        for path in lesson_paths:
            if path in arms:
                arm = arms[path]
                alpha = arm.get("alpha", 1.0)
                beta_val = arm.get("beta", 1.0)
                ep = alpha / (alpha + beta_val)
                # Apply floor for confounded lessons (fire in hard session types)
                if arm.get("confounded", False):
                    ep = max(ep, 0.5)
                means[path] = ep
        return means
    except Exception:
        return {}


def _has_routing_match(matched_by: list) -> bool:
    """True if a match carries an explicit routing signal (keyword/pattern/skill).

    Descriptor-overlap and BM25 matches are prefixed ``name:``/``description:``/
    ``tags:``/``bm25:``; a raw keyword string, ``pattern:``, or ``skill:`` entry
    means the prompt explicitly invoked the lesson. Used to gate keyword-only
    skills so generic descriptor/BM25 overlap cannot inject them.
    """
    return any(
        not m.startswith(("name:", "description:", "tags:", "bm25:"))
        for m in matched_by
    )


def _is_keywords_only_skill(path: str) -> bool:
    """True if the skill opts into keyword-only routing (``match.keywords_only``).

    Reads the file's frontmatter on demand (only called for descriptor/BM25-only
    matches, which are rare) so the flag takes effect without a gptme-rag bump.
    """
    try:
        content = Path(path).read_text(encoding="utf-8")
        fm, _ = extract_frontmatter(content)
        match_data = fm.get("match", {})
        return (
            bool(match_data.get("keywords_only"))
            if isinstance(match_data, dict)
            else False
        )
    except Exception:
        return False


def score_lessons(
    lessons: list[dict],
    prompt: str,
    max_results: int = 5,
    bm25_index: dict | None = None,
    *,
    use_bm25: bool | None = None,
    bm25_min_z: float | None = None,
    skill_bm25_min_z: float | None = None,
    routed_skills_only: bool = False,
) -> list[dict]:
    """Match lessons via gptme-rag, then apply Bob Thompson-sampling re-rank.

    ``bm25_index`` is accepted for backward compatibility with the pre-wrapper
    API. Upstream builds its own BM25 index; passing a dict (or omitting the
    argument) enables BM25. Pass ``use_bm25=False`` to disable it.

    TS is applied *before* the top-k cut so a high posterior can promote a
    lesson that would otherwise fall just outside ``max_results``.

    Bob-local gate: a skill that opts into ``match.keywords_only`` is only
    injected when the prompt carries an explicit routing signal (keyword,
    pattern, or skill-name match). Generic descriptor/BM25 overlap alone no
    longer injects it — this fixes marketing-tweet-announce firing on every
    long prompt that mentions tweet/marketing/launch in passing.

    ``routed_skills_only`` applies that rule to every skill (except
    policy-``exempt`` ones). PreToolUse sets it: over 2026-11-07..13, 93.8% of
    the 11,120 skill pointers injected on tool events had no routing match,
    and 2 of 1,356 sampled pointers were followed by a ``Skill()`` call.
    """
    if not _GPTME_RAG_AVAILABLE:
        return []
    if use_bm25 is None:
        use_bm25 = True
    cap = max(max_results, len(lessons))
    skill_kwargs: dict[str, Any] = {}
    if skill_bm25_min_z is not None and _skill_bm25_supported():
        skill_kwargs = {
            "skill_bm25_min_z": skill_bm25_min_z,
            "skill_bm25_exempt_paths": {
                lesson["path"]
                for lesson in lessons
                if lesson.get("is_skill")
                and _classify_lesson(lesson["path"])[0] == "exempt"
            },
        }
    corpus_kwargs: dict[str, Any] = {}
    if bm25_min_z is not None and _bm25_min_z_supported():
        corpus_kwargs["bm25_min_z"] = bm25_min_z
    results: list[dict[str, Any]] = _upstream_score_lessons(
        lessons,
        prompt,
        max_results=cap,
        use_bm25=use_bm25,
        **skill_kwargs,
        **corpus_kwargs,
    )
    results = [
        r
        for r in results
        if _has_routing_match(r.get("matched_by", []))
        or not (
            (
                routed_skills_only
                and r.get("is_skill")
                and _classify_lesson(r["path"])[0] != "exempt"
            )
            or _is_keywords_only_skill(r["path"])
        )
    ]
    if results:
        ts_means = load_ts_means([r["path"] for r in results])
        for r in results:
            ts_mean = ts_means.get(r["path"], 0.5)
            r["score"] += TS_WEIGHT * ts_mean
            r["ts_score"] = ts_mean
        results.sort(key=lambda x: -x["score"])
    return results[:max_results]


def score_pretool_lessons(lessons: list, tool_text: str, match_text: str, **kw) -> list:
    """Input-only lesson BM25; preserve combined-query scoring for skills."""
    max_results, kw = kw["max_results"], {**kw, "max_results": len(lessons)}
    found = score_lessons(lessons, tool_text, **kw) if tool_text.strip() else []
    routed = score_lessons(lessons, match_text, use_bm25=False, **kw)
    found += [m for m in routed if _has_routing_match(m.get("matched_by", []))]
    found = [m for m in found if not m.get("is_skill")]
    combined = score_lessons(lessons, match_text, **kw)
    found += [m for m in combined if m.get("is_skill")]
    best: dict[str, dict] = {}
    for match in sorted(found, key=lambda m: -m["score"]):
        best.setdefault(match["path"], match)
    return list(best.values())[:max_results]


def score_memories(
    workspace: Path,
    text: str,
    max_results: int,
    *,
    project_workspace: Path | None = None,
) -> list[dict]:
    """Adapt shared keyword memory matches to the hook's injection envelope."""
    try:
        from gptme.memory import MemoryStore
        from gptme.memory.match import match_memories
    except ImportError:
        # Older gptme installs still support the existing lesson-only hook.
        return []

    # The hook lives in the agent brain, while Claude may be working in another
    # project. Preserve project precedence and include the brain as agent scope.
    env = {
        **os.environ,
        "GPTME_AGENT_WORKSPACE": os.environ.get("GPTME_AGENT_WORKSPACE")
        or str(workspace),
    }
    store = MemoryStore.from_workspace(project_workspace or workspace, env=env)
    return [
        {
            "path": str(hit.entry.path.resolve()),
            "title": hit.entry.index_title,
            "description": hit.entry.description,
            "body": hit.entry.body,
            "score": hit.score,
            "matched_by": hit.matched_by,
            "is_memory": True,
        }
        for hit in match_memories(store, text, limit=max_results)
        if hit.entry.path is not None
    ]


# --- Holdout filtering (A/B testing) ---


def parse_holdout_lessons_env(value: str | None = None) -> set[str]:
    """Parse comma-separated lesson identifiers from HOLDOUT_LESSONS env var.

    Supports multiple identifier formats: file stem, filename, full/partial path,
    lesson ID (from frontmatter ``id`` field), or parent directory name (for SKILL.md).

    Example::

        HOLDOUT_LESSONS="browser-verification,strategic/scope-discipline.md"
    """
    raw = os.environ.get("HOLDOUT_LESSONS", "") if value is None else value
    if not raw:
        return set()
    return {
        token.strip().lower().replace("\\", "/")
        for token in raw.split(",")
        if token.strip()
    }


def is_held_out_lesson(lesson: dict, holdout_lessons: set[str]) -> bool:
    """Return True if the lesson matches a configured holdout identifier."""
    if not holdout_lessons:
        return False

    path = Path(str(lesson["path"]))
    path_str = str(path).lower().replace("\\", "/")
    identifiers = {
        path_str,
        path.name.lower(),
        # For SKILL.md files, use parent dir name as identifier; otherwise file stem
        (path.parent.name if path.name.lower() == "skill.md" else path.stem).lower(),
    }

    lesson_id = lesson.get("id")
    if isinstance(lesson_id, str) and lesson_id.strip():
        identifiers.add(lesson_id.strip().lower())

    for token in holdout_lessons:
        if token in identifiers:
            return True
        # Path suffix matching for partial paths like "strategic/foo.md"
        if "/" in token or token.endswith(".md"):
            normalized = token.lstrip("./")
            if path_str == normalized or path_str.endswith(f"/{normalized}"):
                return True

    return False


def filter_held_out_lessons(
    lessons: list[dict], holdout_lessons: set[str]
) -> list[dict]:
    """Remove lessons selected for holdout from injection output."""
    if not holdout_lessons:
        return lessons
    return [
        lesson for lesson in lessons if not is_held_out_lesson(lesson, holdout_lessons)
    ]


# --- Randomized lesson-dropout for causal LOO ---
# NOTE: Mirrors gptme/lessons/auto_include.py _apply_lesson_dropout / _log_dropout.
# If dropout logic changes in gptme core, update here too (and vice versa).
# Future: import from gptme core once the CC hook can safely depend on gptme being installed.


def _get_dropout_epsilon() -> float:
    """Get lesson-dropout probability from LESSON_DROPOUT_EPSILON env var (default 0.0)."""
    raw = os.environ.get("LESSON_DROPOUT_EPSILON")
    if raw is None:
        return 0.0
    try:
        epsilon = float(raw)
    except ValueError:
        return 0.0
    if not math.isfinite(epsilon) or epsilon <= 0.0:
        return 0.0
    return min(epsilon, 1.0)


def _get_dropout_epsilon_validated_core() -> float:
    """Get dropout epsilon for validated_core lessons (default 0.05).

    Only meaningful when global LESSON_DROPOUT_EPSILON > 0 (the global switch activates
    the dropout system; this controls how aggressively validated_core lessons are sampled).
    Override with LESSON_DROPOUT_EPSILON_VALIDATED_CORE env var.
    """
    raw = os.environ.get("LESSON_DROPOUT_EPSILON_VALIDATED_CORE")
    if raw is None:
        return 0.05
    try:
        epsilon = float(raw)
    except ValueError:
        return 0.05
    if not math.isfinite(epsilon):
        return 0.05
    return min(max(epsilon, 0.0), 1.0)


def _get_dropout_epsilon_for_class(policy_class: str, global_epsilon: float) -> float:
    """Return the effective dropout probability for a given policy class.

    - exempt: always 0.0 (never withheld, regardless of global_epsilon)
    - validated_core: min(LESSON_DROPOUT_EPSILON_VALIDATED_CORE, global_epsilon)
    - holdout / unknown: global_epsilon (LESSON_DROPOUT_EPSILON)

    When global_epsilon=0 the dropout system is off; validated_core is also 0.0
    so that the global switch is a clean disable, not a class-level one.
    validated_core epsilon is bounded by global_epsilon so a gentle global rate
    cannot withhold validated_core lessons at a higher rate than ordinary ones.
    """
    if policy_class == "exempt":
        return 0.0
    if global_epsilon <= 0.0:
        return 0.0
    if policy_class == "validated_core":
        return min(_get_dropout_epsilon_validated_core(), global_epsilon)
    return global_epsilon


def _get_dropout_log_dir(workspace: Path) -> Path:
    """Dropout log directory (LESSON_DROPOUT_LOG_DIR or workspace/state/lesson-dropout)."""
    raw = os.environ.get("LESSON_DROPOUT_LOG_DIR")
    return Path(raw) if raw else workspace / "state" / "lesson-dropout"


def _assignment_lesson_record(lesson: dict, *, effective_epsilon: float) -> dict:
    """Compact per-lesson assignment fields shared by both dropout arms.

    ``origin`` and ``predicted`` are constant now that every candidate is a
    direct match. They stay in the record so receipts written before the
    co-occurrence predictor was removed (``origin: "predicted"``) and receipts
    written after it share one schema.
    """
    return {
        "path": lesson.get("path", ""),
        "title": lesson.get("title", ""),
        "effective_epsilon": effective_epsilon,
        "origin": "keyword",
        "predicted": False,
    }


def _enrich_assignment_arm(lessons: list[dict], *, assignment_id: str) -> list[dict]:
    """Attach policy class/version and the shared assignment identity."""
    enriched: list[dict] = []
    for lesson in lessons:
        policy_class, policy_version = _classify_lesson(lesson.get("path", ""))
        record = dict(lesson)
        record["policy_class"] = policy_class
        record["policy_version"] = policy_version
        record["assignment_id"] = assignment_id
        enriched.append(record)
    return enriched


def _log_dropout(
    session_id: str,
    epsilon: float,
    withheld: list[dict],
    workspace: Path,
    *,
    kept: list[dict] | None = None,
    event_type: str | None = None,
    assignment_id: str | None = None,
) -> None:
    """Append a dropout record for causal LOO analysis. Failures are swallowed.

    Both arms are logged here, before formatting/dedup. Extra fields are
    additive so legacy withheld-only readers keep working.
    """
    import uuid

    try:
        log_dir = _get_dropout_log_dir(workspace)
        log_dir.mkdir(parents=True, exist_ok=True)

        assignment_id = assignment_id or str(uuid.uuid4())
        enriched_withheld = _enrich_assignment_arm(
            withheld, assignment_id=assignment_id
        )
        enriched_matched = _enrich_assignment_arm(
            kept or [], assignment_id=assignment_id
        )

        # Get policy manifest version from the manifest itself
        manifest = _load_policy_manifest()
        manifest_version = manifest.get("version", 1)

        record = {
            "ts": time.time(),
            "session_id": session_id,
            "epsilon": epsilon,
            "policy_version": manifest_version,
            "assignment_id": assignment_id,
            "withheld": enriched_withheld,
            "matched": enriched_matched,
        }
        if event_type:
            record["event"] = event_type
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", session_id)
        with open(log_dir / f"{safe_id}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        pass


def _apply_lesson_dropout(
    matches: list[dict],
    session_id: str,
    workspace: Path,
    *,
    event_type: str | None = None,
) -> list[dict]:
    """Apply class-aware dropout to the matches, logging ONE unified record.

    The analysis script receives a single JSONL record per hook invocation
    containing both assignment arms, not a keep arm that waits for formatting.

    Class-aware epsilons (all require global LESSON_DROPOUT_EPSILON > 0 to activate):
    - exempt: 0.0 (never withheld regardless of global epsilon)
    - validated_core: LESSON_DROPOUT_EPSILON_VALIDATED_CORE (default 0.05)
    - holdout / unknown: LESSON_DROPOUT_EPSILON (global epsilon)
    """
    import random
    import uuid

    epsilon = _get_dropout_epsilon()

    # Always log when epsilon>0, even if there are no matches, so
    # lesson-loo-analysis.py can distinguish treatment-group sessions
    # (epsilon>0, possibly 0 withheld) from control-group sessions (epsilon=0).
    if epsilon <= 0.0:
        return matches

    # Guard: if the policy manifest is unavailable or broken, _classify_lesson
    # returns the "*" sentinel (all lessons as "holdout").  Classification is
    # unreliable in this state — we cannot guarantee that exempt lessons are
    # preserved, so skip dropout entirely to fail safe.
    manifest = _load_policy_manifest()
    if "*" in manifest.get("holdout_population", []):
        _log_dropout(session_id, epsilon, [], workspace, kept=[], event_type=event_type)
        return matches

    withheld: list[dict] = []
    kept_records: list[dict] = []
    assignment_id = str(uuid.uuid4())

    kept: list[dict] = []
    for lesson in matches:
        policy_class, _ = _classify_lesson(lesson.get("path", ""))
        eff_epsilon = _get_dropout_epsilon_for_class(policy_class, epsilon)
        entry = _assignment_lesson_record(lesson, effective_epsilon=eff_epsilon)
        if eff_epsilon > 0.0 and random.random() < eff_epsilon:
            withheld.append(entry)
        else:
            kept_records.append(entry)
            kept.append(lesson)

    _log_dropout(
        session_id,
        epsilon,
        withheld,
        workspace,
        kept=kept_records,
        event_type=event_type,
        assignment_id=assignment_id,
    )
    return kept


# --- Session state for cross-invocation dedup ---


def _state_file(session_id: str) -> Path:
    """Get the state file path for a session."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # Sanitize session_id for filesystem
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", session_id)
    return STATE_DIR / f"{safe_id}.json"


def load_session_state(session_id: str, *, strict: bool = False) -> dict:
    """Load session state (injected lessons, last pretool time).

    A missing file is a fresh session. Other failures return the fresh state,
    or raise with ``strict`` (used by byte-budget accounting, which must not
    mistake an unreadable counter for zero).
    """
    try:
        sf = _state_file(session_id)
        if sf.exists():
            data = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except TimeoutError:
        raise  # hook budget alarm: must reach the top-level handler
    except Exception:
        if strict:
            raise
    return {"injected": [], "last_pretool": 0}


def save_session_state(session_id: str, state: dict, *, strict: bool = False) -> None:
    """Save session state atomically (write-then-rename for POSIX safety).

    Failures are swallowed unless ``strict``.
    """
    try:
        sf = _state_file(session_id)
        tmp = sf.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(sf)  # atomic on POSIX; avoids partial reads under concurrent hooks
    except Exception:
        if strict:
            raise


# Longest wait for the per-session state lock. Holders only read and write a
# small JSON file, so this is reached only if a holder is stuck. The wait is
# bounded because the post-emission commit runs after the SIGALRM budget is
# disarmed and must never hang.
SESSION_STATE_LOCK_WAIT_SECONDS = 2.0


@contextmanager
def _session_state_lock(session_id: str):
    """Hold an exclusive per-session lock (best-effort, fail-open).

    Hooks for parallel tool calls run concurrently in one session. The state
    file is replaced atomically, but a load-modify-save is not, so writers take
    this sidecar lock to avoid losing each other's updates (notably the byte
    budget counter). Without ``fcntl``, on any lock error, or after
    ``SESSION_STATE_LOCK_WAIT_SECONDS`` it degrades to the previous unlocked
    behaviour; the hook's own timeout still propagates.
    """
    handle = None
    if fcntl is not None:
        try:
            handle = open(
                _state_file(session_id).with_suffix(".state.lock"),
                "a",
                encoding="utf-8",
            )
            deadline = time.monotonic() + SESSION_STATE_LOCK_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
        except TimeoutError:
            if handle is not None:
                handle.close()
            raise
        except Exception:
            if handle is not None:
                handle.close()
            handle = None
    try:
        yield
    finally:
        if handle is not None:
            handle.close()  # Closing the descriptor releases the flock.


def update_session_state(session_id: str, mutate) -> None:
    """Locked load-modify-save of the session state (load/save stay fail-open)."""
    with _session_state_lock(session_id):
        state = load_session_state(session_id)
        mutate(state)
        save_session_state(session_id, state)


# --- Fixed-prompt repeat window ---


def prompt_repeat_window() -> int:
    """Configured window size in prompt events (0 disables the window)."""
    raw = os.environ.get(PROMPT_REPEAT_WINDOW_ENV, "").strip()
    if not raw:
        return DEFAULT_PROMPT_REPEAT_WINDOW
    try:
        return max(int(raw), 0)
    except ValueError:
        # A malformed knob must not silently change injection behaviour.
        return DEFAULT_PROMPT_REPEAT_WINDOW


def _window_workspace(workspace: Path) -> Path:
    """Map a linked git worktree to the checkout that owns its repository.

    An agent that runs each session in its own throwaway worktree would
    otherwise get a fresh, empty prompt window per session, so a repeated
    launcher prompt could never be recognised (measured 2026-11-16: every
    worktree-lane window file stopped at ``seq 1``). A linked worktree has a
    ``.git`` *file* pointing at ``<common>/worktrees/<name>``, whose
    ``commondir`` file locates the shared git dir. Anything unreadable or not
    shaped like that keeps the workspace as-is.

    The hook ``cwd`` may be a subdirectory of the worktree, so the nearest
    ancestor holding ``.git`` is the worktree root; the subdirectory maps to the
    same relative path under the owning checkout (``<wt>/sub`` ->
    ``<main>/sub``), so every worktree's ``sub`` shares one window.
    """
    original = Path(workspace)
    try:
        start = original.resolve()
        root = next((d for d in (start, *start.parents) if (d / ".git").exists()), None)
        if root is None:
            return original
        dot_git = root / ".git"
        if not dot_git.is_file():
            return original
        first = dot_git.read_text(encoding="utf-8").splitlines()[0]
        if not first.startswith("gitdir:"):
            return original
        gitdir = Path(first[len("gitdir:") :].strip())
        if not gitdir.is_absolute():
            gitdir = root / gitdir
        common = (
            gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()
        ).resolve()
        if common.name != ".git":
            return original
        return common.parent / start.relative_to(root)
    except (OSError, IndexError, ValueError):
        return original


def _prompt_window_file(workspace: Path, state_dir: Path | None = None) -> Path:
    """Per-workspace prompt-window state file, under the /tmp state root.

    Keyed by workspace because a shared state root serves every agent workspace
    on the box; a prompt repeat is only meaningful inside one workspace. Linked
    worktrees of one repository count as the same workspace.
    """
    import hashlib

    root = STATE_DIR if state_dir is None else state_dir
    resolved = str(_window_workspace(Path(workspace)).resolve()).encode("utf-8")
    digest = hashlib.sha256(resolved).hexdigest()[:16]
    return root / f"prompt-window-{digest}.json"


_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b")
_CLOCK_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")
# Hyphen/underscore/dot/slash-joined identifiers: session labels
# (``bob-autonomous-claude-code-4107``), journal names (``session-883d.md``),
# dated paths. Labels are often all digits, so a "mixed hex" rule alone misses
# them.
# The lookbehind anchors each match at a run start. Without it, a long
# separator-free run (pasted hex/bytecode) is rescanned from every offset, which
# is O(n^2) and pushes the hook past its budget (#3061). Output is unchanged:
# a match can never begin mid-run, because the run start would match first.
_JOINED_ID_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)+")
# Anchored for the same reason as _JOINED_ID_RE: a long digit-free segment
# would otherwise be rescanned from every offset looking for a digit.
_JOINED_SEGMENT_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]*\d[A-Za-z0-9]*")
# Standalone short hashes (``883d``, ``2f8387ce``): hex with a digit and a letter.
_MIXED_HEX_RE = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{4,}\b")


def _normalize_prompt_line(line: str) -> str:
    """Normalize id-like tokens so per-run launcher values do not look novel.

    Standalone plain numbers are kept: "fix issue 123" and "fix issue 456" must
    stay distinct. Inside a joined identifier any segment with a digit becomes
    ``<id>`` (accepting that ``fix-2170`` and ``fix-2171`` then collide).
    """
    line = line.strip()
    line = _UUID_RE.sub("<uuid>", line)
    line = _CLOCK_RE.sub("<time>", line)
    line = _JOINED_ID_RE.sub(lambda m: _JOINED_SEGMENT_RE.sub("<id>", m.group(0)), line)
    return _MIXED_HEX_RE.sub("<hex>", line)


def _prompt_line_keys(prompt_text: str, scope: tuple) -> dict[str, list[str]]:
    """Map each scoped normalized-line digest to its original prompt lines."""
    import hashlib

    keys: dict[str, list[str]] = {}
    for raw in prompt_text.splitlines():
        normalized = _normalize_prompt_line(raw)
        if not normalized:
            continue
        key = hashlib.sha256(
            json.dumps([normalized, scope]).encode("utf-8")
        ).hexdigest()[:24]
        keys.setdefault(key, []).append(raw)
    return keys


class PromptWindow(tuple):
    """``(repeat, prompt_digest)`` plus the text prompt-time matching should use.

    Unpacks as a 2-tuple. ``match_text`` is the novel lines when only some lines
    were seen within the window, else the whole prompt. ``lines_total`` and
    ``lines_novel`` count distinct normalized lines.
    """

    match_text: str
    lines_total: int
    lines_novel: int

    def __new__(
        cls,
        repeat: bool,
        digest: str,
        match_text: str = "",
        lines_total: int = 0,
        lines_novel: int = 0,
    ):
        obj = super().__new__(cls, (repeat, digest))
        obj.match_text = match_text
        obj.lines_total = lines_total
        obj.lines_novel = lines_novel
        return obj


def _int_positions(raw: object) -> dict[str, int]:
    positions: dict[str, int] = {}
    if not isinstance(raw, dict):
        return positions
    for key, value in raw.items():
        try:
            positions[str(key)] = int(value)
        except (TypeError, ValueError, OverflowError):
            continue
    return positions


def _load_prompt_window(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except TimeoutError:
        raise
    except (OSError, ValueError):
        return {"seq": 0, "hashes": {}, "lines": {}}
    if not isinstance(data, dict):
        return {"seq": 0, "hashes": {}, "lines": {}}
    hashes = data.get("hashes")
    if not isinstance(hashes, dict):
        hashes = {}
    lines = data.get("lines")
    if not isinstance(lines, dict):
        lines = {}
    try:
        seq = int(data.get("seq", 0))
    except (TypeError, ValueError, OverflowError):
        seq = 0
    return {"seq": seq, "hashes": hashes, "lines": lines}


def _save_prompt_window(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(path)
    except TimeoutError:
        raise
    except OSError:
        pass  # Fail-open: a state error must never change hook output.


def _advance_prompt_window(path: Path, size: int) -> dict:
    """Read fresh state under the workspace lock and prune expired positions."""
    state = _load_prompt_window(path)
    seq = state["seq"] + 1

    def live(raw: object) -> dict[str, int]:
        return {
            key: position
            for key, position in _int_positions(raw).items()
            if 0 <= seq - position <= size
        }

    return {"seq": seq, "hashes": live(state["hashes"]), "lines": live(state["lines"])}


def _prune_prompt_lock_sidecars(path: Path, keep: Collection[str]) -> None:
    """Unlink expired scoped-prompt lock files that are not currently held.

    JSON expiry only shrinks the hashes map. Each distinct scoped prompt also
    creates ``path.with_suffix(f".{digest}.lock")``, and those directory entries
    would otherwise grow with every historical prompt. Unlink only when a
    non-blocking exclusive lock succeeds, so a live holder keeps its inode.
    Openers must validate their inode after locking: an opener can still be
    waiting on the removed inode when another invocation recreates the path.
    """
    if fcntl is None:
        return
    # path is ``prompt-window-<ws>.json``; sidecars are
    # ``prompt-window-<ws>.<digest>.lock``. Using ``path.name`` would prefix
    # with ``.json.`` and never match.
    prefix = f"{path.stem}."
    suffix = ".lock"
    try:
        entries = list(path.parent.iterdir())
    except OSError:
        return
    for sidecar in entries:
        name = sidecar.name
        if not (name.startswith(prefix) and name.endswith(suffix)):
            continue
        digest = name[len(prefix) : -len(suffix)]
        if not digest or digest in keep:
            continue
        handle = None
        try:
            handle = sidecar.open("a", encoding="utf-8")
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            sidecar.unlink()
        except OSError:
            pass
        finally:
            if handle is not None:
                handle.close()


@contextmanager
def check_prompt_repeat(
    prompt_text: str,
    workspace: Path,
    *,
    window: int | None = None,
    state_dir: Path | None = None,
    scope: tuple = (),
):
    """Serialize checking and successful processing of a scoped prompt.

    Yields a :class:`PromptWindow`, which unpacks as ``(repeat, prompt_digest)``.
    Novelty is per line: each non-blank line is normalized
    (:func:`_normalize_prompt_line`) and checked against the lines recorded in
    the last ``window`` prompt events for this workspace. ``repeat`` is True
    when every line was seen; the caller then emits an empty payload (reason
    ``fixed_prompt_repeat``) instead of re-injecting the same documents that a
    fixed launcher prompt always matches. When only some lines were seen,
    ``match_text`` holds just the novel lines, so per-run boilerplate cannot
    pin the prompt-time cap while event-specific text still drives matching.

    Only novel lines refresh their position. A seen line keeps its old one, so
    boilerplate ages out of the window and is matched again after ``window``
    events — otherwise a permanently fixed prompt would be recorded forever by
    its own repeats and never inject at all. This is a cooldown, not a
    permanent block. The caller must return normally after emitting its decision;
    exceptions (including SystemExit) do not commit the position. ``window == 0``
    disables the check, as does unavailable POSIX locking. State I/O errors fail
    open, but budget timeouts propagate. Only identical scoped prompts serialize
    processing; the workspace lock covers short state transactions, not matching.
    Different prompts that share lines and overlap may both treat the shared
    lines as novel (fail-open: an extra injection, never a lost one).
    The post-output workspace reacquire is bounded: it retries non-blocking
    for a short deadline and skips the commit (fail-open) rather than hanging
    after SIGALRM is disarmed.
    """
    import hashlib

    # Surrounding whitespace is transport noise, not user intent: strip so a
    # prompt that differs only by a trailing newline counts as the same prompt.
    digest = hashlib.sha256(
        json.dumps([prompt_text.strip(), scope]).encode("utf-8")
    ).hexdigest()
    line_keys = _prompt_line_keys(prompt_text, scope)
    whole = PromptWindow(False, digest, prompt_text, len(line_keys), len(line_keys))
    size = prompt_repeat_window() if window is None else max(int(window), 0)
    if size == 0 or fcntl is None:
        yield whole
        return
    prompt_lock = None
    state_lock = None
    try:
        path = _prompt_window_file(workspace, state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Always take the scoped prompt lock first, avoiding lock-order cycles.
        # Pruning may unlink an unlocked inode after we open it but before we
        # acquire its lock. Retry stale handles; once the current inode is
        # locked, pruning's non-blocking flock cannot unlink it during matching.
        prompt_path = path.with_suffix(f".{digest}.lock")
        while True:
            prompt_lock = prompt_path.open("a", encoding="utf-8")
            fcntl.flock(prompt_lock, fcntl.LOCK_EX)
            held = os.fstat(prompt_lock.fileno())
            try:
                current = prompt_path.stat()
            except FileNotFoundError:
                current = None
            if current is not None and (held.st_dev, held.st_ino) == (
                current.st_dev,
                current.st_ino,
            ):
                break
            prompt_lock.close()
            prompt_lock = None
        state_lock = path.with_suffix(".lock").open("a", encoding="utf-8")
        fcntl.flock(state_lock, fcntl.LOCK_EX)
        state = _advance_prompt_window(path, size)
        novel = [
            key
            for key in line_keys
            if key not in state["lines"] or (state["seq"] - state["lines"][key]) >= size
        ]
        repeat = bool(line_keys) and not novel
        if len(novel) == len(line_keys):
            decision = whole
        else:
            novel_text = "\n".join(line for key in novel for line in line_keys[key])
            decision = PromptWindow(
                repeat, digest, novel_text, len(line_keys), len(novel)
            )
        fcntl.flock(state_lock, fcntl.LOCK_UN)
    except TimeoutError:
        if state_lock is not None:
            state_lock.close()
        if prompt_lock is not None:
            prompt_lock.close()
        raise
    except (OSError, ValueError, TypeError):
        if state_lock is not None:
            state_lock.close()
        if prompt_lock is not None:
            prompt_lock.close()
        yield whole
        return
    try:
        # Only this scoped prompt stays locked during matching. A timeout,
        # exception or process death publishes no successful position.
        yield decision
        try:
            # Bounded, not blocking: emit helpers have already disarmed
            # SIGALRM, so a plain LOCK_EX here would hang until the harness
            # kills us and discards the already-written context. Retry
            # LOCK_NB until a short deadline; skip the commit if the
            # workspace lock stays held — extra injection later is fail-open.
            deadline = time.monotonic() + 0.5
            while True:
                try:
                    fcntl.flock(state_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        return
                    time.sleep(0.01)
            # Other prompts may have completed while we matched: merge against
            # fresh state rather than overwriting their events or hashes.
            state = _advance_prompt_window(path, size)
            if not repeat:
                state["hashes"][digest] = state["seq"]
            for key in novel:
                state["lines"][key] = state["seq"]
            _save_prompt_window(path, state)
            _prune_prompt_lock_sidecars(path, set(state["hashes"]) | {digest})
        except TimeoutError:
            raise
        except (OSError, ValueError, TypeError):
            pass  # Output already succeeded; state bookkeeping is fail-open.
    finally:
        state_lock.close()
        prompt_lock.close()


# A pointer render puts its ``*Source:`` line right after the "(skill pointer)"
# or "(lesson pointer)" heading; transcripts store that newline raw or JSON-escaped.
_TRANSCRIPT_SOURCE_RE = re.compile(
    r"(?P<pointer>\((?P<oversized>oversized )?(?:skill|lesson) pointer\)(?:\\n|\n))?"
    r"\*Source: (?P<path>[^*]+)\*"
)


def get_already_injected(
    session_id: str,
    transcript_path: str | None = None,
    *,
    include_pointers: bool = False,
) -> set[str]:
    """Get set of lesson paths already injected in this session.

    Uses state with transcript fallback. Ordinary pointers require
    ``include_pointers`` so later prompts can show the full body;
    oversized pointers are final and always count, even after state loss.
    """
    injected: set[str] = set()
    # In pointer mode every event renders pointers, so a repeat pointer is
    # suppressed on prompt events too.
    include_pointers = include_pointers or pointer_mode()

    # From state file
    state = load_session_state(session_id)
    injected.update(state.get("injected", []))
    if include_pointers:
        injected.update(state.get("pointed", []))

    # From transcript (catches lessons from before state tracking)
    if transcript_path:
        try:
            with open(transcript_path, encoding="utf-8") as f:
                for line in f:
                    for m in _TRANSCRIPT_SOURCE_RE.finditer(line):
                        provisional = m.group("pointer") and not m.group("oversized")
                        if provisional and not include_pointers:
                            continue
                        injected.add(m.group("path").strip())
        except TimeoutError:
            raise  # hook budget alarm: must reach the top-level handler
        except Exception:
            pass

    return injected


# --- Match text extraction ---


def build_pretool_match_text(tool_name: str, tool_input: dict) -> str:
    """Build match text from PreToolUse tool name and input fields."""
    parts = []

    # Extract relevant fields from tool input.
    # `command` is handled separately: quoted literals are stripped first because
    # grep patterns, python -c strings, etc. are data not intent and dominate the
    # false-match class (measured in session 72ce: every misfire was a quoted literal).
    for key in (
        "file_path",
        "pattern",
        "prompt",
        "query",
        "url",
        "description",
        "message",
    ):
        val = tool_input.get(key)
        if val and isinstance(val, str):
            parts.append(val)

    command = tool_input.get("command")
    if command and isinstance(command, str):
        parts.append(_strip_quoted_spans(command))

    return " ".join(parts)


def extract_recent_transcript_text(
    transcript_path: str | None,
    max_messages: int = 1,
    max_chars_per_message: int = 800,
    max_total_chars: int = 1500,
) -> str:
    """Extract text from the most recent tool-result message in the transcript.

    Broadens lesson matching beyond tool input — lessons can be triggered by
    keywords appearing in tool outputs (e.g. "merge conflicts" in a Bash
    output triggers the PR conflict lesson even if the user prompt is just
    "fix it").

    Only includes tool_result content (actual command outputs, errors, file
    contents). Assistant text blocks are excluded — they contain incidental
    keyword mentions from reasoning/discussion that cause ~90% false positive
    rate (measured via LLM-as-judge in session 260).

    Window reduced from 6→1 message (session 269): matching against 6 recent
    tool outputs caused 95% noop rate because old outputs contain incidental
    keywords. Only the MOST RECENT tool output is relevant for "what just
    happened" lesson triggers.

    Skips: system prompt, assistant text blocks, tool_use inputs.
    Includes: tool_result content (string, or the text blocks of a list),
    most recent message only. Parallel results in one message share a window
    entry; an all-empty result message still replaces the window. Each sibling
    gets its own character budget. The total cap prioritizes newer results'
    prefixes, then returns the retained text in transcript order.
    """
    if not transcript_path or max_messages <= 0:
        return ""
    try:
        recent: deque[list[str]] = deque(maxlen=max_messages)
        with open(transcript_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue

                entry_type = entry.get("type", "")
                message = entry.get("message", {})
                role = message.get("role", "")
                content = message.get("content", "")

                # Tool result content only (skip assistant text — too noisy).
                # Parallel siblings share one window entry: an empty/image
                # sibling must not evict useful text, but an all-empty message
                # still clears stale output from the previous message (#3063).
                if entry_type == "user" and role == "user":
                    if results := _message_tool_results(content):
                        recent.append(results)

        return _select_window(recent, max_chars_per_message, max_total_chars)
    except TimeoutError:
        raise  # hook budget alarm: must reach the top-level handler
    except Exception:
        return ""


# --- Output helpers ---


def emit_empty(
    event_name: str, session_id: str | None = None, reason: str = ""
) -> None:
    """Emit empty hook output (no context to inject).

    With ``session_id``, also records a measured-zero emission receipt.
    """
    # For PreToolUse, exit 0 with no output is cleanest — doesn't interfere
    # with permissions. For UserPromptSubmit, we emit the standard structure.
    _disarm_hook_budget()
    if event_name == "UserPromptSubmit":
        json.dump(
            {"hookSpecificOutput": {"hookEventName": event_name}},
            sys.stdout,
        )
        sys.stdout.flush()
    if session_id:
        if not _GPTME_RAG_AVAILABLE and reason != "hook_budget_timeout":
            reason = "dependency_missing"
        _write_emission_receipt(session_id, event_name, 0, "empty", reason)


def _is_skill_path(path: str) -> bool:
    """True if the matched file is a SKILL.md (pointer-inject on PreToolUse)."""
    return Path(path).name.lower() == "skill.md"


def _renders_as_lesson_pointer(m: dict) -> bool:
    """True if a non-skill lesson renders as Rule + path: in pointer mode, or
    when its body alone is over the event budget (``mark_oversized_lessons``)."""
    return (
        _lp is not None
        and (pointer_mode() or bool(m.get("oversized")))
        and not _is_skill_path(m["path"])
        and not m.get("is_memory")
        and _lp.extract_rule(m.get("body", "")) is not None
    )


def _renders_as_pointer(m: dict, event_type: str) -> bool:
    """True if this match is emitted as a pointer rather than its body."""
    if pointer_mode() and m.get("is_memory"):
        return False
    if _is_skill_path(m["path"]):
        return event_type == "PreToolUse" or pointer_mode() or bool(m.get("oversized"))
    return _renders_as_lesson_pointer(m)


def _render_lesson(m: dict, event_type: str) -> list[str]:
    """Render one matched lesson as context lines.

    On PreToolUse, whole SKILL.md documents are rendered as a compact pointer
    (name + description + path) instead of the full body — a ~3,000-token bet
    on a low-confidence trigger. Lessons (small by design, 30-50 lines) and all
    UserPromptSubmit matches keep full-body injection.

    With ``CONTEXT_RENDER_MODE=pointer`` skills point on both events, and a
    lesson renders as its verbatim ``## Rule`` plus its source path. A lesson
    without an extractable Rule, and every memory, keep the full body. A lesson
    or skill over the event byte budget renders as its pointer in either mode.
    """
    oversized = "oversized " if m.get("oversized") else ""
    if _renders_as_lesson_pointer(m):
        lines = _lp.render_lesson_pointer(m, _lp.extract_rule(m["body"]) or "")
        lines[0] = f"### {m['title']} ({oversized}lesson pointer)"
        return lines
    if _renders_as_pointer(m, event_type):
        desc = m.get("description", "").strip()
        lines = [f"### {m['title']} ({oversized}skill pointer)"]
        lines.append(f"*Source: {m['path']}*")
        if desc:
            lines.append(f"*Description: {desc}*")
        lines.append(f"*Read the full skill at `{m['path']}` when relevant.*")
        return lines
    return [
        f"### {m['title']}",
        f"*Source: {m['path']}*\n",
        m["body"],
        "",
    ]


def format_lessons(
    matches: list[dict],
    already_injected: set[str],
    event_type: str = "UserPromptSubmit",
) -> str:
    """Format matched lessons as markdown context."""
    parts: list[str] = []

    for m in matches:
        if m["path"] in already_injected:
            continue
        parts.extend(_render_lesson(m, event_type))

    if not parts:
        return ""

    return "## Matched Lessons (auto-injected)\n\n" + "\n".join(parts)


# --- Byte budget ---


def _budget_from_env(name: str, default: int) -> int:
    """Read one byte budget; ``0`` disables it, malformed values keep the default."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(int(raw), 0)
    except ValueError:
        return default


def byte_budgets() -> tuple[int, int]:
    """Configured (per-event, per-session) byte budgets; ``0`` means unlimited."""
    return (
        _budget_from_env(EVENT_BYTE_BUDGET_ENV, DEFAULT_EVENT_BYTE_BUDGET),
        _budget_from_env(SESSION_BYTE_BUDGET_ENV, DEFAULT_SESSION_BYTE_BUDGET),
    )


def _context_bytes(matches: list[dict], event_type: str) -> int:
    return len(format_lessons(matches, set(), event_type=event_type).encode("utf-8"))


def mark_oversized_lessons(matches: list[dict], budget: int) -> list[dict]:
    """Flag lessons and skills whose body never fits, even in a fresh session.
    Only lessons with a Rule and skills have a fallback pointer. Measure the
    prompt body even on tool events, so an oversized skill's pointer is final.
    """
    full = "UserPromptSubmit"
    return [
        {**m, "oversized": True}
        if _context_bytes([m], full) > budget
        and not m.get("is_memory")
        and _renders_as_pointer({**m, "oversized": True}, full)
        else m
        for m in matches
    ]


def fit_lessons_to_budget(
    matches: list[dict], event_type: str, allowed: int
) -> tuple[list[dict], list[dict]]:
    """Keep whole lessons, first-fit in priority order, within ``allowed`` bytes.

    Returns ``(kept, dropped)``. The size measured is the formatted context
    including its heading, i.e. exactly what would be emitted. A lesson that
    does not fit is skipped and later, smaller ones may still fit. A single
    lesson larger than ``allowed`` is dropped, never truncated; see
    :func:`mark_oversized_lessons` for one that no event can hold.
    """
    kept: list[dict] = []
    dropped: list[dict] = []
    for m in matches:
        if _context_bytes([*kept, m], event_type) <= allowed:
            kept.append(m)
        else:
            dropped.append(m)
    return kept, dropped


def reserve_lesson_budget(
    session_id: str, matches: list[dict], event_type: str
) -> tuple[list[dict], dict]:
    """Trim ``matches`` to the event and remaining session budget, and debit it.

    Returns ``(kept, receipt_fields)``. The session total lives in the
    session state file (``budget_bytes``) and is read-modify-written under the
    session lock, so concurrent hook processes of one session do not both
    spend the same remainder. The lock is best-effort: if it cannot be taken
    within ``SESSION_STATE_LOCK_WAIT_SECONDS`` the update proceeds unlocked.
    Bytes are debited before emission, so a failed emission over-counts. An
    unreadable or unwritable counter raises instead; the caller then injects
    untrimmed with ``budget_error``, so those bytes are not counted and a
    persistently unwritable state file leaves the budget unenforced.
    """
    event_budget, session_budget = byte_budgets()
    if not matches or (event_budget == 0 and session_budget == 0):
        return matches, {}
    whole = min(b for b in (event_budget, session_budget) if b)
    matches = mark_oversized_lessons(matches, whole)
    # Strict I/O: an unreadable or unwritable counter raises, so the caller
    # falls back to untrimmed injection and marks the receipt, instead of
    # trimming against (or failing to record) a wrong session total.
    with _session_state_lock(session_id):
        state = load_session_state(session_id, strict=True)
        try:
            used = max(int(state.get("budget_bytes", 0)), 0)
        except (TypeError, ValueError):
            used = 0
        limits = []
        if event_budget:
            limits.append(event_budget)
        if session_budget:
            limits.append(max(session_budget - used, 0))
        kept, dropped = fit_lessons_to_budget(matches, event_type, min(limits))
        if kept:
            used += _context_bytes(kept, event_type)
            state["budget_bytes"] = used
            save_session_state(session_id, state, strict=True)
    return kept, {"budget_dropped": len(dropped), "session_bytes": used}


def refund_lesson_budget(session_id, reserved, kept, event_type) -> None:
    """Return the bytes reserved for lessons this hook lost the claim on."""
    refund = _context_bytes(reserved, event_type) - (
        _context_bytes(kept, event_type) if kept else 0
    )
    if refund <= 0:
        return

    def _refund(state: dict) -> None:
        try:
            used = max(int(state.get("budget_bytes", 0)), 0)
        except (TypeError, ValueError):
            return
        state["budget_bytes"] = max(used - refund, 0)

    update_session_state(session_id, _refund)
    _RECEIPT_FIELDS["session_bytes"] = max(
        int(_RECEIPT_FIELDS["session_bytes"]) - refund, 0
    )


def claim_inflight_lessons(
    session_id, matches, event_type="", *, release=False, claimed=None, owner=""
):
    """Claim lessons; cleanup may release only the same acquisition's ``owner``."""
    stamp, kept = time.time(), [] if claimed is None else claimed

    def _update(state: dict) -> None:
        live = {
            p: t
            for p, t in (state.get("inflight") or {}).items()
            if isinstance(t, int | float)
            and stamp - t < max(2 * HOOK_BUDGET_SECONDS, 16)
        }
        taken = set(state.get("injected", [])) | set(live)
        if event_type == "PreToolUse" or pointer_mode():
            taken |= set(state.get("pointed", []))
        owners = state.setdefault("inflight_owners", {})
        kept.extend(m for m in matches if release or m["path"] not in taken)
        for m in kept:
            if not release or (owner and owners.get(m["path"]) == owner):
                live[m["path"]] = 0.0 if release else stamp
                owners[m["path"]] = owner
        state["inflight"] = live
        state["inflight_owners"] = {p: owners.get(p, "") for p in live}

    update_session_state(session_id, _update)
    return kept


def extract_tool_sequence(
    transcript_path: str | None, max_tools: int = 50
) -> list[str]:
    """Extract the sequence of tool names used so far in the session.

    Reads the JSONL transcript and collects tool_use block names from assistant
    messages. Returns the last `max_tools` tools to keep the sequence bounded.
    """
    if not transcript_path:
        return []
    try:
        tools: list[str] = []
        with open(transcript_path, encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if entry.get("type") != "assistant":
                    continue
                msg = entry.get("message", {})
                content = msg.get("content", [])
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            tools.append(block.get("name", "?"))
        return tools[-max_tools:]
    except TimeoutError:
        raise  # hook budget alarm: must reach the top-level handler
    except Exception:
        return []


def log_trajectory_match(
    session_id: str,
    event_type: str,
    tool_sequence: list[str],
    current_tool: str,
    matched_lessons: list[dict],
    already_injected: set[str],
) -> None:
    """Append a trajectory-match record to the daily log.

    Each record captures: when a lesson was matched, what tool sequence preceded it,
    and which lesson fired. Records written before the co-occurrence predictor was
    removed may carry ``predicted`` / ``prediction_lift`` on a lesson entry.

    Log format: one JSON object per line in a daily file.
    """
    newly_matched = [m for m in matched_lessons if m["path"] not in already_injected]
    if not newly_matched:
        return

    try:
        log_dir = _trajectory_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"{time.strftime('%Y-%m-%d')}.jsonl"

        # Build compact n-gram context (last 10 tools)
        recent_tools = tool_sequence[-10:]

        record = {
            "ts": time.time(),
            "session_id": session_id,
            "event": event_type,
            "current_tool": current_tool,
            "tool_seq": recent_tools,
            "tool_count": len(tool_sequence),
            "lessons": [
                {
                    "path": m["path"],
                    "title": m["title"],
                    "score": m.get("score", 0),
                    "matched_by": m.get("matched_by", []),
                }
                for m in newly_matched
            ],
        }

        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        pass  # Never fail the hook for logging


def _get_lesson_events_file(session_id: str) -> Path:
    """Get the path to the lesson events JSONL file for this session.

    Location: /tmp/cc-session-{id}-lessons.jsonl
    Format: append-only, one JSON event per line
    """
    tmpdir = Path(os.environ.get("TMPDIR", "/tmp"))
    # Sanitize session_id for filesystem safety
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", session_id)
    return tmpdir / f"cc-session-{safe_id}-lessons.jsonl"


def _log_lesson_events(
    session_id: str,
    event_type: str,
    matches: list[dict],
    already_injected: set[str],
) -> None:
    """Log structured lesson injection events for efficacy measurement.

    Appends to /tmp/cc-session-{id}-lessons.jsonl with:
    - lesson_name: human-readable lesson title
    - lesson_file: path to .md file
    - match_type: keyword, pattern, skill_name, descriptor or semantic
    - injection_point: UserPromptSubmit or PreToolUse (hook name)
    - sequence_order: ordinal position in this injection (1, 2, 3, ...)
    - timestamp_inject: ISO8601 UTC timestamp when lesson was matched

    Never fails the hook for logging failures.
    """
    events_to_log = []

    # Log keyword/pattern/semantic matches
    for i, lesson in enumerate(matches, start=1):
        if lesson["path"] in already_injected:
            continue

        # Determine match_type from matched_by field
        matched_by = lesson.get("matched_by", [])
        match_type = "unknown"
        if matched_by:
            first_match = matched_by[0].lower()
            if "skill:" in first_match:
                match_type = "skill_name"
            elif "pattern:" in first_match:
                match_type = "pattern"
            elif "bm25:" in first_match:
                match_type = "semantic"
            elif "descriptor:" in first_match or first_match.startswith(
                ("name:", "description:", "tags:")
            ):
                # Skill descriptor-overlap matches (upstream _score_skill_descriptor)
                match_type = "descriptor"
            else:
                # Default to keyword for simple matches
                match_type = "keyword"

        events_to_log.append(
            {
                "lesson_name": lesson.get("title", ""),
                "lesson_file": lesson.get("path", ""),
                "match_type": match_type,
                "injection_point": event_type,
                "sequence_order": i,
                "timestamp_inject": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        )

    if not events_to_log:
        return

    # Append events to the session's lesson events file
    try:
        events_file = _get_lesson_events_file(session_id)
        with open(events_file, "a", encoding="utf-8") as f:
            for event in events_to_log:
                f.write(json.dumps(event) + "\n")
    except Exception:
        pass  # Never fail the hook for logging


# After the budget expires the alarm keeps firing at this interval until it is
# disarmed. A broad ``except Exception`` (or the selector's own TimeoutError
# handler) that swallows one alarm therefore cannot leave the rest of the hook
# unbounded: the next alarm interrupts it again and reaches the top level.
_BUDGET_REFIRE_SECONDS = 0.05


def _arm_hook_budget(seconds: float) -> None:
    """Hard wall-clock budget. A timed-out hook's stdout is discarded."""
    if not hasattr(signal, "SIGALRM") or not hasattr(signal, "setitimer"):
        return

    def _handler(_signum, _frame):
        raise TimeoutError("match-lessons hook budget exceeded")

    signal.signal(signal.SIGALRM, _handler)
    signal.setitimer(signal.ITIMER_REAL, seconds, _BUDGET_REFIRE_SECONDS)


def _disarm_hook_budget() -> None:
    if hasattr(signal, "setitimer"):
        signal.setitimer(signal.ITIMER_REAL, 0.0)


# Prefix, not COMMAND: the precision path reads LESSONS_SELECTOR_GUARDS on its own.
_SELECTOR_KEY = b"LESSONS_SELECTOR_"
# tomlkit/tomllib decode ``"LESSONS\u005fSELECTOR_COMMAND"`` to the real key.
# A literal scan of LESSONS_SELECTOR_ would miss it and skip a configured selector.
_TOML_UNICODE_ESCAPE_RE = re.compile(rb"\\u[0-9a-fA-F]{4}|\\U[0-9a-fA-F]{8}")


def _selector_possibly_configured() -> bool:
    """Byte-scan the user config layers so absent ``LESSONS_SELECTOR_*`` keys skip
    the ~90 ms ``gptme.config`` import. Anything unusual answers True (real loader)."""
    try:
        # gptme's loader hardcodes ~/.config (ignores XDG_CONFIG_HOME); match it.
        cfg_dir = os.path.expanduser("~/.config/gptme")
        if not os.path.isabs(cfg_dir) or not os.path.exists(
            os.path.join(cfg_dir, "config.toml")
        ):
            return True
        for name in ("config.runtime.toml", "config.toml", "config.local.toml"):
            try:
                with open(os.path.join(cfg_dir, name), "rb") as fh:
                    data = fh.read()
                if _SELECTOR_KEY in data or _TOML_UNICODE_ESCAPE_RE.search(data):
                    return True
            except FileNotFoundError:
                continue
        return False
    except Exception:
        return True


def _selector_settings() -> dict:
    """Only global user configuration may authorize selector execution/spend."""
    if not _selector_possibly_configured():
        return {}
    try:
        from gptme.config import load_user_config

        return load_user_config().env
    except Exception:
        return {}


def _selector_exempt(item: dict, guards: set[str]) -> bool:
    """Canonical protected-item policy for selection and final precision evidence."""
    path = Path(str(item["path"]).lower())
    return bool(
        item.get("is_memory")
        or item.get("always_apply")
        or item.get("alwaysApply")
        or str(item.get("priority", "")).lower() == "critical"
        or _classify_lesson(item["path"])[0] == "exempt"
        or any(
            guard in (str(path), path.name, path.stem, path.parent.name)
            or str(path).endswith("/" + guard.lstrip("./"))
            for guard in guards
        )
    )


_SELECTOR_EXPERIMENT = "shared-lesson-selector-v1"
_SELECTOR_LIVE_SUFFIX = ".live.json"


def _check_enrollment_admission(enrollment_dir: str, run_id: str) -> bool:
    """Return True only if this session is an authorized treatment arm.

    Controls, rehearsal arms, and unenrolled sessions always return False so
    the shared service is never called — zero calls even when global selector
    settings are configured.  Reads two immutable files written by
    shared_lesson_enrollment.py; never modifies state.
    """
    import uuid

    try:
        if str(uuid.UUID(run_id)) != run_id:
            return False
        directory = Path(enrollment_dir)
        enrollment_path = directory / f"{run_id}.json"
        if not enrollment_path.exists():
            return False
        enrollment = json.loads(enrollment_path.read_text(encoding="utf-8"))
        if (
            enrollment.get("experiment") != _SELECTOR_EXPERIMENT
            or enrollment.get("run_id") != run_id
            or enrollment.get("arm") != "treatment"
        ):
            return False  # controls always skip the service
        live_path = directory / f"{run_id}{_SELECTOR_LIVE_SUFFIX}"
        if not live_path.exists():
            return False
        live_auth = json.loads(live_path.read_text(encoding="utf-8"))
        return (
            live_auth.get("experiment") == _SELECTOR_EXPERIMENT
            and live_auth.get("run_id") == run_id
            and live_auth.get("arm") == "treatment"
            and live_auth.get("selection_authorized") is True
        )
    except Exception:
        return False


def select_advisory_lessons(matches: list[dict], hook_input: dict) -> list[dict]:
    """Opt-in transport to the shared selector; preserve guards and memories."""
    import selectors
    import subprocess
    import tempfile

    settings = _selector_settings()
    command_json = settings.get("LESSONS_SELECTOR_COMMAND", "")
    guards = {
        item.strip().lower().replace("\\", "/")
        for item in settings.get("LESSONS_SELECTOR_GUARDS", "").split(",")
        if item.strip()
    }
    if not command_json or not guards or os.name != "posix":
        return matches
    session_id = hook_input.get("session_id")
    if not isinstance(session_id, str) or not session_id or session_id == "unknown":
        return matches

    # Gate: only authorized treatment arms reach the shared service.
    # Controls and rehearsal/unenrolled sessions use the deterministic matcher
    # and make zero selection calls even when global selector settings exist.
    _run_id = os.environ.get("BOB_SESSION_ID", "")
    _enrollment_dir = os.environ.get("BOB_LESSON_ENROLLMENT_REHEARSAL_DIR", "")
    if not _check_enrollment_admission(_enrollment_dir, _run_id):
        return matches

    advisory = {
        item["path"]: item for item in matches if not _selector_exempt(item, guards)
    }
    if not advisory:
        return matches
    try:
        command = json.loads(command_json)
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) and arg for arg in command)
        ):
            return matches
        timeout = float(settings.get("LESSONS_SELECTOR_TIMEOUT", "2"))
        if not math.isfinite(timeout) or not 0 < timeout <= min(
            30, HOOK_BUDGET_SECONDS / 2
        ):
            return matches
        max_calls = int(settings.get("LESSONS_SELECTOR_MAX_CALLS", "0"))
        model = settings.get("LESSONS_SELECTOR_MODEL")
        if not model or not 0 < max_calls <= 10:
            return matches
        state = load_session_state(session_id)
        prompt_event = hook_input.get("hook_event_name") == "UserPromptSubmit"
        query = (
            hook_input.get("prompt", "")
            if prompt_event
            else state.get("selector_query", "")
        )
        if not isinstance(query, str) or not query.strip():
            return matches
        if prompt_event:
            update_session_state(
                session_id, lambda state: state.update(selector_query=query)
            )
        request = {
            "version": 1,
            "runtime": "claude-code",
            "session_id": session_id,
            "event_kind": "user_prompt" if prompt_event else "tool",
            "query": query,
            "context_fingerprint": json.dumps(
                {
                    "workspace": str(get_workspace()),
                    "repo": os.environ.get("GPTME_CURRENT_REPO", ""),
                    "category": detect_session_category(),
                },
                sort_keys=True,
            ),
            "policy_version": json.dumps(
                {
                    "adapter": 1,
                    "guards": sorted(guards),
                    "manifest": _load_policy_manifest().get("version", 1),
                }
            ),
            "candidates": [
                {
                    "id": path,
                    "description": item.get("description") or item.get("title", ""),
                    "metadata": {
                        "keywords": item.get("keywords", []),
                        "tags": item.get("tags", []),
                    },
                }
                for path, item in advisory.items()
            ],
            "fallback_ids": list(advisory),
            "max_results": 3,
            "model": model,
            "max_calls_per_session": max_calls,
            "timeout_seconds": timeout,
        }
        payload = json.dumps(request).encode()
        if len(payload) > 1_048_576:
            return matches
        # Bound both elapsed time and bytes while draining the CLI output.
        with tempfile.TemporaryFile() as source:
            source.write(payload)
            source.seek(0)
            process = subprocess.Popen(
                command,
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            raw = bytearray()
            deadline = time.monotonic() + timeout + 0.25
            timed_out = False
            try:
                assert process.stdout is not None
                with process.stdout, selectors.DefaultSelector() as poller:
                    poller.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not poller.select(remaining):
                            timed_out = True
                            raise TimeoutError("selector deadline exceeded")
                        chunk = os.read(process.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        raw.extend(chunk)
                        if len(raw) > 1_048_576:
                            raise ValueError("selector output too large")
                    process.wait(timeout=max(0.001, deadline - time.monotonic()))
            finally:
                # Kill the whole group on timeout even when the direct child has
                # already exited: a grandchild can inherit the stdout pipe and
                # keep this read loop blocked until the deadline. Leaving it
                # running would stall every subsequent invocation.
                if process.returncode is None or timed_out:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
            if process.returncode:
                return matches
            result = json.loads(raw)
        if (
            not isinstance(result, dict)
            or type(result.get("version")) is not int
            or result["version"] != 1
        ):
            return matches
        status, ids = result.get("status"), result.get("ids")
        if status not in ("selected", "empty") or not isinstance(ids, list):
            return matches
        if any(not isinstance(item, str) or item not in advisory for item in ids):
            return matches
        if (status == "empty" and ids) or (status == "selected" and not ids):
            return matches
        selected = set(dict.fromkeys(ids))
        if len(selected) != len(ids) or len(selected) > request["max_results"]:
            return matches
        return [
            item
            for item in matches
            if item["path"] not in advisory or item["path"] in selected
        ]
    except (
        OSError,
        ValueError,
        TypeError,
        RecursionError,
        subprocess.TimeoutExpired,
        TimeoutError,
    ):
        return matches


def main():
    _RECEIPT_FIELDS.clear()
    # Read hook input from stdin
    try:
        raw_input = _STDIN_CACHE if _STDIN_CACHE is not None else sys.stdin.read()
        hook_input = json.loads(raw_input)
    except (json.JSONDecodeError, Exception):
        sys.exit(0)
    # Valid JSON of the wrong shape fails open like unparseable input.
    if not isinstance(hook_input, dict):
        sys.exit(0)

    # Detect event type from hook_event_name (available in all hook inputs)
    event_type = hook_input.get("hook_event_name", "UserPromptSubmit")
    session_id = hook_input.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        session_id = "unknown"
    transcript_path = hook_input.get("transcript_path")
    if not isinstance(transcript_path, str):
        transcript_path = None
    if not _GPTME_RAG_AVAILABLE:
        _warn_dependency_missing()
        if not _SHELL_MATCH_AVAILABLE:
            emit_empty(event_type, session_id, "dependency_missing")
            sys.exit(0)
        # The lesson fallback is empty, but keyword memories use an independent
        # matcher. Continue through that path and annotate the final receipt.
    # Preserve user intent before all early returns (including no-match).
    private_dir = os.environ.get("BOB_LESSON_PRECISION_DIR", "")
    if private_dir and event_type == "UserPromptSubmit":
        try:
            from context.lesson_precision import save_intent

            save_intent(Path(private_dir), session_id, hook_input.get("prompt", ""))
        except Exception:
            pass  # Missing private evidence never changes matching/output.

    # --- Build match text based on event type ---
    lesson_bm25_text: str | None = None  # PreToolUse: tool input only
    if event_type == "UserPromptSubmit":
        match_text = hook_input.get("prompt", "")
        if not isinstance(match_text, str):
            match_text = ""
        max_results = MAX_PROMPT_LESSONS
        # Prompt suppression must not suppress the intent used by tool-time
        # selection. Retain raw queries only for enrolled, authorized treatment.
        if (
            isinstance(match_text, str)
            and match_text.strip()
            and isinstance(session_id, str)
            and session_id not in ("", "unknown")
            and _check_enrollment_admission(
                os.environ.get("BOB_LESSON_ENROLLMENT_REHEARSAL_DIR", ""),
                os.environ.get("BOB_SESSION_ID", ""),
            )
        ):
            update_session_state(
                session_id, lambda state: state.update(selector_query=match_text)
            )

    elif event_type == "PreToolUse":
        state = load_session_state(session_id)
        # Before the throttle: a body read is evidence regardless of matching.
        if _lp is not None:
            _lp.record_fetches(
                _get_lesson_receipts_file(session_id),
                session_id,
                state.get("pointed") or [],
                hook_input,
                RECEIPT_VERSION,
            )
        # Throttle: skip if we matched recently
        elapsed = time.time() - state.get("last_pretool", 0)
        if elapsed < PRETOOL_COOLDOWN_SECONDS:
            emit_empty(event_type, session_id, "cooldown")
            sys.exit(0)

        tool_name = hook_input.get("tool_name", "")
        tool_input = hook_input.get("tool_input", {})
        if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
            emit_empty(event_type, session_id, "invalid_tool_input")
            sys.exit(0)

        tool_match_text = build_pretool_match_text(tool_name, tool_input)
        # Also match against most recent tool output (not assistant text)
        # so lessons fire on *what just happened* (e.g. merge conflict in
        # last Bash output → inject conflict lesson for next tool call).
        transcript_text = extract_recent_transcript_text(transcript_path)
        lesson_bm25_text = tool_match_text
        match_text = (
            f"{tool_match_text}\n{transcript_text}"
            if transcript_text
            else tool_match_text
        )
        max_results = MAX_PRETOOL_LESSONS

    else:
        # Unknown event type — no-op
        sys.exit(0)

    # Strip system-reminder blocks from match text — these contain previously
    # injected lesson content whose keywords would self-referentially re-match
    # (gptme-contrib#341). Filtering here covers both event types.
    reminder_re = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
    match_text = reminder_re.sub("", match_text)
    if lesson_bm25_text is not None:
        lesson_bm25_text = reminder_re.sub("", lesson_bm25_text)

    if not match_text.strip():
        emit_empty(event_type, session_id, "empty_match_text")
        sys.exit(0)

    workspace = get_workspace()
    session_cat = detect_session_category()
    current_repo = os.environ.get("GPTME_CURRENT_REPO") or None
    harness = detect_harness()
    project_cwd = hook_input.get("cwd")
    project_workspace = (
        Path(project_cwd)
        if isinstance(project_cwd, str) and Path(project_cwd).is_absolute()
        else Path.cwd()
    )
    # HOLDOUT_LESSONS changes which documents can be emitted, so it is part of
    # the matching scope. A holdout run that suppresses every match must not
    # later skip a non-holdout run of the same prompt as a fixed-prompt repeat.
    holdout_lessons = parse_holdout_lessons_env()
    scope = (
        # Share both the state file and its keys across linked worktrees.
        # Keep project_workspace unchanged for project-local lesson discovery.
        str(_window_workspace(project_workspace).resolve()),
        current_repo,
        # Like HOLDOUT_LESSONS, this setting changes which documents can be emitted.
        "*" if includes_gated_lessons(session_cat) else session_cat,
        harness,
        tuple(sorted(holdout_lessons)),
    )

    # --- Fixed-prompt window (UserPromptSubmit only) ---
    # A launcher that sends the same boilerplate prompt every run would otherwise
    # re-inject the same documents indefinitely, because per-session dedup starts
    # empty on every run. Skipping here leaves tool-time matching intact.
    window = (
        check_prompt_repeat(match_text, workspace, scope=scope)
        if event_type == "UserPromptSubmit"
        else nullcontext(PromptWindow(False, "", match_text))
    )
    with window as decision:
        repeated = decision[0]
        if event_type == "UserPromptSubmit" and decision.lines_total:
            _RECEIPT_FIELDS["prompt_lines"] = decision.lines_total
            _RECEIPT_FIELDS["prompt_novel_lines"] = decision.lines_novel
        # Only lines not seen within the window drive prompt-time matching.
        match_text = decision.match_text or match_text
        if repeated:
            emit_empty(event_type, session_id, "fixed_prompt_repeat")
        else:
            _match_and_emit(
                hook_input,
                event_type,
                session_id,
                transcript_path,
                match_text,
                max_results,
                workspace,
                project_workspace,
                session_cat,
                current_repo,
                harness,
                holdout_lessons,
                lesson_bm25_text=lesson_bm25_text,
            )
    sys.exit(0)


def _match_and_emit(
    hook_input,
    event_type,
    session_id,
    transcript_path,
    match_text,
    max_results,
    workspace,
    project_workspace,
    session_cat,
    current_repo,
    harness,
    holdout_lessons,
    lesson_bm25_text=None,
):
    # --- Scan and match lessons and keyworded memories ---
    import uuid

    lesson_dirs = load_lesson_dirs(workspace)
    lessons = scan_lessons(lesson_dirs)
    lessons = filter_by_harness(lessons, harness)
    # Agents whose launcher sets no category can opt out of dropping gated lessons.
    if not includes_gated_lessons(session_cat):
        lessons = filter_by_session_category(lessons, session_cat)
    lessons = filter_by_repo(lessons, current_repo)

    score_kwargs: dict = {"skill_bm25_min_z": SKILL_BM25_MIN_Z}
    # Corpus has grown ~2× since z=4.0 was calibrated (450→930 lessons).
    # Raise the gate to suppress weak BM25-only matches (precision regression fix).
    score_kwargs["bm25_min_z"] = 6.0
    # Tool events carry no user intent, so descriptor/BM25 overlap alone
    # must not inject a skill pointer there; prompt-time matching is unchanged.
    score_kwargs["routed_skills_only"] = event_type == "PreToolUse"
    raw_matches = (
        score_lessons(lessons, match_text, max_results=max_results, **score_kwargs)
        if lesson_bm25_text is None
        else score_pretool_lessons(
            lessons,
            lesson_bm25_text,
            match_text,
            max_results=max_results,
            **score_kwargs,
        )
    )
    raw_matches.extend(
        score_memories(
            workspace, match_text, max_results, project_workspace=project_workspace
        )
    )
    raw_matches.sort(key=lambda match: -match["score"])
    # A configured lesson directory can also expose a memory's physical file.
    # Keep one candidate across both sources before applying the shared cap.
    unique_matches: dict[Path, dict] = {}
    for match in raw_matches:
        existing_match = unique_matches.setdefault(Path(match["path"]).resolve(), match)
        if match.get("is_memory"):
            existing_match["is_memory"] = True
    raw_matches = list(unique_matches.values())[:max_results]
    if event_type == "PreToolUse":
        # Arm the cooldown only once the scan/match work has completed. Empty
        # injection is the common case, so arm before the no-match early exit
        # (otherwise the cooldown never fires and every tool call re-scans at
        # full price). Arming after the work — not before it — means a hook
        # timeout cannot suppress the next invocation for the cooldown window.
        update_session_state(
            session_id, lambda state: state.update(last_pretool=time.time())
        )
    if not raw_matches:
        emit_empty(event_type, session_id, "no_match")
        return

    # --- Dedup: skip already-injected lessons ---
    already_injected = get_already_injected(
        session_id, transcript_path, include_pointers=event_type == "PreToolUse"
    )

    # --- Holdout filtering (A/B testing via HOLDOUT_LESSONS env var) ---
    matches = filter_held_out_lessons(raw_matches, holdout_lessons)

    matches = select_advisory_lessons(matches, hook_input)

    # --- Randomized dropout for causal LOO (mirrors gptme/lessons/auto_include.py) ---
    # Log both arms here, before format_lessons / already-injected filtering.
    matches = _apply_lesson_dropout(
        matches, session_id, workspace, event_type=event_type
    )

    skill_cap = (
        MAX_PROMPT_SKILLS if event_type == "UserPromptSubmit" else MAX_PRETOOL_SKILLS
    )
    matches = [m for m in matches if m["path"] not in already_injected]
    matches = apply_skill_cap(matches, skill_cap)

    # --- Byte budget: keep whole lessons in priority order, before logging and
    # before dedup is committed, so a trimmed lesson stays eligible later ---
    if matches:
        try:
            matches, budget_fields = reserve_lesson_budget(
                session_id, matches, event_type
            )
        except TimeoutError:
            raise
        except Exception:
            # Fail open: a budget accounting error must never block injection.
            budget_fields = {"budget_error": True}
        _RECEIPT_FIELDS.update(budget_fields)
        if not matches:
            emit_empty(event_type, session_id, "byte_budget")
            return
    candidates, matches, owner = matches, [], uuid.uuid4().hex
    try:
        claim_inflight_lessons(
            session_id, candidates, event_type, claimed=matches, owner=owner
        )
        if "session_bytes" in _RECEIPT_FIELDS and len(matches) < len(candidates):
            # The budget was debited before the claim; lessons a parallel hook
            # won are emitted there, not here, so refund them (#3064).
            refund_lesson_budget(session_id, candidates, matches, event_type)
        # Phase 1a efficacy events.
        _log_lesson_events(session_id, event_type, matches, already_injected)
        context = format_lessons(matches, already_injected, event_type=event_type)
        if not context:
            emit_empty(event_type, session_id, "all_suppressed")
            return
        # --- Log trajectory data ---
        tool_sequence = extract_tool_sequence(transcript_path)
        current_tool = ""
        if event_type == "PreToolUse":
            current_tool = hook_input.get("tool_name", "")
        log_trajectory_match(
            session_id,
            event_type,
            tool_sequence,
            current_tool,
            matches,
            already_injected,
        )
        # Emit post-dedup/dropout/cap items; retain user intent, not tool literals.
        precision_items = None
        intent = ""
        if os.environ.get("BOB_LESSON_PRECISION_DIR"):
            try:
                from context.lesson_precision import load_intent

                intent = load_intent(
                    Path(os.environ["BOB_LESSON_PRECISION_DIR"]), session_id
                )
            except Exception:
                intent = ""
            guards = {
                item.strip().lower().replace("\\", "/")
                for item in _selector_settings()
                .get("LESSONS_SELECTOR_GUARDS", "")
                .split(",")
                if item.strip()
            }
            # Missing protected-set configuration leaves precision unknown.
            if guards:
                precision_items = [
                    {
                        "item_id": item["path"],
                        "text": "\n".join(_render_lesson(item, event_type)),
                    }
                    for item in matches
                    if not _selector_exempt(item, guards)
                ]
        _emit_context(
            event_type,
            session_id,
            context,
            precision_items=precision_items,
            intent=intent,
        )

        # Commit after output; keep failures retryable and pointers separate for later body injection.
        def _commit(state: dict) -> None:
            pointed = {m["path"] for m in matches if _renders_as_pointer(m, event_type)}
            existing = set(state.get("injected", []))
            # An oversized body never follows, so its pointer is final.
            existing.update(
                m["path"]
                for m in matches
                if m["path"] not in pointed or m.get("oversized")
            )
            state["injected"] = list(existing)
            if pointed:
                state["pointed"] = sorted(pointed.union(state.get("pointed", [])))
            if event_type == "PreToolUse":
                state["last_pretool"] = time.time()

        update_session_state(session_id, _commit)
    finally:  # an unemitted claim must not block a retry
        _disarm_hook_budget()  # SIGALRM refires during timeout unwinding.
        claim_inflight_lessons(session_id, matches, release=True, owner=owner)


def self_check() -> int:
    """Validate the actual interpreter and configured directories without stdin."""
    if not _GPTME_RAG_AVAILABLE:
        _warn_dependency_missing()
        return 1
    try:
        lesson_dirs = load_lesson_dirs(get_workspace())
        if not any(path.is_dir() for path in lesson_dirs):
            print("match-lessons: no lesson directory resolves", file=sys.stderr)
            return 1
    except (OSError, ValueError, TypeError) as exc:
        print(
            f"match-lessons: cannot resolve lesson directories: {exc}", file=sys.stderr
        )
        return 1
    print("match-lessons: ok (matcher import and lesson directory)")
    return 0


def _run_with_budget(budget_seconds: float) -> None:
    """Run ``main()`` under the wall-clock budget; a timeout degrades to empty."""
    try:
        _arm_hook_budget(budget_seconds)
        main()
    except TimeoutError:
        # Stop the re-firing alarm before any recovery work can be interrupted.
        _disarm_hook_budget()
        # Degrade to empty rather than letting the harness discard a partial
        # JSON payload. emit_empty is fail-open: no injection is better than
        # a hung hook. Recover the event type from the cached stdin read at
        # startup: main() consumes that cache rather than sys.stdin, so it is
        # still readable here. A PreToolUse timeout must emit no payload, not
        # a UserPromptSubmit-shaped one.
        event = "UserPromptSubmit"
        session_id = None
        try:
            cached = json.loads(_STDIN_CACHE or "")
            event = cached.get("hook_event_name") or event
            session_id = cached.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                session_id = "unknown"
        except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
            pass
        # Discard metadata from the abandoned emission decision. In particular,
        # session_bytes counts reservations, not successfully emitted bytes;
        # the conservative debit remains, but is not this empty output's size.
        _RECEIPT_FIELDS.clear()
        if not _GPTME_RAG_AVAILABLE:
            _RECEIPT_FIELDS["dependency_missing"] = True
        # Record the timeout as a measured-zero receipt: without one, a hook
        # that ran out of budget is indistinguishable from one that never ran.
        emit_empty(event, session_id, "hook_budget_timeout")
        sys.exit(0)
    finally:
        _disarm_hook_budget()


if __name__ == "__main__":
    if "--self-check" in sys.argv[1:]:
        sys.exit(self_check())
    _run_with_budget(HOOK_BUDGET_SECONDS)
