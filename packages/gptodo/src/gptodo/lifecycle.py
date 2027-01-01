"""Canonical lifecycle transformation and transactional task mutation.

Mutation locks are short-lived serialization locks, not execution leases. Callers
supply patches/callbacks, never a stale replacement Post. Validation precedes
atomic replacement, so rejected edits leave the exact pre-image untouched.
"""

from __future__ import annotations

import copy
import errno
import fcntl
import hashlib
import math
import os
import re
import shlex
import stat
import tempfile
import time
import warnings
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

import yaml

from gptodo.frontmatter_compat import frontmatter, read_text_newline, render_update
from gptodo.fences import unfenced_lines
from gptodo.gate import check_gate_change, parse_gate, stamp_deadline_push
from gptodo.utils import (
    _ITEM_PREFIX,
    advance_wait,
    count_subtasks,
    find_repo_root,
    is_valid_recur_value,
    load_tasks,
    normalize_state,
    parse_wait,
    resets_on_done,
    skipped_subtask_items,
    validate_task_file,
)

Intent = Literal["normal", "operator_reopen", "sync_reopen", "requeue", "alert_refire"]
CANONICAL_LIST_FIELDS = {"tags", "depends", "requires", "blocks", "related", "discovered-from"}
Change = tuple[str, str, Any]
LOCK_DIR_NAME = ".gptodo-locks"


class TransitionError(ValueError):
    """Invalid or unauthorized lifecycle transition."""


def done_gate_blockers(
    meta: dict[str, Any],
    content: str,
    *,
    final_verified: Any = None,
    will_reset: bool = False,
) -> tuple[list[str], bool]:
    """Evaluate the done gate for one task.

    Returns ``(problems, unverified)``: ``problems`` lists unresolved checkboxes
    and skipped items with no owner; ``unverified`` is True when a
    ``success_criterion`` has no ``verified`` evidence. ``final_verified`` is the
    evidence as it will be on disk (defaults to the current ``verified``). A
    ``will_reset`` task (recurring, reset to waiting instead of closing) is
    exempt from the unverified check and keeps its skipped items.
    """
    pending = count_subtasks(content, checklist_only=True).pending
    unowned = [] if will_reset else [t for t, ok in skipped_subtask_items(content) if not ok]
    problems = []
    if pending:
        problems.append(f"{pending} unresolved checkbox(es)")
    if unowned:
        problems.append(
            f"{len(unowned)} skipped item(s) with no follow-up link or 'declined:' "
            f"({'; '.join(unowned)})"
        )
    verified = meta.get("verified") if final_verified is None else final_verified
    unverified = (
        not will_reset
        and bool(str(meta.get("success_criterion") or "").strip())
        and not str(verified or "").strip()
    )
    return problems, unverified


class StaleTaskError(TransitionError):
    """The candidate no longer has the expected state."""


@dataclass
class MutationResult:
    old_state: str
    requested_state: str | None
    effective_state: str
    changed_fields: dict[str, tuple[Any, Any]]
    post: Any
    written: bool


def validate_transition(
    old: str,
    new: Any,
    *,
    force: bool = False,
    intent: Intent = "normal",
    strict: bool | None = None,
) -> str:
    from gptodo.checker import VALID_TRANSITIONS

    if not isinstance(new, str) or not new:
        raise TransitionError("state cannot be null or removed")
    new = str(normalize_state(new, warn=False))
    if new not in VALID_TRANSITIONS:
        raise TransitionError(f"Invalid state: {new}")
    if old == new:
        return str(new)
    if force or intent == "operator_reopen":
        return str(new)
    if intent == "sync_reopen" and old == "done" and new == "todo":
        return str(new)
    # "requeue" needs no rule here: active -> todo/backlog is on the table. The name
    # stays accepted for callers that pass it.
    if intent == "alert_refire" and old in ("done", "cancelled") and new in ("todo", "waiting"):
        return str(new)
    if old in ("done", "cancelled"):
        raise TransitionError("Refusing to reopen terminal state(s) without --force")
    if new not in VALID_TRANSITIONS.get(old, []):
        if strict is None:
            strict = os.environ.get("GPTODO_STRICT_TRANSITIONS", "").lower() in ("1", "true", "yes")
        message = f"Illegal state transition: {old} -> {new}. Legal from '{old}': {', '.join(VALID_TRANSITIONS.get(old, []))}"
        if strict:
            raise TransitionError(message)
        warnings.warn(message, UserWarning, stacklevel=2)
    return str(new)


