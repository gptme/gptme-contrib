#!/usr/bin/env python3
"""Cross-harness lifecycle hook for automatic agent session journaling.

Supports both Antigravity (agy) and Claude Code from a single stdlib-only script,
auto-detecting the harness from the hook JSON payload on stdin (or --harness):

Antigravity (agy) — camelCase payload, strict protojson stdout:
  - SessionStart: injects the journal procedure (--skill-file) via injectSteps.
  - PreInvocation (invocationNum == 0): detects new CHECKPOINT compaction steps
    in transcript.jsonl and injects a one-time reminder to journal compacted work.
  - Stop (NO_TOOL_CALL, fullyIdle, not continuationActive): detects unjournaled
    substantive work since the last journal write/nudge and returns
    {"decision": "continue", "reason": ...} once.

Claude Code — snake_case payload:
  - SessionStart: prints the journal procedure (--skill-file) to stdout.
  - PreCompact: prints the <journal-entry> block prompt for the compaction summary.
  - PostCompact: parses <journal-entry> from compact_summary and appends/creates
    the session's journal entry (refusing secret-like strings).
  - Stop (not stop_hook_active): detects unjournaled substantive work in the
    Claude Code JSONL transcript and returns {"decision": "block", "reason": ...} once.

Never fires in skipped workspaces (--skip-workspace / JOURNAL_HOOK_SKIP_WORKSPACES),
subagents (agy SYSTEM_SDK-only transcripts, Claude Code isSidechain transcripts),
or when JOURNAL_HOOK_DISABLE=1. Always fails open so a broken hook never blocks a session.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_SKILL_FILE = SCRIPT_DIR.parent / "SKILL.md"
DEFAULT_JOURNAL_NEW = SCRIPT_DIR / "journal-new.sh"
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "gptme-journal-hook"

BLOCK_RE = re.compile(r"<journal-entry>\s*(.*?)\s*</journal-entry>", re.S)
SECRET_RE = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
WRAPUP_RE = re.compile(
    r"\b(wrap\s*up|good\s*night|goodnight|done\s+for\s+(?:today|now)"
    r"|signing\s+off|that'?s\s+all(?:\s+for\s+now)?|end\s+session)\b",
    re.I,
)

# High-signal durable milestones in shell commands.
MILESTONE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "git commit",
        re.compile(r"(?:^|[;&|]\s*)(?:git\b[^;&|\n]*\bcommit\b|git-safe-commit\b)"),
    ),
    (
        "git push",
        re.compile(r"(?:^|[;&|]\s*)git\b[^;&|\n]*\b(?:push|safe-push-master)\b"),
    ),
    ("gh pr merge", re.compile(r"\bgh\s+pr\s+merge\b")),
    ("gh pr create", re.compile(r"\bgh\s+pr\s+create\b")),
    ("gh issue create", re.compile(r"\bgh\s+issue\s+create\b")),
    ("gh workflow run", re.compile(r"\bgh\s+workflow\s+run\b")),
    ("gptodo", re.compile(r"\bgptodo\s+(?:add|edit|done|complete)\b")),
    ("gptmail send", re.compile(r"\bgptmail\s+agent\s+send\b")),
    ("package install", re.compile(r"\b(?:brew\s+install|uv\s+tool\s+install)\b")),
    (
        "service change",
        re.compile(r"\bsystemctl\s+(?:restart|start|stop|enable|disable|reload)\b"),
    ),
)

PUSH_ONLY_RE = re.compile(
    r"^\s*(?:cd\s+[^\n;&|]+&&\s*)?git\b[^\n;&|]*\b(?:safe-push-master|push(?:\s+\S+){0,2})\s*$"
)

NON_PROJECT_WRITE_MARKERS = (
    "/.gemini/antigravity-cli/brain/",
    "/.gemini/antigravity/brain/",
)

NON_PROJECT_WRITE_PREFIXES = (
    "/tmp/",
    "/private/tmp/",
)


def _is_non_project_write(path: str) -> bool:
    return path.startswith(NON_PROJECT_WRITE_PREFIXES) or any(
        marker in path for marker in NON_PROJECT_WRITE_MARKERS
    )


FILE_EDIT_THRESHOLD = 3


@dataclass(frozen=True)
class HookConfig:
    harness: str
    event_override: str
    journal_repo: Path | None
    journal_dir: str
    skill_file: Path
    journal_new_cmd: str
    commit_hint: str
    state_dir: Path
    skip_workspaces: tuple[Path, ...]
    disable_envs: tuple[str, ...]
    file_edit_threshold: int = FILE_EDIT_THRESHOLD


def _parse_skip_workspaces(cli_values: list[str]) -> tuple[Path, ...]:
    raw: list[str] = list(cli_values)
    env_val = os.environ.get("JOURNAL_HOOK_SKIP_WORKSPACES", "")
    if env_val:
        raw.extend(p for p in env_val.split(os.pathsep) if p.strip())
    result: list[Path] = []
    for item in raw:
        try:
            result.append(Path(item).expanduser().resolve())
        except OSError:
            result.append(Path(item).expanduser())
    return tuple(result)


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _extract_session_start_time(transcript_path: str) -> datetime | None:
    """Return the earliest ISO timestamp from a JSONL transcript, in local tz."""
    if not transcript_path:
        return None
    path = Path(transcript_path)
    if not path.is_file():
        return None
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for _ in range(50):
                line = f.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue
                ts = row.get("timestamp") or row.get("created_at")
                if not isinstance(ts, str) or not ts.strip():
                    continue
                iso = ts.strip()
                if iso.endswith("Z"):
                    iso = iso[:-1] + "+00:00"
                try:
                    dt = datetime.fromisoformat(iso)
                except ValueError:
                    continue
                if dt.tzinfo is None:
                    return dt.astimezone()
                return dt.astimezone()
    except OSError:
        return None
    return None


def build_config(argv: list[str] | None = None) -> HookConfig:
    parser = argparse.ArgumentParser(
        description="Cross-harness lifecycle hook for automatic session journaling."
    )
    parser.add_argument(
        "--harness",
        choices=("auto", "agy", "claude-code"),
        default=os.environ.get("JOURNAL_HOOK_HARNESS", "auto"),
    )
    parser.add_argument("--event", default="")
    parser.add_argument(
        "--journal-repo",
        default=os.environ.get("JOURNAL_HOOK_REPO", ""),
        help="Repository root containing the journal directory (defaults to git root of cwd).",
    )
    parser.add_argument(
        "--journal-dir",
        default=os.environ.get("JOURNAL_HOOK_DIR", "journal"),
        help="Relative directory inside --journal-repo (default: journal).",
    )
    parser.add_argument(
        "--skill-file",
        default=os.environ.get("JOURNAL_HOOK_SKILL_FILE", str(DEFAULT_SKILL_FILE)),
        help="Journal SKILL.md injected on SessionStart.",
    )
    parser.add_argument(
        "--journal-new-cmd",
        default=os.environ.get("JOURNAL_HOOK_NEW_CMD", ""),
        help="Command hint for scaffolding new journal entries.",
    )
    parser.add_argument(
        "--commit-hint",
        default=os.environ.get("JOURNAL_HOOK_COMMIT_HINT", ""),
        help="Optional commit/push instructions appended to journal prompts.",
    )
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("JOURNAL_HOOK_STATE_DIR", str(DEFAULT_STATE_DIR)),
        help="Directory for per-session debounce state and log.jsonl.",
    )
    parser.add_argument(
        "--skip-workspace",
        action="append",
        default=[],
        help="Workspace directory prefix to skip (repeatable).",
    )
    parser.add_argument(
        "--disable-env",
        action="append",
        default=[],
        help="Additional env var name that disables the hook when set to '1'.",
    )
    parser.add_argument(
        "--file-edit-threshold",
        type=int,
        default=_parse_int_env("JOURNAL_HOOK_FILE_EDIT_THRESHOLD", FILE_EDIT_THRESHOLD),
    )
    args = parser.parse_args(argv)

    repo = Path(args.journal_repo).expanduser() if args.journal_repo else None
    jdir = args.journal_dir.strip("/") or "journal"
    disable_envs = tuple(dict.fromkeys(["JOURNAL_HOOK_DISABLE", *args.disable_env]))
    return HookConfig(
        harness=args.harness,
        event_override=args.event,
        journal_repo=repo,
        journal_dir=jdir,
        skill_file=Path(args.skill_file).expanduser(),
        journal_new_cmd=args.journal_new_cmd,
        commit_hint=args.commit_hint,
        state_dir=Path(args.state_dir).expanduser(),
        skip_workspaces=_parse_skip_workspaces(args.skip_workspace),
        disable_envs=disable_envs,
        file_edit_threshold=max(1, args.file_edit_threshold),
    )


def detect_harness(payload: dict[str, Any], configured: str, event: str) -> str:
    if configured in ("agy", "claude-code"):
        return configured
    agy_keys = (
        "conversationId",
        "transcriptPath",
        "hookEventName",
        "continuationActive",
        "fullyIdle",
        "invocationNum",
        "artifactDirectoryPath",
    )
    cc_keys = (
        "session_id",
        "transcript_path",
        "hook_event_name",
        "stop_hook_active",
        "compact_summary",
    )
    if any(k in payload for k in agy_keys):
        return "agy"
    if any(k in payload for k in cc_keys):
        return "claude-code"
    if event == "PreInvocation":
        return "agy"
    return "claude-code"


def detect_event(payload: dict[str, Any], override: str) -> str:
    if override:
        return override
    return str(payload.get("hookEventName") or payload.get("hook_event_name") or "")


def is_disabled(cfg: HookConfig) -> bool:
    return any(os.environ.get(var) == "1" for var in cfg.disable_envs)


def is_skipped_workspace(cwd: str, skip_workspaces: tuple[Path, ...]) -> bool:
    if not cwd or not skip_workspaces:
        return False
    try:
        resolved = Path(cwd).expanduser().resolve()
    except OSError:
        resolved = Path(cwd).expanduser()
    for prefix in skip_workspaces:
        if resolved == prefix or prefix in resolved.parents:
            return True
    return False


def resolve_journal_repo(cfg: HookConfig, cwd: str) -> Path:
    if cfg.journal_repo is not None:
        return cfg.journal_repo
    base = Path(cwd).expanduser() if cwd else Path.cwd()
    try:
        proc = subprocess.run(
            ["git", "-C", str(base), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip())
    except Exception:
        pass
    return base


def safe_session_key(harness: str, session_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", session_id).strip("._-") or "unknown"
    return f"{harness}-{cleaned[:96]}"


def load_state(cfg: HookConfig, harness: str, session_id: str) -> dict[str, Any]:
    sfile = cfg.state_dir / f"{safe_session_key(harness, session_id)}.json"
    if not sfile.is_file():
        return {}
    try:
        data = json.loads(sfile.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(
    cfg: HookConfig, harness: str, session_id: str, state: dict[str, Any]
) -> None:
    try:
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        sfile = cfg.state_dir / f"{safe_session_key(harness, session_id)}.json"
        sfile.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def log_event(cfg: HookConfig, harness: str, **row: Any) -> None:
    try:
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "t": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "harness": harness,
            **row,
        }
        with (cfg.state_dir / "log.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def unquote_arg(value: Any) -> str:
    """Decode transcript tool args (agy stores JSON-encoded strings inside JSON)."""
    if not isinstance(value, str):
        return ""
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except Exception:
            pass
    return value


JOURNAL_COMMIT_MSG_RE = re.compile(r"""(?:^|[\s'"])journal:\s""", re.I)


def _journal_patterns(journal_dir: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    escaped = re.escape(journal_dir)
    path_re = re.compile(
        rf"(?:^|/|\\)({escaped}/\d{{4}}-\d{{2}}-\d{{2}}/[A-Za-z0-9._-]+\.md)"
    )
    cmd_re = re.compile(
        rf"""(?:journal-new\.sh|{escaped}/\d{{4}}-\d{{2}}-\d{{2}}/|git\s+[^\n]*\bcommit\b[^\n]*(?:^|[\s'"])journal:\s)""",
        re.I,
    )
    return path_re, cmd_re


def _is_journal_only_command(
    cmd: str, journal_dir: str, cmd_re: re.Pattern[str]
) -> bool:
    if not cmd_re.search(cmd):
        return False
    if "journal-new.sh" in cmd and not re.search(
        r"\b(?:git\s+(?:add|commit|diff|status|log)|pytest)\b", cmd
    ):
        return True
    if re.search(r"\b(?:safe-push-master|git-safe-commit|commit|push)\b", cmd) and (
        re.search(
            rf"(?:^|[\s'\"/]){re.escape(journal_dir)}/\d{{4}}-\d{{2}}-\d{{2}}/", cmd
        )
        or bool(JOURNAL_COMMIT_MSG_RE.search(cmd))
    ):
        return True
    if re.search(
        rf"(?:>>?|\btee\b)\s*(?:-a\s+)?[^\n]*{re.escape(journal_dir)}/\d{{4}}-\d{{2}}-\d{{2}}/",
        cmd,
    ):
        return True
    return False


def _is_journal_file_path(
    target: str, journal_repo: Path, journal_dir: str, path_re: re.Pattern[str]
) -> str | None:
    m = path_re.search(target)
    if not m:
        return None
    rel = m.group(1)
    # Match either inside the configured journal repo or as a repo-relative path.
    repo_prefix = f"{str(journal_repo).rstrip('/')}/{journal_dir}/"
    if target.startswith(repo_prefix) or target.startswith(f"{journal_dir}/"):
        return rel
    if f"/{journal_repo.name}/{journal_dir}/" in target:
        return rel
    return None


@dataclass
class TranscriptSummary:
    has_user_explicit: bool = False
    latest_step: int = -1
    latest_checkpoint_step: int = -1
    last_journal_step: int = -1
    known_journal_path: str | None = None
    milestones: list[tuple[int, str]] = field(default_factory=list)
    file_edits: list[tuple[int, str]] = field(default_factory=list)

    def unjournaled_work(
        self,
        since_step: int,
        *,
        until_step: int | None = None,
        last_user_input: str = "",
        file_edit_threshold: int = FILE_EDIT_THRESHOLD,
    ) -> list[str]:
        tier_a: list[str] = []
        seen_a: set[str] = set()
        for step, label in self.milestones:
            if step <= since_step:
                continue
            if until_step is not None and step > until_step:
                continue
            if label not in seen_a:
                seen_a.add(label)
                tier_a.append(label)

        edited_paths: set[str] = set()
        edit_count = 0
        for step, path in self.file_edits:
            if step <= since_step:
                continue
            if until_step is not None and step > until_step:
                continue
            edit_count += 1
            if path:
                edited_paths.add(path)

        reasons: list[str] = list(tier_a)
        if edit_count >= file_edit_threshold:
            reasons.append(f"{edit_count} file edits ({len(edited_paths)} file(s))")
        elif not reasons and edit_count > 0 and WRAPUP_RE.search(last_user_input or ""):
            reasons.append(f"wrap-up with {edit_count} file edit(s)")

        return reasons


def _iter_tool_calls(row: dict[str, Any]) -> list[tuple[str, str]]:
    """Extract normalized (kind, value) tool calls from either agy or Claude Code rows.

    Returns tuples of ("cmd", command_str) or ("write", file_path_str).
    """
    calls: list[tuple[str, str]] = []

    # Antigravity (agy) PLANNER_RESPONSE format
    if row.get("type") == "PLANNER_RESPONSE":
        for tc in row.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            name = tc.get("name") or ""
            args = tc.get("args") or {}
            if not isinstance(args, dict):
                continue
            if name in ("write_file", "edit_file"):
                path = unquote_arg(args.get("Path"))
                if path:
                    calls.append(("write", path))
            elif name == "run_command":
                cmd = unquote_arg(args.get("CommandLine"))
                if cmd:
                    calls.append(("cmd", cmd))
        return calls

    # Claude Code assistant message format
    if row.get("type") == "assistant":
        msg = row.get("message")
        if not isinstance(msg, dict):
            return calls
        content = msg.get("content")
        if not isinstance(content, list):
            return calls
        for blk in content:
            if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                continue
            name = blk.get("name") or ""
            inp = blk.get("input") or {}
            if not isinstance(inp, dict):
                continue
            if name == "Bash":
                cc_cmd = inp.get("command")
                if isinstance(cc_cmd, str) and cc_cmd:
                    calls.append(("cmd", cc_cmd))
            elif name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                cc_path = inp.get("file_path") or inp.get("notebook_path")
                if isinstance(cc_path, str) and cc_path:
                    calls.append(("write", cc_path))
    return calls


def analyze_transcript(
    transcript_path: str, journal_repo: Path, journal_dir: str
) -> TranscriptSummary | None:
    path = Path(transcript_path)
    if not path.is_file():
        return None

    path_re, cmd_re = _journal_patterns(journal_dir)
    summary = TranscriptSummary()
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line_num, line in enumerate(f):
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue

                step_idx = row.get("step_index")
                if not isinstance(step_idx, int):
                    step_idx = line_num
                if step_idx > summary.latest_step:
                    summary.latest_step = step_idx

                if row.get("isSidechain") is True:
                    continue

                row_type = row.get("type")
                if row.get("source") == "USER_EXPLICIT" or row_type == "user":
                    summary.has_user_explicit = True

                if row_type == "CHECKPOINT":
                    if step_idx > summary.latest_checkpoint_step:
                        summary.latest_checkpoint_step = step_idx
                    continue

                for kind, val in _iter_tool_calls(row):
                    if kind == "write":
                        rel = _is_journal_file_path(
                            val, journal_repo, journal_dir, path_re
                        )
                        if rel is not None:
                            summary.last_journal_step = max(
                                summary.last_journal_step, step_idx
                            )
                            summary.known_journal_path = rel
                            continue
                        if not _is_non_project_write(val):
                            summary.file_edits.append((step_idx, val))
                    elif kind == "cmd":
                        if _is_journal_only_command(val, journal_dir, cmd_re):
                            chained_non_git = [
                                label
                                for label, pat in MILESTONE_PATTERNS
                                if label not in ("git commit", "git push")
                                and pat.search(val)
                            ]
                            m = path_re.search(val)
                            if m:
                                summary.known_journal_path = m.group(1)
                            if chained_non_git:
                                for label in chained_non_git:
                                    summary.milestones.append((step_idx, label))
                                continue
                            summary.last_journal_step = max(
                                summary.last_journal_step, step_idx
                            )
                            continue
                        # A standalone push right after a journal commit finishes journaling.
                        if (
                            summary.last_journal_step >= 0
                            and step_idx - summary.last_journal_step <= 4
                            and PUSH_ONLY_RE.match(val)
                            and not any(
                                s > summary.last_journal_step
                                for s, _ in summary.milestones
                            )
                            and not any(
                                s > summary.last_journal_step
                                for s, _ in summary.file_edits
                            )
                        ):
                            summary.last_journal_step = max(
                                summary.last_journal_step, step_idx
                            )
                            continue
                        for label, pat in MILESTONE_PATTERNS:
                            if pat.search(val):
                                summary.milestones.append((step_idx, label))
    except OSError:
        return None

    return summary


def strip_frontmatter(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return "\n".join(lines[i + 1 :]).lstrip("\n")
    return text


def render_skill_context(cfg: HookConfig) -> str:
    if not cfg.skill_file.is_file():
        return ""
    try:
        body = strip_frontmatter(cfg.skill_file.read_text(encoding="utf-8")).strip()
    except OSError:
        return ""
    if not body:
        return ""
    return (
        "## Journal procedure (always loaded; follow it when wrapping up, "
        "ending a session, or journaling)\n" + body
    )


def _target_hint(cfg: HookConfig, harness: str, known_path: str | None) -> str:
    if known_path:
        return (
            f"Append a dated update section to `{known_path}` (never edit earlier sections) "
            f"or create a new `{cfg.journal_dir}/YYYY-MM-DD/{harness}-<topic>.md` "
            "if this work belongs to a different day/topic"
        )
    if cfg.journal_new_cmd:
        cmd_hint = cfg.journal_new_cmd.replace("{harness}", harness).replace(
            "<harness>", harness
        )
        return (
            f"Scaffold `{cfg.journal_dir}/YYYY-MM-DD/{harness}-<topic>.md` with "
            f"`{cmd_hint}` (use `JOURNAL_DATE=YYYY-MM-DD` if the work happened earlier)"
        )
    return (
        f"Create `{cfg.journal_dir}/YYYY-MM-DD/{harness}-<topic>.md` "
        f"(or use `{DEFAULT_JOURNAL_NEW}`, setting `JOURNAL_DATE=YYYY-MM-DD` if earlier)"
    )


def handle_session_start(cfg: HookConfig, harness: str) -> tuple[str, int]:
    text = render_skill_context(cfg)
    if harness == "agy":
        if not text:
            return "{}", 0
        return (
            json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]}),
            0,
        )
    return text, 0


def handle_pre_compact(
    cfg: HookConfig, harness: str, payload: dict[str, Any]
) -> tuple[str, int]:
    """Emit PreCompact instructions on stdout for Claude Code's compaction summarizer.

    Claude Code passes exit-0 stdout from PreCompact hooks directly as custom
    instructions to the compaction summary call, which produces the
    <journal-entry> block parsed by PostCompact.
    """
    sid = str(payload.get("session_id") or payload.get("conversationId") or "")
    trigger = str(payload.get("trigger") or "")
    log_event(cfg, harness, event="PreCompact", trigger=trigger, session=sid)
    state = load_state(cfg, harness, sid) if sid else {}
    known = str(state.get("journal_path") or "")

    lines = [
        "Journal block. End the summary with exactly one block in the form below. "
        "A PostCompact hook writes it to the journal right after this compaction, "
        "so it is the session's journal entry for the work about to be summarized away.",
        "",
        "<journal-entry>",
        f"file: <repo-relative path of the journal entry this session already wrote or appended to, like {cfg.journal_dir}/YYYY-MM-DD/{harness}-<topic>.md, or the word new>",
        "topic: <short-kebab-case-topic>",
        "title: <one line saying what the session did>",
        "project: <repo or area>",
        "model: <model id>",
        "outcome: <done|partial|blocked>",
        "---",
        "<15 to 30 lines of markdown under the headings ## Context, ## What happened, ## Decisions, ## Pointers>",
        "</journal-entry>",
        "",
        "Rules for the block:",
        "- Cover only what happened since this session last wrote or appended its journal entry. "
        "If an earlier summary already carried a journal block, do not repeat its content.",
        "- Record state changes, decisions with their reasons, and pointers: commits, PRs, issues, "
        "files, tasks and memories written. Open threads belong in tasks; name the task, do not restate it.",
        "- Keep every privacy rule in force in this session: no secret values, nothing the session "
        "was told to keep out of files.",
        "- If nothing changed state since the last entry, or the session was trivial Q&A, write "
        "<journal-entry>none</journal-entry> instead.",
    ]
    if known:
        lines.append(
            f"- This session's journal entry so far: {known} (use it as the file: value)."
        )
    return "\n".join(lines), 0


def _parse_journal_block(block: str) -> tuple[dict[str, str], str]:
    head, sep, body = block.partition("\n---\n")
    if not sep:
        return {}, block.strip()
    meta: dict[str, str] = {}
    for line in head.splitlines():
        k, _, v = line.partition(":")
        stripped = v.strip()
        if stripped:
            meta[k.strip().lower()] = stripped
    return meta, body.strip()


def handle_post_compact(
    cfg: HookConfig, harness: str, payload: dict[str, Any], cwd: str
) -> tuple[str, int]:
    sid = str(payload.get("session_id") or payload.get("conversationId") or "")
    trigger = str(payload.get("trigger") or "")
    blocks = BLOCK_RE.findall(str(payload.get("compact_summary") or ""))
    if not blocks:
        log_event(
            cfg,
            harness,
            event="PostCompact",
            session=sid,
            trigger=trigger,
            action="no-block",
        )
        return "", 0
    meta, body = _parse_journal_block(blocks[-1])
    if not body or body.strip().lower() == "none":
        log_event(
            cfg,
            harness,
            event="PostCompact",
            session=sid,
            trigger=trigger,
            action="none",
        )
        return "", 0
    if SECRET_RE.search(blocks[-1]):
        log_event(
            cfg,
            harness,
            event="PostCompact",
            session=sid,
            trigger=trigger,
            action="refused-secret-like",
        )
        return "", 0

    repo = resolve_journal_repo(cfg, cwd)
    journal_root = (repo / cfg.journal_dir).resolve()
    file_re = re.compile(
        rf"^{re.escape(cfg.journal_dir)}/\d{{4}}-\d{{2}}-\d{{2}}/[A-Za-z0-9._-]+\.md$"
    )
    now = datetime.now().astimezone()
    stamp = now.strftime("%Y-%m-%d %H:%M%z")
    state = load_state(cfg, harness, sid) if sid else {}

    target: Path | None = None
    for cand in (meta.get("file", ""), str(state.get("journal_path") or "")):
        cand = cand.strip().strip("`")
        if file_re.match(cand):
            resolved = (repo / cand).resolve()
            if journal_root in resolved.parents and resolved.is_file():
                target = resolved
                break

    if target is not None:
        section = re.sub(r"(?m)^## ", "### ", body)
        with target.open("a", encoding="utf-8") as f:
            f.write(
                f"\n## Before compaction, {stamp} ({trigger or 'compact'})\n\n{section}\n"
            )
        action = "appended"
    else:
        topic = (
            re.sub(r"[^a-z0-9-]+", "-", meta.get("topic", "").lower()).strip("-")[:60]
            or f"session-{sid[:8] or 'unknown'}"
        )
        transcript_path = str(
            payload.get("transcript_path") or payload.get("transcriptPath") or ""
        )
        started_dt = _extract_session_start_time(transcript_path) or now
        work_day = started_dt.strftime("%Y-%m-%d")
        day_dir = journal_root / work_day
        day_dir.mkdir(parents=True, exist_ok=True)
        target = day_dir / f"{harness}-{topic}.md"
        n = 2
        while target.exists():
            target = day_dir / f"{harness}-{topic}-{n}.md"
            n += 1
        outcome = (meta.get("outcome") or "partial").split()[0].lower()
        if outcome not in ("done", "partial", "blocked"):
            outcome = "partial"
        write_note = (
            f"written {stamp} by the compaction hook ({trigger or 'compact'})"
            if work_day != now.strftime("%Y-%m-%d")
            else f"written by the compaction hook ({trigger or 'compact'})"
        )
        front = [
            "---",
            f"harness: {harness}",
            f"host: {socket.gethostname().split('.')[0]}",
            f"project: {meta.get('project', Path(cwd).name if cwd else repo.name)}",
            f"model: {meta.get('model', 'unknown')}",
            f"outcome: {outcome}",
            f"started: {started_dt.strftime('%Y-%m-%dT%H:%M%z')}  # {write_note}",
            f"session: {sid}",
            "---",
            "",
            f"# {meta.get('title') or topic.replace('-', ' ').capitalize()}",
            "",
            "",
        ]
        target.write_text("\n".join(front) + body + "\n", encoding="utf-8")
        action = "created"

    rel = f"{cfg.journal_dir}/{target.relative_to(journal_root).as_posix()}"
    if sid:
        state["journal_path"] = rel
        save_state(cfg, harness, sid, state)
    log_event(
        cfg,
        harness,
        event="PostCompact",
        session=sid,
        trigger=trigger,
        action=action,
        path=rel,
    )
    return "", 0


def handle_pre_invocation(
    cfg: HookConfig, harness: str, payload: dict[str, Any], cwd: str
) -> tuple[str, int]:
    if payload.get("invocationNum", 0) != 0:
        return "{}", 0

    transcript_path = str(
        payload.get("transcriptPath") or payload.get("transcript_path") or ""
    )
    sid = str(payload.get("conversationId") or payload.get("session_id") or "")
    if not transcript_path or not sid:
        return "{}", 0

    repo = resolve_journal_repo(cfg, cwd)
    summary = analyze_transcript(transcript_path, repo, cfg.journal_dir)
    if summary is None or not summary.has_user_explicit:
        return "{}", 0
    if summary.latest_checkpoint_step < 0:
        return "{}", 0

    state = load_state(cfg, harness, sid)
    last_prompted_cp = int(state.get("last_prompted_checkpoint", -1))
    if summary.latest_checkpoint_step <= last_prompted_cp:
        return "{}", 0

    known_path = summary.known_journal_path or state.get("journal_path")
    since_step = max(summary.last_journal_step, last_prompted_cp)
    reasons = summary.unjournaled_work(
        since_step,
        until_step=summary.latest_checkpoint_step,
        file_edit_threshold=cfg.file_edit_threshold,
    )

    state["last_prompted_checkpoint"] = summary.latest_checkpoint_step
    if known_path:
        state["journal_path"] = known_path
    save_state(cfg, harness, sid, state)

    if not reasons:
        log_event(
            cfg,
            harness,
            event="PreInvocation",
            session=sid,
            action="checkpoint-noop",
            checkpoint=summary.latest_checkpoint_step,
        )
        return "{}", 0

    hint = _target_hint(cfg, harness, known_path)
    extra = f" {cfg.commit_hint}" if cfg.commit_hint else ""
    msg = (
        f"Auto-journal hook (compaction CHECKPOINT step {summary.latest_checkpoint_step}): "
        f"unjournaled work detected before compaction ({', '.join(reasons)}). "
        f"Before or alongside continuing, journal the compacted work: {hint}.{extra} "
        "Skip only if nothing durable changed state since the last journal entry."
    )
    log_event(
        cfg,
        harness,
        event="PreInvocation",
        session=sid,
        action="checkpoint-injected",
        checkpoint=summary.latest_checkpoint_step,
        reasons=reasons,
        journal_path=known_path,
    )
    return (
        json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}),
        0,
    )


