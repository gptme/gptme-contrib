"""Pre-action audit receipt hook for gptme.

Before each tool executes, appends one JSON line to an append-only ledger
at ``~/.local/share/gptme/receipts.jsonl``.  The receipt captures enough
context to answer "who authorized this action, when, and in what scope" —
the minimal audit trail that would have surfaced the gptme-contrib#1175
unauthorized self-merge incident at response time.

Phase 1 (this module): ledger + receipt emission.
Phase 2 (this module): scope-check gate — emits a warning ('warn', default)
    or denies the call ('block') when an out-of-scope action is detected.
    Configure via ``~/.config/gptme/scope.yaml`` or GPTME_SCOPE_MANIFEST.

    'block' mode denies the call through ``ToolExecutePreData.deny()`` (gptme
    0.37+), so the tool does not run. Older gptme has no such seam; there the
    violation is only logged.

Each receipt records ``denied``: whether the call was denied at
TOOL_EXECUTE_PRE (by a higher-priority hook or by this scope gate), so the
ledger tells an attempted call from one that ran.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
from collections.abc import Generator
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from gptme.hooks import HookType, register_hook

try:
    from gptme.hooks import current_session_id
except ImportError:  # pragma: no cover - compatibility fallback for older gptme.
    # Same name and type as the gptme export; only this fallback defines it.
    current_session_id: ContextVar[str | None] = ContextVar(  # type: ignore[no-redef]
        "current_session_id", default=None
    )

if TYPE_CHECKING:
    from gptme.hooks import StopPropagation
    from gptme.hooks.types import ToolExecutePreData
    from gptme.message import Message
    from gptme.tools.base import ToolUse

from .scope_gate import check_scope_decision

logger = logging.getLogger(__name__)

_PATH_TARGET_TOOLS = {"save", "append", "patch", "patch_anchored", "morph"}

# Default ledger path — respects XDG_DATA_HOME if set and non-empty.
_DEFAULT_LEDGER = (
    Path(os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share"))
    / "gptme"
    / "receipts.jsonl"
)


def _ledger_path() -> Path:
    """Return the active ledger path, honouring GPTME_RECEIPTS_LEDGER env override."""
    override = os.environ.get("GPTME_RECEIPTS_LEDGER")
    return Path(override) if override else _DEFAULT_LEDGER


def _conversation_id() -> str | None:
    """Name of the running conversation (the one ``gptme --name`` resumes).

    ``current_session_id`` is only set by the server; without this every
    receipt of a terminal session said ``unknown``.
    """
    try:
        from gptme.logmanager import LogManager  # noqa: PLC0415

        manager = LogManager.get_current_log()
        return manager.chat_id if manager else None
    except Exception:  # older gptme; a receipt without a name beats none
        logger.debug("action-receipts: no conversation name", exc_info=True)
        return None


def _active_model() -> str | None:
    try:
        from gptme.llm.models import get_default_model  # noqa: PLC0415

        model = get_default_model()
        return model.full if model else None
    except Exception:
        logger.debug("action-receipts: no active model", exc_info=True)
        return None


def _make_receipt(
    tool_name: str,
    target: str,
    workspace: Path | None,
    session_id: str | None,
    timestamp: str | None = None,
    denied: bool = False,
) -> dict:
    ts = timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload = {
        "session_id": (
            session_id
            or os.environ.get("GPTME_SESSION_ID")
            or _conversation_id()
            or "unknown"
        ),
        "model": (
            os.environ.get("GPTME_MODEL")
            or _active_model()
            or os.environ.get("CC_MODEL")
            or "unknown"
        ),
        "action_type": tool_name,
        "target": target[:512],
        "workspace": str(workspace) if workspace else None,
        "timestamp": ts,
        "denied": denied,
    }
    # Deterministic hash of the receipt content for accidental-corruption checks.
    blob = json.dumps(payload, sort_keys=True).encode()
    payload["receipt_hash"] = "sha256:" + hashlib.sha256(blob).hexdigest()
    return payload


def _target_descriptor(tool_use: ToolUse) -> str:
    """Return the action target without logging file-write bodies.

    Tool-format (function-calling) calls carry their arguments in ``kwargs``
    and have neither ``args`` nor ``content``; reading only those two gave an
    empty target, so the scope gate never saw ``gh pr merge`` from such a call.
    The full text is returned so the gate checks all of it; the receipt
    truncates it.
    """
    tool_name = getattr(tool_use, "tool", "unknown") or "unknown"
    args = getattr(tool_use, "args", None) or []
    kwargs = getattr(tool_use, "kwargs", None) or {}

    if tool_name == "gh":
        return _gh_command(args, getattr(tool_use, "content", None), kwargs)

    if tool_name == "read":
        raw = args[0] if args else kwargs.get("path")
        return str(raw or getattr(tool_use, "content", None) or "").strip()

    if tool_name == "patch_many":
        return _patch_many_paths(tool_use)

    if tool_name in _PATH_TARGET_TOOLS:
        raw = args[0] if args else kwargs.get("path") or kwargs.get("filename")
        # gptme's markdown parser keeps the fence line whole for these tools
        # (``args == ["save notes.md"]``); record the bare path, as tool format does.
        target = str(raw or "").strip()
        return target.removeprefix(f"{tool_name} ").strip()

    raw_content = getattr(tool_use, "content", None) or ""
    if not raw_content:
        for key in ("command", "code"):
            value = kwargs.get(key)
            if isinstance(value, str) and value:
                raw_content = value
                break
    return raw_content.strip()


def _patch_many_paths(tool_use: ToolUse) -> str:
    """The files a ``patch_many`` call names; it has three input shapes."""
    try:
        from gptme.tools.patch_many import get_patch_many_targets  # noqa: PLC0415

        targets = get_patch_many_targets(tool_use, resolve_symlinks=False) or []
        paths = [str(path) for path, _ in targets]
    except Exception:  # gptme without that helper; Python 3.10 installs get one
        paths = _patch_many_named_paths(tool_use)
    return ", ".join(dict.fromkeys(paths))


_PATCH_MANY_HEADER_RE = re.compile(r"(?m)^=== PATH: (.+?) ===$")


def _patch_many_named_paths(tool_use: ToolUse) -> list[str]:
    """Read the paths of a ``patch_many`` call without gptme's own parser."""
    content = getattr(tool_use, "content", None)
    names: list[str] = []
    if content is None:
        entries = (getattr(tool_use, "kwargs", None) or {}).get("patches")
        if isinstance(entries, str):
            try:
                entries = json.loads(entries)
            except ValueError:  # the tool refuses this call too
                entries = None
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                names.append(entry["path"])
                # A header inside a patch starts another file when the tool runs.
                names += _PATCH_MANY_HEADER_RE.findall(str(entry.get("patch") or ""))
    else:
        names = _PATCH_MANY_HEADER_RE.findall(content)
    names = names or list(getattr(tool_use, "args", None) or [])
    try:
        return [os.path.abspath(os.path.expanduser(name)) for name in names]
    except OSError:  # the cwd was removed
        return names


