"""Discover session files across agent harnesses.

Scans known session directories for gptme, Claude Code, Codex CLI,
Copilot CLI, and Pi, filtering by date range. This replaces the directory
scanning logic previously duplicated in gptme-activity-summary's
session_data.py and cc_session_data.py.

Discovery is read-only. In particular, Pi's native tree JSONL files are
historical artifacts: callers may retain their paths in session records, but
must not move, rewrite, or delete the source files during discovery or sync.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import re
from collections.abc import Callable, Sequence
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from .compressed import (
    CODEX_ROLLOUT_PATTERNS,
    decompressor_available,
    is_compressed,
    open_session_text,
    read_session_head,
    session_stem,
)
from .config import ROOT_HARNESSES, configured_roots
from .pi import (
    PiSessionFormatError,
    active_pi_records,
    is_pi_session_header,
    parse_finite_json_float,
    reject_nonfinite_json,
    validate_pi_records,
)

logger = logging.getLogger(__name__)

DEFAULT_GPTME_LOGS_DIR = Path.home() / ".local" / "share" / "gptme" / "logs"
DEFAULT_CC_PROJECTS_DIR = Path.home() / ".claude" / "projects"
DEFAULT_CC_TEAMS_DIR = Path.home() / ".claude" / "teams"
DEFAULT_CODEX_SESSIONS_DIR = Path.home() / ".codex" / "sessions"
DEFAULT_COPILOT_STATE_DIR = Path.home() / ".copilot" / "session-state"
DEFAULT_PI_SESSIONS_DIR = Path.home() / ".pi" / "agent" / "sessions"
DEFAULT_AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"

# CC emits these as the assistant `model` field when no real model ran
# (e.g. authentication failure 401 → message with model="<synthetic>"),
# so they must not be returned as the session's model.
_SENTINEL_MODELS = frozenset({"<synthetic>", "unknown"})


def _get_gptme_logs_dir() -> Path:
    """Get gptme logs directory: ``GPTME_LOGS_DIR``, ``XDG_DATA_HOME``, or default."""
    env_dir = os.environ.get("GPTME_LOGS_DIR")
    if env_dir:
        return Path(env_dir)
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data) / "gptme" / "logs"
    return DEFAULT_GPTME_LOGS_DIR


def _get_claude_home() -> Path | None:
    """Claude Code config dir from ``CLAUDE_HOME`` or ``CLAUDE_CONFIG_DIR``.

    ``CLAUDE_CONFIG_DIR`` is the variable Claude Code itself reads, so sandboxed
    runs with their own config dir write their transcripts under it.
    """
    for var in ("CLAUDE_HOME", "CLAUDE_CONFIG_DIR"):
        env_dir = os.environ.get(var)
        if env_dir:
            return Path(env_dir).expanduser()
    return None


def _get_cc_projects_dir() -> Path:
    """Get Claude Code projects directory from env or default."""
    claude_home = _get_claude_home()
    if claude_home is not None:
        return claude_home / "projects"
    return DEFAULT_CC_PROJECTS_DIR


def _get_cc_teams_dir() -> Path:
    """Get Claude Code Agent Teams directory from env or default."""
    claude_home = _get_claude_home()
    if claude_home is not None:
        return claude_home / "teams"
    return DEFAULT_CC_TEAMS_DIR


def _get_cc_extra_projects_dirs() -> list[Path]:
    """Additional roots laid out like ``~/.claude/projects`` (archived sessions).

    Operators that rotate closed Claude Code sessions out of the live projects
    directory (so CC startup and scanners stop walking tens of thousands of
    files) keep the same ``<root>/<project-slug>/<session-id>.jsonl`` layout in
    an archive root. Set ``GPTME_CC_EXTRA_PROJECTS_DIRS`` (``os.pathsep``-
    separated) so discovery and session-id lookups keep seeing them.
    """
    raw = os.environ.get("GPTME_CC_EXTRA_PROJECTS_DIRS", "")
    dirs = [Path(part).expanduser() for part in raw.split(os.pathsep) if part.strip()]
    return dirs + configured_roots("claude-code")


def _unique(roots: Sequence[Path]) -> list[Path]:
    return list(dict.fromkeys(roots))


def _cc_roots(cc_dir: Path | None, extra_dirs: Sequence[Path] | None) -> list[Path]:
    """Live projects dir first, then archive roots; duplicates removed."""
    live = cc_dir if cc_dir is not None else _get_cc_projects_dir()
    extra = extra_dirs if extra_dirs is not None else _get_cc_extra_projects_dirs()
    return _unique([live, *extra])


def find_cc_session_file(
    session_id: str,
    cc_dir: Path | None = None,
    extra_dirs: Sequence[Path] | None = None,
    project: str | None = None,
) -> Path | None:
    """Locate ``<root>/<project>/<session_id>.jsonl`` across live + archive roots.

    The live projects dir wins over archive roots. When *project* (the CC
    project slug, e.g. ``-home-user-repo``) is known it is probed directly;
    otherwise every project dir under each root is checked. Never picks by
    mtime — a session id names exactly one file.
    """
    if not session_id or Path(session_id).name != session_id:
        return None
    if project is not None and (not project or Path(project).name != project):
        return None
    name = f"{session_id}.jsonl"
    for root in _cc_roots(cc_dir, extra_dirs):
        if project is not None:
            candidate = root / project / name
            if candidate.is_file():
                return candidate
            continue
        try:
            project_dirs = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for project_dir in project_dirs:
            candidate = project_dir / name
            if candidate.is_file():
                return candidate
    return None


def _get_codex_sessions_dir() -> Path:
    """Get Codex CLI sessions dir: ``CODEX_SESSIONS_DIR``, ``CODEX_HOME/sessions``, or default."""
    env_dir = os.environ.get("CODEX_SESSIONS_DIR")
    if env_dir:
        return Path(env_dir)
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home).expanduser() / "sessions"
    return DEFAULT_CODEX_SESSIONS_DIR


def _get_agy_brain_dir() -> Path:
    """Get the Antigravity CLI (agy) brain directory from env or default."""
    env_dir = os.environ.get("AGY_BRAIN_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_AGY_BRAIN_DIR


def _get_copilot_state_dir() -> Path:
    """Get Copilot CLI session-state directory from env or default."""
    env_dir = os.environ.get("COPILOT_STATE_DIR")
    if env_dir:
        return Path(env_dir)
    return DEFAULT_COPILOT_STATE_DIR


def _expand_pi_path(value: str) -> Path:
    """Expand a Pi session directory string to a filesystem :class:`Path`.

    Handles Pi's supported ``~`` spellings, ``file://`` URIs (as accepted by
    Pi 0.84.4+ in ``sessionDir``), and plain filesystem paths.  Non-``file``
    URI schemes and malformed ``file://`` values (empty path component) fail
    closed with :exc:`ValueError`.

    URI parsing runs only when the value is actually a URI (``file:`` prefix
    or ``://``).  ``urlparse`` treats a Windows drive letter as a scheme
    (``C:\\Users`` → scheme ``c``), so feeding every string through it would
    reject ordinary Windows absolute paths.
    """
    # Gate on URI shape, not on urlparse().scheme — see docstring.
    if value.startswith("file:") or "://" in value:
        parsed = urlparse(value)
        if parsed.scheme == "file":
            # url2pathname unquotes percent-escapes and, on Windows, converts
            # file:///C:/... to a drive-letter path.
            path_str = url2pathname(parsed.path)
            if not path_str:
                raise ValueError(f"Malformed file:// URI — no path component: {value!r}")
            return Path(path_str)
        if parsed.scheme:
            raise ValueError(f"Unsupported URI scheme in Pi session dir: {parsed.scheme!r}")
    # Plain path — preserve Pi's tilde expansion without Python's user lookup.
    if value == "~":
        return Path.home()
    if value.startswith("~/") or (os.name == "nt" and value.startswith("~\\")):
        return Path.home() / value[2:]
    return Path(value)


def _get_pi_sessions_dir() -> Path:
    """Get Pi's native session directory using Pi's startup precedence.

    ``PI_CODING_AGENT_SESSION_DIR`` is Pi's direct session-directory override.
    Otherwise Pi merges global and project ``settings.json`` files, with the
    project ``sessionDir`` winning. Relative configured paths resolve from the
    startup working directory, matching Pi's ``SessionManager``. When no
    override is configured, sessions live below the agent directory.
    """
    session_dir = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    if session_dir:
        return _expand_pi_path(session_dir)

    agent_dir = _expand_pi_path(os.environ.get("PI_CODING_AGENT_DIR") or "~/.pi/agent")
    configured_session_dir: str | None = None
    for scope, settings_path in (
        ("global", agent_dir / "settings.json"),
        ("project", Path.cwd() / ".pi" / "settings.json"),
    ):
        try:
            settings = json.loads(
                settings_path.read_text(encoding="utf-8-sig"),
                parse_constant=reject_nonfinite_json,
                parse_float=parse_finite_json_float,
            )
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            logger.warning("Ignoring unreadable Pi %s settings %s: %s", scope, settings_path, exc)
            continue
        if not isinstance(settings, dict):
            logger.warning("Ignoring non-object Pi %s settings: %s", scope, settings_path)
            continue
        if "sessionDir" not in settings:
            continue
        value = settings["sessionDir"]
        # Pi's deep merge gives the project key precedence even when its value
        # is null/empty. Such a value selects the normal default store rather
        # than reviving a valid global override.
        configured_session_dir = None
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not value:
            logger.warning(
                "Ignoring invalid Pi %s sessionDir %r in %s", scope, value, settings_path
            )
            continue
        configured_session_dir = value

    if configured_session_dir is not None:
        configured = _expand_pi_path(configured_session_dir)
        return configured if configured.is_absolute() else Path.cwd() / configured
    return agent_dir / "sessions"


def _session_in_range(session_name: str, start: date, end: date) -> bool:
    """Check if a gptme session directory name falls within a date range.

    gptme session dirs are named like ``YYYY-MM-DD-rest-of-name``.
    """
    try:
        session_date = date.fromisoformat(session_name[:10])
        return start <= session_date <= end
    except (ValueError, IndexError):
        return False


def _quick_datetime_from_jsonl(
    jsonl_path: Path, timestamp_key: str = "timestamp"
) -> datetime | None:
    """Extract session start datetime from the first timestamped line of a JSONL file.

    Reads only until the first valid timestamp is found (fast). *timestamp_key*
    names the per-line field (agy step events use ``created_at``).
    """
    try:
        with open_session_text(jsonl_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                ts_str = entry.get(timestamp_key)
                if isinstance(ts_str, str) and ts_str:
                    try:
                        return datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                    except (ValueError, TypeError):
                        continue
    except (OSError, UnicodeDecodeError, RuntimeError) as e:
        logger.debug("Failed to read %s: %s", jsonl_path, e)
    return None


def _quick_date_from_jsonl(jsonl_path: Path) -> date | None:
    """Extract session date from the first timestamped line of a JSONL file.

    Reads only until the first valid timestamp is found (fast).
    """
    dt = _quick_datetime_from_jsonl(jsonl_path)
    return dt.date() if dt else None


def _quick_pi_header(jsonl_path: Path) -> dict | None:
    """Read Pi's small first-line session header without scanning the tree."""
    try:
        with jsonl_path.open(encoding="utf-8") as session_file:
            first_line = session_file.readline(8192).strip()
        if not first_line:
            return None
        header = json.loads(
            first_line,
            parse_constant=reject_nonfinite_json,
            parse_float=parse_finite_json_float,
        )
        return header if is_pi_session_header(header) else None
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None


def _pi_header_datetime(header: dict, jsonl_path: Path) -> datetime | None:
    """Parse and UTC-normalize a Pi header timestamp without escaping failures."""
    timestamp = header.get("timestamp")
    if not isinstance(timestamp, str):
        logger.warning(
            "Skipping Pi session with invalid header timestamp %r: %s",
            timestamp,
            jsonl_path,
        )
        return None
    try:
        session_datetime = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if session_datetime.tzinfo is None:
            session_datetime = session_datetime.replace(tzinfo=timezone.utc)
        return session_datetime.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        logger.warning(
            "Skipping Pi session with invalid header timestamp %r: %s",
            timestamp,
            jsonl_path,
        )
        return None


def decode_cc_project_path(encoded: str) -> str:
    """Decode a Claude Code project directory name to the original filesystem path.

    CC encodes workspace paths by replacing ``/`` with ``-``, e.g.::

        -home-bob-bob  ->  /home/bob/bob

    .. warning::
        This decoding is **lossy** for paths whose directory components contain
        hyphens.  Because CC uses ``-`` for both path separators *and* literal
        hyphens in directory names, ``-home-bob-my-project`` is ambiguous: it
        could represent ``/home/bob/my-project`` or ``/home/bob/my/project``
        (among other combinations).  No information is available at decode time
        to distinguish the two cases, so the result may be incorrect for such
        paths.
    """
    if not encoded.startswith("-"):
        return encoded
    return encoded.replace("-", "/")


def extract_cc_model(jsonl_path: Path) -> str | None:
    """Extract the model from the first assistant message in a Claude Code JSONL file.

    CC JSONL lines have the structure::

        {"message": {"role": "assistant", "model": "claude-opus-4-6", ...}, ...}

    Scans up to 50 lines to find an assistant message with a model field.

    .. note::
        This only reads the trajectory file. Claude Code sessions invoked
        with ``claude -p --stream-json --session-id X`` (batch / autonomous
        usage) write a stub trajectory with no assistant messages — the
        actual model lives in the stream log. Use
        :func:`resolve_cc_session_model` when you have a session id and
        want to cover both pipelines.
    """
    try:
        with open(jsonl_path, encoding="utf-8", errors="replace") as f:
            # Read at most 512 KiB to avoid blocking on huge single-line files.
            chunk = f.read(512 * 1024)
        for i, line in enumerate(chunk.split("\n", 50)):
            if i >= 50:
                break
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            msg = entry.get("message", {})
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                model = msg.get("model")
                if model and model not in _SENTINEL_MODELS:
                    return str(model)
    except OSError as e:
        logger.debug("Failed to read %s for model extraction: %s", jsonl_path, e)
    return None


def extract_cc_cwd(jsonl_path: Path) -> str | None:
    """Return the first ``cwd`` recorded in a Claude Code JSONL file.

    Claude Code stamps each user/assistant line with the session's working
    directory. Unlike the project-dir name, it is the exact path, so it
    disambiguates workspaces whose dir names encode identically
    (``/a/my-ws``, ``/a/my/ws`` and ``/a/my.ws`` all become ``-a-my-ws``).

    Scans up to 50 lines. Returns ``None`` when no line carries a ``cwd``
    (e.g. stub trajectories from ``claude -p``) or the file can't be read.
    """
    try:
        with open(jsonl_path, encoding="utf-8", errors="replace") as f:
            # Read at most 512 KiB to avoid blocking on huge single-line files.
            chunk = f.read(512 * 1024)
    except OSError as e:
        logger.debug("Failed to read %s for cwd extraction: %s", jsonl_path, e)
        return None
    for i, line in enumerate(chunk.split("\n", 50)):
        if i >= 50:
            break
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            cwd = entry.get("cwd")
            if isinstance(cwd, str) and cwd:
                return cwd
    return None


def _model_from_cc_stream_log(log_path: Path) -> str | None:
    """Extract model from a ``claude -p --stream-json`` log's init line.

    Autonomous runs invoke ``claude -p --stream-json`` and tee the stream
    to ``/tmp/cc-session-{hash}.log``. The first line is a
    ``type=system, subtype=init`` JSON event with ``model`` at the top
    level — that's the authoritative model for the entire run.

    Returns ``None`` on any parse / IO failure.
    """
    try:
        with open(log_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    return None
                if not isinstance(obj, dict):
                    return None
                model = obj.get("model")
                if isinstance(model, str) and model and model not in _SENTINEL_MODELS:
                    return model
                return None
    except (OSError, UnicodeDecodeError) as e:
        logger.debug("Failed to read %s for model extraction: %s", log_path, e)
    return None


def resolve_cc_session_model(
    session_id: str,
    project_dir: Path | None = None,
    tmp_dir: Path | None = None,
    extra_dirs: Sequence[Path] | None = None,
) -> str | None:
    """Resolve the model actually used by a Claude Code session.

    Claude Code has two session pipelines with different storage layouts:

    1. **Batch / autonomous** (``claude -p --stream-json --session-id X``)
       writes only a stub trajectory at ``{project_dir}/{id}.jsonl``
       (``aiTitle`` / ``sessionId`` metadata, no assistant messages). The
       actual stream is teed to ``/tmp/cc-session-{hash}.log``, and a
       pointer file at ``/tmp/cc-session-log-ref-{id}.txt`` contains the
       log path. The first line of the log is a ``type=system,
       subtype=init`` event with ``model`` at the top level.

    2. **Interactive** CC sessions write a full trajectory to
       ``{project_dir}/{id}.jsonl`` with ``message.model`` on each
       assistant line.

    Preference order: stream log first (covers the batch / autonomous
    pipeline, which is the dominant usage for bandit updates), falling
    back to the trajectory (interactive).

    Returns ``None`` when neither source attributes — callers should
    refuse to guess rather than silently pick another session's model
    (see the post-mortem in ErikBjare/bob#615 for the contamination
    vector this guarantees against).

    :param session_id: the ``CC_SESSION_ID`` / ``--session-id`` uuid.
    :param project_dir: Claude Code project directory (``~/.claude/projects/<slug>``).
        If ``None``, only the stream log is consulted.
    :param tmp_dir: directory containing the ``cc-session-log-ref-*.txt``
        pointer files. Defaults to ``/tmp``.
    :param extra_dirs: archive roots laid out like ``~/.claude/projects``
        (default ``GPTME_CC_EXTRA_PROJECTS_DIRS``); consulted across project
        slugs when the live trajectory is absent or cannot attribute a model.
    """
    if not session_id:
        return None

    if tmp_dir is None:
        tmp_dir = Path("/tmp")

    ref = tmp_dir / f"cc-session-log-ref-{session_id}.txt"
    if ref.is_file():
        try:
            log_path = Path(ref.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeDecodeError) as e:
            logger.debug("Failed to read pointer %s: %s", ref, e)
            log_path = None
        if log_path and log_path.is_file():
            model = _model_from_cc_stream_log(log_path)
            if model:
                return model

    if project_dir is not None:
        name = f"{session_id}.jsonl"
        for root in _cc_roots(project_dir.parent, extra_dirs):
            try:
                project_dirs = sorted(path for path in root.iterdir() if path.is_dir())
            except OSError:
                continue
            for candidate_dir in project_dirs:
                candidate = candidate_dir / name
                if candidate.is_file() and (model := extract_cc_model(candidate)):
                    return model

    return None


def parse_gptme_config(session_dir: Path) -> dict:
    """Parse a gptme session's ``config.toml`` for metadata.

    Returns a dict with keys: ``model``, ``workspace``, ``interactive``, ``run_kind``.
    All keys are always present (empty string / True as defaults).
    """
    config_path = session_dir / "config.toml"
    result = {"model": "", "workspace": "", "interactive": True, "run_kind": ""}
    if not config_path.exists():
        return result
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ImportError:
            return result
    try:
        with open(config_path, "rb") as f:
            config = tomllib.load(f)
        chat = config.get("chat", {})
        result["model"] = chat.get("model", "") or config.get("model", "")
        result["workspace"] = chat.get("workspace", "") or config.get("workspace", "")
        result["interactive"] = chat.get("interactive", config.get("interactive", True))
        result["run_kind"] = chat.get("run_kind", "")
    except Exception as e:
        logger.debug("Failed to parse %s: %s", config_path, e)
    return result


def discover_gptme_sessions(
    start: date,
    end: date,
    logs_dir: Path | None = None,
    *,
    include_evals: bool = False,
) -> list[Path]:
    """Find gptme session directories within a date range.

    Scans ``~/.local/share/gptme/logs/`` (or ``GPTME_LOGS_DIR``) for
    conversation directories dated in ``[start, end]``. Names normally start
    with ``YYYY-MM-DD-``; conversations started with a custom ``--name`` lack
    that prefix and are dated by ``conversation.jsonl``'s modification time.

    Eval sessions (``gptme-evals-*``) are excluded unless *include_evals*: these
    are automated benchmark runs that should not count as real agent work sessions.

    Returns sorted list of session directory paths.
    """
    if logs_dir is None:
        logs_dir = _get_gptme_logs_dir()
    if not logs_dir.exists():
        logger.debug("gptme logs directory does not exist: %s", logs_dir)
        return []

    sessions: list[Path] = []
    try:
        for entry in sorted(logs_dir.iterdir()):
            if not entry.is_dir():
                continue
            # Skip eval benchmark sessions — they are not real work sessions
            # and inflate NOOP counts when synced into session records.
            if not include_evals and is_eval_run(entry.name):
                continue
            day = _gptme_conversation_day(entry)
            if day is not None and start <= day <= end:
                sessions.append(entry)
    except PermissionError:
        logger.debug("Permission denied reading: %s", logs_dir)
    return sessions


# Minimum file size for CC sessions to filter out stub sessions.
# CC creates ~2.8KB metadata-only stubs for sessions that never got an
# assistant response (e.g. cancelled before first reply, permission prompts
# that were declined).  These contain only permission-mode, system prompts,
# and user messages — no actual work.  Counting them inflates NOOP rates.
CC_MIN_SESSION_SIZE = 4096  # bytes


def _cc_candidates(
    start: date,
    cc_dir: Path | None,
    min_size: int,
    extra_dirs: Sequence[Path] | None,
) -> dict[str, list[tuple[float, Path]]]:
    """Map each Claude Code transcript name to its ``(mtime, path)`` copies.

    Copies are in root order. No transcript is opened: only files that cannot
    start on or after *start* judging by their mtime are left out (see
    :func:`discover_cc_sessions`).
    """
    candidates: dict[str, list[tuple[float, Path]]] = {}
    # For normally written transcripts (or archives preserving their mtimes),
    # mtime is no earlier than the start. Files last written before the range (with a day
    # of slack for clock skew) cannot start in it; skipping them avoids opening
    # every historical transcript (~110k files on a long-lived host).
    cutoff_date = start - timedelta(days=1) if start > date.min else date.min
    min_mtime = datetime.combine(cutoff_date, time.min, tzinfo=timezone.utc).timestamp()
    for root in _cc_roots(cc_dir, extra_dirs):
        if not root.exists():
            logger.debug("CC projects directory does not exist: %s", root)
            continue
        try:
            project_dirs = sorted(root.iterdir())
        except OSError as e:
            logger.debug("Failed to read CC projects root %s: %s", root, e)
            continue
        # Errors are handled per entry: one bad file or directory (e.g. a
        # dangling symlink) must not hide everything that sorts after it.
        for project_dir in project_dirs:
            try:
                if not project_dir.is_dir():
                    continue
                # Creating a transcript bumps its project dir's mtime, so a dir
                # last modified before the cutoff holds no session that starts
                # in range. Most project dirs are dead worktree paths (13k dirs,
                # 59k files on one live host): skip them without a per-file stat.
                if project_dir.stat().st_mtime < min_mtime:
                    continue
                jsonl_files = sorted(project_dir.glob("*.jsonl"))
            except OSError as e:
                logger.debug("Failed to read CC project %s: %s", project_dir, e)
                continue
            for jsonl_file in jsonl_files:
                # Skip stub sessions (metadata-only, no assistant response)
                try:
                    st = jsonl_file.stat()
                except OSError as e:
                    logger.debug("Failed to stat CC session %s: %s", jsonl_file, e)
                    continue
                if min_size > 0 and st.st_size < min_size:
                    continue
                if st.st_mtime < min_mtime:
                    continue
                candidates.setdefault(jsonl_file.name, []).append((st.st_mtime, jsonl_file))
    return candidates


def list_cc_transcripts(
    start: date,
    cc_dir: Path | None = None,
    min_size: int = CC_MIN_SESSION_SIZE,
    extra_dirs: Sequence[Path] | None = None,
) -> list[Path]:
    """List Claude Code transcripts written since *start*, without opening any.

    Every copy of a session is listed, and so are sessions that started before
    *start* but were written after it: a superset of what
    :func:`discover_cc_sessions` returns for a range that ends today. Meant for
    finding one transcript by a property of its path. Newest file first.
    """
    copies = _cc_candidates(start, cc_dir, min_size, extra_dirs).values()
    return [path for _, path in sorted((c for group in copies for c in group), reverse=True)]


def discover_cc_sessions(
    start: date,
    end: date,
    cc_dir: Path | None = None,
    min_size: int = CC_MIN_SESSION_SIZE,
    extra_dirs: Sequence[Path] | None = None,
    newest: int | None = None,
    start_dates: dict[Path, date] | None = None,
) -> list[Path]:
    """Find Claude Code session JSONL files within a date range.

    Scans ``~/.claude/projects/`` (or ``CLAUDE_HOME/projects/``) for
    session ``.jsonl`` files, then any archive roots with the same layout
    (*extra_dirs*, default ``GPTME_CC_EXTRA_PROJECTS_DIRS``). A session id
    present in more than one root is reported once, from the first root.
    Uses quick first-line timestamp extraction for fast date filtering.

    With *newest*, only the *newest* most recently written sessions in the
    range are returned, and transcripts are opened newest first until they are
    found instead of all of them. *start_dates*, if given, receives the start
    date of every returned path, so callers need not open the file again.

    Files smaller than *min_size* bytes are skipped — these are typically
    stub sessions that never received an assistant response.

    Date filtering assumes transcript mtimes are no earlier than their embedded
    start timestamps (with one day of slack). Archive/import tools must preserve
    those mtimes or update them to the import time, not backdate them; otherwise
    an in-range transcript can be skipped without reading its contents.

    The same holds for project directory mtimes: a project dir is skipped
    entirely when its own mtime predates the cutoff, so a tool that backdates a
    directory below its contents' mtimes (instead of to the import time) can
    hide an in-range transcript. Creating a transcript bumps the dir mtime
    (appending to one does not), and a transcript is created no earlier than
    its start timestamp, which is what makes the prune safe for normal use.

    Returns list of session JSONL file paths, sorted by start date and path.
    """
    # An upper bound for each session's mtime: which copy counts is only known
    # after reading its start date.
    groups = sorted(
        _cc_candidates(start, cc_dir, min_size, extra_dirs).values(),
        key=lambda copies: max(mtime for mtime, _ in copies),
        reverse=True,
    )
    found: list[tuple[float, date, Path]] = []
    for copies in groups:
        if newest is not None and len(found) >= newest:
            found.sort(key=lambda item: item[0], reverse=True)
            del found[newest:]
            if not found or found[-1][0] >= max(mtime for mtime, _ in copies):
                break
        for mtime, path in copies:
            session_date = _quick_date_from_jsonl(path)
            if session_date is not None and start <= session_date <= end:
                found.append((mtime, session_date, path))
                break
    if newest is not None:
        found.sort(key=lambda item: item[0], reverse=True)
        del found[newest:]
    if start_dates is not None:
        start_dates.update((path, session_date) for _, session_date, path in found)
    return [path for _, path in sorted((d, path) for _, d, path in found)]


def discover_codex_sessions(
    start: date,
    end: date,
    codex_dir: Path | None = None,
    extra_dirs: Sequence[Path] = (),
) -> list[Path]:
    """Find Codex CLI session JSONL files within a date range.

    Scans ``~/.codex/sessions/YYYY/MM/DD/`` for rollout JSONL files.
    Uses the directory date structure for fast filtering (no file reads needed).

    Returns sorted list of session JSONL file paths.
    """
    roots = (
        [codex_dir, *extra_dirs]
        if codex_dir is not None
        else [
            _get_codex_sessions_dir(),
            *configured_roots("codex"),
        ]
    )
    found = [item for root in _unique(roots) for item in _dated_codex_sessions(start, end, root)]
    # Dedup across all roots first: a compressed copy in an archive root with a
    # plain sibling in the live root is still discovered through the plain file,
    # so it must not count as a lost session.
    found = _one_copy_per_session(found)
    if not decompressor_available():
        # Codex compresses older rollouts; without a decompressor they cannot
        # be read, so say how many are missing instead of dropping them quietly.
        skipped = sum(1 for _, path in found if is_compressed(path))
        if skipped:
            logger.warning(
                "Skipped %d compressed Codex rollout(s): no zstd decompressor "
                "(install the 'zstandard' package or the 'zstd' CLI)",
                skipped,
            )
            found = [(d, p) for d, p in found if not is_compressed(p)]
    return [path for _, path in sorted(found)]


def _dated_codex_sessions(start: date, end: date, codex_dir: Path) -> list[tuple[date, Path]]:
    if not codex_dir.exists():
        logger.debug("Codex sessions directory does not exist: %s", codex_dir)
        return []

    dated_sessions: list[tuple[date, Path]] = []
    try:
        for year_dir in _safe_subdirs(codex_dir):
            for month_dir in _safe_subdirs(year_dir):
                for day_dir in _safe_subdirs(month_dir):
                    try:
                        dir_date = date(
                            int(year_dir.name),
                            int(month_dir.name),
                            int(day_dir.name),
                        )
                    except (ValueError, TypeError):
                        continue
                    if not (start <= dir_date <= end):
                        continue
                    for pattern in CODEX_ROLLOUT_PATTERNS:
                        for jsonl_file in sorted(day_dir.glob(pattern)):
                            dated_sessions.append((dir_date, jsonl_file))
    except PermissionError:
        logger.warning("Permission denied reading: %s", codex_dir)
    return dated_sessions


def _one_copy_per_session(dated_sessions: list[tuple[date, Path]]) -> list[tuple[date, Path]]:
    """Keep one file per Codex session when both a plain and a compressed copy exist.

    Codex can leave ``X.jsonl`` and ``X.jsonl.zst`` side by side while it
    rewrites a rollout. Both would share one session id, so discovery would
    report the same session twice. Prefer the plain file while both exist:
    the compressed copy may still be in progress even if its mtime is newer.
    """
    chosen: dict[tuple[date, str], tuple[date, Path]] = {}
    for dir_date, path in dated_sessions:
        key = (dir_date, session_stem(path))
        current = chosen.get(key)
        if current is None or _prefer_session_copy(path, current[1]):
            chosen[key] = (dir_date, path)
    return list(chosen.values())


def _prefer_session_copy(candidate: Path, current: Path) -> bool:
    return is_compressed(current) and not is_compressed(candidate)


def _safe_iterdir(path: Path) -> list[Path]:
    """Return ``path``'s entries sorted, skipping an unreadable directory.

    One unreadable entry must not abort a whole harness scan: ``iterdir()`` on a
    root-owned subdirectory raises ``PermissionError``, and the previous single
    ``try`` around the loop silently dropped every session visited after it.
    """
    try:
        return sorted(path.iterdir())
    except OSError as exc:
        logger.warning("Skipping unreadable directory %s: %s", path, exc)
        return []


def _safe_subdirs(path: Path) -> list[Path]:
    """List child directories without letting one failed stat abort the scan."""
    directories = []
    for entry in _safe_iterdir(path):
        try:
            if entry.is_dir():
                directories.append(entry)
        except OSError as exc:
            logger.warning("Skipping unreadable directory %s: %s", entry, exc)
    return directories


def _load_pi_native_records(jsonl_path: Path) -> list[dict] | None:
    """Load a Pi native session candidate, returning ``None`` for non-Pi JSONL.

    Once the first record identifies the file as Pi, parsing is strict: invalid
    JSON, print-stream events, malformed trees, and unsupported versions raise
    :class:`PiSessionFormatError`. The one exception is an unterminated final
    fragment from a session that Pi is actively appending: discovery parses the
    last complete newline-delimited prefix. This prevents a normal concurrent
    write from temporarily hiding the session while still failing closed on
    malformed complete records and future formats.
    """
    records: list[dict] = []
    pi_session = False
    try:
        snapshot = jsonl_path.read_bytes()
    except OSError as exc:
        logger.warning("Skipping unreadable Pi session candidate %s: %s", jsonl_path, exc)
        return None

    if not snapshot:
        return None

    incomplete_tail = not snapshot.endswith((b"\n", b"\r"))
    try:
        text = snapshot.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A concurrent append can expose only the first bytes of a UTF-8 code
        # point. Keep the last complete newline-delimited prefix in that one
        # case; decoding errors inside completed records remain visible.
        if not incomplete_tail or exc.end != len(snapshot):
            logger.warning("Skipping unreadable Pi session candidate %s: %s", jsonl_path, exc)
            return None
        stable_end = snapshot.rfind(b"\n") + 1
        if stable_end <= 0:
            return None
        try:
            text = snapshot[:stable_end].decode("utf-8")
        except UnicodeDecodeError as stable_exc:
            logger.warning(
                "Skipping unreadable Pi session candidate %s: %s", jsonl_path, stable_exc
            )
            return None
        logger.warning(
            "Reading stable prefix of Pi session with an incomplete UTF-8 tail: %s", jsonl_path
        )

    lines = text.split("\n")
    for line_number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(
                line,
                parse_constant=reject_nonfinite_json,
                parse_float=parse_finite_json_float,
            )
        except json.JSONDecodeError as exc:
            if pi_session and incomplete_tail and line_number == len(lines):
                logger.warning(
                    "Reading stable prefix of Pi session with an incomplete JSON tail: %s",
                    jsonl_path,
                )
                break
            if pi_session:
                raise PiSessionFormatError(
                    f"{jsonl_path}: invalid JSON on line {line_number}: {exc.msg}"
                ) from exc
            return None
        except (ValueError, RecursionError) as exc:
            if pi_session:
                raise PiSessionFormatError(
                    f"{jsonl_path}: invalid JSON on line {line_number}: {exc}"
                ) from exc
            return None

        if not records:
            if not is_pi_session_header(record):
                return None
            pi_session = True
        if not isinstance(record, dict):
            raise PiSessionFormatError(
                f"{jsonl_path}: record on line {line_number} is not an object"
            )
        records.append(record)

    if not records:
        return None
    try:
        return validate_pi_records(records)
    except PiSessionFormatError as exc:
        raise PiSessionFormatError(f"{jsonl_path}: {exc}") from exc


def discover_pi_sessions(
    start: date,
    end: date,
    pi_dir: Path | None = None,
) -> list[Path]:
    """Find native Pi v3 tree-JSONL sessions within a date range.

    Pi's default store is ``~/.pi/agent/sessions/`` and is organized into
    per-workspace subdirectories, while ``--session-dir`` may point at a flat
    custom directory. Discovery therefore scans recursively and validates each
    Pi-looking file as the native v3 tree schema. Print-mode streams, malformed
    trees, and future versions are visibly warned and skipped instead of
    becoming false NOOPs or hiding readable sibling sessions.

    No minimum-size filter is applied: a small, genuine NOOP is still a
    historical session. This function is strictly read-only and never moves,
    rewrites, truncates, or deletes a source trajectory.
    """
    roots = [pi_dir] if pi_dir is not None else [_get_pi_sessions_dir(), *configured_roots("pi")]
    found = [item for root in _unique(roots) for item in _dated_pi_sessions(start, end, root)]
    return [path for _, path in sorted(found)]


def _dated_pi_sessions(start: date, end: date, pi_dir: Path) -> list[tuple[datetime, Path]]:
    # ``_get_pi_sessions_dir`` already applies exactly Pi's supported `~`
    # spellings. A second Path.expanduser() would reinterpret literal
    # ``~username`` paths that Pi resolves relative to its startup cwd.
    pi_dir = pi_dir.absolute()
    if not pi_dir.exists():
        logger.debug("Pi sessions directory does not exist: %s", pi_dir)
        return []

    sessions_with_dates: list[tuple[datetime, Path]] = []
    seen_paths: set[Path] = set()

    def _walk_error(error: OSError) -> None:
        logger.warning("Skipping unreadable Pi session directory: %s", error)

    for root, directory_names, file_names in os.walk(
        pi_dir, topdown=True, onerror=_walk_error, followlinks=False
    ):
        directory_names.sort()
        for file_name in sorted(file_names):
            if not file_name.endswith(".jsonl"):
                continue
            jsonl_file = Path(root) / file_name
            try:
                if not jsonl_file.is_file():
                    continue
            except OSError as exc:
                logger.warning("Skipping unreadable Pi session candidate %s: %s", jsonl_file, exc)
                continue

            # Date-filter from the small header before materializing the full
            # tree. The authoritative snapshot is checked again below in case
            # a file changes between these two read-only operations.
            quick_header = _quick_pi_header(jsonl_file)
            if quick_header is not None:
                quick_datetime = _pi_header_datetime(quick_header, jsonl_file)
                if quick_datetime is None:
                    continue
                if not (start <= quick_datetime.date() <= end):
                    continue
            try:
                records = _load_pi_native_records(jsonl_file)
            except PiSessionFormatError as exc:
                logger.warning("Skipping malformed or unsupported Pi session: %s", exc)
                continue
            if records is None:
                continue
            session_datetime = _pi_header_datetime(records[0], jsonl_file)
            if session_datetime is None:
                continue
            if start <= session_datetime.date() <= end:
                resolved = jsonl_file.resolve()
                if resolved not in seen_paths:
                    seen_paths.add(resolved)
                    sessions_with_dates.append((session_datetime, resolved))
    return sessions_with_dates


def session_date_from_path(harness: str, path: Path) -> date | None:
    """Extract session date from a discovered session path.

    Uses fast, no-I/O extraction where possible:

    - **gptme**: parse from session directory name (``YYYY-MM-DD-…``), else the
      mtime of ``conversation.jsonl`` for undated names
    - **codex**: parse from directory structure (``…/YYYY/MM/DD/file.jsonl``)
    - **claude-code**, **copilot**, **pi**: read first timestamp from the JSONL file

    Returns ``None`` if the date cannot be determined.
    """
    if harness == "gptme":
        # path is either the session dir or a .jsonl inside it
        # Undated names (``--name``) fall back to conversation.jsonl's mtime.
        return _gptme_conversation_day(path.parent if path.suffix == ".jsonl" else path)
    elif harness == "agy":
        dt = _quick_datetime_from_jsonl(path, "created_at")
        return dt.date() if dt else None
    elif harness == "codex":
        # path is at …/YYYY/MM/DD/file.jsonl
        try:
            parts = path.parts
            return date(int(parts[-4]), int(parts[-3]), int(parts[-2]))
        except (ValueError, IndexError):
            return None
    else:
        # claude-code, copilot, pi: date is embedded in the JSONL file
        return _quick_date_from_jsonl(path)


def session_datetime_from_path(harness: str, path: Path) -> datetime | None:
    """Extract session start datetime from a discovered session path.

    For **claude-code**, **copilot**, and **pi**, reads the first event timestamp
    from the JSONL file, yielding a real datetime (not a placeholder).
    For **gptme** and **codex**, the path structure only encodes a date, so this
    returns ``None`` unless the session's JSONL can be located and read.

    Callers that need a real start time (e.g. to avoid noon-UTC placeholder
    timestamps when syncing into the store) should prefer this function over
    ``session_date_from_path``.

    Returns ``None`` if the datetime cannot be determined.
    """
    if harness == "gptme":
        # path is either the session dir or a .jsonl inside it; try conversation.jsonl
        jsonl = path if path.suffix == ".jsonl" else path / "conversation.jsonl"
        if jsonl.is_file():
            return _quick_datetime_from_jsonl(jsonl)
        return None
    elif harness == "agy":
        return _quick_datetime_from_jsonl(path, "created_at")
    elif harness == "codex":
        # path is at …/YYYY/MM/DD/file.jsonl — read first timestamp if available
        if path.is_file():
            return _quick_datetime_from_jsonl(path)
        return None
    else:
        # claude-code, copilot, pi: start time is embedded in the JSONL file
        return _quick_datetime_from_jsonl(path)


_CODEX_ROLLOUT_ID_RE = re.compile(
    r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)


def _codex_session_name(stem: str) -> str | None:
    """Return a stable name for a Codex rollout filename stem.

    Codex names its sessions ``rollout-YYYY-MM-DDTHH-MM-SS-<session-id>.jsonl``.
    The first-8-chars-of-stem rule yields the literal ``rollout-`` prefix for
    every such file, which is not a useful name. Extract the trailing Codex
    session id and return its first 8 chars (matching the claude-code
    convention) instead. Unknown stem shapes fall back to the old rule.
    """
    m = _CODEX_ROLLOUT_ID_RE.match(stem)
    if m:
        return m.group(1)[:8]
    return stem[:8] if stem else None


def extract_session_name(harness: str, path: Path) -> str | None:
    """Extract a human-readable session name from a discovered session path.

    - **gptme**: strip the date prefix from the directory name
      (``2026-03-05-dancing-blue-fish`` → ``dancing-blue-fish``)
    - **claude-code**: first 8 characters of the JSONL filename (UUID)
    - **codex**: JSONL filename stem
    - **copilot**: parent directory name (UUID, first 8 chars)
    - **agy**: brain directory UUID, first 8 chars
    - **pi**: latest active-branch session name, falling back to the full header ID

    Returns ``None`` if no meaningful name can be extracted.
    """
    if harness == "gptme":
        # path is either the session dir or a .jsonl inside it
        dir_name = path.parent.name if path.suffix == ".jsonl" else path.name
        # Strip YYYY-MM-DD- prefix (only if first 10 chars form a valid date)
        if len(dir_name) > 11 and dir_name[10] == "-":
            try:
                date.fromisoformat(dir_name[:10])
                return dir_name[11:]
            except ValueError:
                pass
        return dir_name
    elif harness == "claude-code":
        # JSONL filename is a UUID like "abc12345-...-def67890.jsonl"
        return path.stem[:8]
    elif harness == "codex":
        # A compressed rollout keeps the same name as its plain form, so the
        # session stays one session when Codex rewrites it as .jsonl.zst.
        return _codex_session_name(session_stem(path))
    elif harness == "copilot":
        return path.parent.name[:8]
    elif harness == "agy":
        # brain/<uuid>/.system_generated/logs/transcript.jsonl; the short prefix
        # is display only, identity stays the full UUID. Wrapper logs and copies
        # outside that layout have no directory-derived name.
        if path.parent.name == "logs" and path.parent.parent.name == ".system_generated":
            return path.parent.parent.parent.name[:8] or None
        return None
    elif harness == "pi":
        records = _load_pi_native_records(path)
        if records is None:
            return None
        for entry in reversed(active_pi_records(records)[1:]):
            if entry.get("type") != "session_info":
                continue
            name = entry.get("name")
            if isinstance(name, str) and name:
                return name
        session_id = records[0].get("id")
        return session_id if isinstance(session_id, str) and session_id else None
    return None


def extract_project(harness: str, path: Path) -> str | None:
    """Extract the project/workspace from a discovered session path.

    - **claude-code**: the transcript's ``cwd`` when it matches the project
      directory name, else the lossy :func:`decode_cc_project_path`
      (e.g. ``-Users-erb-myproj`` → ``/Users/erb/myproj``)
    - **gptme**: read ``workspace`` from the session's ``config.toml``
    - **codex**: read ``payload.cwd`` from the first event in the JSONL file
    - **pi**: read ``cwd`` from the native session header

    Returns ``None`` for harnesses where project cannot be determined.
    """
    if harness == "claude-code":
        # path is a JSONL file inside a project dir
        dir_name = path.parent.name
        cwd = extract_cc_cwd(path)
        # A cwd that doesn't encode to the dir name is from a session that moved.
        if cwd and re.sub(r"[^A-Za-z0-9]", "-", cwd) == dir_name:
            return cwd
        return decode_cc_project_path(dir_name)
    elif harness == "gptme":
        # path is either the session dir or conversation.jsonl inside it
        session_dir = path.parent if path.suffix == ".jsonl" else path
        config = parse_gptme_config(session_dir)
        workspace = config.get("workspace", "")
        return workspace if workspace else None
    elif harness == "codex":
        # Read the first event's payload.cwd from the JSONL file
        return _first_event_cwd(path)
    elif harness == "pi":
        header = _quick_pi_header(path)
        if header is None:
            return None
        cwd = header.get("cwd")
        return cwd if isinstance(cwd, str) and cwd else None
    return None


# Codex's first event (``session_meta``) embeds the full base instructions,
# so it is routinely tens of KiB. The bound only guards against pathological
# single-line files; a too-small bound silently drops every session's cwd.
_CODEX_FIRST_LINE_LIMIT = 1 << 20


def _first_event_cwd(jsonl_path: Path) -> str | None:
    """Extract ``payload.cwd`` from the first event in a Codex JSONL file."""
    try:
        # Bounded for plain rollouts; a compressed one has to be decompressed
        # first, but only its first line is decoded.
        raw = read_session_head(jsonl_path, _CODEX_FIRST_LINE_LIMIT)
        first_line = (
            raw.split(b"\n", 1)[0][:_CODEX_FIRST_LINE_LIMIT].decode("utf-8", "replace").strip()
        )
        if not first_line:
            return None
        event = json.loads(first_line)
        payload: dict[str, object] = event.get("payload", {})
        cwd: object = payload.get("cwd")
        return str(cwd) if isinstance(cwd, str) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError, RuntimeError):
        return None


def discover_agy_sessions(
    start: date,
    end: date,
    agy_dir: Path | None = None,
) -> list[Path]:
    """Find native Antigravity CLI (agy) transcripts within a date range.

    Scans ``~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript.jsonl``
    (override with ``AGY_BRAIN_DIR``). The full-log companion beside each file is
    read by the parser, not returned here, so each session appears once.

    Returns sorted list of compact transcript paths.
    """
    roots = [agy_dir] if agy_dir is not None else [_get_agy_brain_dir(), *configured_roots("agy")]
    found = [item for root in _unique(roots) for item in _dated_agy_sessions(start, end, root)]
    return [path for _, path in sorted(found)]


def _dated_agy_sessions(start: date, end: date, agy_dir: Path) -> list[tuple[date, Path]]:
    if not agy_dir.exists():
        logger.debug("agy brain directory does not exist: %s", agy_dir)
        return []

    sessions_with_dates: list[tuple[date, Path]] = []
    for session_dir in _safe_iterdir(agy_dir):
        try:
            transcript = session_dir / ".system_generated" / "logs" / "transcript.jsonl"
            if not transcript.is_file():
                continue
            started = _quick_datetime_from_jsonl(transcript, "created_at")
            if started is None:
                continue
            if start <= started.date() <= end:
                sessions_with_dates.append((started.date(), transcript))
        except OSError as exc:
            logger.warning("Skipping unreadable session %s: %s", session_dir, exc)
    return sessions_with_dates


def discover_cursor_sessions(
    start: date,
    end: date,
    cursor_dir: Path | None = None,
) -> list[Path]:
    """Find Cursor conversation JSON files within a date range.

    Looks under *cursor_dir* (default ``~/.cursor``) for:

    - ``conversations/<uuid>/conversation.json`` and ``conversations/<uuid>.json``
    - ``cursor-chat-history.json`` and
      ``User/workspaceStorage/<hash>/cursor-chat-history.json``

    Messages may carry no timestamps, so the file's modification date (its last
    write) is used for the range filter. Returns a sorted list of paths.
    """
    if cursor_dir is None:
        cursor_dir = Path.home() / ".cursor"
    candidates = [cursor_dir / "cursor-chat-history.json"]
    conversations = cursor_dir / "conversations"
    if conversations.is_dir():
        for entry in _safe_iterdir(conversations):
            candidates.append(entry if entry.suffix == ".json" else entry / "conversation.json")
    storage = cursor_dir / "User" / "workspaceStorage"
    if storage.is_dir():
        candidates.extend(entry / "cursor-chat-history.json" for entry in _safe_subdirs(storage))
    found = []
    for path in candidates:
        try:
            if not path.is_file():
                continue
            modified = datetime.fromtimestamp(path.stat().st_mtime).date()
        except OSError:
            continue
        if start <= modified <= end:
            found.append(path)
    return sorted(found)


def discover_grok_sessions(
    start: date,
    end: date,
    grok_dir: Path | None = None,
) -> list[Path]:
    """Find captured Grok Build stream-json trajectories within a date range.

    Grok Build has no native transcript location; launchers capture its
    stream-json output themselves. Scans ``*.jsonl`` directly under the
    directory named by ``GROK_TRAJECTORY_DIR`` (or *grok_dir*). Without either,
    nothing is discovered.

    The stream lines carry no timestamps, so the file's modification date
    (the session's last write) is used for the range filter.

    Returns sorted list of trajectory paths.
    """
    if grok_dir is None:
        env_dir = os.environ.get("GROK_TRAJECTORY_DIR")
        if not env_dir:
            return []
        grok_dir = Path(env_dir).expanduser()
    if not grok_dir.is_dir():
        logger.debug("Grok trajectory directory does not exist: %s", grok_dir)
        return []

    sessions_with_dates: list[tuple[date, Path]] = []
    try:
        for path in _safe_iterdir(grok_dir):
            if path.suffix != ".jsonl":
                continue
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime).date()
            except OSError:
                continue
            if start <= modified <= end:
                sessions_with_dates.append((modified, path))
    except PermissionError:
        logger.warning("Permission denied reading: %s", grok_dir)
    return [path for _, path in sorted(sessions_with_dates)]