def handle_stop(
    cfg: HookConfig, harness: str, payload: dict[str, Any], cwd: str
) -> tuple[str, int]:
    noop = "{}" if harness == "agy" else ""

    if harness == "agy":
        if payload.get("terminationReason") != "NO_TOOL_CALL":
            return noop, 0
        if not payload.get("fullyIdle", False):
            return noop, 0
        if payload.get("continuationActive", False):
            return noop, 0
    else:
        if payload.get("stop_hook_active", False):
            return noop, 0

    transcript_path = str(
        payload.get("transcriptPath") or payload.get("transcript_path") or ""
    )
    sid = str(payload.get("conversationId") or payload.get("session_id") or "")
    if not transcript_path or not sid:
        return noop, 0

    repo = resolve_journal_repo(cfg, cwd)
    summary = analyze_transcript(transcript_path, repo, cfg.journal_dir)
    if summary is None or not summary.has_user_explicit:
        return noop, 0

    state = load_state(cfg, harness, sid)
    last_nudge_step = int(state.get("last_nudge_step", -1))
    known_path = summary.known_journal_path or state.get("journal_path")
    since_step = max(summary.last_journal_step, last_nudge_step)

    last_user_input = str(
        payload.get("lastUserInput") or payload.get("last_user_input") or ""
    )
    reasons = summary.unjournaled_work(
        since_step,
        last_user_input=last_user_input,
        file_edit_threshold=cfg.file_edit_threshold,
    )
    if not reasons:
        if known_path and known_path != state.get("journal_path"):
            state["journal_path"] = known_path
            save_state(cfg, harness, sid, state)
        return noop, 0

    state["last_nudge_step"] = summary.latest_step
    if known_path:
        state["journal_path"] = known_path
    save_state(cfg, harness, sid, state)

    hint = _target_hint(cfg, harness, known_path)
    extra = f" {cfg.commit_hint}" if cfg.commit_hint else ""
    reason = (
        f"Auto-journal hook: unjournaled substantive work detected ({', '.join(reasons)}). "
        f"Before finishing this turn, journal the completed work: {hint}.{extra} "
        "Add a 1-line note with the journal path. Skip (without nagging) only if the task "
        "is still mid-flight waiting on user input or nothing durable changed state."
    )
    log_event(
        cfg,
        harness,
        event="Stop",
        session=sid,
        action="continue-to-journal",
        since_step=since_step,
        latest_step=summary.latest_step,
        reasons=reasons,
        journal_path=known_path,
    )
    decision = "continue" if harness == "agy" else "block"
    return json.dumps({"decision": decision, "reason": reason}), 0


