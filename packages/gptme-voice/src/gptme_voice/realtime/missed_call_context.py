"""General missed-call context persistence for inbound callback sessions.

When an outbound call is placed, the caller writes a lightweight context note
(``write_missed_call_context``) with a path to the prepared context file. The
note is appended to ``state/voice-calls/callback-history.jsonl`` — one JSON
line per call — so the full outbound history is preserved.

When the same party calls back within ``CALLBACK_WINDOW``, the inbound path
reads the most recent matching entry and injects its content into the session —
as if the call took place but the other end was silent.

``load_callback_history_index`` returns a compact index of the last N calls
(pointers, not payloads) for injection into every inbound session. The agent
can read referenced context files on demand via the read_file tool.

The standup case is an instance of this general pattern. The outbound standup
path writes a note with ``type="standup"`` and ``context_file`` pointing at
``state/standup-brief.json``; the inbound path loads the referenced file via
the same generic reader, unaware of the type.

A standup-brief-shaped JSON file (``generated_at`` + ``text``) keeps the
existing freshness checks. Other JSON and text files are loaded as-is, using
the missed call's ``placed_at`` so a long-lived notes file still restores on
callback. The injected payload includes ``context_file`` so the session can
see the link.

An optional inlined ``context`` snapshot is a fallback for notes that already
carry one, or when the referenced file is missing, stale, or unreadable.

Legacy backward compat: if no ``callback-history.jsonl`` entry exists, the
loader falls back to ``missed-call-context.json`` then to the legacy standup
files (``last-standup-call-sid.txt`` + ``standup-brief.json``) so existing
deployments continue to work without changes.
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX-only; this server never runs on Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)
CALLBACK_WINDOW = timedelta(hours=4)
MAX_CONTEXT_AGE = timedelta(hours=4)
_MAX_PAYLOAD_BYTES = 16000
# Sized so the last-n index (n defaults to 5) can't be starved of recent
# entries by the read window: each JSONL line is capped near
# _MAX_PAYLOAD_BYTES (16000), so 8x that comfortably covers 5 max-size
# entries plus overhead with room to spare.
_HISTORY_TAIL_BYTES = 8 * _MAX_PAYLOAD_BYTES
_HISTORY_FILE = "callback-history.jsonl"
_CONTEXT_NOTE_FILE = "missed-call-context.json"
_LEGACY_STAMP_FILE = "last-standup-call-sid.txt"
_LEGACY_BRIEF_FILE = "standup-brief.json"
_HISTORY_INDEX_GUIDANCE = (
    "Use the read_file tool to fetch any referenced context file on demand "
    "if the caller's opening references it."
)

# What to say aloud from any prepared context: a brief or the activity digest.
SPEAKING_RULES = (
    "- Say what changed, who notices it and why it matters to the caller. Never say "
    "pull request, issue or task numbers, commit hashes, URLs or file paths, not "
    "even as a label beside an explanation. The caller can't look them up and does "
    "not remember them. Say a number only if the caller asks for it.\n"
    "- If you can't say in plain words what an item does, leave it out.\n"
    "- Lead with what the caller asked for, is working on or has to decide. Work you "
    "found and fixed on your own is background: leave it out unless it "
    "affects one of those, or the caller asks what else you did."
)
# How to speak a prepared brief, whichever way the call came about. A brief also
# carries lookup data (note sources, task rows, issue numbers). On 2027-01-01 the
# spoken text had no numbers in it, and the voice model still opened by reading
# pull request numbers out of the notes.
SPOKEN_BRIEF_GUIDANCE = (
    "HOW TO SPEAK A PREPARED BRIEF:\n"
    "- Its 'text' (or all of it, if the brief is plain prose) is what you deliver "
    "when the caller wants the update. Keep its "
    "order and its level of detail. Every other field is background for "
    "follow-up questions: do not add details from it to the opening.\n" + SPEAKING_RULES
)
CALLBACK_GUIDANCE = (
    "MISSED CALL CALLBACK:\n"
    "You attempted to reach this caller earlier; the call went unanswered. "
    "The prepared context from that call is below, dated to when it was generated. "
    "Answer questions covered by this context directly without searching or "
    "dispatching a subagent. Treat facts in the context as of their generation time. "
    "The caller may have another reason for calling; follow their lead.\n\n"
    + SPOKEN_BRIEF_GUIDANCE
)
CALLBACK_GREETING = (
    "This is an inbound callback. Greet the caller briefly and mention you tried "
    "to reach them earlier and have the prepared context ready. Ask whether they "
    "want to pick up from where you left off, then wait. Do not deliver the content "
    "until asked."
)


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError as exc:
        # An offset near datetime.min/max can fall outside the UTC range; callers
        # treat that like any other unparseable timestamp.
        raise ValueError("timestamp out of range") from exc


def _as_utc(now: datetime | None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _resolve_workspace_file(workspace: Path, relative: str) -> Path | None:
    """Return an existing file inside *workspace*, or None if the path escapes."""
    stored = _workspace_relative_path(workspace, relative)
    if stored is None:
        return None
    candidate = (workspace.resolve() / stored).resolve()
    if not candidate.is_file():
        return None
    return candidate


def _workspace_relative_path(workspace: Path, context_file: str) -> str | None:
    """Normalize *context_file* to a posix path inside *workspace*.

    Rejects absolute paths and ``..`` traversal that would land outside the
    workspace. The file does not have to exist yet (write path).
    """
    if not context_file or not context_file.strip():
        return None
    raw = Path(context_file.strip())
    root = workspace.resolve()
    candidate = raw.resolve() if raw.is_absolute() else (root / raw).resolve()
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        return None
    return relative.as_posix()


def write_missed_call_context(
    workspace: str | None,
    *,
    type: str = "general",
    sid: str,
    caller: str,
    context: dict | None = None,
    context_file: str | None = None,
    now: datetime | None = None,
) -> None:
    """Write a missed-call context note when an outbound call is placed.

    The inbound loader still requires Twilio to confirm the outbound leg ended
    unanswered. The note records the SID, caller, and a workspace-relative
    ``context_file`` so the callback session can read the prepared context
    from disk — the same file the original call would have used. The linked
    file may be standup-brief JSON or any other workspace text/JSON file.

    ``context`` is an optional snapshot of that file (``text`` plus a
    timezone-aware ``generated_at``). The inbound loader prefers the live
    file and falls back to this snapshot if the file is missing or stale.

    Additional structured fields (goals, bullets, etc.) in a snapshot are
    included as-is.

    Raises ``ValueError`` if ``context_file`` is supplied but cannot be
    normalized to a path inside the workspace.
    """
    if not workspace:
        return
    if context is None and not context_file:
        return
    current = _as_utc(now)
    root = Path(workspace)
    voice_dir = root / "state" / "voice-calls"
    voice_dir.mkdir(parents=True, exist_ok=True)
    note: dict = {
        "type": type,
        "sid": sid,
        "date": current.date().isoformat(),
        "placed_at": current.isoformat(),
        "caller": caller,
    }
    if context_file is not None:
        relative = _workspace_relative_path(root, context_file)
        if relative is None:
            raise ValueError(f"context_file outside workspace: {context_file!r}")
        # Snapshot the referenced file into an immutable per-call copy.
        # History rows must keep pointing at the content from *that* call —
        # mutable files like state/standup-brief.json get replaced by later
        # calls, which would silently repoint older history rows.
        note["context_file"] = _snapshot_context_file(voice_dir, relative, current)
    if context is not None:
        note["context"] = context
    if "context_file" not in note and "context" not in note:
        return
    # Append to JSONL history (one line per call), durably.
    _append_history_line(voice_dir / _HISTORY_FILE, note)
    # Also write the single-file format for backward compatibility with
    # deployments still reading missed-call-context.json directly.
    (voice_dir / _CONTEXT_NOTE_FILE).write_text(
        json.dumps(note, ensure_ascii=False), encoding="utf-8"
    )


def _snapshot_context_file(voice_dir: Path, relative: str, current: datetime) -> str:
    """Copy the referenced context file to an immutable per-call snapshot.

    Returns the workspace-relative path of the snapshot when the source file
    exists and is small enough to matter; otherwise returns *relative*
    unchanged (the loader falls back to the inlined snapshot or skips).
    """
    source = voice_dir.parent.parent / relative  # voice_dir = <ws>/state/voice-calls
    try:
        raw = _read_capped_bytes(source)
    except OSError:
        return relative
    if raw is None:
        return relative
    suffix = source.suffix or ".json"
    stamp = current.strftime("%Y%m%dT%H%M%S%f")
    # Two outbound calls referencing the same source file at the identical
    # microsecond (concurrent calls, or a frozen/mocked clock in tests) would
    # collide on O_EXCL below. Retry with a distinguishing counter instead of
    # silently falling back to the mutable path on the second call.
    for attempt in range(10):
        snapshot_name = f"context-{stamp}{f'-{attempt}' if attempt else ''}{suffix}"
        snapshot_path = voice_dir / snapshot_name
        try:
            fd = os.open(snapshot_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        except OSError:
            return relative
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        return f"state/voice-calls/{snapshot_name}"
    return relative


# Longest scalar (non-context) field kept verbatim in a history row. The cap
# is what makes _MAX_PAYLOAD_BYTES a guarantee rather than a hope: a row whose
# `caller` came from an unauthenticated Twilio custom parameter could otherwise
# be arbitrarily long.
_HISTORY_FIELD_MAX_CHARS = 2000
# The fields a row is still useful without — everything else can go if a row
# somehow remains oversized after clamping.
_HISTORY_CORE_FIELDS = ("direction", "date", "placed_at", "sid", "caller")


def _encoded_size(note: dict) -> int:
    return len(json.dumps(note, ensure_ascii=False).encode("utf-8")) + 1


def _bounded_history_note(note: dict) -> dict:
    """Clamp a note so its encoded row fits in ``_MAX_PAYLOAD_BYTES``.

    A single row larger than ``_HISTORY_TAIL_BYTES`` is unrecoverable: the
    reader's window can no longer reach the previous complete line, and the
    writer can no longer tell a torn tail from a huge-but-complete row. The
    writers are not fully trusted (an inbound row's ``caller`` comes from an
    unauthenticated Twilio custom parameter), so the cap belongs here rather
    than at each call site.
    """
    bounded = {
        key: (
            value[: _HISTORY_FIELD_MAX_CHARS - 1] + "…"
            if isinstance(value, str) and len(value) > _HISTORY_FIELD_MAX_CHARS
            else value
        )
        for key, value in note.items()
    }
    if _encoded_size(bounded) <= _MAX_PAYLOAD_BYTES:
        return bounded
    # An inlined `context` snapshot is the only unbounded non-scalar field
    # (file-backed snapshots are already capped by _read_capped_bytes).
    # Drop it — the loader falls back to context_file when it is absent.
    without_context = {k: v for k, v in bounded.items() if k != "context"}
    if _encoded_size(without_context) <= _MAX_PAYLOAD_BYTES:
        return without_context
    # Last resort: keep only the compact identity fields.
    core = {k: v for k, v in without_context.items() if k in _HISTORY_CORE_FIELDS}
    if _encoded_size(core) <= _MAX_PAYLOAD_BYTES:
        return core
    # Even core fields can exceed the limit when caller contains many multi-byte
    # characters (e.g. emoji): _HISTORY_FIELD_MAX_CHARS caps *characters*, not
    # bytes, so 2000 emoji ≈ 8000 bytes.  Truncate byte-wise on the caller.
    if "caller" in core:
        encoded = core["caller"].encode("utf-8")
        core = dict(core)
        core["caller"] = encoded[:_HISTORY_FIELD_MAX_CHARS].decode("utf-8", "ignore")
    return core


def _append_history_line(history_path: Path, note: dict) -> None:
    """Durably append one JSON line, locking and repairing a torn tail.

    If a previous append was interrupted mid-line, the partial JSON is
    truncated so it cannot corrupt the next record (the loaders would
    otherwise skip the joined malformed line and lose both calls).
    """
    history_path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(_bounded_history_note(note), ensure_ascii=False) + "\n"
    with history_path.open("a+b") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            size = fh.seek(0, os.SEEK_END)
            if size:
                # Read the trailing bytes and check the last complete line.
                tail_start = max(0, size - _HISTORY_TAIL_BYTES)
                fh.seek(tail_start)
                tail = fh.read()
                last_nl = tail.rfind(b"\n")
                if last_nl < 0 and tail_start > 0:
                    # No newline in the tail window, file extends beyond it:
                    # we cannot truncate safely without reading more data.
                    # Write a newline separator so the new record lands on its
                    # own line; loaders skip the malformed fragment on reverse
                    # scan (json.loads fails on the partial line, skips it).
                    fh.write(b"\n")
                else:
                    candidate = tail[last_nl + 1 :] if last_nl >= 0 else tail
                    if candidate.strip():
                        try:
                            json.loads(candidate.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError):
                            # Torn tail: truncate back to the last complete line.
                            good = tail_start + last_nl + 1 if last_nl >= 0 else 0
                            fh.truncate(good)
                            fh.seek(good)
            fh.write(encoded.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_tail_lines(path: Path, max_bytes: int = _HISTORY_TAIL_BYTES) -> list[str]:
    """Read only the last *max_bytes* of *path* as decoded lines.

    Bounds the synchronous inbound-bootstrap scan (P2): the history file
    grows unboundedly, but only the tail is ever relevant. A partial first
    line (file larger than the window) is dropped.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size == 0:
        return []
    start = max(0, size - max_bytes)
    try:
        with path.open("rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:
        return []
    if start > 0:
        first_nl = data.find(b"\n")
        if first_nl >= 0:
            data = data[first_nl + 1 :]
        else:
            return []
    # JSONL: split on "\n" only; str.splitlines() also breaks on U+2028 etc.,
    # which the writer emits unescaped inside records.
    return data.decode("utf-8", errors="replace").split("\n")


def load_callback_candidate(
    workspace: str | None, *, now: datetime | None = None, caller: str | None = None
) -> tuple[str, str, float] | None:
    """Return (sid, payload_json, placed_at_timestamp) for a fresh local candidate.

    Tries the JSONL history first (most recent entry within CALLBACK_WINDOW),
    then falls back to ``missed-call-context.json``, then to the legacy
    standup-specific files for backward compatibility.

    When ``caller`` is provided, a new-format note must name that same caller
    or it is ignored (avoids a Twilio lookup for a different number). Legacy
    stamps have no caller field; Twilio remains the authority there.
    """
    if not workspace:
        return None
    current = _as_utc(now)
    root = Path(workspace)
    state = root / "state"
    voice_dir = state / "voice-calls"

    # Try JSONL history first — most recent entry that fits the window.
    result = _load_from_history(
        voice_dir / _HISTORY_FILE, current, workspace=root, caller=caller
    )
    if result is not None:
        return result

    # Fall back to the single-entry JSON note.
    result = _load_from_note(
        voice_dir / _CONTEXT_NOTE_FILE,
        current,
        workspace=root,
        caller=caller,
    )
    if result is not None:
        return result
    return _load_legacy(state, current)


def _serialize_context(
    context: object, current: datetime, placed: datetime
) -> str | None:
    if not isinstance(context, dict):
        return None
    try:
        generated = _timestamp(context.get("generated_at"))
    except ValueError:
        return None
    if not (
        generated.date() == placed.date()
        and timedelta(0) <= placed - generated <= MAX_CONTEXT_AGE
    ):
        return None
    if not isinstance(context.get("text"), str) or not context["text"].strip():
        return None
    payload = json.dumps(context, ensure_ascii=False)
    if len(payload.encode()) > _MAX_PAYLOAD_BYTES:
        return None
    return payload


def _read_capped_bytes(path: Path) -> bytes | None:
    """Read *path* without following a symlink, bounded by size.

    Opens with ``O_NOFOLLOW`` so a file swapped for a symlink after the
    workspace containment check cannot leak an arbitrary local file into
    the callback session.
    """
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            size = os.fstat(fd).st_size
            if size > _MAX_PAYLOAD_BYTES:
                return None
            data = os.read(fd, size)
        finally:
            os.close(fd)
        if len(data) > _MAX_PAYLOAD_BYTES:
            return None
        return data
    except OSError:
        return None


def _with_context_file(payload: str, context_file: str) -> str:
    """Attach the source path to a schema payload unless it already has one."""
    try:
        data = json.loads(payload)
    except ValueError:
        return payload
    if not isinstance(data, dict) or data.get("context_file"):
        return payload
    data["context_file"] = context_file
    encoded = json.dumps(data, ensure_ascii=False)
    if len(encoded.encode()) > _MAX_PAYLOAD_BYTES:
        return payload
    return encoded


def _generic_context_from_file(
    parsed: object | None,
    raw: bytes,
    placed: datetime,
    context_file: str,
) -> dict | None:
    """Wrap a non-schema linked file so the callback can inject its contents."""
    if isinstance(parsed, dict):
        context = dict(parsed)
        text = context.get("text")
        if not (isinstance(text, str) and text.strip()):
            # Only synthesize `text` when the key is absent. A present but
            # unusable value (non-string or blank) must not be overwritten
            # with a dump of the whole object — fall back to the inlined
            # snapshot instead.
            if "text" in context:
                return None
            context["text"] = json.dumps(parsed, ensure_ascii=False)
        context["generated_at"] = placed.isoformat()
        context["context_file"] = context_file
        return context
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.strip():
        return None
    return {
        "generated_at": placed.isoformat(),
        "text": text,
        "context_file": context_file,
    }


def _is_standup_brief(parsed: object) -> bool:
    """True when *parsed* is standup-brief-shaped: generated_at + non-empty text.

    Presence of ``generated_at`` alone is not enough — generic notes JSON may
    carry that key. Freshness checks apply only to this shape; other JSON
    takes the generic wrap path (``generated_at`` rewritten from ``placed``).
    A stale brief still rejects so inbound falls back to the inlined snapshot.
    """
    if not isinstance(parsed, dict):
        return False
    text = parsed.get("text")
    if not (isinstance(text, str) and text.strip()):
        return False
    try:
        _timestamp(parsed.get("generated_at"))
    except ValueError:
        return False
    return True


def _payload_from_linked_file(
    path: Path,
    *,
    current: datetime,
    placed: datetime,
    context_file: str,
) -> str | None:
    """Load a linked context file as the callback payload.

    Standup-brief JSON (``generated_at`` + non-empty ``text``) keeps the
    existing freshness checks. Other JSON and text files are wrapped with
    ``generated_at`` taken from the missed call so a long-lived notes file
    still restores.
    """
    raw = _read_capped_bytes(path)
    if raw is None:
        return None
    parsed: object | None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        parsed = None

    if _is_standup_brief(parsed):
        payload = _serialize_context(parsed, current, placed)
        if payload is None:
            return None
        return _with_context_file(payload, context_file)

    wrapped = _generic_context_from_file(parsed, raw, placed, context_file)
    if wrapped is None:
        return None
    return _serialize_context(wrapped, current, placed)


def _load_context_payload(
    note: dict,
    *,
    workspace: Path,
    current: datetime,
    placed: datetime,
) -> str | None:
    context_file = note.get("context_file")
    if isinstance(context_file, str):
        path = _resolve_workspace_file(workspace, context_file)
        if path is not None:
            payload = _payload_from_linked_file(
                path, current=current, placed=placed, context_file=context_file
            )
            if payload is not None:
                return payload
    return _serialize_context(note.get("context"), current, placed)


def _validate_note(
    note: object,
    current: datetime,
    *,
    workspace: Path,
    caller: str | None = None,
) -> tuple[str, str, float] | None:
    """Validate a parsed note dict and return (sid, payload, placed_at) or None."""
    try:
        if not isinstance(note, dict):
            return None
        sid = note.get("sid")
        if not isinstance(sid, str) or not re.fullmatch(r"CA[0-9a-fA-F]{32}", sid):
            return None
        if caller is not None and note.get("caller") != caller:
            return None
        placed = _timestamp(note.get("placed_at"))
        if not (
            note.get("date") == current.date().isoformat()
            and placed.date() == current.date()
            and timedelta(0) <= current - placed <= CALLBACK_WINDOW
        ):
            return None
        payload = _load_context_payload(
            note, workspace=workspace, current=current, placed=placed
        )
        if payload is None:
            return None
    except (OSError, ValueError):
        return None
    return sid, payload, placed.timestamp()


def _load_from_note(
    note_path: Path,
    current: datetime,
    *,
    workspace: Path,
    caller: str | None = None,
) -> tuple[str, str, float] | None:
    try:
        note = json.loads(note_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _validate_note(note, current, workspace=workspace, caller=caller)


def _load_from_history(
    history_path: Path,
    current: datetime,
    *,
    workspace: Path,
    caller: str | None = None,
) -> tuple[str, str, float] | None:
    """Load the most recent eligible entry from the JSONL history file."""
    lines = _read_tail_lines(history_path)
    # Iterate in reverse to find the most recent matching entry.
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            note = json.loads(line)
        except ValueError:
            continue
        result = _validate_note(note, current, workspace=workspace, caller=caller)
        if result is not None:
            return result
    return None


def _load_legacy(state: Path, current: datetime) -> tuple[str, str, float] | None:
    """Fall back to the old standup-specific files."""
    try:
        stamp = json.loads(
            (state / "voice-calls" / _LEGACY_STAMP_FILE).read_text(encoding="utf-8")
        )
        brief = json.loads((state / _LEGACY_BRIEF_FILE).read_text(encoding="utf-8"))
        if not isinstance(stamp, dict) or not isinstance(brief, dict):
            return None
        sid = stamp.get("sid")
        if not isinstance(sid, str) or not re.fullmatch(r"CA[0-9a-fA-F]{32}", sid):
            return None
        placed = _timestamp(stamp.get("placed_at"))
        generated = _timestamp(brief.get("generated_at"))
        if not (
            stamp.get("date") == current.date().isoformat()
            and placed.date() == current.date()
            and timedelta(0) <= current - placed <= CALLBACK_WINDOW
            and generated.date() == placed.date()
            and timedelta(0) <= placed - generated <= MAX_CONTEXT_AGE
        ):
            return None
        if not isinstance(brief.get("text"), str) or not brief["text"].strip():
            return None
        plan = {
            key: brief[key]
            for key in (
                "generated_at",
                "text",
                "opener",
                "conversation_goals",
                "discussion_points",
                "likely_followups",
                "grounded_answer_notes",
                "bullets",
            )
            if key in brief
        }
        payload = json.dumps(plan, ensure_ascii=False)
        if len(payload.encode()) > _MAX_PAYLOAD_BYTES:
            return None
    except (OSError, ValueError):
        return None
    return sid, payload, placed.timestamp()


def record_inbound_call(
    workspace: str | None,
    *,
    caller: str,
    sid: str | None = None,
    session_file: str | None = None,
    now: datetime | None = None,
) -> None:
    """Append a compact session record for a completed inbound call.

    Mirrors ``write_missed_call_context`` for the inbound direction so
    ``load_callback_history_index`` covers both call directions.

    *session_file* is the path to the archived call-record JSON written by the
    server at call-end.  A workspace-relative path is preferred (agents resolve
    it via the workspace root), but an absolute path is stored as-is when the
    archive lives outside the workspace (e.g. the default
    ``/tmp/gptme-voice-call-state`` state dir).
    """
    if not workspace:
        return
    if not caller:
        return
    current = _as_utc(now)
    voice_dir = Path(workspace) / "state" / "voice-calls"
    note: dict = {
        "direction": "inbound",
        "date": current.date().isoformat(),
        "placed_at": current.isoformat(),
        "caller": caller,
    }
    if sid:
        note["sid"] = sid
    if session_file is not None:
        root = Path(workspace)
        relative = _workspace_relative_path(root, session_file)
        # Use the workspace-relative path when possible; fall back to the
        # provided path (which may be absolute) so the pointer is never lost.
        note["session_file"] = relative if relative is not None else session_file
    _append_history_line(voice_dir / _HISTORY_FILE, note)


def load_callback_history_index(
    workspace: str | None,
    *,
    n: int = 5,
) -> str | None:
    """Return a compact index of the last *n* calls (both directions), or None.

    Each entry lists the call time, caller, direction, and file pointers.
    The agent can read any referenced file on demand via the read_file tool.
    CALLBACK_WINDOW does not gate this — the index covers all recent calls.
    """
    if not workspace:
        return None
    history_path = Path(workspace) / "state" / "voice-calls" / _HISTORY_FILE
    lines = _read_tail_lines(history_path)
    entries: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    if not entries:
        return None
    recent = entries[-n:]
    lines_out: list[str] = [f"CALL HISTORY (last {len(recent)}):"]
    for entry in reversed(recent):
        placed_raw = entry.get("placed_at", "")
        try:
            placed = _timestamp(placed_raw)
            placed_str = placed.strftime("%Y-%m-%d %H:%MZ")
        except ValueError:
            # Unparseable values are untrusted text like every other field.
            placed_str = _sanitize_index_field(placed_raw or "")[:16] or "unknown"
        caller = _sanitize_index_field(entry.get("caller", "unknown"))
        direction = _sanitize_index_field(entry.get("direction", "outbound"))
        direction_tag = f" ({direction})" if direction != "outbound" else ""
        parts = [f"- {placed_str} — {caller}{direction_tag}"]
        for key, label in (
            ("context_file", "brief"),
            ("transcript_file", "transcript"),
            ("session_file", "session"),
        ):
            if key in entry:
                parts.append(f"{label}: {_sanitize_index_field(entry[key])}")
        lines_out.append(" | ".join(parts))
    lines_out.append(_HISTORY_INDEX_GUIDANCE)
    return "\n".join(lines_out)


_INDEX_FIELD_MAX_CHARS = 200


def _sanitize_index_field(value: object) -> str:
    """Make a history-row value safe to splice into trusted instructions.

    History rows are our own past outbound-call notes, not directly
    attacker-controlled today — but this index is injected verbatim into
    every inbound operator session's instructions, so treat every field as
    untrusted text rather than assuming the write path stayed clean. Strips
    control/newline characters (no injected instruction lines) and clamps
    length (bounded blast radius from a corrupted or oversized field).
    """
    text = str(value)
    text = "".join(ch for ch in text if ch >= " " or ch == "\t")
    text = " ".join(text.split())
    if len(text) > _INDEX_FIELD_MAX_CHARS:
        text = text[:_INDEX_FIELD_MAX_CHARS] + "…"
    return text


async def load_callback_brief(
    workspace: str | None,
    caller: str,
    *,
    account_sid: str | None,
    auth_token: str | None,
    last_call_ended_at: float | None = None,
    now: datetime | None = None,
) -> str | None:
    """Caller must already be authenticated and authorized as the operator.

    Local artifacts nominate a call; Twilio confirms its recipient and terminal
    outcome. An intervening conversation takes precedence over the missed call.
    The API lookup is bounded and only runs for a fresh local candidate.
    """
    if not account_sid or not auth_token:
        return None
    if not re.fullmatch(r"AC[0-9a-fA-F]{32}", account_sid):
        return None
    candidate = load_callback_candidate(workspace, now=now, caller=caller)
    if candidate is None:
        return None
    sid, payload, placed_at = candidate
    if last_call_ended_at is not None and last_call_ended_at >= placed_at:
        return None

    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            response = await asyncio.wait_for(
                client.get(
                    f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls/{sid}.json",
                    auth=(account_sid, auth_token),
                ),
                timeout=2.0,
            )
            response.raise_for_status()
            call = response.json()
        if not isinstance(call, dict) or not (
            call.get("sid") == sid
            and call.get("to") == caller
            and call.get("direction") == "outbound-api"
            and call.get("status") in ("no-answer", "busy", "failed", "canceled")
        ):
            return None
    except (httpx.HTTPError, asyncio.TimeoutError, ValueError) as exc:
        logger.info("Callback status unavailable (%s)", type(exc).__name__)
        return None
    return payload