def requeue_blockers(old: str, new: str, meta: dict[str, Any]) -> list[str]:
    """Blocker fields still set on a task that went from active back to the queue.

    They contradict a queue state: ``waiting_for`` keeps the task out of ``ready``.
    A leftover ``probe`` is only provenance and is not reported.
    """
    from gptodo.gate import parse_gate

    if old != "active" or new not in ("todo", "backlog"):
        return []
    found = ["waiting_for"] if str(meta.get("waiting_for") or "").strip() else []
    return found + (["gate"] if parse_gate(meta) is not None else [])


def _list_item_matches(item: Any, value: Any) -> bool:
    """Whether a CLI string names a list item YAML may have loaded as non-str.

    A hand-written ``tags: [2026, on]`` holds an int and a bool, which never
    equal the CLI strings "2026" and "on". Compare against the value as YAML
    reads it, by type too so True does not match 1.
    """
    if item == value or isinstance(item, str) or not isinstance(value, str):
        return bool(item == value)
    try:
        typed = yaml.safe_load(value)
    except (yaml.YAMLError, ValueError):
        return False
    if type(item) is not type(typed):
        return False
    if isinstance(item, float) and math.isnan(item) and math.isnan(typed):
        return True
    return bool(item == typed)


# The checkbox items the done gate counts (see ``count_subtasks``): any bullet or
# number, optionally blockquoted. Groups: everything before the box, its marker.
_CHECKBOX_LINE = re.compile(rf"^(\s*(?:>\s*)?{_ITEM_PREFIX} )(\[[ x-]\]|\[SKIP\]|✅|🏃)")


def resolve_subtask_lines(content: str, edits: list[tuple[str, str]]) -> dict[str, int]:
    """Map each checklist selector to its unique line in ``content`` (empty if no edits).

    Resolved against the original body so a batch is order-independent: a missing,
    ambiguous or line-sharing selector rejects the whole batch.
    """
    if not edits:
        return {}
    lines = content.split("\n")
    selected: dict[str, int] = {}
    used: set[int] = set()
    for text, _state in edits:
        matches = [
            i
            for i, _, _ in unfenced_lines(lines)
            if text in lines[i] and _CHECKBOX_LINE.match(lines[i])
        ]
        if not matches:
            raise TransitionError(f"Subtask not found: {text}")
        if len(matches) != 1:
            raise TransitionError(f"Ambiguous subtask: {text}")
        if matches[0] in used:
            raise TransitionError(f"Duplicate subtask: {text}")
        used.add(matches[0])
        selected[text] = matches[0]
    return selected


def set_subtask_line_state(line: str, value: str) -> str:
    """Return a checklist ``line`` toggled to ``value`` ("done" or "todo").

    The single definition of what ``--set-subtask`` writes, shared by
    ``transform_post`` and the CLI's done-gate preview so both agree on every
    checkbox form ``resolve_subtask_lines`` selects (bare, blockquoted, skipped).
    """
    match = _CHECKBOX_LINE.match(line)
    if not match:
        return line
    # Only the leading checkbox is toggled, never one quoted in the item title.
    # "[-]" is the intentionally-skipped marker; it can be toggled back to
    # done/todo. Setting an item *to* skipped is not exposed via the CLI: a skip
    # must carry a reason (see TASKS.md, Checkbox Semantics).
    prefix, marker = match.groups()
    # Strikethrough forms must have their ~~ markup stripped when toggling
    # back; otherwise count_subtasks re-classifies the result as skipped and
    # the toggle is a silent no-op.
    title = re.sub(r"^\s*~~(.+?)~~.*$", r" \1", line[match.end() :])
    if title and not title[0].isspace():
        title = f" {title}"  # "✅shipped" needs a space to become a real checkbox
    # Bare [-] form: strip the trailing reason parenthetical via regex (one
    # nested level, e.g. "(deferred: see (issue #5))"). [SKIP] carries no
    # required reason, so a trailing "(v2)" or "foo()" there is title text.
    if marker == "[-]":
        title = re.sub(r"\s*\([^)]*(?:\([^)]*\)[^)]*)*\)\s*$", "", title).rstrip()
    return f"{prefix}[{'x' if value == 'done' else ' '}]{title}"


# waiting_for labels that never name a person's decision.
_SELF_RELEASING_LABELS = ("live_event:", "task_dependency:", "time_gate:")
_PR_STATE_FIELDS = {"state", "mergedAt"}


_SHELL_OPERATORS = ";&|()\n"
_GH_VALUE_OPTIONS = {"--repo", "-R", "--jq", "-q"}