def _get_gptme_extra_logs_dirs() -> list[Path]:
    """Extra gptme logs dirs from ``GPTME_EXTRA_LOGS_DIRS`` (``os.pathsep``-separated).

    Each entry may be a glob (for example ``~/runs/gptme-logs-*``), so launchers
    that give every run its own ``GPTME_LOGS_DIR`` can be covered by one pattern.
    """
    raw = os.environ.get("GPTME_EXTRA_LOGS_DIRS", "")
    dirs: list[Path] = []
    for part in raw.split(os.pathsep):
        pattern = os.path.expanduser(part.strip())
        if not pattern:
            continue
        if any(ch in pattern for ch in "*?["):
            dirs.extend(Path(match) for match in sorted(glob.glob(pattern)))
        else:
            dirs.append(Path(pattern))
    return dirs + configured_roots("gptme")


def _strip_date_prefix(name: str) -> str:
    """Drop a leading ``YYYY-MM-DD-`` prefix from a session name, if present."""
    try:
        date.fromisoformat(name[:10])
    except (ValueError, IndexError):
        return name
    if len(name) > 10 and name[10] == "-":
        return name[11:]
    return name


def _gptme_conversation_day(entry: Path) -> date | None:
    """Date of a gptme conversation dir: its ``YYYY-MM-DD-`` prefix, else mtime.

    Undated names (``--name my-run``) fall back to ``conversation.jsonl``'s
    modification time (the last write). A dir without one is not a
    conversation and yields ``None``.
    """
    try:
        return date.fromisoformat(entry.name[:10])
    except ValueError:
        pass
    try:
        mtime = (entry / "conversation.jsonl").stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(mtime).date()