def run_hook(cfg: HookConfig, payload: dict[str, Any]) -> tuple[str, int]:
    event = detect_event(payload, cfg.event_override)
    harness = detect_harness(payload, cfg.harness, event)
    noop = "{}" if harness == "agy" else ""

    if is_disabled(cfg):
        return noop, 0

    cwd = str(payload.get("cwd") or os.getcwd())
    if is_skipped_workspace(cwd, cfg.skip_workspaces):
        return noop, 0

    if event == "SessionStart":
        return handle_session_start(cfg, harness)
    if event == "PreCompact":
        return handle_pre_compact(cfg, harness, payload)
    if event == "PostCompact":
        return handle_post_compact(cfg, harness, payload, cwd)
    if event == "PreInvocation":
        return handle_pre_invocation(cfg, harness, payload, cwd)
    if event == "Stop":
        return handle_stop(cfg, harness, payload, cwd)
    return noop, 0


def main(argv: list[str] | None = None) -> int:
    cfg: HookConfig | None = None
    raw = ""
    try:
        cfg = build_config(argv)
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        out, code = run_hook(cfg, payload)
        if out:
            print(out)
        return code
    except (Exception, SystemExit) as e:
        if isinstance(e, SystemExit) and e.code in (0, None):
            return 0
        if cfg is not None:
            harness = cfg.harness if cfg.harness != "auto" else "unknown"
            log_event(
                cfg, harness, event="error", error=f"{type(e).__name__}: {e}"[:200]
            )
        is_agy = (cfg is not None and cfg.harness == "agy") or any(
            k in raw
            for k in ('"hookEventName"', '"conversationId"', '"transcriptPath"')
        )
        if is_agy:
            print("{}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