def _extract_shell_commands(probe: str) -> list[list[str]] | None:
    """Split a shell probe into simple command token lists, including inside $(...).

    None if in doubt: an open quote, a backtick, a background job, or a quoted or
    escaped operator, which looks the same as a real one once it is a token.
    """
    unquoted = re.sub(
        r"""'[^']*'|"(?:\\.|[^"\\])*"|(\\.)""",
        lambda match: match[1] or "",
        probe,
        flags=re.DOTALL,
    )
    if re.search(rf"\\[{_SHELL_OPERATORS}]", unquoted) or re.search(
        rf"(['\"])[{_SHELL_OPERATORS}]+\1", probe
    ):
        return None
    lexer = shlex.shlex(probe, posix=True, punctuation_chars=_SHELL_OPERATORS)
    lexer.whitespace = " \t"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    commands: list[list[str]] = [[]]
    for i, tok in enumerate(tokens):
        if tok == "&":
            # ``2>&1`` and ``&>file`` belong to the command, a lone ``&`` ends it.
            if not (tokens[i - 1 : i] and tokens[i - 1].endswith(">")) and not (
                tokens[i + 1 : i + 2] and tokens[i + 1].startswith(">")
            ):
                return None
        elif tok and not tok.strip(_SHELL_OPERATORS):
            commands.append([])
        elif tok.startswith("$(") and tok.endswith(")"):
            nested = _extract_shell_commands(tok[2:-1])
            if nested is None:
                return None
            commands[-1].append(tok)
            commands[:0] = nested
        elif "$(" in tok or "`" in tok or re.search(r"\bgh\s", tok):
            return None
        else:
            commands[-1].append(tok)
    return [command for command in commands if command]


def _reads_only_pr_state(probe: str) -> bool:
    """True for a probe that asks GitHub about a PR's state and nothing else."""
    commands = _extract_shell_commands(probe)
    if not commands:
        return False
    gh_invocations = 0
    for tokens in commands:
        idx = next((i for i, t in enumerate(tokens) if t.split("/")[-1] == "gh"), None)
        if idx is None:
            continue
        args = tokens[idx + 1 :]
        if len(args) < 2 or args[0] != "pr" or args[1] != "view":
            return False
        for i, arg in enumerate(args):
            # Loops use ``$n`` for the number or repo; elsewhere it may be options.
            is_value = i == 2 or args[i - 1] in _GH_VALUE_OPTIONS
            if "$" in arg and (arg == "$" or not is_value):
                return False
        gh_invocations += 1
        json_fields: list[str] = []
        i = 2
        while i < len(args):
            tok = args[i]
            if tok in ("-c", "--comments", "-w", "--web"):
                return False
            if tok == "--json":
                if i + 1 >= len(args):
                    return False
                json_fields.append(args[i + 1])
                i += 2
                continue
            if tok.startswith("--json="):
                json_fields.append(tok.split("=", 1)[1])
                i += 1
                continue
            i += 1
        if not json_fields:
            return False
        for field_list in json_fields:
            fields = [f.strip() for f in field_list.split(",")]
            if not fields or not all(f in _PR_STATE_FIELDS for f in fields):
                return False
    return gh_invocations > 0


def probe_releases_wait(metadata: dict[str, Any]) -> bool:
    """True when ``probe:`` alone ends this wait.

    Other labels and unlabelled prose may name a person who has to decide, and
    ``wait_kind: machine`` would take such a wait off the human-gate lane, so
    the author declares those. So do tasks carrying a typed ``gate:`` or a
    workspace ``*_gate_class`` field.
    """
    probe = str(metadata.get("probe") or "").strip()
    if not probe or metadata.get("gate"):
        return False
    if any(str(key).endswith("_gate_class") for key in metadata):
        return False
    label = str(metadata.get("waiting_for") or "").strip().lower()
    if label.startswith(_SELF_RELEASING_LABELS):
        return True
    return label.startswith("external_review:") and _reads_only_pr_state(probe)