def is_eval_run(name: str) -> bool:
    """Whether a gptme conversation directory called *name* holds an eval run."""
    return _strip_date_prefix(name).startswith("gptme-evals-")


def discover_gptme_extra_sessions(
    start: date,
    end: date,
    logs_dirs: Sequence[Path] | None = None,
    *,
    include_evals: bool = False,
) -> list[Path]:
    """Find gptme conversations in extra logs dirs within a date range.

    For launchers that point ``GPTME_LOGS_DIR`` at a per-run directory, so the
    sessions never land in the default logs dir. Scans conversation dirs
    directly under each dir from ``GPTME_EXTRA_LOGS_DIRS`` (or *logs_dirs*).
    Without either, nothing is discovered.

    Per-run conversation names often lack the ``YYYY-MM-DD-`` prefix; those
    are dated by ``conversation.jsonl``'s modification time (the last write).
    Eval sessions are excluded, as in :func:`discover_gptme_sessions`.

    Returns sorted list of session directory paths.
    """
    if logs_dirs is None:
        logs_dirs = _get_gptme_extra_logs_dirs()
    sessions_with_dates: list[tuple[date, Path]] = []
    for logs_dir in logs_dirs:
        try:
            if not logs_dir.is_dir():
                logger.debug("gptme extra logs directory does not exist: %s", logs_dir)
                continue
            for entry in logs_dir.iterdir():
                try:
                    if entry.name.startswith(".") or not entry.is_dir():
                        continue
                    # Same eval-exclusion semantics as discover_gptme_sessions:
                    # strip the optional YYYY-MM-DD- prefix (only when the name
                    # actually carries one), then match the remainder by
                    # prefix, not substring.
                    if not include_evals and is_eval_run(entry.name):
                        continue
                    day = _gptme_conversation_day(entry)
                    if day is not None and start <= day <= end:
                        sessions_with_dates.append((day, entry))
                except OSError as exc:
                    logger.debug("Cannot read gptme conversation %s: %s", entry, exc)
        except OSError as exc:
            logger.debug("Cannot read gptme extra logs directory %s: %s", logs_dir, exc)
    return [path for _, path in sorted(sessions_with_dates)]


