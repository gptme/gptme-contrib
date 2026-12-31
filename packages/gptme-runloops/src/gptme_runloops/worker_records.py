"""PM worker post-session bookkeeping (record writing, PR-state diff, delivery check).

Behavior-identical port of the inline ``python3`` heredoc blocks from
ErikBjare/bob ``scripts/github/project-monitoring-worker.sh`` (step 3 of the
Phase-2 execution-consolidation migration; see
``knowledge/technical-designs/reactive-dispatch-phase2-3-execution-consolidation.md``
in that repo). Steps 1-2 were contrib#1261 (:mod:`gptme_runloops.merge_lifecycle`)
and contrib#1262 (:mod:`gptme_runloops.prompt_templates`). The bash remains the
runtime hotpath until the brain-side shim PR; the golden/table tests in
``tests/test_worker_records.py`` are what that shim will diff against.

Bash source blocks ported (ErikBjare/bob @
98e7da0eb18543c53ca7f7ee207eb679010ccffb):

- ``project-monitoring-worker.sh:110-127`` — CC rate-limit log parser
  (``python3 - "$_cc_log" <<'PYEOF'``): find the first *rejected*
  ``rate_limit_event`` in a stream-json log → :func:`parse_rate_limit_rejection`.
- ``project-monitoring-worker.sh:283-323`` — primary session-record write via
  ``gptme_sessions.post_session`` → :func:`write_post_session_record`
  (``post_session``/``make_store`` injected by the caller).
- ``project-monitoring-worker.sh:325-373`` — legacy fallback record write via
  ``metaproductivity.sessions.SessionRecord`` → :func:`fallback_outcome` +
  :func:`write_fallback_session_record` (``make_record`` injected).
- ``project-monitoring-worker.sh:377-502`` — PR-state before/after diff +
  deliverables dedupe + outcome upgrade hook → :func:`parse_pr_snapshot`,
  :func:`apply_pr_state_diff`, :func:`update_record_pr_state`
  (``fetch_pr_snapshot`` is the default gh adapter; ``upgrade_outcome``
  injected).
- ``project-monitoring-worker.sh:505-627`` — worker-result manifest build +
  record enrichment → :func:`collect_commit_oids`,
  :func:`apply_worker_result_to_payload`, :func:`write_worker_result_manifest`
  (``agent_events.worker_results`` functions injected).
- ``project-monitoring-worker.sh:651-666`` — delivery-check JSON field
  extractor (``python3 -c``) → :func:`extract_delivery_field`; plus the
  surrounding pure bash decisions ``project-monitoring-worker.sh:668-690``
  → :func:`normalize_delivery_outcome`, :func:`compute_latency_outcome`.
- ``project-monitoring-worker.sh:692-718`` — latency-ledger append via
  ``metaproductivity.project_monitoring_latency`` →
  :func:`append_worker_latency_records` (``append_latency_records`` injected).
- ``project-monitoring-worker.sh:743-766`` — auto wait-and-merge gate JSONL
  log entry → :func:`build_wait_merge_gate_entry`,
  :func:`append_wait_merge_gate_log`.
- ``project-monitoring-worker.sh:70`` — the ``_item_types_json`` splitter
  (heredoc-injection hardening) → :func:`split_item_types`.
- ``project-monitoring-worker.sh:808-815`` — arc auto-close PR-state reader
  (``python3 -c``) → :func:`read_record_pr_state_after`.

Design rules (same as steps 1-2):

- Parse/compute/diff logic is pure: data in, data out. File and subprocess
  I/O is separated into thin orchestrators whose side-effecting collaborators
  (``post_session``, ``make_record``, ``build_worker_result``,
  ``append_latency_records``, the gh snapshot fetcher) are injected — the
  agent-side packages they come from (``gptme_sessions``, brain-side
  ``metaproductivity``/``agent_events``) are NOT imported here. One exception:
  the outcome label reads transcripts through ``gptme_sessions`` (a declared
  dependency), lazily, and falls back to ``observe`` when that fails.
- Bob-specific paths/config are parameters with defaults; nothing points at
  ``/home/bob``.
- The bash heredocs receive values via ``${var@Q}`` string interpolation
  (which is why the bash pre-encodes ``item_types`` as JSON — worker.sh:67-70);
  these functions take real parameters, eliminating that injection class.
  The brain shim passes values via argv/env instead.
- Failure contract: the bash runs each heredoc under ``|| true`` (or uses a
  non-zero exit to trigger the legacy fallback), so a heredoc that dies
  mid-way simply skips that bookkeeping step. The orchestrators preserve
  this by *raising* on the same conditions the heredocs die on (bad JSON in
  required inputs, gh timeout, non-numeric PR number); callers wrap with the
  same tolerance the bash uses.
- Where the bash behavior is quirky, the port preserves it and marks the
  spot with a ``# NOTE(parity):`` comment. Behavior changes come later, with
  the brain-side switchover.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gptme_runloops.utils.state import atomic_write_text, locked_state_file

# Commit-oid extraction from deliverable strings (worker.sh:519).
# NOTE(parity): re.IGNORECASE is redundant in the bash heredoc too — findall
# runs on ``deliverable.lower()`` — but it is part of the source pattern, so
# it is preserved.
COMMIT_OID_RE = re.compile(r"\b[0-9a-f]{7,40}\b", re.IGNORECASE)

# Latency outcomes the bash case-whitelist accepts (worker.sh:671-674).
KNOWN_DELIVERY_OUTCOMES: frozenset[str] = frozenset(
    {"handled", "orphan_no_delivery", "no_action_needed", "failed"}
)

logger = logging.getLogger(__name__)

# --- PM worker outcome subtype detection ---
#
# Subtypes classify the mutating level of a PM worker pass:
#   ship    — created or merged a PR (highest mutating signal)
#   engage  — pushed code, posted a comment/review (lower mutating signal)
#   observe — read-only pass; no mutating commands detected
#
# Rules:
#   - Only inspect agent-authored entries (CC type='assistant' or gptme
#     role='assistant'). Never scan whole-file text or injected prompt text
#     (see lessons/infrastructure/trajectory-predicate-prompt-text-leak.md).
#   - Command-gate ship/engage: match the CLI command input, not output text.
#   - ship takes priority over engage; both take priority over observe.

# Match only a command position: start of a shell segment, optionally following
# common wrappers (``env X=...`` / assignments). This deliberately does not
# match command names inside quoted arguments, comments, or search patterns.
_WORKER_CMD_PREFIX = r"(?:^|[;&|]\s*)(?:env\s+)?(?:[A-Za-z_]\w*=\S+\s+)*"

# Ship: create or merge a PR (permanently changes repo state).
_WORKER_SHIP_CMD_RE = re.compile(
    _WORKER_CMD_PREFIX + r"gh\s+pr\s+(?:create|merge)\b", re.MULTILINE
)

# Engage: push code or post a comment/review (mutating but lower-value than ship).
_WORKER_ENGAGE_CMD_RE = re.compile(
    _WORKER_CMD_PREFIX + r"(?:git\s+push\b"
    r"|gh\s+(?:pr|issue)\s+(?:comment|review)\b"
    r"|gh\s+api\s+repos/[^\s]+/(?:pulls|issues)/\d+/(?:comments|reviews)\b)",
    re.MULTILINE,
)


def _iter_json_objects(text: str, start: int) -> Iterator[dict[str, Any]]:
    """Yield adjacent JSON objects from ``text`` beginning at ``start``.

    ``JSONDecoder.raw_decode`` understands braces nested inside objects and
    quoted strings, unlike a regular expression ending at the first ``}``.
    The caller invokes this at each AT-tool marker, so adjacent calls are
    decoded independently.
    """
    decoder = json.JSONDecoder()
    cursor = start
    while cursor < len(text):
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor >= len(text) or text[cursor] != "{":
            return
        try:
            value, end = decoder.raw_decode(text, cursor)
        except json.JSONDecodeError:
            return
        if isinstance(value, dict):
            yield value
        cursor = end


def _iter_bash_commands(lines: Iterable[str]) -> Iterator[str]:
    """Yield Bash command strings from agent-authored trajectory entries only.

    Handles two trajectory formats (:func:`_iter_transcript_commands` reads the rest):
    - CC (Claude Code): ``type='assistant'`` records whose ``message.content``
      contains ``type='tool_use'`` blocks with ``name='Bash'``.
    - gptme: ``role='assistant'`` records whose ``content`` string embeds tool
      calls as ``@shell(id): {"command": "..."}`` or `` ```bash\\n...\\n``` ``.

    Skips system, user, and result records to avoid false positives from
    injected prompt text (CLAUDE.md, lessons, system prompts).
    """
    _at_tool_re = re.compile(r"@(?:shell|bash)\([^)]+\):\s*", re.DOTALL)
    _fence_re = re.compile(r"```(?:bash|sh)\n(.*?)\n```", re.DOTALL)

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue

        # CC format: type='assistant', message.content is a list of content blocks.
        if entry.get("type") == "assistant":
            content = entry.get("message", {}).get("content", [])
            if not isinstance(content, list):
                continue
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "tool_use" and item.get("name") == "Bash":
                    args = item.get("input", {})
                    if not isinstance(args, dict):
                        continue
                    cmd = args.get("command") or args.get("code") or args.get("cmd", "")
                    if cmd:
                        yield str(cmd)

        # gptme format: role='assistant', content is a string with embedded tool calls.
        elif entry.get("role") == "assistant":
            content = entry.get("content", "")
            if not isinstance(content, str):
                continue
            # AT-format: @shell(call_id): {"command": "..."}
            for m in _at_tool_re.finditer(content):
                args = next(_iter_json_objects(content, m.end()), None)
                if args is None:
                    continue
                cmd = args.get("command") or args.get("code") or args.get("cmd", "")
                if cmd:
                    yield str(cmd)
            # Fence-format: ```bash\n...\n```
            for m in _fence_re.finditer(content):
                yield m.group(1)


_CODEX_CMD_RE = re.compile(r"\bcmd\s*:\s*(\"(?:\\.|[^\"\\])*\")")

_SHELL_WRAPPERS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})
_SHELL_INLINE_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")


def _command_from_arg(cmd: object) -> str | None:
    """Return the command a tool-call argument describes, or ``None``.

    Codex's legacy ``shell`` tool takes a wrapper (``["bash", "-lc", "<script>"]``)
    or a direct argv (``["git", "push"]``); only the wrapper's last part is the command.
    """
    if isinstance(cmd, str):
        return cmd or None
    if not isinstance(cmd, list):
        return None
    parts = [part for part in cmd if isinstance(part, str) and part]
    if not parts:
        return None
    if Path(parts[0]).name in _SHELL_WRAPPERS:
        flags = [i for i, part in enumerate(parts) if _SHELL_INLINE_FLAG_RE.match(part)]
        # After the script's flag, the rest are positional parameters, not run.
        if flags and flags[0] + 1 < len(parts):
            return parts[flags[0] + 1]
    return " ".join(parts)


def _iter_transcript_commands(trajectory: Path) -> Iterator[str]:
    """Yield shell commands from any harness that gptme-sessions can read.

    For trajectories :func:`_iter_bash_commands` finds nothing in: Grok Build,
    Codex and others keep their tool calls in a shape of their own.
    """
    from gptme_sessions.transcript import read_transcript

    for message in read_transcript(trajectory).messages:
        args = message.tool_input
        if message.role != "assistant" or not isinstance(args, dict):
            continue
        cmd = _command_from_arg(args.get("command") or args.get("cmd"))
        if cmd is not None:
            yield cmd
        elif message.tool_name == "exec" and isinstance(args.get("raw"), str):
            # Codex code mode: JavaScript that calls exec_command({cmd: "..."})
            for literal in _CODEX_CMD_RE.findall(args["raw"]):
                try:
                    yield json.loads(literal)
                except json.JSONDecodeError:
                    continue


def _worker_commands(trajectory: Path) -> list[str]:
    with trajectory.open(encoding="utf-8", errors="replace") as fh:
        commands = list(_iter_bash_commands(fh))
    if commands:
        return commands
    try:
        return list(_iter_transcript_commands(trajectory))
    except Exception:  # noqa: BLE001
        # The label is an extra: neither a missing gptme-sessions nor an odd
        # transcript may stop the caller from writing the session record.
        logger.warning("could not read commands from %s", trajectory, exc_info=True)
        return []


def detect_worker_outcome_subtype(trajectory: Path | None) -> str:
    """Derive a PM worker outcome subtype from executed Bash commands.

    Returns one of:
    - ``"ship"``    — executed ``gh pr create`` or ``gh pr merge``
    - ``"engage"``  — pushed code or posted a PR/issue comment/review
    - ``"observe"`` — no mutating commands detected (read-only pass)

    Only inspects agent-authored trajectory entries to avoid false positives
    from injected prompt text. Returns ``"observe"`` when no trajectory is
    provided or it cannot be read.
    """
    if trajectory is None or not trajectory.is_file():
        return "observe"
    has_engage = False
    try:
        for cmd in _worker_commands(trajectory):
            if _WORKER_SHIP_CMD_RE.search(cmd):
                return "ship"
            if _WORKER_ENGAGE_CMD_RE.search(cmd):
                has_engage = True
    except OSError:
        return "observe"
    return "engage" if has_engage else "observe"


def augment_with_outcome_subtype(
    payload: dict[str, Any],
    trajectory: Path | None,
) -> dict[str, Any]:
    """Add ``outcome_subtype`` to a PM session record when outcome is productive.

    Only annotates ``outcome='productive'`` records — failed, noop, and unknown
    outcomes get no subtype. Mutates and returns ``payload``.
    """
    if str(payload.get("outcome") or "").strip().lower() == "productive":
        payload["outcome_subtype"] = detect_worker_outcome_subtype(trajectory)
    return payload


# --- CC rate-limit log parsing (worker.sh:110-127) ---


@dataclass(frozen=True)
class RateLimitRejection:
    """The first *rejected* rate_limit_event found in a CC stream-json log.

    Field values are whatever JSON types the log carried (``resetsAt`` is
    typically an int epoch); :meth:`render` stringifies them exactly the way
    the heredoc's ``print(..., sep='\\t')`` does.
    """

    rate_limit_type: Any
    resets_at: Any

    def render(self) -> str:
        """The heredoc's stdout line, consumed by the bash via ``cut -f1/-f2``."""
        return f"{self.rate_limit_type}\t{self.resets_at}"