def transform_post(
    prior: Any,
    changes: list[Change],
    *,
    now: datetime | None = None,
    force: bool = False,
    intent: Intent = "normal",
    strict: bool | None = None,
) -> Any:
    """Pure edit lifecycle, including body changes and effective recurrence state.

    Same-state terminal reassertions do not invent completion timestamps. Explicit
    completed overrides win. Cron remains terminal with scheduler fields intact.
    Recurrence uses the legacy advance_wait algorithm and a single atomic write.
    """
    now = now or datetime.now(timezone.utc)
    post = copy.deepcopy(prior)
    old = normalize_state(str(prior.metadata.get("state") or "backlog"), warn=False)
    for op, field, value in changes:
        if op not in ("set", "add", "remove", "set_subtask", "set_body"):
            raise TransitionError(f"Unknown mutation operation: {op}")
        if field == "state":
            if op != "set":
                raise TransitionError("state must be set, never added/removed")
            validate_transition(old, value, force=force, intent=intent, strict=strict)
    # Snapshot the pre-edit state: the completed-stamp logic below must key off
    # a real *transition*, not the post-edit final state (which cannot tell an
    # idempotent re-save apart from a state change).
    _prior_state = normalize_state(
        str(post.metadata.get("state", "backlog") or "backlog"), warn=False
    )

    body_changes = [value for op, _field, value in changes if op == "set_body"]
    if len(body_changes) > 1:
        raise TransitionError("body may only be replaced once per mutation")
    subtask_content = body_changes[0] if body_changes else post.content
    subtask_lines = resolve_subtask_lines(
        subtask_content, [(f, v) for op, f, v in changes if op == "set_subtask"]
    )

    # Apply all changes. Body replacement is applied first so checklist indices
    # are resolved against and written to the same content regardless of operation order.
    if body_changes:
        post.content = body_changes[0]
    # Apply all changes
    for op, field, value in changes:
        if op == "set_body":
            continue
        elif op == "set_subtask":
            # field is subtask_text, value is state ("done" or "todo"). The target
            # line was resolved against the effective body above, so a batch is
            # order-independent and never lands on a line another selector hit.
            lines = post.content.split("\n")
            i = subtask_lines[field]
            lines[i] = set_subtask_line_state(lines[i], value)
            post.content = "\n".join(lines)
        elif field in CANONICAL_LIST_FIELDS and op in ("add", "remove"):
            # Handle incremental list edits (after normalization via FIELD_ALIASES).
            current = post.metadata.get(field)
            # A null field or a hand-written scalar ("tags: infra") is a list of
            # zero or one items, not a crash.
            if current is None:
                current = []
            elif isinstance(current, str):
                current = [current]
            elif not isinstance(current, list):
                raise TransitionError(
                    f"Cannot {op} {field}: expected a list, got {type(current).__name__}"
                )
            if op == "add":
                # Dedupe by equality, not hashing: hand-written items can be
                # mappings (related: [{url: ...}]), which dict.fromkeys rejects.
                merged: list[Any] = []
                for item in current:
                    if item not in merged:
                        merged.append(item)
                # Only the incoming CLI value is a selector; preserve distinct
                # stored types such as 2026 and "2026" in the existing list.
                if not any(_list_item_matches(item, value) for item in merged):
                    merged.append(value)
                post.metadata[field] = merged
            else:
                post.metadata[field] = [x for x in current if not _list_item_matches(x, value)]
        else:  # set operation, including replacement/clearing of list fields
            if value is None:  # Clear field with "none" value
                post.metadata.pop(field, None)
            else:
                # Normalize deprecated states at write time (defense in depth)
                if field == "state":
                    value = normalize_state(value, warn=False)

                post.metadata[field] = value
    # Gate updates follow the final value, just like the last-assignment-wins
    # apply loop (e.g. --set wait none --set wait NEW preserves the gate).
    wait_changed = any(op == "set" and field == "wait" for op, field, _value in changes)
    wait_cleared = wait_changed and post.metadata.get("wait") is None
    wait_set = wait_changed and not wait_cleared
    explicit_state = any(op == "set" and field == "state" for op, field, _value in changes)
    # A machine gate without a date or probe is no longer a machine gate.
    if wait_cleared and not post.metadata.get("probe"):
        if post.metadata.get("wait_kind") == "machine":
            post.metadata.pop("wait_kind", None)
    # A new date on a waiting recurring task with no other blocker is its
    # recurrence gate again.
    if (
        wait_set
        and post.metadata.get("state") == "waiting"
        and post.metadata.get("recur")
        and not post.metadata.get("waiting_for")
    ):
        post.metadata["wait_kind"] = "machine"
    # A probe releases the wait, so declare it a machine wait: left blank, task
    # schema checks refuse the file. An edit that names wait_kind (even to clear
    # it) always wins.
    if (
        any(op == "set" and field in ("state", "probe") for op, field, _value in changes)
        and not any(field == "wait_kind" for _op, field, _value in changes)
        and post.metadata.get("state") == "waiting"
        and not post.metadata.get("wait_kind")
        and probe_releases_wait(post.metadata)
    ):
        post.metadata["wait_kind"] = "machine"
    # Clearing wait: on a recurrence-gated waiting task means it is no longer
    # gated. Without an explicit state or another declared blocker, release it
    # to todo instead of leaving a waiting task with nothing to wait on.
    if (
        wait_cleared
        and not explicit_state
        and post.metadata.get("state") == "waiting"
        and post.metadata.get("recur")
        and not post.metadata.get("waiting_for")
        and not post.metadata.get("probe")
    ):
        post.metadata["state"] = "todo"
    # A manual release out of waiting (`--set state todo`) clears the human
    # blocker too: a leftover waiting_for keeps the released task hidden from
    # ready selection exactly like the recurrence case above. Fields this edit
    # sets explicitly win; wait: and probe: stay (date and provenance). A typed
    # gate: belongs to this waiting spell: left behind, a later park on something
    # else would run its expired on_timeout again.
    if _prior_state == "waiting" and post.metadata.get("state") != "waiting":
        _explicit = {field for op, field, _value in changes if op == "set"}
        for _blocker_field in (
            "waiting_for",
            "waiting_since",
            "wait_kind",
            "recheck_after",
        ):
            if _blocker_field not in _explicit:
                post.metadata.pop(_blocker_field, None)
        if "gate" not in _explicit:
            _gate = post.metadata.pop("gate", None)
            # An event gate is its probe:, so the two end together.
            if (
                isinstance(_gate, dict)
                and _gate.get("kind") == "event"
                and "probe" not in _explicit
            ):
                post.metadata.pop("probe", None)
    # Auto-set waiting_since only when THIS edit explicitly sets state to waiting
    # AND the task says what it waits on: waiting_for (present or set in the same
    # edit) or a valid gate:. Without either, an injected waiting_since would trigger
    # the pre-commit hook error "waiting_since requires waiting_for".
    transitioning_to_waiting = any(
        op == "set" and field == "state" and value == "waiting" for op, field, value in changes
    )
    waiting_for_present = post.metadata.get("waiting_for") or any(
        op == "set" and field == "waiting_for" and value is not None for op, field, value in changes
    )
    if transitioning_to_waiting and (waiting_for_present or parse_gate(post.metadata)):
        # Full ISO datetime for intra-day resolution (ErikBjare request, 2026-06-16).
        # validate_task_frontmatter.py's validate_timestamp() accepts both YYYY-MM-DD
        # and full ISO datetime via datetime.fromisoformat().
        _now_iso = now.isoformat(timespec="seconds")
        if not post.metadata.get("waiting_since"):
            post.metadata["waiting_since"] = _now_iso

        # Cumulative waiting history (TASKS.md schema), written here so it can
        # never disagree with waiting_since. Both fields were documented but
        # had no live writer until 2026-09-03 — the only writer was a one-shot
        # git-history backfill with no caller, so every value in the tree was
        # frozen at whenever someone last ran it by hand.
        #
        # The discriminator is the *prior* state, not a missing waiting_since:
        # leaving waiting does not clear waiting_since, so its absence would
        # miss exactly the re-parks these fields exist to count.
        if _prior_state != "waiting":
            # first_waiting_since is stamped once and never overwritten — it
            # is the cumulative blocker age that survives re-parks.
            _since = post.metadata.get("waiting_since")
            # YAML loads an unquoted timestamp as a datetime; str() would write
            # it with a space separator, unlike waiting_since.
            post.metadata.setdefault(
                "first_waiting_since",
                _now_iso
                if _since is None
                else _since.isoformat()
                if isinstance(_since, datetime | date)
                else str(_since),
            )

            # waiting_spell_count counts distinct waiting spells; >= 3 is the
            # re-park signal read by task_metadata_hygiene_audit check 16.
            # Absent (or hand-corrupted) means "no spells recorded yet", so
            # the post-increment value is 1.
            try:
                _prior_spells = int(post.metadata.get("waiting_spell_count") or 0)
            except (TypeError, ValueError):
                _prior_spells = 0
            post.metadata["waiting_spell_count"] = max(_prior_spells, 0) + 1

    # Strip now-stale actionable/blocker metadata when the edit lands the task
    # in a terminal state (TASKS.md best-practice #7: terminal tasks must not
    # keep next_action/waiting_for/waiting_since/wait). Recurring tasks reset to
    # waiting further below and must keep these fields, so skip when recur is set.
    # tracking_issue / upstream_coordination_id are intentionally preserved for
    # permanent traceability.
    # cancelled is terminal regardless of recur. A done task only escapes the
    # terminal path when the recurrence reset below actually fires, and that
    # reset is gated on resets_on_done() — so gate the *completed stamp*
    # on the same parse rather than on the truthiness of recur:. Values the
    # parser rejects (malformed strings, and cron expressions, which are
    # documented-valid but not yet computed) leave the task sitting in done, so
    # they are terminal in practice and must be stamped like any other.
    #
    # Stale-field cleanup is deliberately gated *differently*, on
    # is_valid_recur_value() rather than parse_recur_interval(). A cron recur:
    # is a documented-valid recurrence that gptodo simply cannot compute yet —
    # the next-fire date lives in wait: and is maintained by whatever external
    # scheduler owns the cron. Stripping wait:/next_action: there destroys that
    # external state irrecoverably, so cron tasks keep their scheduling fields
    # even though they are stamped and left in done. Genuinely malformed recur:
    # values are not a recurrence at all, so they are cleaned like any terminal
    # task.
    recur = post.metadata.get("recur")
    _will_recur = post.metadata.get("state") == "done" and resets_on_done(recur)
    _recur_is_valid = recur is not None and is_valid_recur_value(str(recur))
    _is_terminal_nonrecurring = post.metadata.get("state") == "cancelled" or (
        post.metadata.get("state") == "done" and not _will_recur
    )
    _should_strip_stale_fields = post.metadata.get("state") == "cancelled" or (
        post.metadata.get("state") == "done" and not _recur_is_valid
    )
    if _should_strip_stale_fields:
        _stale_fields = (
            "next_action",
            "waiting_for",
            "waiting_since",
            "wait",
            # Cumulative waiting history is cleared on terminal states only
            # (TASKS.md schema): it exists to answer "how long was this
            # really stuck?" and is meaningless once the task is closed.
            "first_waiting_since",
            "waiting_spell_count",
            # Wait-review handles from a waiting spell: a terminal task has no
            # wait left to review or recheck (TASKS.md: terminal tasks carry no
            # wait fields).
            "review_by",
            "recheck_after",
        )
        # An explicit value for a field the strip is about to drop would be
        # reported as a successful edit while writing nothing. Refuse instead;
        # clearing (value None) stays allowed. Match the apply loop's
        # last-assignment-wins semantics when a field is set more than once.
        _final_stale_sets = {
            field: value for op, field, value in changes if op == "set" and field in _stale_fields
        }
        _explicit_stale = sorted(
            field for field, value in _final_stale_sets.items() if value is not None
        )
        if _explicit_stale:
            raise TransitionError(
                f"Refusing to set {', '.join(_explicit_stale)} on a "
                f"{post.metadata.get('state')} task: terminal tasks drop "
                "actionable/blocker fields. Reopen the task first."
            )
        for _stale_field in _stale_fields:
            post.metadata.pop(_stale_field, None)

    # Auto-set completed timestamp when transitioning to a terminal state, and
    # clear a stale stamp when this edit reopens a task. Both halves defer to an
    # explicit `--set completed ...` in the same edit: the user's value wins over
    # the automation in either direction.
    #
    # A non-terminal task carrying completed is stale even if the reopen happened
    # outside gptodo (for example by editing the Markdown directly). Replace that
    # stale value on the next terminal transition so the latest completion gets
    # the timestamp, unless this invocation explicitly supplies or clears it.
    #
    # Both halves are gated on `_prior_state` — the state the task held *before*
    # this edit — because a post-edit-only check cannot distinguish a transition
    # from a re-assertion:
    #   - Without the prior-state gate on the stamp, re-saving an already-done
    #     legacy task (`--set state done` on a task that is already done and
    #     predates this feature, so has no `completed`) fabricates a completion
    #     of "just now", corrupting exactly the completion-duration / fast-close
    #     signals this stamp exists to measure.
    #   - Without the prior-state gate on the clear, an ordinary forward move
    #     like waiting → active or backlog → todo silently deletes a `completed`
    #     the task legitimately carries. Only a genuine reopen (terminal → open)
    #     should drop it.
    _terminal_states = ("done", "cancelled")
    _state_target = next(
        (value for op, field, value in reversed(changes) if op == "set" and field == "state"),
        None,
    )
    _completed_explicitly_cleared = any(
        op == "set" and field == "completed" and value is None for op, field, value in changes
    )
    _completed_explicitly_set = any(
        op == "set" and field == "completed" and value is not None for op, field, value in changes
    )
    _is_terminal_transition = (
        _prior_state not in _terminal_states
        and _state_target in _terminal_states
        and _is_terminal_nonrecurring
    )
    if (
        _is_terminal_transition
        and not _completed_explicitly_set
        and not _completed_explicitly_cleared
    ):
        post.metadata["completed"] = now.isoformat(timespec="seconds")
    elif (
        _prior_state in _terminal_states
        and _state_target is not None
        and _state_target not in _terminal_states
        and not _completed_explicitly_set
    ):
        post.metadata.pop("completed", None)

    if any(op == "set" and field == "state" and value == "done" for op, field, value in changes):
        recur = post.metadata.get("recur")
        if post.metadata.get("state") == "done" and resets_on_done(recur):
            next_wait = advance_wait(parse_wait(post.metadata.get("wait")), str(recur), now=now)
            wait_iso = next_wait.isoformat()
            post.metadata.update(
                state="waiting",
                wait=wait_iso,
                wait_kind="machine",
                waiting_since=now.isoformat(timespec="seconds"),
            )
            # recur: + wait: are the gate; no waiting_for restating the date.
            post.metadata.pop("waiting_for", None)
            post.metadata.pop("probe", None)
            # The completed cycle's gate cannot constrain the next recurrence.
            post.metadata.pop("gate", None)
            if not _completed_explicitly_set:
                post.metadata.pop("completed", None)
            # A new cycle starts with an open checklist. Leaving last cycle's
            # `- [x]` ticked makes the revived task show N/N done, so it can be
            # closed again without doing the work.
            post.content = untick_checklist(post.content)
    return post