def discover_copilot_sessions(
    start: date,
    end: date,
    copilot_dir: Path | None = None,
) -> list[Path]:
    """Find Copilot CLI session event files within a date range.

    Scans ``~/.copilot/session-state/<uuid>/events.jsonl`` for session files.
    Uses quick first-line timestamp extraction for date filtering.

    Returns sorted list of session JSONL file paths.
    """
    roots = (
        [copilot_dir]
        if copilot_dir is not None
        else [_get_copilot_state_dir(), *configured_roots("copilot-cli")]
    )
    found = [item for root in _unique(roots) for item in _dated_copilot_sessions(start, end, root)]
    return [path for _, path in sorted(found)]


def _dated_copilot_sessions(start: date, end: date, copilot_dir: Path) -> list[tuple[date, Path]]:
    if not copilot_dir.exists():
        logger.debug("Copilot session-state directory does not exist: %s", copilot_dir)
        return []

    sessions_with_dates: list[tuple[date, Path]] = []
    for session_dir in _safe_iterdir(copilot_dir):
        try:
            if not session_dir.is_dir():
                continue
            events_file = session_dir / "events.jsonl"
            if not events_file.exists():
                continue
            session_date = _quick_date_from_jsonl(events_file)
            if session_date is None:
                continue
            if start <= session_date <= end:
                sessions_with_dates.append((session_date, events_file))
        except OSError as exc:
            logger.warning("Skipping unreadable session %s: %s", session_dir, exc)
    return sessions_with_dates