def parse_rate_limit_rejection(lines: Iterable[str]) -> RateLimitRejection | None:
    """Find the first REJECTED rate_limit_event in a stream-json log.

    Mirrors worker.sh:110-127: blank lines and JSON-invalid lines are
    skipped; the first ``type == "rate_limit_event"`` whose
    ``rate_limit_info.status == "rejected"`` wins; missing info keys yield
    ``""``. Returns ``None`` when no rejection is present (the heredoc
    prints nothing → the bash sees ``_cc_rl_info=""`` and does NOT block).

    NOTE(parity): a rate_limit_event whose ``rate_limit_info`` is not a dict
    raises (the heredoc dies on ``.get`` of a non-dict), aborting the scan
    even if a later line holds a valid rejection. The bash catches the
    non-zero exit (``|| _cc_rl_info=""``) and treats it as "no rejection".
    """
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        # NOTE(parity): non-dict JSON lines (arrays, strings) die on .get in
        # the heredoc; same here.
        if d.get("type") == "rate_limit_event":
            info = d.get("rate_limit_info", {})
            if info.get("status") == "rejected":
                return RateLimitRejection(
                    rate_limit_type=info.get("rateLimitType", ""),
                    resets_at=info.get("resetsAt", ""),
                )
    return None


# --- Shared helpers ---


def resolve_trajectory(path_str: str | None) -> Path | None:
    """Trajectory-path resolution shared by both record writers (worker.sh:301-303).

    Empty/None → ``None``; a path that is not an existing regular file →
    ``None``.
    """
    trajectory = Path(path_str) if path_str else None
    if trajectory is not None and not trajectory.is_file():
        return None
    return trajectory


def split_item_types(text: str) -> list[str]:
    """Whitespace-split an ``item_types`` string (worker.sh:70).

    The bash pre-encodes this as a JSON array purely to survive ``${var@Q}``
    heredoc injection; with real parameters the split is all that remains.
    """
    return text.split()