_TICKED_RE = re.compile(
    r"^([ \t]*(?:(?:[-*+]|[0-9]+[.)])[ \t]+)+)(?:\[[xX]\](?=[ \t]|$)|✅(?P<tight>(?![ \t]|$))?)"
)


def untick_checklist(content: str) -> str:
    """Reset `- [x]` and `- ✅` items to `- [ ]` for a new recurrence cycle.

    Fenced code blocks are left alone (they hold examples, not the task's
    checklist). `- [-]` skipped items keep their marker and reason: a skip is a
    deliberate, documented decision, not a completed action to reopen.
    """
    lines = content.split("\n")
    for index, prefix, text in unfenced_lines(lines):
        # `- ✅shipped` needs a separator to become a real `- [ ] ` checkbox.
        lines[index] = prefix + _TICKED_RE.sub(
            lambda m: m[1] + ("[ ] " if m["tight"] is not None else "[ ]"), text, count=1
        )
    return "\n".join(lines)


_CREATE_AT_ATTEMPTS = 10


def _create_at(name: str, flags: int, mode: int, dir_fd: int) -> int:
    """os.open(name, flags, mode, dir_fd=dir_fd), retried on a spurious ENOENT.

    On macOS, O_CREAT relative to a dir_fd can fail with ENOENT while other
    processes create the same new file (gptme/gptme-contrib#4482); a plain path
    does not. By the next try the file exists, so a short bounded retry keeps
    the dir_fd pinning. A directory that is really gone still raises.
    """
    for attempt in range(_CREATE_AT_ATTEMPTS):
        try:
            return os.open(name, flags, mode, dir_fd=dir_fd)
        except FileNotFoundError:
            if attempt == _CREATE_AT_ATTEMPTS - 1:
                raise
            time.sleep(0.001 * (attempt + 1))
    raise AssertionError("unreachable")