# Env overrides for default log roots, listed in ``discover``/``sync`` help.
ROOT_ENV_HELP = (
    "gptme: GPTME_LOGS_DIR (else XDG_DATA_HOME/gptme/logs), plus GPTME_EXTRA_LOGS_DIRS; "
    "claude-code: CLAUDE_HOME or CLAUDE_CONFIG_DIR (+/projects), plus "
    "GPTME_CC_EXTRA_PROJECTS_DIRS; codex: CODEX_SESSIONS_DIR or CODEX_HOME/sessions; "
    "copilot-cli: COPILOT_STATE_DIR; pi: PI_CODING_AGENT_SESSION_DIR or PI_CODING_AGENT_DIR; "
    "agy: AGY_BRAIN_DIR. [[roots]] in the config file add to them"
)


def parse_root_specs(specs: Sequence[str]) -> dict[str, list[Path]]:
    """Parse repeatable ``HARNESS=PATH`` specs; PATH may be a glob.

    Raises :class:`ValueError` for a malformed spec, unknown harness, or a PATH
    naming a file. A glob matching nothing yields no roots for that spec (not an
    error); a glob drops non-directory matches.
    """
    roots: dict[str, list[Path]] = {}
    for spec in specs:
        harness, sep, raw = spec.partition("=")
        harness = harness.strip()
        if not sep or not raw.strip():
            raise ValueError(f"expected HARNESS=PATH, got {spec!r}")
        if harness not in ROOT_HARNESSES:
            raise ValueError(
                f"unknown harness {harness!r} in {spec!r}; choose from {', '.join(ROOT_HARNESSES)}"
            )
        pattern = os.path.expanduser(raw.strip())
        if os.path.isdir(pattern):
            # An existing directory is literal, even if its name has glob
            # characters (``/runs/[exp1]``); glob semantics would miss it.
            paths = [Path(pattern)]
        elif any(ch in pattern for ch in "*?["):
            # A glob can also match stray files (notes, logs): roots are dirs.
            paths = [Path(m) for m in sorted(glob.glob(pattern)) if os.path.isdir(m)]
        elif os.path.isfile(pattern):
            raise ValueError(f"root is not a directory: {spec!r}")
        else:
            paths = [Path(pattern)]
        roots.setdefault(harness, []).extend(paths)
    return roots


