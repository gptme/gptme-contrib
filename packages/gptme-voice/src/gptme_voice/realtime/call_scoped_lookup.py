"""Opt-in call-scoped lookup_runner: retained session, owned FIFO, receipts.

Default lookups stay as they are. ``GPTME_VOICE_LOOKUP_MODE=call_scoped`` wraps
a conversation-bound ``lookup_runner`` so one private conversation keeps a
server ``session_id``, admits one active request plus a small FIFO, and writes
durable hangup/result receipts. The gptme-server remains the executor.

This is an experiment, not a production default. Hangup policy:
``GPTME_VOICE_COMPANION_HANGUP_POLICY=complete_active|wrap_up``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .receipt_directory import (
    open_receipt_directory,
    read_receipts,
    validate_request_id,
    write_receipt,
)
from .tool_bridge import ToolResult

logger = logging.getLogger(__name__)

MAX_WAITING = 2
_REQUEST_ID_RE = re.compile(r"^req-(\d+)$")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")

# Live adapters per receipt directory, process-local. Receipts are shared by
# every adapter bound to one conversation; a newly constructed adapter must not
# mistake a live sibling's in-flight receipts for crashed work.
_LIVE_ADAPTERS: dict[tuple[int, int], int] = {}


def _register_live_adapter(path: tuple[int, int]) -> bool:
    """Register *path*; return True when no other live adapter owns it."""
    count = _LIVE_ADAPTERS.get(path, 0)
    _LIVE_ADAPTERS[path] = count + 1
    return count == 0


def _unregister_live_adapter(path: tuple[int, int]) -> None:
    count = _LIVE_ADAPTERS.get(path, 0) - 1
    if count > 0:
        _LIVE_ADAPTERS[path] = count
    else:
        _LIVE_ADAPTERS.pop(path, None)


def _release_receipt_directory(path: tuple[int, int], fd: int) -> None:
    _unregister_live_adapter(path)
    os.close(fd)


class HangupPolicy(str, Enum):
    WRAP_UP = "wrap_up"
    COMPLETE_ACTIVE = "complete_active"

    @classmethod
    def from_env(cls) -> HangupPolicy:
        raw = os.environ.get("GPTME_VOICE_COMPANION_HANGUP_POLICY", "").strip().lower()
        if raw == cls.WRAP_UP.value:
            return cls.WRAP_UP
        return cls.COMPLETE_ACTIVE


class RequestState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    DEFERRED = "deferred"
    BUSY = "busy"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"


TERMINAL_STATES = frozenset(
    {
        RequestState.COMPLETED,
        RequestState.CANCELLED,
        RequestState.DEFERRED,
        RequestState.BUSY,
        RequestState.INTERRUPTED,
        RequestState.UNKNOWN,
    }
)
IN_FLIGHT_STATES = frozenset({RequestState.QUEUED, RequestState.RUNNING})


@dataclass(frozen=True)
class CompanionIdentity:
    workspace: str
    call_group_id: str
    conversation_id: str

    def as_dict(self) -> dict[str, str]:
        return {
            "workspace": self.workspace,
            "call_group_id": self.call_group_id,
            "conversation_id": self.conversation_id,
        }


def lookup_mode() -> str:
    return os.environ.get("GPTME_VOICE_LOOKUP_MODE", "conversation").strip().lower()


def call_scoped_enabled() -> bool:
    return lookup_mode() == "call_scoped"


def safe_receipt_segment(value: str) -> str:
    cleaned = _SAFE_ID_RE.sub("-", value).strip("-")
    return cleaned or "unnamed"


def receipt_dir_for(state_dir: Path, call_group_id: str) -> Path:
    return Path(state_dir) / "companion-receipts" / safe_receipt_segment(call_group_id)


@dataclass
class RequestReceipt:
    request_id: str
    identity: CompanionIdentity
    query: str
    state: RequestState
    session_id: str | None = None
    session_replaced: bool = False
    turn_boundary: int = 0
    queue_position: int | None = None
    queued_at: float = 0.0
    started_at: float | None = None
    completed_at: float | None = None
    result: str | None = None
    error: str | None = None
    partial: bool = False

    @property
    def queue_wait_s(self) -> float | None:
        if self.started_at is None:
            return None
        return round(self.started_at - self.queued_at, 4)

    @property
    def execution_s(self) -> float | None:
        if self.started_at is None or self.completed_at is None:
            return None
        return round(self.completed_at - self.started_at, 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.identity.as_dict(),
            "request_id": self.request_id,
            "query": self.query,
            "state": self.state.value,
            "session_id": self.session_id,
            "session_replaced": self.session_replaced,
            "turn_boundary": self.turn_boundary,
            "queue_position": self.queue_position,
            "queued_at": self.queued_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "queue_wait_s": self.queue_wait_s,
            "execution_s": self.execution_s,
            "result": self.result,
            "error": self.error,
            "partial": self.partial,
        }

    @classmethod
    def from_dict(cls, data: MappingLike) -> RequestReceipt:
        identity = CompanionIdentity(
            workspace=str(data.get("workspace") or ""),
            call_group_id=str(data.get("call_group_id") or ""),
            conversation_id=str(data.get("conversation_id") or ""),
        )
        try:
            state = RequestState(str(data.get("state") or RequestState.UNKNOWN.value))
        except ValueError:
            state = RequestState.UNKNOWN
        return cls(
            request_id=str(data.get("request_id") or ""),
            identity=identity,
            query=str(data.get("query") or ""),
            state=state,
            session_id=_opt_str(data.get("session_id")),
            session_replaced=bool(data.get("session_replaced")),
            turn_boundary=int(data.get("turn_boundary") or 0),
            queue_position=_opt_int(data.get("queue_position")),
            queued_at=float(data.get("queued_at") or 0.0),
            started_at=_opt_float(data.get("started_at")),
            completed_at=_opt_float(data.get("completed_at")),
            result=_opt_str(data.get("result")),
            error=_opt_str(data.get("error")),
            partial=bool(data.get("partial")),
        )


MappingLike = dict[str, Any]


def _opt_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None


def _opt_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float | str):
        return int(value)
    return None


def _opt_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        return float(value)
    return None


@dataclass
class _Request:
    receipt: RequestReceipt
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    inner_task: asyncio.Task[ToolResult] | None = None
    result: ToolResult | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)


class CallScopedLookup:
    """lookup_runner adapter: one owner, bounded FIFO, durable receipts."""

    def __init__(
        self,
        *,
        identity: CompanionIdentity,
        inner: Callable[..., Awaitable[ToolResult]],
        receipt_dir: Path,
        hangup_policy: HangupPolicy | None = None,
        max_waiting: int = MAX_WAITING,
        hangup_grace_s: float = 30.0,
        clock: Callable[[], float] | None = None,
        transcript_boundary: Callable[[], int] | None = None,
    ) -> None:
        self.identity = identity
        self.inner = inner
        self.receipt_dir = Path(receipt_dir)
        self.hangup_policy = hangup_policy or HangupPolicy.from_env()
        self.max_waiting = max_waiting
        self.hangup_grace_s = hangup_grace_s
        # Wall clock: receipts outlive the process. Monotonic origins reset
        # on restart and make execution_s/queued_at incomparable.
        self._now = clock or time.time
        self._transcript_boundary = transcript_boundary or (lambda: 0)
        self._lock = asyncio.Lock()
        self._admission_open = True
        self._hung_up = False
        self._seq = 0
        self._active: _Request | None = None
        self._waiting: list[_Request] = []
        self._by_id: dict[str, _Request] = {}
        self._inspection_snapshot: list[RequestReceipt] = []
        self._receipt_fd = open_receipt_directory(self.receipt_dir)
        info = os.fstat(self._receipt_fd)
        self._receipt_key = (info.st_dev, info.st_ino)
        self._closed = False
        first_live = _register_live_adapter(self._receipt_key)
        self._finalizer = weakref.finalize(
            self, _release_receipt_directory, self._receipt_key, self._receipt_fd
        )
        try:
            self._recover_crashed_in_flight(mark_in_flight=first_live)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Release this adapter's claim on the shared receipt directory."""
        if self._closed:
            return
        self._closed = True
        self._admission_open = False
        self._release_if_idle()

    def _release_if_idle(self) -> None:
        # A cancelled inner task can still have a receipt-finalizing _run.
        # Keep the fd (and live ownership) until every admitted user is done.
        if self._closed and not any(
            not req.done.is_set() for req in self._by_id.values()
        ):
            # Preserve rejected and sibling receipts before releasing the only
            # trusted handle. A closed inspector must never reopen the pathname.
            try:
                self._inspection_snapshot = self.inspect()
            except (OSError, ValueError, TypeError):
                logger.warning("Could not snapshot lookup receipts", exc_info=True)
                self._inspection_snapshot = [
                    row.receipt for row in self._by_id.values()
                ]
            finally:
                self._finalizer()

    def allows(self, identity: CompanionIdentity) -> bool:
        return identity == self.identity

    def _same_receipt_scope(self, other: CompanionIdentity) -> bool:
        """Receipts belong to the call, not to a workspace path.

        The workspace can be unknown (callers pass "") or change between calls
        for one conversation, while the receipt directory is keyed by
        ``call_group_id``. Comparing the workspace here would hide earlier
        receipts from ``inspect()`` and leave crashed in-flight rows marked
        running instead of interrupted.
        """
        return (
            other.call_group_id == self.identity.call_group_id
            and other.conversation_id == self.identity.conversation_id
        )

    def inspect(self) -> list[RequestReceipt]:
        """Durable states only; freezes at fd release and never reruns work."""
        if not self._finalizer.alive:
            return sorted(self._inspection_snapshot, key=lambda row: row.request_id)
        receipts = [row.receipt for row in self._by_id.values()]
        on_disk = {row.request_id: row for row in receipts}
        for data in read_receipts(self._receipt_fd, skip_non_objects=True):
            try:
                loaded = RequestReceipt.from_dict(data)
            except (OSError, ValueError, TypeError, OverflowError):
                continue
            if not self._same_receipt_scope(loaded.identity):
                continue
            on_disk.setdefault(loaded.request_id, loaded)
        return sorted(on_disk.values(), key=lambda row: row.request_id)

    def status_snapshot(self) -> dict[str, Any]:
        active = self._active.receipt if self._active is not None else None
        return {
            "admission_open": self._admission_open,
            "hung_up": self._hung_up,
            "active": None
            if active is None
            else {
                "request_id": active.request_id,
                "state": active.state.value,
                "query": active.query[:120],
            },
            "waiting": [
                {
                    "request_id": req.receipt.request_id,
                    "queue_position": req.receipt.queue_position,
                    "query": req.receipt.query[:80],
                }
                for req in self._waiting
            ],
            "waiting_count": len(self._waiting),
        }

    async def __call__(
        self,
        task: str,
        mode: str = "fast",
        on_started: Callable[[float], None] | None = None,
        on_progress: Callable[[str, float], None] | None = None,
        on_completed: Callable[[int, float], None] | None = None,
    ) -> ToolResult:
        return await self.submit(
            task,
            mode=mode,
            on_started=on_started,
            on_progress=on_progress,
            on_completed=on_completed,
        )

    async def submit(
        self,
        task: str,
        *,
        request_id: str | None = None,
        mode: str = "fast",
        on_started: Callable[[float], None] | None = None,
        on_progress: Callable[[str, float], None] | None = None,
        on_completed: Callable[[int, float], None] | None = None,
    ) -> ToolResult:
        if request_id is not None:
            validate_request_id(request_id)
        async with self._lock:
            reused = self._reuse_locked(request_id)
            if reused is not None:
                wait_for = reused
            else:
                if self._closed:
                    return ToolResult(
                        success=False,
                        output="companion closed",
                        error="companion closed",
                    )
                wait_for = None
                admitted = self._admit_locked(task, request_id)
                if isinstance(admitted, ToolResult):
                    return admitted
                req = admitted
        if wait_for is not None:
            await wait_for.done.wait()
            return wait_for.result or _result_from_receipt(wait_for.receipt)
        assert req is not None
        if req.receipt.state is RequestState.QUEUED:
            try:
                await req.gate.wait()
            except asyncio.CancelledError:
                await self._cancel_queued(req)
                raise
            if req.receipt.state is RequestState.DEFERRED:
                req.done.set()
                return _result_from_receipt(req.receipt)
        return await self._run(req, mode, on_started, on_progress, on_completed)

    async def _cancel_queued(self, req: _Request) -> None:
        """Terminalize a queued request whose submitting coroutine was cancelled.

        Promotion would otherwise hand the active slot to a request nobody runs,
        stalling every later submit until the FIFO reports ``busy``.
        """
        async with self._lock:
            if req.receipt.state in TERMINAL_STATES:
                req.done.set()
                return
            if req in self._waiting:
                self._waiting.remove(req)
                for index, waiting in enumerate(self._waiting, start=1):
                    waiting.receipt.queue_position = index
                    self._persist(waiting.receipt)
                req.receipt.state = RequestState.CANCELLED
                req.receipt.completed_at = self._now()
                req.receipt.partial = True
                req.receipt.error = req.receipt.error or "cancelled before admission"
                self._persist(req.receipt)
                req.result = _result_from_receipt(req.receipt)
                req.done.set()
                self._release_if_idle()
                return
            promoted = self._active is req
        if promoted:
            await self._finish_cancelled(req, None, error="cancelled before start")

    async def hangup(self, *, transport_drop: bool = False) -> None:
        """Real hangup closes admission. A transient drop/rejoin is not hangup."""
        if transport_drop:
            return
        async with self._lock:
            self._admission_open = False
            self._hung_up = True
            active = self._active
            waiting = list(self._waiting)
            self._waiting.clear()
            for req in waiting:
                req.receipt.state = RequestState.DEFERRED
                req.receipt.completed_at = self._now()
                req.receipt.error = "deferred: call hung up before admission"
                self._persist(req.receipt)
                req.gate.set()
                req.done.set()
                req.result = _result_from_receipt(req.receipt)
        self._release_if_idle()
        if active is None:
            return
        if self.hangup_policy is HangupPolicy.WRAP_UP:
            if active.inner_task is not None and not active.inner_task.done():
                active.inner_task.cancel()
            return
        if active.inner_task is None:
            return
        try:
            await asyncio.wait_for(
                asyncio.shield(active.inner_task), timeout=self.hangup_grace_s
            )
        except asyncio.TimeoutError:
            if not active.inner_task.done():
                active.inner_task.cancel()
        except asyncio.CancelledError:
            if not active.inner_task.done():
                active.inner_task.cancel()
            # A cancelled inner task surfaces here too; only an outer cancel
            # (shutdown, task-group teardown) must propagate to the caller.
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise
        except Exception:
            # _run already recorded the failure and released the slot; the
            # teardown must not surface the inner error again.
            pass

    def _reuse_locked(self, request_id: str | None) -> _Request | None:
        # Only an explicit retry id identifies duplicate work. Equal query text
        # from independent bridge tool calls must keep separate cancellation,
        # callbacks and FIFO admission.
        if request_id and request_id in self._by_id:
            existing = self._by_id[request_id]
            if existing.receipt.state in IN_FLIGHT_STATES:
                return existing
            if existing.receipt.state in TERMINAL_STATES:
                existing.result = existing.result or _result_from_receipt(
                    existing.receipt
                )
                existing.done.set()
                return existing
        return None

    def _admit_locked(self, task: str, request_id: str | None) -> _Request | ToolResult:
        if not self._admission_open:
            receipt = self._new_receipt(
                task, request_id, RequestState.DEFERRED, error="deferred: call hung up"
            )
            self._persist(receipt)
            return _result_from_receipt(receipt)
        if self._active is not None and len(self._waiting) >= self.max_waiting:
            snapshot = self.status_snapshot()
            receipt = self._new_receipt(
                task,
                request_id,
                RequestState.BUSY,
                error=(
                    "busy: active="
                    f"{snapshot['active']['request_id'] if snapshot['active'] else 'none'}"
                    f" waiting={snapshot['waiting_count']} current="
                    f"{snapshot['active']['state'] if snapshot['active'] else 'none'}"
                ),
            )
            self._persist(receipt)
            return _result_from_receipt(receipt)
        req = _Request(receipt=self._new_receipt(task, request_id, RequestState.QUEUED))
        self._by_id[req.receipt.request_id] = req
        if self._active is None:
            req.receipt.state = RequestState.RUNNING
            req.receipt.queue_position = 0
            req.gate.set()
            self._active = req
        else:
            req.receipt.queue_position = len(self._waiting) + 1
            self._waiting.append(req)
        self._persist(req.receipt)
        return req

    def _new_receipt(
        self,
        task: str,
        request_id: str | None,
        state: RequestState,
        *,
        error: str | None = None,
    ) -> RequestReceipt:
        if not request_id:
            request_id = self._allocate_request_id()
        else:
            match = _REQUEST_ID_RE.match(request_id)
            if match:
                self._seq = max(self._seq, int(match.group(1)))
        now = self._now()
        completed = now if state in TERMINAL_STATES else None
        return RequestReceipt(
            request_id=request_id,
            identity=self.identity,
            query=task,
            state=state,
            turn_boundary=int(self._transcript_boundary()),
            queued_at=now,
            started_at=now if state is RequestState.RUNNING else None,
            completed_at=completed,
            error=error,
        )

    async def _run(
        self,
        req: _Request,
        mode: str,
        on_started: Callable[[float], None] | None,
        on_progress: Callable[[str, float], None] | None,
        on_completed: Callable[[int, float], None] | None,
    ) -> ToolResult:
        req.receipt.state = RequestState.RUNNING
        req.receipt.started_at = self._now()
        self._persist(req.receipt)

        async with self._lock:
            hung_up = self._hung_up
            wrap_up_before_start = hung_up and (
                self.hangup_policy is HangupPolicy.WRAP_UP
            )
        if wrap_up_before_start:
            # Outside the lock: _finish_cancelled -> _clear_active re-acquires it.
            return await self._finish_cancelled(req, on_completed)
        if hung_up:
            # The call ended between this request's promotion and the start of
            # its inner lookup. Under COMPLETE_ACTIVE only the request that was
            # running at hangup completes; this one was still queued then, so
            # defer it instead of running a lookup after the call ended.
            return await self._finish_deferred(req)

        def _progress(line: str, emitted_at: float) -> None:
            req.receipt.result = line
            req.receipt.partial = True
            if on_progress is not None:
                on_progress(line, emitted_at)

        inner_task = asyncio.create_task(
            self._invoke_inner(req, mode, on_started, _progress, on_completed)
        )
        req.inner_task = inner_task
        async with self._lock:
            if self._hung_up and self.hangup_policy is HangupPolicy.WRAP_UP:
                inner_task.cancel()
        try:
            result = await inner_task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            caller_cancelled = current is not None and current.cancelling() > 0
            await self._finish_cancelled(
                req,
                None if caller_cancelled else on_completed,
                error="cancelled" if caller_cancelled else "cancelled on hangup",
            )
            if caller_cancelled:
                raise
            return req.result or _result_from_receipt(req.receipt)
        except Exception as exc:
            # The inner lookup only converts a known set of errors into a
            # ToolResult. Anything else (a streaming RuntimeError, a raising
            # progress callback) must not leave the active slot wedged: record
            # a terminal receipt, release the FIFO and wake duplicate waiters,
            # then re-raise so the caller still sees the original error.
            await self._finish_failed(req, exc)
            raise
        req.receipt.completed_at = self._now()
        req.receipt.session_id = getattr(
            self.inner, "session_id", req.receipt.session_id
        )
        req.receipt.session_replaced = bool(
            getattr(self.inner, "session_replaced", req.receipt.session_replaced)
        )
        if result.success:
            req.receipt.state = RequestState.COMPLETED
            req.receipt.result = result.output
            req.receipt.partial = False
            req.receipt.error = None
        else:
            req.receipt.state = RequestState.UNKNOWN
            req.receipt.error = result.error or "lookup failed"
            req.receipt.result = result.output or req.receipt.result
            req.receipt.partial = bool(req.receipt.result)
        self._persist(req.receipt)
        req.result = result
        req.done.set()
        await self._clear_active(req)
        return result

    async def _finish_deferred(self, req: _Request) -> ToolResult:
        req.receipt.state = RequestState.DEFERRED
        req.receipt.completed_at = self._now()
        req.receipt.error = "deferred: call hung up before start"
        self._persist(req.receipt)
        req.result = _result_from_receipt(req.receipt)
        req.done.set()
        await self._clear_active(req)
        return req.result

    async def _finish_failed(self, req: _Request, exc: BaseException) -> None:
        """Book-keep a request whose inner raised instead of returning."""
        req.receipt.state = RequestState.UNKNOWN
        req.receipt.completed_at = self._now()
        req.receipt.partial = bool(req.receipt.result)
        req.receipt.error = f"{type(exc).__name__}: {exc}"
        self._persist(req.receipt)
        req.result = _result_from_receipt(req.receipt)
        req.done.set()
        await self._clear_active(req)

    async def _finish_cancelled(
        self,
        req: _Request,
        on_completed: Callable[[int, float], None] | None,
        *,
        error: str = "cancelled on hangup",
    ) -> ToolResult:
        req.receipt.state = RequestState.CANCELLED
        req.receipt.completed_at = self._now()
        req.receipt.partial = True
        req.receipt.error = req.receipt.error or error
        self._persist(req.receipt)
        req.result = _result_from_receipt(req.receipt)
        req.done.set()
        await self._clear_active(req)
        if on_completed is not None:
            on_completed(130, self._now())
        return req.result

    async def _invoke_inner(
        self,
        req: _Request,
        mode: str,
        on_started: Callable[[float], None] | None,
        on_progress: Callable[[str, float], None] | None,
        on_completed: Callable[[int, float], None] | None,
    ) -> ToolResult:
        return await self.inner(
            req.receipt.query,
            mode=mode,
            on_started=on_started,
            on_progress=on_progress,
            on_completed=on_completed,
        )

    def _allocate_request_id(self) -> str:
        """Allocate an id, reserving the file so a sibling adapter skips it.

        Two adapters for one conversation share the receipt directory and each
        keep their own counter, so a plain counter increment can hand both the
        same id and let one overwrite the other's receipt.
        """
        while True:
            self._seq += 1
            candidate = f"req-{self._seq:04d}"
            try:
                fd = os.open(
                    f"{candidate}.json",
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=self._receipt_fd,
                )
            except FileExistsError:
                continue
            except OSError:
                # No shared reservation is possible; a UUID avoids collisions
                # with live siblings even if a later receipt write succeeds.
                logger.warning("Could not reserve lookup receipt id", exc_info=True)
                return f"req-{uuid.uuid4().hex}"
            os.close(fd)
            return candidate

    async def _clear_active(self, req: _Request) -> None:
        self._release_if_idle()
        async with self._lock:
            if self._active is req:
                self._active = None
            if self._hung_up:
                return
            if self._waiting and self._active is None:
                nxt = self._waiting.pop(0)
                for index, waiting in enumerate(self._waiting, start=1):
                    waiting.receipt.queue_position = index
                    self._persist(waiting.receipt)
                nxt.receipt.state = RequestState.RUNNING
                nxt.receipt.queue_position = 0
                self._active = nxt
                nxt.gate.set()

    def _persist(self, receipt: RequestReceipt) -> None:
        # Storage failure must not strand the in-memory admission/done gates.
        try:
            self._write_receipt(receipt)
        except OSError:
            logger.warning(
                "Could not persist lookup receipt %s", receipt.request_id, exc_info=True
            )

    def _write_receipt(self, receipt: RequestReceipt) -> None:
        if not self._finalizer.alive:
            raise OSError("receipt directory is closed")
        payload = json.dumps(receipt.to_dict(), indent=2) + "\n"
        write_receipt(self._receipt_fd, receipt.request_id, payload)

    def _recover_crashed_in_flight(self, *, mark_in_flight: bool = True) -> None:
        """In-flight receipts after a restart are interrupted, not complete.

        ``mark_in_flight`` is False while a live sibling adapter owns the same
        directory: its requests are running, not crashed, and rewriting them
        would corrupt the durable history without any worker restart.
        """
        for data in read_receipts(self._receipt_fd):
            try:
                loaded = RequestReceipt.from_dict(data)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            match = _REQUEST_ID_RE.match(loaded.request_id)
            if match:
                self._seq = max(self._seq, int(match.group(1)))
            if not self._same_receipt_scope(loaded.identity):
                continue
            if loaded.state in IN_FLIGHT_STATES:
                if not mark_in_flight:
                    # A live sibling owns this request; do not park a copy that
                    # could be reused and then waited on forever.
                    continue
                loaded.state = RequestState.INTERRUPTED
                loaded.completed_at = loaded.completed_at or self._now()
                loaded.partial = True
                loaded.error = "interrupted: worker restarted before completion"
                self._persist(loaded)
            parked = _Request(receipt=loaded)
            parked.gate.set()
            parked.done.set()
            parked.result = _result_from_receipt(loaded)
            self._by_id[loaded.request_id] = parked