@contextmanager
def mutation_lock(path: Path) -> Iterator[None]:
    # A stable separate inode must survive os.replace. Locking the task inode
    # would allow a waiter and a new opener to lock different generations.
    # The lock lives beside the task, not under $TMPDIR: sandboxed shells and
    # PrivateTmp= services see different temp dirs, but every writer shares the
    # task's own directory.
    canonical = path.resolve()
    if not os.access(canonical.parent, os.W_OK):
        # Nobody can os.replace a task here as this user, so there is no write
        # to serialize; keep dry runs working on read-only checkouts.
        yield
        return
    # Whoever may write tasks here must be able to lock them, so the lock dir
    # takes the task dir's group and mode instead of the creator's umask.
    parent = canonical.parent.stat()
    directory = canonical.parent / LOCK_DIR_NAME
    try:
        directory.mkdir()
        created = True
    except FileExistsError:
        created = False
    # The dir is group-writable without a sticky bit, so a group member may have
    # swapped it, its .gitignore or the lock file for a symlink or FIFO. Pin the
    # directory by fd (never follow it) and create everything through that fd.
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if created:
            with suppress(OSError):  # not a member of that group
                os.fchown(dir_fd, -1, parent.st_gid)
            os.fchmod(dir_fd, parent.st_mode & 0o2777)
        # Create-only: an existing .gitignore (or a planted symlink) is left alone.
        with suppress(FileExistsError):
            ignore_fd = _create_at(
                ".gitignore",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o666,
                dir_fd,
            )
            with os.fdopen(ignore_fd, "w", encoding="utf-8") as handle:
                handle.write("*\n")
                os.fchmod(handle.fileno(), parent.st_mode & 0o666)
        # Hashed so a name near NAME_MAX still fits. Lock files are never
        # deleted: unlinking one would split its waiters across two inodes.
        lock_name = hashlib.sha256(os.fsencode(canonical.name)).hexdigest() + ".lock"
        # flock needs no write access, so another user's lock file works
        # read-only. O_NOFOLLOW|O_NONBLOCK: never follow or block on a planted
        # symlink or FIFO.
        fd = _create_at(
            lock_name,
            os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o666,
            dir_fd,
        )
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "task lock is not a regular file", lock_name)
        if info.st_uid == os.geteuid():
            os.fchmod(fd, parent.st_mode & 0o666)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # releases the lock