def _write_record(record_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically serialize a record (``ensure_ascii=False``)."""
    atomic_write_text(record_path, json.dumps(payload, ensure_ascii=False))


# --- Primary session-record write (worker.sh:283-323) ---


def finalize_post_session_record(
    record: Mapping[str, Any],
    grade: Any,
    item_timeout: int,
) -> dict[str, Any]:
    """Post-process a ``post_session`` record dict (worker.sh:318-321).

    Adds the grade and, when a positive timeout was configured, the
    ``timeout_seconds`` field.
    """
    finalized = dict(record)
    finalized["grade"] = grade
    if item_timeout > 0:
        finalized["timeout_seconds"] = item_timeout
    return finalized


def write_post_session_record(
    record_file: Path | str,
    *,
    harness: str,
    model: str | None,
    session_id: str,
    exit_code: int,
    duration_seconds: int,
    item_timeout: int,
    trajectory_path: str | None,
    post_session: Callable[..., Any],
    make_store: Callable[[Path], Any],
    session_ran: bool = False,
) -> None:
    """Write the monitoring session record via an injected ``post_session``.

    Mirrors worker.sh:283-323. ``post_session`` and ``make_store`` are the
    caller's ``gptme_sessions.post_session.post_session`` and a
    ``SessionStore`` factory taking the sessions dir (the record file's
    parent) — injected so this package does not depend on gptme-sessions.

    ``session_ran`` is the cause signal that disambiguates exit 75/76: the same
    codes mean "lock busy, nothing ran" (the default) and, for gptme, "rate
    limit / auth error" after a session did run (gptme/gptme-contrib#2084 made
    the child's real status visible). The caller sets it when the run left
    session evidence (see ``run_item``); a code alone cannot tell them apart.

    Raises on any failure (the bash uses the heredoc's non-zero exit to
    trigger the legacy fallback writer).
    """
    record_path = Path(record_file)
    record_path.parent.mkdir(parents=True, exist_ok=True)
    trajectory = resolve_trajectory(trajectory_path)

    # gptme_sessions treats every non-zero exit except 124 as failed, and 124
    # as a timeout. Lock-busy (75/76) is neither: no session ran. Passing 124
    # as a sentinel would grade/persist the session with timeout semantics
    # before this function could rewrite the returned dict. Write a local
    # non-failure record instead and skip the canonical writer — unless a
    # session actually ran, in which case 75/76 is a throttle/auth failure and
    # the canonical writer must ingest its trajectory.
    if exit_code in (75, 76) and not session_ran:
        record: dict[str, Any] = {
            "harness": harness,
            "model": model if model else None,
            "run_type": "monitoring",
            "trigger": "timer",
            "category": "pm-react",
            "session_id": session_id,
            "duration_seconds": duration_seconds,
            "exit_code": exit_code,
            "outcome": "unknown",
        }
        if item_timeout > 0:
            record["timeout_seconds"] = item_timeout
        if trajectory is not None:
            record["trajectory_path"] = str(trajectory)
        augment_with_outcome_subtype(record, trajectory)
        with locked_state_file(record_path):
            _write_record(record_path, record)
        return

    store = make_store(record_path.parent)
    result = post_session(
        store=store,
        harness=harness,
        # NOTE(parity): empty model → None here, but → "unknown" in the
        # fallback writer below (worker.sh:309 vs :358). Preserved.
        model=model if model else None,
        run_type="monitoring",
        trigger="timer",
        category="pm-react",
        exit_code=exit_code,
        duration_seconds=duration_seconds,
        trajectory_path=trajectory,
        session_id=session_id,
        # run.sh starts Claude Code with this id, and the lesson hook names its
        # events file after it. The parent has no $CC_SESSION_ID to fall back to.
        harness_session_id=session_id if harness == "claude-code" else None,
    )
    record = finalize_post_session_record(
        result.record.to_dict(), result.grade, item_timeout
    )
    augment_with_outcome_subtype(record, trajectory)
    with locked_state_file(record_path):
        _write_record(record_path, record)


# --- Legacy fallback record write (worker.sh:325-373) ---


def fallback_outcome(exit_code: int, session_ran: bool = False) -> str:
    """The fallback writer's outcome heuristic (worker.sh:325-326).

    NOTE(parity): a timeout (exit 124) records as ``"unknown"``, not
    ``"failed"`` or ``"timeout"`` — only non-zero non-124 exits are
    ``"failed"``. Preserved. Lock-busy defers (75/76) also record as
    ``"unknown"``: they are the fleet's SuccessExitStatus conventions, not
    failures — unless ``session_ran`` (a 75/76 after a session ran is a
    rate-limit/auth failure, not a defer).
    """
    if exit_code in (0, 124):
        return "unknown"
    if exit_code in (75, 76) and not session_ran:
        return "unknown"
    return "failed"


def build_fallback_record_payload(
    base_record: Mapping[str, Any],
    *,
    session_id: str,
    duration_seconds: int,
    exit_code: int,
    item_timeout: int,
    trajectory: Path | None,
) -> dict[str, Any]:
    """Augment a base SessionRecord dict the way worker.sh:364-372 does.

    NOTE(parity): ``duration_seconds`` is re-assigned even though the base
    record already carries it (worker.sh:366 duplicates :363's constructor
    argument). Preserved.
    """
    payload = dict(base_record)
    payload["session_id"] = session_id
    payload["duration_seconds"] = duration_seconds
    payload["exit_code"] = int(exit_code)
    if item_timeout > 0:
        payload["timeout_seconds"] = item_timeout
    if trajectory is not None:
        payload["trajectory_path"] = str(trajectory)
    return payload


def write_fallback_session_record(
    record_file: Path | str,
    *,
    harness: str,
    model: str | None,
    outcome: str,
    session_id: str,
    exit_code: int,
    duration_seconds: int,
    item_timeout: int,
    trajectory_path: str | None,
    make_record: Callable[..., Mapping[str, Any]],
) -> None:
    """Write the legacy fallback record (worker.sh:335-373).

    ``make_record`` is the caller's base-record factory — e.g.
    ``lambda **kw: SessionRecord(**kw).to_dict()`` over the brain's
    ``metaproductivity.sessions.SessionRecord`` — injected so this package
    does not depend on brain-side code. It receives exactly the constructor
    arguments the heredoc passes (worker.sh:356-363).
    """
    record_path = Path(record_file)
    record_path.parent.mkdir(parents=True, exist_ok=True)
    trajectory = resolve_trajectory(trajectory_path)
    base_record = make_record(
        harness=harness,
        model=model if model else "unknown",
        run_type="monitoring",
        category="pm-react",
        outcome=outcome,
        duration_seconds=duration_seconds,
    )
    payload = build_fallback_record_payload(
        base_record,
        session_id=session_id,
        duration_seconds=duration_seconds,
        exit_code=exit_code,
        item_timeout=item_timeout,
        trajectory=trajectory,
    )
    augment_with_outcome_subtype(payload, trajectory)
    with locked_state_file(record_path):
        _write_record(record_path, payload)


# --- PR-state before/after diff (worker.sh:377-502) ---


def normalize_oid(value: Any) -> str:
    """worker.sh:385-386 — stringified, stripped, lowercased ('' for falsy)."""
    return str(value or "").strip().lower()


def _review_disposition_snapshot(payload: dict[str, Any]) -> dict[str, str]:
    """Observe dispositions only for the current head's standing findings.

    Pin the count to the finding set, so a replacement review at the same head
    cannot look like adjudication of the previous review. Missing or malformed
    markers remain unobserved, never an invented zero.
    """
    head = normalize_oid(payload.get("headRefOid"))
    comments = payload.get("comments")
    if not head or not isinstance(comments, list):
        return {}
    state = None
    for comment in comments:
        if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
            continue
        for line in comment["body"].splitlines():
            match = re.fullmatch(r"<!-- bob-ai-review (\{.*\}) -->", line)
            if match:
                try:
                    state = json.loads(match.group(1))
                except ValueError:
                    state = None
    if not isinstance(state, dict):
        return {}
    sha = normalize_oid(state.get("sha"))
    findings = state.get("findings")
    dispositions = state.get("dispositions", {})
    if (
        not sha
        or not head.startswith(sha)
        or not isinstance(findings, list)
        or not isinstance(dispositions, dict)
    ):
        return {}
    fps: set[str] = set()
    for finding in findings:
        if not isinstance(finding, dict):
            return {}
        fp = finding.get("fp")
        if not isinstance(fp, str) or not fp:
            return {}
        fps.add(fp)
    identity = hashlib.sha256(json.dumps(sorted(fps)).encode()).hexdigest()
    return {
        "aiReviewFindingSet": identity,
        "aiReviewDispositions": str(
            sum(isinstance(dispositions.get(fp), dict) for fp in fps)
        ),
        "aiReviewFindingCount": str(len(fps)),
    }


def normalize_pr_snapshot(payload: Any) -> dict[str, str]:
    """Normalize PR state, threads, and current-head review dispositions.

    Comments supply the standing AI-review marker; only its finding-set
    identity and disposition count survive normalization. Also preserves
    enriched fields when parsing a captured before snapshot.

    Mirrors worker.sh:389-399: non-dict payloads → ``{}``; ``mergeCommit``
    may be the gh object form (``{"oid": ...}``) or a bare value; state is
    uppercased, oids lowercased.
    """
    if not isinstance(payload, dict):
        return {}
    merge_commit = payload.get("mergeCommit")
    if isinstance(merge_commit, dict):
        merge_commit = merge_commit.get("oid")
    snapshot = {
        "state": str(payload.get("state") or "").strip().upper(),
        "headRefOid": normalize_oid(payload.get("headRefOid")),
        "mergeCommit": normalize_oid(merge_commit),
    }
    # Preserved only when present: gh pr view cannot report it, so its
    # absence must stay distinguishable from an observed count of 0.
    threads = _parse_thread_count(payload.get("unresolvedThreads"))
    if threads is not None:
        snapshot["unresolvedThreads"] = str(threads)
    if payload.get("mergeArmed") in ("0", "1"):
        snapshot["mergeArmed"] = payload["mergeArmed"]
    snapshot.update(_review_disposition_snapshot(payload))
    # Capture is serialized for the before side; retain its normalized fields.
    count = _parse_thread_count(payload.get("aiReviewDispositions"))
    identity = payload.get("aiReviewFindingSet")
    if count is not None and isinstance(identity, str) and identity:
        snapshot["aiReviewDispositions"] = str(count)
        snapshot["aiReviewFindingSet"] = identity
        findings = _parse_thread_count(payload.get("aiReviewFindingCount"))
        if findings is not None:
            snapshot["aiReviewFindingCount"] = str(findings)
    return snapshot


def parse_pr_snapshot(raw: str) -> dict[str, str]:
    """Parse a raw snapshot JSON string; empty/invalid → ``{}`` (worker.sh:402-410)."""
    raw = raw.strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return normalize_pr_snapshot(payload)


def dedupe_deliverables(values: Sequence[Any]) -> list[str]:
    """Case-insensitive dedupe keeping the first spelling (worker.sh:436-448).

    NOTE(parity): this differs from the worker-result manifest's dedupe
    (:func:`normalize_manifest_deliverables`), which is case-SENSITIVE.
    Both are preserved as-is.
    """
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(text)
    return deduped


def apply_pr_state_diff(
    payload: dict[str, Any],
    before: Mapping[str, str],
    after: Mapping[str, str],
) -> dict[str, Any]:
    """Fold normalized before/after snapshots into a record payload.

    Pure core of worker.sh:459-486: sets ``pr_state_before/after``,
    ``pr_head_oid_before/after``, ``pr_merge_commit_before/after`` (each
    only when truthy — an empty observation never clears a field), appends
    the new head to deliverables when the head advanced, and replaces
    ``deliverables`` with the case-insensitively deduped list (always, even
    when empty). Mutates and returns ``payload``.
    """
    deliverables = payload.get("deliverables")
    if not isinstance(deliverables, list):
        deliverables = []

    before_head = before.get("headRefOid", "")
    after_head = after.get("headRefOid", "")

    if before.get("state"):
        payload["pr_state_before"] = before["state"]
    if before_head:
        payload["pr_head_oid_before"] = before_head
    if before.get("mergeCommit"):
        payload["pr_merge_commit_before"] = before["mergeCommit"]
    if before.get("unresolvedThreads") is not None:
        payload["pr_unresolved_threads_before"] = before["unresolvedThreads"]

    if after.get("state"):
        payload["pr_state_after"] = after["state"]
    if after_head:
        payload["pr_head_oid_after"] = after_head
    if after.get("mergeCommit"):
        payload["pr_merge_commit_after"] = after["mergeCommit"]
    if after.get("unresolvedThreads") is not None:
        payload["pr_unresolved_threads_after"] = after["unresolvedThreads"]

    for side, snapshot in (("before", before), ("after", after)):
        if snapshot.get("mergeArmed"):
            payload[f"pr_merge_armed_{side}"] = snapshot["mergeArmed"]
        if snapshot.get("aiReviewDispositions") is not None:
            payload[f"pr_ai_review_dispositions_{side}"] = snapshot[
                "aiReviewDispositions"
            ]
        if snapshot.get("aiReviewFindingSet"):
            payload[f"pr_ai_review_finding_set_{side}"] = snapshot["aiReviewFindingSet"]
        if snapshot.get("aiReviewFindingCount") is not None:
            payload[f"pr_ai_review_findings_{side}"] = snapshot["aiReviewFindingCount"]

    if before_head and after_head and before_head != after_head:
        deliverables.append(after_head)

    payload["deliverables"] = dedupe_deliverables(deliverables)
    return payload


def fetch_unresolved_thread_count(
    repo: str,
    number: int | str,
    *,
    cwd: str | Path,
    timeout: float = 20,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> int | None:
    """Count unresolved review threads on a PR, or ``None`` if unobservable."""
    return _fetch_threads_and_merge_armed(
        repo, number, cwd=cwd, timeout=timeout, runner=runner
    )[0]


def _fetch_threads_and_merge_armed(
    repo: str,
    number: int | str,
    *,
    cwd: str | Path,
    timeout: float,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[int | None, bool | None]:
    """Unresolved thread count, and whether the PR is queued or set to auto-merge.

    Best-effort by design: any failure (gh error, timeout, unparseable
    output) returns ``None``, which :func:`derive_effect_signal` treats as
    "not observed" — so the effect verdict degrades to exactly the
    pre-thread-signal behaviour rather than inventing one. Unresolved
    threads are GraphQL-only; ``gh pr view --json`` cannot report them.
    Paginates through all pages so PRs with more than 100 threads are
    counted correctly.
    """
    query = (
        "query($owner:String!,$name:String!,$number:Int!,$after:String){"
        "repository(owner:$owner,name:$name){"
        "pullRequest(number:$number){"
        "isInMergeQueue autoMergeRequest{enabledAt}"
        "reviewThreads(first:100,after:$after){"
        "nodes{isResolved}pageInfo{hasNextPage endCursor}}}}}"
    )
    owner, _, name = str(repo).partition("/")
    if not owner or not name:
        return None, None
    try:
        number_int = int(number)
    except (ValueError, TypeError):
        return None, None
    total = 0
    merge_armed: bool | None = None
    after: str | None = None
    while True:
        cmd = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"number={number_int}",
        ]
        if after is not None:
            cmd += ["-F", f"after={after}"]
        try:
            result = runner(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except Exception:
            return None, None
        if result.returncode != 0:
            return None, None
        try:
            pull = json.loads(result.stdout)["data"]["repository"]["pullRequest"]
            threads_obj = pull["reviewThreads"]
            nodes = threads_obj["nodes"]
            page_info = threads_obj["pageInfo"]
        except Exception:
            return None, None
        if not isinstance(nodes, list):
            return None, None
        if "isInMergeQueue" in pull:
            merge_armed = bool(pull["isInMergeQueue"] or pull.get("autoMergeRequest"))
        total += sum(
            1 for node in nodes if isinstance(node, dict) and not node.get("isResolved")
        )
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor")
        if not after:
            break
    return total, merge_armed


def _parse_github_ts(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def viewer_activity_since(
    repo: str,
    number: int | str,
    since_iso: str,
    *,
    cwd: str | Path,
    timeout: float = 20,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool | None:
    """Did the authenticated gh user comment on or review the PR since *since_iso*?

    ``True``/``False`` when observed, ``None`` when unobservable (gh error,
    unparseable output, bad input). Read-only: one GraphQL query, no posting
    and no local state. Scans the last 50 comments and reviews; a busier
    window can only under-report, so the failure mode is ``none``, never a
    fabricated ``observed``.
    """
    since = _parse_github_ts(since_iso)
    owner, _, name = str(repo).partition("/")
    if since is None or not owner or not name:
        return None
    try:
        number_int = int(number)
    except (ValueError, TypeError):
        return None
    query = (
        "query($owner:String!,$name:String!,$number:Int!){"
        "viewer{login}"
        "repository(owner:$owner,name:$name){"
        "pullRequest(number:$number){"
        "comments(last:50){nodes{author{login}createdAt}}"
        "reviews(last:50){nodes{author{login}submittedAt}}}}}"
    )
    cmd = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={query}",
        "-F",
        f"owner={owner}",
        "-F",
        f"name={name}",
        "-F",
        f"number={number_int}",
    ]
    try:
        result = runner(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)["data"]
        viewer = str(data["viewer"]["login"] or "").lower()
        pr = data["repository"]["pullRequest"]
        events = [(n, "createdAt") for n in pr["comments"]["nodes"]]
        events += [(n, "submittedAt") for n in pr["reviews"]["nodes"]]
    except Exception:
        return None
    if not viewer:
        return None
    for node, ts_field in events:
        if not isinstance(node, dict):
            continue
        author = str((node.get("author") or {}).get("login") or "").lower()
        when = _parse_github_ts(node.get(ts_field))
        if author == viewer and when is not None and when >= since:
            return True
    return False


def viewer_review_since(
    repo: str,
    number: int | str,
    since_iso: str,
    *,
    cwd: str | Path,
    timeout: float = 20,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool | None:
    """Observe a new submitted viewer review on the live PR head, not a comment.

    Paginate reviews; missing/inconsistent head or API failures are unknown.
    Re-read the head on each page so movement during pagination fails closed.
    No PR mutation and no dependency on agent-specific managed-login policy.
    """
    since = _parse_github_ts(since_iso)
    owner, _, name = str(repo).partition("/")
    try:
        number_int = int(number)
    except (ValueError, TypeError):
        return None
    if since is None or not owner or not name or number_int <= 0:
        return None
    query = (
        "query($owner:String!,$name:String!,$number:Int!,$after:String){"
        "viewer{login}repository(owner:$owner,name:$name){"
        "pullRequest(number:$number){headRefOid reviews(first:100,after:$after){"
        "nodes{author{login}state submittedAt commit{oid}}"
        "pageInfo{hasNextPage endCursor}}}}}"
    )
    after: str | None = None
    seen: set[str] = set()
    head: str | None = None
    while True:
        cmd = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"number={number_int}",
        ]
        if after:
            cmd += ["-f", f"after={after}"]
        try:
            result = runner(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if result.returncode != 0:
                return None
            payload = json.loads(result.stdout)
            if payload.get("errors"):
                return None
            data = payload["data"]
            viewer = str(data["viewer"]["login"] or "").lower()
            pr = data["repository"]["pullRequest"]
            current_head = pr["headRefOid"]
            if not viewer or not current_head or (head and head != current_head):
                return None
            head = current_head
            reviews = pr["reviews"]
            for review in reviews["nodes"]:
                author = str((review.get("author") or {}).get("login") or "").lower()
                when = _parse_github_ts(review.get("submittedAt"))
                if (
                    author == viewer
                    and review.get("state")
                    in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED"}
                    and (review.get("commit") or {}).get("oid") == head
                    and when is not None
                    and when >= since
                ):
                    return True
            page = reviews["pageInfo"]
            if not page["hasNextPage"]:
                return False
            after = page["endCursor"]
            if not after or after in seen:
                return None
            seen.add(after)
        except Exception:
            return None


_SUBMITTED_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED"})
_GREEN_CHECK_ROLLUP = "SUCCESS"


def contributor_review_skip_observed(
    repo: str,
    number: int | str,
    *,
    managed_logins: Sequence[str],
    cwd: str | Path,
    timeout: float = 20,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool | None:
    """True when the live PR is a prompt-mandated contributor-review skip.

    Draft, closed/merged, managed-author, non-green CI, or a managed login
    (including the authenticated viewer) already reviewing the current head
    are skips. Head movement is not: the new head stays eligible. API or
    inconsistent-head failures are unknown.
    Missing/invalid configured logins mandate a local skip before GitHub I/O,
    matching the prompt's fail-closed policy. Otherwise missing viewer identity
    is unknown.
    """
    owner, _, name = str(repo).partition("/")
    try:
        number_int = int(number)
    except (ValueError, TypeError):
        return None
    if not owner or not name or number_int <= 0:
        return None
    managed = {str(login).lower() for login in managed_logins if str(login).strip()}
    if not managed:
        # The prompt cannot review without deployment-owned login evidence.
        # This is a mandated stop, not an ineffective review attempt.
        return True
    query = (
        "query($owner:String!,$name:String!,$number:Int!,$after:String){"
        "viewer{login}repository(owner:$owner,name:$name){pullRequest(number:$number){"
        "state isDraft author{login} headRefOid "
        "commits(last:1){nodes{commit{oid statusCheckRollup{state}}}}"
        "reviews(first:100,after:$after){nodes{author{login}state commit{oid}}"
        "pageInfo{hasNextPage endCursor}}}}}"
    )
    after: str | None = None
    seen: set[str] = set()
    head: str | None = None
    while True:
        cmd = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"number={number_int}",
        ]
        if after:
            cmd += ["-f", f"after={after}"]
        try:
            result = runner(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if result.returncode != 0:
                return None
            payload = json.loads(result.stdout)
            if payload.get("errors"):
                return None
            data = payload["data"]
            viewer = str(data["viewer"]["login"] or "").lower()
            if not viewer:
                return None
            managed.add(viewer)
            pr = data["repository"]["pullRequest"]
            current_head = pr["headRefOid"]
            if not current_head or (head and head != current_head):
                return None
            head = current_head
            if str(pr.get("state") or "").upper() != "OPEN" or pr.get("isDraft"):
                return True
            author = str((pr.get("author") or {}).get("login") or "").lower()
            if author and author in managed:
                return True
            commits = (pr.get("commits") or {}).get("nodes") or []
            commit = (commits[-1].get("commit") or {}) if commits else {}
            if commit.get("oid") != head:
                return None
            rollup = commit.get("statusCheckRollup") or {}
            if rollup.get("state") != _GREEN_CHECK_ROLLUP:
                return True
            if managed:
                for review in pr["reviews"]["nodes"]:
                    login = str((review.get("author") or {}).get("login") or "").lower()
                    if (
                        login in managed
                        and review.get("state") in _SUBMITTED_REVIEW_STATES
                        and (review.get("commit") or {}).get("oid") == head
                    ):
                        return True
            page = pr["reviews"]["pageInfo"]
            if not managed or not page["hasNextPage"]:
                return False
            after = page["endCursor"]
            if not after or after in seen:
                return None
            seen.add(after)
        except Exception:
            return None


def fetch_pr_snapshot(
    repo: str,
    number: int | str,
    *,
    cwd: str | Path,
    timeout: float = 20,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, str] | None:
    """Fetch the live PR snapshot via gh (worker.sh:413-433).

    A non-zero gh exit → ``None`` (caller must distinguish from an empty but
    successful response); unparseable stdout → ``{}``.

    NOTE(parity): a gh *timeout* raises (``subprocess.TimeoutExpired``),
    killing the whole diff step — including the already-parsed before-fields
    — exactly as the heredoc dies under its ``|| true``. Preserved.
    """
    result = runner(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "state,headRefOid,mergeCommit,comments",
        ],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        return None
    snapshot = parse_pr_snapshot(result.stdout)
    threads, merge_armed = _fetch_threads_and_merge_armed(
        repo, number, cwd=cwd, timeout=timeout, runner=runner
    )
    if threads is not None:
        snapshot["unresolvedThreads"] = str(threads)
    if merge_armed is not None:
        snapshot["mergeArmed"] = str(int(merge_armed))
    return snapshot


def capture_pr_snapshot_json(
    repo: str,
    number: int | str,
    *,
    cwd: str | Path,
    timeout: float = 20,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """JSON for a *before* snapshot, including the unresolved-thread count.

    The before and after snapshots must be captured the same way or the
    thread signal is inert: a count present on only one side is never
    compared (see :func:`derive_effect_signal`). Returns ``""`` when the PR
    could not be read, which callers already treat as "no before state".
    """
    snapshot = fetch_pr_snapshot(repo, number, cwd=cwd, timeout=timeout, runner=runner)
    if snapshot is None:
        return ""
    return json.dumps(snapshot)


def update_record_pr_state(
    record_file: Path | str,
    *,
    repo: str,
    number: int | str,
    before_json: str,
    cwd: str | Path,
    fetch: Callable[[str, int], dict[str, str] | None] | None = None,
    upgrade_outcome: Callable[[dict[str, Any]], Any] | None = None,
) -> None:
    """Run the whole PR-state diff step against a record file (worker.sh:377-502).

    ``fetch`` overrides the default gh adapter (tests); ``upgrade_outcome``
    is the caller's ``metaproductivity.pr_outcome.upgrade_outcome_from_pr_state``
    or ``None`` when unavailable — the heredoc's ``except ImportError: pass``
    (worker.sh:495-499) maps to passing ``None``.

    Missing or non-dict record → silently returns (worker.sh:451-457).
    """
    record_path = Path(record_file)
    before = parse_pr_snapshot(before_json)
    pr_number = int(number)
    after: dict[str, str] | None
    if fetch is not None:
        after = fetch(repo, pr_number)
    else:
        after = fetch_pr_snapshot(repo, pr_number, cwd=cwd)

    # None signals a gh API failure (non-zero exit); distinguish from an empty
    # but successful response so derive_effect_signal can classify it as infra.
    gh_fetch_failed = after is None
    after_safe: dict[str, str] = after if after is not None else {}

    with locked_state_file(record_path):
        if not record_path.is_file():
            return
        payload = json.loads(record_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return

        payload["gh_snapshot_fetch_failed"] = gh_fetch_failed
        apply_pr_state_diff(payload, before, after_safe)
        outcome_before_upgrade = payload.get("outcome")
        if upgrade_outcome is not None:
            upgrade_outcome(payload)
        if outcome_before_upgrade != payload.get("outcome"):
            trajectory = resolve_trajectory(str(payload.get("trajectory_path") or ""))
            augment_with_outcome_subtype(payload, trajectory)
        _write_record(record_path, payload)


# --- Worker-result manifest (worker.sh:505-627) ---


def normalize_head(value: Any) -> str | None:
    """worker.sh:522-524 — stripped+lowercased str, ``None`` when empty."""
    text = str(value or "").strip().lower()
    return text or None


def normalize_manifest_deliverables(raw: Any) -> list[str]:
    """Case-SENSITIVE deliverables dedupe (worker.sh:527-538).

    NOTE(parity): unlike :func:`dedupe_deliverables` (the PR-state diff's
    case-insensitive dedupe), the manifest builder keys on the stripped text
    itself, so ``"abc"`` and ``"ABC"`` both survive here. Preserved.
    """
    if not isinstance(raw, list):
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
    return cleaned


def collect_commit_oids(
    deliverables: Sequence[str],
    before_head: str | None,
    after_head: str | None,
) -> list[str]:
    """Extract commit oids from deliverables + the head advance (worker.sh:541-554).

    Hex tokens (7-40 chars) are pulled from each lowercased deliverable in
    order, deduped; a head advance appends the new head if not already seen.
    """
    commit_oids: list[str] = []
    for deliverable in deliverables:
        for match in COMMIT_OID_RE.findall(deliverable.lower()):
            if match not in commit_oids:
                commit_oids.append(match)
    if (
        before_head
        and after_head
        and before_head != after_head
        and after_head not in commit_oids
    ):
        commit_oids.append(after_head)
    return commit_oids


def apply_worker_result_to_payload(
    payload: dict[str, Any],
    normalized: Mapping[str, Any],
    manifest_path: Path | str,
) -> dict[str, Any]:
    """Reflect the written manifest back into the record payload.

    Pure core of worker.sh:604-626: worker_result_path, worker_status
    (``"failed"`` when the manifest carries no status), the schema tag,
    optional blocked-reason, artifact paths (truthy values only, stringified),
    git refs, and the intended category. Mutates and returns ``payload``.
    """
    payload["worker_result_path"] = str(manifest_path)
    payload["worker_status"] = str(normalized.get("status") or "failed")
    payload["worker_manifest_schema"] = (
        f"bob.worker-result.v{normalized.get('schema_version', 1)}"
    )

    blocked_reason = normalized.get("blocked_reason")
    if blocked_reason:
        payload["worker_blocked_reason"] = str(blocked_reason)

    artifact_paths = normalized.get("artifact_paths")
    if isinstance(artifact_paths, dict):
        payload["worker_artifact_paths"] = {
            key: str(value) for key, value in artifact_paths.items() if value
        }

    git_refs = normalized.get("git_refs")
    if isinstance(git_refs, dict):
        payload["worker_git_refs"] = git_refs

    task = normalized.get("task")
    if isinstance(task, dict) and task.get("intended_category"):
        payload["worker_intended_category"] = str(task["intended_category"])

    return payload


def write_worker_result_manifest(
    record_file: Path | str,
    *,
    repo: str,
    number: int | str,
    session_id: str,
    exit_code: int,
    duration_seconds: int,
    model: str | None,
    item_types: Sequence[str],
    build_worker_result: Callable[..., dict[str, Any]],
    write_worker_result: Callable[[Path, Mapping[str, Any]], Any],
    load_worker_result: Callable[[Path], Mapping[str, Any] | None],
) -> None:
    """Build + write the worker-result manifest and enrich the record.

    Mirrors worker.sh:505-627. The three ``agent_events.worker_results``
    functions are injected (they live in the caller's workspace packages,
    not here). Missing or non-dict record → silently returns.

    ``build_worker_result`` must return a manifest that already contains the
    ``git_refs``, ``task``, and ``artifact_paths`` submaps (the real
    ``agent_events.build_worker_result`` always does).

    NOTE(parity): ``int(number)`` raises on an empty/non-numeric PR number
    (worker.sh:565), killing the manifest step under the bash ``|| true`` —
    the record then simply never gains ``worker_result_path``. Preserved.

    NOTE(parity): the submap enrichment below hard-indexes ``git_refs``/
    ``task``/``artifact_paths`` exactly like worker.sh:595-600 — a builder
    that omits them raises before the manifest is written, and the record
    never gains ``worker_result_path``, same as the heredoc dying under its
    ``|| true``. Softening this (setdefault) would silently accept manifests
    the bash rejects; a behavior change for the switchover to consider.
    """
    record_path = Path(record_file)
    if not record_path.is_file():
        return

    payload = json.loads(record_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        return

    pr_number = int(number)
    deliverables = normalize_manifest_deliverables(payload.get("deliverables"))
    before_head = normalize_head(payload.get("pr_head_oid_before"))
    after_head = normalize_head(payload.get("pr_head_oid_after"))
    manifest_path = record_path.with_name(f"{record_path.stem}.worker-result.json")
    manifest = build_worker_result(
        worker_kind="project-monitoring-worker",
        worker_id=f"project-monitoring-{session_id}",
        work_item_id=f"{repo}#{pr_number}",
        session_id=session_id,
        draft_path=record_path.with_name(
            f"{record_path.stem}.worker-result.draft.json"
        ),
        exit_code=int(exit_code),
        duration_seconds=int(duration_seconds),
        started_at=None,
        ended_at=None,
        model=model if model else None,
        intended_category="pm-react",
        repo=repo,
        issue_number=pr_number,
        title=None,
        attempt=None,
        deliverables=deliverables,
        start_commit=before_head,
        end_commit=after_head,
        branch=None,
        output_file=None,
        trajectory_path=str(payload.get("trajectory_path") or "") or None,
        worktree_dir=None,
    )
    manifest["git_refs"]["commit_oids"] = collect_commit_oids(
        deliverables, before_head, after_head
    )
    manifest["task"]["item_types"] = list(item_types)
    manifest["task"]["run_type"] = str(payload.get("run_type") or "monitoring")
    manifest["task"]["recorded_outcome"] = str(payload.get("outcome") or "")
    manifest["artifact_paths"]["record_path"] = str(record_path)
    manifest["artifact_paths"].pop("draft_path", None)
    write_worker_result(manifest_path, manifest)
    normalized = load_worker_result(manifest_path) or manifest

    # Re-read under the shared record lock so a concurrent PR-state update is
    # preserved while this comparatively long manifest build runs.
    with locked_state_file(record_path):
        if not record_path.is_file():
            # Cleanup removed the record while we were building the manifest;
            # remove the orphaned manifest so bookkeeping stays consistent.
            manifest_path.unlink(missing_ok=True)
            return
        latest_payload = json.loads(record_path.read_text(encoding="utf-8"))
        if not isinstance(latest_payload, dict):
            return
        apply_worker_result_to_payload(latest_payload, normalized, manifest_path)
        _write_record(record_path, latest_payload)


# --- Delivery check (worker.sh:651-666 extractor; :668-690 decisions) ---


def extract_delivery_field(raw_json: str, field: str) -> str:
    """The delivery-result field extractor (``python3 -c``, worker.sh:651-666).

    Any parse failure → empty payload; booleans render as ``"true"``/
    ``"false"``, ``None``/missing as ``""``, everything else via ``str``.
    """
    try:
        payload = json.loads(raw_json)
    except Exception:
        payload = {}
    # NOTE(parity): a JSON scalar (e.g. `"handled"` or `5`) parses fine but
    # dies on .get in the -c snippet; the bash captures the empty stdout of
    # the failed command, so the observable result is "". Short-circuit
    # non-dict payloads to {} for the same observable "".
    if not isinstance(payload, dict):
        payload = {}
    value = payload.get(field)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


def normalize_delivery_outcome(raw: str) -> str:
    """Whitespace-strip + whitelist the delivery outcome (worker.sh:668-674).

    NOTE(parity): the bash ``tr -d '[:space:]'`` deletes ALL whitespace,
    including interior (``"no action"`` → ``"noaction"`` → unknown →
    ``"handled"``). Unknown outcomes normalize to ``"handled"``. The
    character class is ASCII-only (tr's ``[:space:]``), not Python's
    unicode-aware ``\\s``.
    """
    cleaned = re.sub(r"[ \t\n\r\f\v]+", "", raw)
    if cleaned in KNOWN_DELIVERY_OUTCOMES:
        return cleaned
    return "handled"


def compute_latency_outcome(
    delivery_outcome: str,
    exit_code: int,
    *,
    needs_fallback_reply: str,
    fallback_reply_posted: str,
) -> str:
    """The latency-ledger outcome decision (worker.sh:683-690).

    The two flags arrive as the extractor's rendered strings (``"true"``,
    ``"false"``, or ``""``) and are compared literally, as the bash does.
    A failed session whose missing reply could not be backfilled records
    ``orphan_no_delivery`` (only when the delivery check *asked* for a
    fallback); any other non-zero-exit case records ``failed``; otherwise
    the delivery outcome passes through.
    """
    if exit_code != 0 and fallback_reply_posted != "true":
        if delivery_outcome == "orphan_no_delivery" and needs_fallback_reply == "true":
            return "orphan_no_delivery"
        return "failed"
    return delivery_outcome


# --- Latency-ledger append (worker.sh:692-718) ---


def parse_latency_inputs(
    item_json: str,
    latency_context_json: str,
    ack_result_json: str,
) -> tuple[Any, Any, Any]:
    """Decode the three JSON inputs the way the heredoc does (worker.sh:707-716).

    Empty strings select the defaults (``[]`` for the context, ``None`` for
    the ack result); invalid JSON raises, killing the append under the bash
    ``|| true``. ``item_json`` has no empty-string arm in the heredoc —
    ``json.loads("")`` raises. Preserved.
    """
    item = json.loads(item_json)
    latency_context = json.loads(latency_context_json) if latency_context_json else []
    ack_result = json.loads(ack_result_json) if ack_result_json else None
    return item, latency_context, ack_result


def append_worker_latency_records(
    *,
    repo_root: Path | str,
    item_json: str,
    latency_context_json: str,
    ack_result_json: str,
    handled_at: str,
    session_id: str,
    outcome: str,
    append_latency_records: Callable[..., Any],
) -> None:
    """Append this pass to the latency ledger via an injected recorder.

    Mirrors worker.sh:692-718; ``append_latency_records`` is the caller's
    ``metaproductivity.project_monitoring_latency.append_latency_records``.
    """
    item, latency_context, ack_result = parse_latency_inputs(
        item_json, latency_context_json, ack_result_json
    )
    append_latency_records(
        repo_root=Path(repo_root),
        item=item,
        latency_context=latency_context,
        handled_at=handled_at,
        session_id=session_id,
        outcome=outcome,
        ack_result=ack_result,
    )


# --- Auto wait-and-merge gate log (worker.sh:743-766) ---


def build_wait_merge_gate_entry(
    gate_json: str,
    *,
    timestamp: str,
    repo: str,
    pr_number: int | str,
    item_types: Sequence[str],
    session_id: str,
    session_start: str,
    gate_exit_code: int,
) -> dict[str, Any]:
    """Build one gates.jsonl entry from the gate script's JSON verdict.

    Mirrors worker.sh:748-761: an empty ``gate_json`` → ``{}``; a non-dict
    payload → ``{}``; invalid JSON raises (killed by the bash ``|| true`` —
    no log line). The fixed bookkeeping fields overwrite any same-named
    fields the gate emitted.
    """
    payload = json.loads(gate_json) if gate_json else {}
    if not isinstance(payload, dict):
        payload = {}
    payload.update(
        {
            "timestamp": timestamp,
            "repo": repo,
            "pr_number": int(pr_number),
            "item_types": list(item_types),
            "session_id": session_id,
            "session_start": session_start,
            "gate_exit_code": int(gate_exit_code),
        }
    )
    return payload


def append_wait_merge_gate_log(
    log_path: Path | str,
    entry: Mapping[str, Any],
) -> None:
    """Append a gate entry as a sorted-keys JSONL line (worker.sh:762-765)."""
    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


# --- Arc auto-close PR-state reader (worker.sh:808-815) ---


def read_record_pr_state_after(record_path: Path | str) -> str:
    """Read ``pr_state_after`` (uppercased) from a record file, ``""`` on any error.

    Mirrors the ``python3 -c`` snippet at worker.sh:808-815, whose bare
    ``except Exception: pass`` yields empty stdout for a missing file, bad
    JSON, or a non-dict payload.
    """
    try:
        with open(record_path, encoding="utf-8") as handle:
            data = json.load(handle)
        return str(data.get("pr_state_after", "")).upper()
    except Exception:
        return ""


# --- Observable-effect signal ---
#
# A worker can exit 0, log that it did the work, and still have changed
# nothing on GitHub. Real instance (2026-08-10, gptme/gptme#3468): the worker
# read the findings, made the fix, committed it, then every `git push` failed
# on a pre-push guard. Exit status and the worker's own narration both said
# success; the PR head OID never moved.
#
# So success must be corroborated by an OBSERVABLE EXTERNAL EFFECT, never by
# the worker's own claim. The before/after PR snapshot the worker already
# fetches (apply_pr_state_diff) gives that for free — no extra API call.

EFFECT_OBSERVED = "observed"
EFFECT_NONE = "none"
EFFECT_UNKNOWN = "unknown"
#: gh API call failed at snapshot time — the dispatch cannot be blamed for the
#: PR not moving; classify as infra in the recovery path, not ineffective.
EFFECT_FETCH_FAILED = "fetch_failed"


def _parse_thread_count(value: object) -> int | None:
    """Non-negative int from a snapshot thread count, else ``None``.

    ``None`` means "not observed" and must never be conflated with ``0``
    ("observed, and there are none left") — that distinction is what keeps
    an unfetched count from reading as a resolution.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        count = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return count if count >= 0 else None


# --- Voice post-call effect detection ---
#
# The generic notification-triage route (``gptme_runloops.run_item``) completes
# a voice post-call by running ``scripts/runs/voice/post-call.sh`` inside the
# gptme session. That script writes a terminal row to the trace ledger
# (``state/voice-calls/post-call-events.tsv``) plus a journal linking the call
# record — durable external effects the native ``pm-run-item-slot`` path grades
# ``effect=observed`` via its ``voice_postcall_effect_verified`` shim. But a
# ``voice_postcall`` item has no PR and no thread, so :func:`derive_effect_signal`
# has no signal to read and grades ``unknown``. This helper is the parity check
# for that gap: when the generic route completed the call, the dispatch row
# should carry ``effect=observed`` so the actuation verifier has one
# authoritative signal instead of re-deriving completion from journal markers.

#: ``record=`` token separator, mirrored from the bash
#: ``voice_postcall_records_for_work_file`` (pm-run-item-slot.sh).
VOICE_POSTCALL_RECORD_RE = re.compile(
    r"(?:^|;\s*)record=(.*?)(?=;\s*[A-Za-z_][A-Za-z0-9_]*(?:=|:)|$)"
)

#: Terminal trace phases post-call.sh writes on a completed call. ``run_failed``
#: is deliberately absent — a failed call is not an observed effect.
VOICE_POSTCALL_TERMINAL_PHASES = frozenset({"run_completed", "stub_call_skip"})

#: Env override for the trace ledger, mirroring the bash + prompt-templates param.
VOICE_POSTCALL_TRACE_ENV = "GPTME_VOICE_POST_CALL_TRACE_FILE"

#: Journal markers that link a completed call to its archive record.
_VOICE_POSTCALL_JOURNAL_MARKERS = (
    "**Archive**: `{record}`",
    "**Call record**: `{record}`",
    "**Source record**: `{record}`",
)


def voice_postcall_record_paths(detail: str) -> list[str]:
    """Extract ``record=`` archive paths from a voice_postcall item's detail."""
    return [
        match.group(1).strip()
        for match in VOICE_POSTCALL_RECORD_RE.finditer(detail or "")
    ]


def voice_postcall_journal_path(
    workspace: str | Path, record_paths: Iterable[str], now: datetime
) -> Path:
    """Deterministic journal path post-call.sh writes for the given records."""
    digest = hashlib.sha256()
    for record in record_paths:
        digest.update(record.encode())
        digest.update(b"\0")
    return (
        Path(workspace)
        / "journal"
        / now.astimezone(timezone.utc).strftime("%Y-%m-%d")
        / f"autonomous-session-voice-postcall-{digest.hexdigest()[:8]}.md"
    )


def voice_postcall_effect_observed(
    detail: str,
    workspace: str | Path,
    *,
    now: datetime | None = None,
    trace_file: str | Path | None = None,
) -> bool:
    """True when the generic route completed a voice post-call for ``detail``.

    Mirrors ``voice_postcall_effect_verified`` in
    ``scripts/runs/github/pm-run-item-slot.sh``: a terminal trace row naming
    every record, plus a journal linking every record to its archive.
    """
    records = voice_postcall_record_paths(detail)
    if not records:
        return False

    when = now or datetime.now(timezone.utc)
    journal = voice_postcall_journal_path(workspace, records, when)

    if trace_file is None:
        trace_file = os.environ.get(
            VOICE_POSTCALL_TRACE_ENV,
            str(Path(workspace) / "state" / "voice-calls" / "post-call-events.tsv"),
        )
    trace_file = Path(trace_file)

    trace_ok = False
    try:
        for raw in trace_file.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            parts = raw.split("\t")
            if len(parts) < 3 or parts[1] not in VOICE_POSTCALL_TERMINAL_PHASES:
                continue
            row_records = {part.strip() for part in parts[2].split(",") if part.strip()}
            if all(record in row_records for record in records):
                trace_ok = True
                break
    except OSError:
        trace_ok = False

    journal_ok = False
    try:
        text = journal.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    journal_ok = all(
        any(
            marker.format(record=record) in text
            for marker in _VOICE_POSTCALL_JOURNAL_MARKERS
        )
        for record in records
    )

    return trace_ok and journal_ok


def derive_effect_signal(
    payload: Mapping[str, Any],
    *,
    delivery_outcome: str = "",
) -> str:
    """Derive whether a session produced an observable external effect.

    Reads only what the record already carries (``apply_pr_state_diff``
    output plus the delivery-check verdict):

    - head OID advanced        → a push landed              → ``observed``
    - PR state transitioned    → merged/closed              → ``observed``
    - merge commit appeared    → merged                     → ``observed``
    - merge queued or armed    → the merge is under way     → ``observed``
    - unresolved threads fell  → an adjudication landed     → ``observed``
    - current-head dispositions rose for the same findings → ``observed``
    - delivery outcome handled → a reply was posted         → ``observed``
    - ``orphan_no_delivery``   → session ended with no reply → ``none``
    - before/after both known and identical → nothing moved → ``none``
    - otherwise (fields absent) → ``unknown``

    ``unknown`` is deliberately distinct from ``observed``: absence of
    evidence must never be recorded as evidence of effect.

    .. warning::
       Pass ``delivery_outcome`` **only when a delivery check actually ran**.
       ``"handled"`` is also the permissive default the caller holds when no
       check runs at all — feeding that default in would report observed
       effect for every session that never looked.
    """
    delivery = str(delivery_outcome or "").strip().lower()

    # A confirmed delivery (reply posted) is a definitive positive effect —
    # snapshot fetch failures cannot override it.
    if delivery == "handled":
        return EFFECT_OBSERVED

    # gh API failed at snapshot time: we cannot observe the "after" state, so
    # this is an infra failure, not genuine ineffectiveness.  Takes precedence
    # over orphan_no_delivery so a fetch failure is not recorded as definitive
    # no-effect, but handled delivery above already takes priority.
    if payload.get("gh_snapshot_fetch_failed"):
        return EFFECT_FETCH_FAILED

    if delivery == "orphan_no_delivery":
        return EFFECT_NONE

    before_head = normalize_oid(payload.get("pr_head_oid_before"))
    after_head = normalize_oid(payload.get("pr_head_oid_after"))
    before_state = str(payload.get("pr_state_before") or "").strip().upper()
    after_state = str(payload.get("pr_state_after") or "").strip().upper()
    merge_before = normalize_oid(payload.get("pr_merge_commit_before"))
    merge_after = normalize_oid(payload.get("pr_merge_commit_after"))
    before_threads = _parse_thread_count(payload.get("pr_unresolved_threads_before"))
    after_threads = _parse_thread_count(payload.get("pr_unresolved_threads_after"))

    if before_head and after_head and before_head != after_head:
        return EFFECT_OBSERVED
    if before_state and after_state and before_state != after_state:
        return EFFECT_OBSERVED
    if merge_after and merge_after != merge_before:
        return EFFECT_OBSERVED
    # Queuing a PR moves neither its head nor its state until GitHub merges it.
    # Without this, a dispatch that did its job reads as `none` and is retried.
    if (
        payload.get("pr_merge_armed_before") == "0"
        and payload.get("pr_merge_armed_after") == "1"
    ):
        return EFFECT_OBSERVED

    # Resolving a review thread is a real, complete action that leaves no
    # commit and needs no reply — it is the *correct* resolution for a
    # "needs adjudication: N unresolved thread(s)" item whose fix already
    # landed. Without this signal such a dispatch reads as `none`, burns the
    # ineffective retry budget, and escalates (real instance:
    # gptme/gptme#3613, re-armed twice as `retry_budget_exhausted:ineffective`
    # while its only outstanding work was one already-fixed thread).
    # Only a *decrease* counts: threads can be reopened or newly filed by a
    # reviewer mid-dispatch, and neither is an effect this session produced.
    if before_threads is not None and after_threads is not None:
        if after_threads < before_threads:
            return EFFECT_OBSERVED

    # A disposition edits the existing marker, often without a new comment or
    # review-thread resolution. Compare only the same head and finding set;
    # old suppressed findings and replacement reviews are not adjudication.
    before_dispositions = _parse_thread_count(
        payload.get("pr_ai_review_dispositions_before")
    )
    after_dispositions = _parse_thread_count(
        payload.get("pr_ai_review_dispositions_after")
    )
    before_findings = payload.get("pr_ai_review_finding_set_before")
    after_findings = payload.get("pr_ai_review_finding_set_after")
    if (
        before_head
        and before_head == after_head
        and before_findings
        and before_findings == after_findings
        and before_dispositions is not None
        and after_dispositions is not None
        and after_dispositions > before_dispositions
    ):
        return EFFECT_OBSERVED

    # A forced same-head re-review that clears every finding is the prescribed
    # fix for a stale body-snapshot finding (lesson ai-review-body-snapshot-
    # finding). The sweep skips an already-reviewed head, so a clear-to-zero at
    # the same head during a dispatch is this session's work. Without it the
    # fix reads as `none` and spends the ineffective budget: gptme/gptme#4479
    # was escalated that way, which then blocked a real finding on the same
    # head. A replacement review with any surviving finding is still `none`.
    before_count = _parse_thread_count(payload.get("pr_ai_review_findings_before"))
    after_count = _parse_thread_count(payload.get("pr_ai_review_findings_after"))
    if (
        before_head
        and before_head == after_head
        and before_count is not None
        and after_count is not None
        and before_count > 0
        and after_count == 0
    ):
        return EFFECT_OBSERVED

    # Nothing moved — but only call that "none" when we actually observed
    # both sides of at least one signal.
    if (
        (before_head and after_head)
        or (before_state and after_state)
        or (before_threads is not None and after_threads is not None)
    ):
        return EFFECT_NONE
    return EFFECT_UNKNOWN


def read_record_effect_signal(
    record_path: Path | str,
    *,
    delivery_outcome: str = "",
) -> str:
    """:func:`derive_effect_signal` over a record file. ``unknown`` on any error."""
    try:
        with open(record_path, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return EFFECT_UNKNOWN
        return derive_effect_signal(data, delivery_outcome=delivery_outcome)
    except Exception:
        return EFFECT_UNKNOWN