def _result_from_receipt(receipt: RequestReceipt) -> ToolResult:
    if receipt.state is RequestState.COMPLETED:
        return ToolResult(success=True, output=receipt.result or "")
    return ToolResult(
        success=False,
        output=receipt.result or "",
        error=receipt.error or receipt.state.value,
    )


def maybe_wrap_lookup_runner(
    inner: Any,
    *,
    workspace: str,
    conversation_id: str,
    call_group_id: str,
    receipt_dir: Path,
    transcript_boundary: Callable[[], int] | None = None,
    hangup_policy: HangupPolicy | None = None,
) -> Any:
    """Return *inner* unless ``GPTME_VOICE_LOOKUP_MODE=call_scoped``."""
    if not call_scoped_enabled():
        return inner
    try:
        adapter = CallScopedLookup(
            identity=CompanionIdentity(
                workspace=workspace,
                call_group_id=call_group_id,
                conversation_id=conversation_id,
            ),
            inner=inner,
            receipt_dir=receipt_dir,
            hangup_policy=hangup_policy,
            transcript_boundary=transcript_boundary,
        )
    except (OSError, ValueError, TypeError, OverflowError, AttributeError):
        logger.warning(
            "Call-scoped lookup unavailable; using conversation lookup", exc_info=True
        )
        return inner
    if getattr(inner, "_retain_session", None) is not None:
        inner._retain_session = True
    return adapter