def _write_atomic(path: Path, text: str, newline: str) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(path.stat().st_mode & 0o777)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def mutate_task(
    path: Path,
    changes: list[Change] | None = None,
    *,
    patch: dict[str, Any] | None = None,
    expected_state: str | None = None,
    prepare: Callable[[Any], list[Change]] | None = None,
    now: datetime | None = None,
    force: bool = False,
    intent: Intent = "normal",
    strict: bool | None = None,
    dry_run: bool = False,
    completion_effects: bool = True,
) -> MutationResult:
    """Fresh-read, validate and replace a task under a per-path mutation lock.

    ``prepare`` derives both metadata/body changes from the locked fresh Post.
    ``None`` patch values remove optional fields; state=None always fails.
    Hooks and propagation run after releasing the lock. Like CLI edit, an
    explicit same-state done request can rerun hooks (not timestamps).
    """
    path = Path(path).resolve()
    with mutation_lock(path):
        raw_text, newline = read_text_newline(path)
        prior = frontmatter.loads(raw_text)
        old = normalize_state(str(prior.metadata.get("state") or "backlog"), warn=False)
        if expected_state is not None and old != normalize_state(expected_state, warn=False):
            raise StaleTaskError(f"Expected state {expected_state}, found {old}: {path}")
        operations = list(changes or []) + [
            ("set", key, value) for key, value in (patch or {}).items()
        ]
        if prepare is not None:
            operations.extend(prepare(copy.deepcopy(prior)))
        post = transform_post(prior, operations, now=now, force=force, intent=intent, strict=strict)
        stamp_deadline_push(prior.metadata, post.metadata)
        # Legacy malformed recurrence can still be closed/cleaned. Do not
        # reject an unrelated pre-existing schema defect, but never introduce
        # new ones. State null/invalid is independently rejected above.
        prior_errors = validate_task_file(path, prior)
        errors = [error for error in validate_task_file(path, post) if error not in prior_errors]
        errors.extend(check_gate_change(prior.metadata, post.metadata))
        if errors:
            raise TransitionError("; ".join(errors))
        fields = {
            key: (prior.metadata.get(key), post.metadata.get(key))
            for key in prior.metadata.keys() | post.metadata.keys()
            if prior.metadata.get(key) != post.metadata.get(key)
        }
        changed = bool(fields) or prior.content != post.content
        requested = next(
            (value for op, key, value in reversed(operations) if op == "set" and key == "state"),
            None,
        )
        effective = normalize_state(str(post.metadata.get("state") or old), warn=False)
        result = MutationResult(old, requested, effective, fields, post, changed and not dry_run)
        if result.written:
            in_place = all(op != "set_body" for op, _field, _value in operations)
            text = render_update(raw_text, prior, post, in_place=in_place)
            _write_atomic(path, text, newline)
    if (
        not dry_run
        and completion_effects
        and requested in ("done", "cancelled")
        and result.effective_state in ("done", "cancelled")
    ):
        run_completion_effects(path)
    return result


_effect_paths: ContextVar[frozenset[Path]] = ContextVar(
    "gptodo_completion_paths", default=frozenset()
)


def run_completion_effects(path: Path) -> None:
    """Run hooks and propagation for a task after its mutation is committed."""
    path = Path(path).resolve()
    active = _effect_paths.get()
    if path in active:
        return
    token = _effect_paths.set(active | {path})
    try:
        _run_completion_effects(path)
    finally:
        _effect_paths.reset(token)


# Internal compatibility alias for callers/tests written before the public batch helper.
_completion_effects = run_completion_effects


def _run_completion_effects(path: Path) -> None:
    import subprocess
    from gptodo.unblock import auto_unblock_with_fan_in

    repo_root = find_repo_root(path.parent.parent if path.parent.name == "tasks" else path.parent)
    tasks_dir = repo_root / "tasks"
    if not tasks_dir.is_dir():
        return
    tasks = load_tasks(tasks_dir)
    completed = next((task for task in tasks if task.path.resolve() == path), None)
    if completed is None or _current_state(path) not in ("done", "cancelled"):
        return
    hook = os.environ.get("HOOK_TASK_DONE")
    if hook and _current_state(path) == "done":
        try:
            subprocess.run([hook, completed.id, completed.name, str(repo_root)], check=False)
        except Exception as exc:
            warnings.warn(f"Task completion hook error: {exc}", stacklevel=2)
    # A hook can itself reopen the task. Do not propagate stale completion.
    # Both done and cancelled are terminal: a cancelled dependency must release
    # its dependents too (gptme/gptme-contrib#3905).
    if _current_state(path) in ("done", "cancelled"):
        auto_unblock_with_fan_in([completed.id], tasks, tasks_dir)


def _current_state(path: Path) -> str | None:
    try:
        value = frontmatter.load(path).metadata.get("state")
        return value if isinstance(value, str) else None
    except OSError:
        return None