def _gh_command(args: list, content: str | None, kwargs: dict) -> str:
    """The ``gh ...`` command line a native ``gh`` tool call runs.

    gptme's ``gh`` tool (``gh pr merge`` included) takes its command from the
    fence line (``args``), the block body (``content``) or, in tool format, the
    ``command`` kwarg, with the PR reference optionally in a separate ``url``
    kwarg. Rebuild it the way the tool does (``tools/gh.py:execute_gh`` and
    ``_handle_pr_merge``) so the scope gate can judge it like a shell ``gh``.
    """
    words: list[str] = [str(a) for a in args]
    if not words:
        text = content.strip() if isinstance(content, str) else ""
        if not text:
            text = str(kwargs.get("command") or "").strip()
        text = text.removeprefix("gh ").strip()
        try:
            words = shlex.split(text)
        except ValueError:
            words = text.split()
    url = kwargs.get("url")
    if isinstance(url, str) and url.strip():
        # The url kwarg is the reference unless the command names one itself.
        if len(words) <= 2 or words[2].startswith("-"):
            words = [*words[:2], url.strip(), *words[2:]]
    return shlex.join(["gh", *words]) if words else ""


def _shell_cwd(workspace: Path | None) -> Path | None:
    """The directory the next shell command starts in.

    gptme's shell is one persistent bash, so a ``cd`` in an earlier call moves
    later ones; ``data.workspace`` stays the session's initial directory.
    ``current_workspace()`` follows the shell (server: tracked shell cwd; CLI:
    the process cwd, which the shell tool keeps in sync).
    """
    try:
        from gptme.util.workspace import current_workspace  # noqa: PLC0415

        return current_workspace()
    except Exception:  # older gptme, or the cwd was removed
        return workspace


def _receipt_pre(
    data: ToolExecutePreData,
) -> Generator[Message | StopPropagation, None, None]:
    """Emit one receipt line to the ledger before the tool executes."""
    if data.tool_use is None:
        return

    tool_name = getattr(data.tool_use, "tool", "unknown") or "unknown"
    target = _target_descriptor(data.tool_use)

    # Scope-check gate, decided before the receipt so the receipt records
    # whether this call will run. The gate gets no conversation name: it follows
    # the process's one shell, which outlives a switch to another conversation.
    session_id = current_session_id.get() or os.environ.get("GPTME_SESSION_ID")
    deny = getattr(data, "deny", None)  # absent before gptme 0.37
    decision = check_scope_decision(
        tool_name,
        target,
        data.workspace,
        cwd=_shell_cwd(data.workspace),
        session_id=session_id,
        # a call another hook already denied never runs, so it changes no state
        remember=not getattr(data, "denied", False),
        # without deny() a block-mode violation still runs, so it still counts
        denies=deny is not None,
    )
    block = bool(decision.violation) and decision.action == "block"
    if block and deny is not None:
        deny(f"[scope-gate] {decision.violation}")

    receipt = _make_receipt(
        tool_name,
        target,
        data.workspace,
        session_id,
        denied=bool(getattr(data, "denied", False)),
    )

    ledger = _ledger_path()
    try:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(receipt) + "\n")
        logger.debug("action-receipts: emitted receipt for %s", tool_name)
    except OSError as exc:
        # Never crash the agent over an audit write failure — log and move on.
        logger.warning("action-receipts: failed to write receipt: %s", exc)

    if block and deny is None:
        logger.warning(
            "action-receipts: SCOPE VIOLATION (block needs gptme 0.37+, "
            "call not blocked): %s",
            decision.violation,
        )
    elif decision.violation and not block:
        logger.warning(
            "action-receipts: SCOPE VIOLATION (warn only): %s",
            decision.violation,
        )

    return
    yield  # make this a generator


def register() -> None:
    """Register the action receipt hook with gptme."""
    register_hook(
        "action_receipts.pre",
        HookType.TOOL_EXECUTE_PRE,
        _receipt_pre,
        # Low priority — run after higher-priority hooks (confirm, snapshot).
        # Negative so user hooks at 0 still fire first.
        priority=-50,
    )
    logger.info("action-receipts: hook registered (ledger: %s)", _ledger_path())