def _nested_root(root: Path, child: str) -> Path:
    """Accept a harness home (``CLAUDE_CONFIG_DIR``, ``CODEX_HOME``) or its *child* dir."""
    nested = root / child
    return nested if nested.is_dir() else root


# harness -> (discoverer name, its root-dir keyword, optional child dir of a
# harness home). Names are resolved at call time so module-level patches apply.
_DIR_DISCOVERERS: dict[str, tuple[str, str, str | None]] = {
    "codex": ("discover_codex_sessions", "codex_dir", "sessions"),
    "copilot-cli": ("discover_copilot_sessions", "copilot_dir", None),
    "copilot": ("discover_copilot_sessions", "copilot_dir", None),
    "pi": ("discover_pi_sessions", "pi_dir", None),
    "agy": ("discover_agy_sessions", "agy_dir", None),
}


def discover_harness_sessions(
    harness: str,
    start: date,
    end: date,
    roots: Sequence[Path] | None = None,
    *,
    cc_newest: int | None = None,
    cc_undated: bool = False,
    start_dates: dict[Path, date] | None = None,
    include_evals: bool = False,
) -> list[Path]:
    """Discover one harness's sessions, from *roots* if given, else the defaults.

    *roots* replace the default and env-configured roots for that harness, so a
    comparison over isolated runs sees only those runs. A Claude Code root may
    be a config dir (``CLAUDE_CONFIG_DIR``) or its ``projects`` dir; a Codex
    root may be ``CODEX_HOME`` or its ``sessions`` dir. Without *roots*, gptme
    also scans ``GPTME_EXTRA_LOGS_DIRS``. Paths found under more than one root
    are reported once (by absolute path; symlink aliases are left to callers).

    *cc_newest* and *start_dates* are passed to :func:`discover_cc_sessions`;
    with *cc_undated*, :func:`list_cc_transcripts` is used instead. They have no
    effect on other harnesses, and *include_evals* only affects gptme.
    """
    found: list[Path] = []
    if harness == "gptme":
        if roots is None:
            found = [
                *discover_gptme_sessions(start, end, include_evals=include_evals),
                *discover_gptme_extra_sessions(start, end, include_evals=include_evals),
            ]
        else:
            found = [
                p
                for r in roots
                for p in discover_gptme_sessions(
                    start, end, logs_dir=r, include_evals=include_evals
                )
            ]
    elif harness == "claude-code":
        cc_dirs: dict[str, Any] = {}
        if roots:
            cc_roots = [_nested_root(r, "projects") for r in roots]
            # An explicit (empty) extra_dirs keeps GPTME_CC_EXTRA_PROJECTS_DIRS out.
            cc_dirs = {"cc_dir": cc_roots[0], "extra_dirs": cc_roots[1:]}
        if roots is None or roots:
            if cc_undated:
                found = list_cc_transcripts(start, **cc_dirs)
            else:
                found = discover_cc_sessions(
                    start, end, newest=cc_newest, start_dates=start_dates, **cc_dirs
                )
    elif harness in _DIR_DISCOVERERS:
        name, dir_kwarg, child = _DIR_DISCOVERERS[harness]
        discover: Callable[..., list[Path]] = globals()[name]
        if roots is None:
            found = discover(start, end)
        else:
            dirs = [_nested_root(r, child) if child else r for r in roots]
            if harness == "codex":
                # One call for all roots, so a compressed copy in one root is
                # matched with its plain sibling in another.
                found = discover(start, end, codex_dir=dirs[0], extra_dirs=dirs[1:]) if dirs else []
            else:
                found = [p for d in dirs for p in discover(start, end, **{dir_kwarg: d})]
    else:
        raise ValueError(f"unknown harness {harness!r}")
    seen: set[str] = set()
    unique: list[Path] = []
    for path in found:
        key = os.path.abspath(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique
