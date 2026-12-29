"""ATIF v1.7 export adapter for gptme-sessions.

Converts a cross-harness SessionTranscript into the Agent Trajectory
Interchange Format (ATIF) v1.7 used by Pier and cross-harness RL pipelines
(DeepSWE, Terminal-Bench).

Schema reference: https://github.com/pier-ai/pier (commit 0c802fc, datacurve-pier 0.3.1)
See also: the `benchmark/pier-gptme/` offline smoke for a raw-message reference
implementation of the same grouping and linking rules.

## Conversion limits

- Tool call grouping: consecutive tool-call NormalizedMessages from the same
  assistant turn are merged onto one ATIF step. Text + tools from the same turn
  are merged when the text comes immediately before the tool calls. A call that
  follows a tool result starts a new step: the model sees a result only in its
  next turn. Fragments of one source record (``usage_carried``) stay together,
  because a harness can log a result before the rest of the turn.
- Call ID linking: tool_call_id is authoritative; duplicate call IDs raise
  ValueError rather than guessing which invocation owns a result. Unlinked
  results attach to the latest tool-owning step, or the latest text step if
  no call has opened a window. Explicit results and user/system boundaries
  close the window; a new tool call reopens it.
- Metrics: populated from ``NormalizedMessage.usage`` when available. gptme
  sessions carry per-message usage (input_tokens/output_tokens) in record
  ``metadata.usage``; ``_normalize_gptme()`` extracts it. Claude Code, Codex,
  and other harnesses may not populate it. extra_agent_fields only enriches
  the agent block.
- Images, attachment payloads, subagent trees, and reasoning deltas are omitted.
- An empty-message agent step is valid per ATIF when it carries tool_calls.
- gptme tool calls are parsed out of message content by
  ``_normalize_gptme()``: native ``@tool(call_id): {json}`` (call IDs kept and
  linked), markdown fenced blocks, and both XML forms. Native syntax quoted
  inside a plain fenced block is example text and is not parsed. Tool results
  become ``role="tool_result"`` and link by the record's ``call_id``; a result
  with no call ID stays unlinked rather than guessed.
- What remains unparsed from gptme content: subagent trees and attachment
  payloads (see above). Use the raw-message converter in
  ``benchmark/pier-gptme/`` only if you need its harness-specific behaviour;
  this path no longer loses tool structure.
"""

from __future__ import annotations

import json
from typing import Any

from .transcript import SessionTranscript


def _accumulate_metrics(step: dict[str, Any], usage: dict[str, Any]) -> None:
    """Merge per-message token counts into the step-level metrics block.

    Field names follow ATIF v1.7 ``Metrics`` (``prompt_tokens``,
    ``completion_tokens``, ``cached_tokens``, ``cost_usd``); the model is
    ``extra="forbid"``, so harness-native names like ``input_tokens`` would
    make the whole trajectory fail ``Trajectory.model_validate``.

    gptme reports ``input_tokens`` *excluding* cache reads, while ATIF defines
    ``prompt_tokens`` as the total including cached and non-cached. Cache
    counters are therefore folded into ``prompt_tokens`` and also reported
    separately as ``cached_tokens``. Absent keys stay absent — missing usage is
    unknown, not zero.
    """
    cur = step.get("metrics", {})

    def _num(key: str) -> int:
        return int(cur.get(key) or 0)

    prompt = _num("prompt_tokens") + int(usage.get("input_tokens") or 0)
    prompt += int(usage.get("cache_read_tokens") or 0)
    prompt += int(usage.get("cache_creation_tokens") or 0)
    completion = _num("completion_tokens") + int(usage.get("output_tokens") or 0)
    cached = _num("cached_tokens") + int(usage.get("cache_read_tokens") or 0)

    metrics: dict[str, Any] = {}
    if prompt:
        metrics["prompt_tokens"] = prompt
    if completion:
        metrics["completion_tokens"] = completion
    if cached:
        metrics["cached_tokens"] = cached
    cost = usage.get("cost")
    if cost is None:
        cost = usage.get("cost_usd")
    if cost is not None:
        metrics["cost_usd"] = float(cur.get("cost_usd") or 0.0) + float(cost)
    if metrics:
        step["metrics"] = metrics


def _changes_model(step_model: str | None, message_model: str | None, has_calls: bool) -> bool:
    """Whether a message was written by another model than its open step.

    A message with no model after a modelled step is a change too: the step's
    model is not recorded for it (a command the user ran), so it must not join.
    So is a modelled message after calls that carry no model: the model did not
    make those calls.
    """
    if step_model:
        return step_model != message_model
    return has_calls and bool(message_model)


def _new_agent_step(step_id: int, content: str, timestamp: str | None) -> dict[str, Any]:
    step: dict[str, Any] = {"step_id": step_id, "source": "agent", "message": content}
    if timestamp:
        step["timestamp"] = timestamp
    return step


def session_transcript_to_atif(
    transcript: SessionTranscript,
    *,
    notes: str | None = None,
    extra_agent_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert a SessionTranscript to an ATIF v1.7 dict.

    Parameters
    ----------
    transcript:
        Normalized cross-harness transcript from ``read_transcript()``.
    notes:
        Optional human-readable annotation appended to the ATIF envelope.
    extra_agent_fields:
        Optional extra fields merged into the ``agent`` block (e.g.
        ``{"tool_format": "native"}`` for harness-specific metadata).

    Returns
    -------
    dict
        ATIF v1.7 envelope ready for ``json.dumps``.

    Raises
    ------
    ValueError
        Two tool invocations share a source call ID, making result ownership
        ambiguous. Source IDs must be unique within the transcript.
    """
    steps: list[dict[str, Any]] = []
    # Reserve source IDs so generated IDs cannot collide with a later call.
    source_call_ids = {msg.tool_call_id for msg in transcript.messages if msg.tool_call_id}
    # Maps tool_call_id → the ATIF step dict that owns that call.
    call_steps: dict[str, dict[str, Any]] = {}
    # The step (pending or already emitted) that accepts the next unlinked tool
    # result. Cleared by an explicit call-ID result or a user/system boundary.
    # Using a dedicated pointer rather than (pending or active_action) prevents
    # a post-explicit-result unlinked message from accidentally landing on the
    # still-pending step.
    implicit_target: dict[str, Any] | None = None
    # Accumulator for the current agent turn (text + tool calls).
    pending: dict[str, Any] | None = None
    # A tool result came in after the pending step was opened.
    pending_has_result = False

    def _flush_pending() -> None:
        nonlocal pending
        if pending is None:
            return
        steps.append(pending)
        pending = None

    def _new_pending(
        content: str, timestamp: str | None, *, update_implicit: bool = True
    ) -> dict[str, Any]:
        nonlocal implicit_target, pending_has_result
        pending_has_result = False
        step = _new_agent_step(len(steps) + 1, content, timestamp)
        if update_implicit:
            implicit_target = step
        return step

    last_reply_id: str | None = None
    for msg in transcript.messages:
        role = msg.role
        same_reply = msg.reply_id is not None and msg.reply_id == last_reply_id
        reply_changed = msg.reply_id is not None and last_reply_id is not None and not same_reply
        if role == "assistant":
            last_reply_id = msg.reply_id
        elif role != "tool_result":
            last_reply_id = None
        if (
            role == "assistant"
            and pending
            and (
                reply_changed
                or _changes_model(
                    pending.get("model_name"), msg.model, bool(pending.get("tool_calls"))
                )
            )
        ):
            # Known replies stay separate even before either call has a result.
            _flush_pending()

        # ---- Tool result -----------------------------------------------
        if role == "tool_result":
            pending_has_result = True
            call_id = msg.tool_call_id
            # Explicit call-ID → look up the registered step.
            # No call-ID → use the implicit target (cleared by prior explicit result).
            target = call_steps.get(call_id) if call_id else implicit_target
            if target is None:
                # No owning step: skip silently (unrecorded call).
                continue
            result: dict[str, Any] = {
                "content": msg.tool_result if msg.tool_result is not None else msg.content,
                "extra": {"harness_role": "tool_result"},
            }
            if call_id:
                result["source_call_id"] = call_id
            if msg.timestamp:
                result["extra"]["timestamp"] = msg.timestamp
            if msg.is_error:
                result["extra"]["is_error"] = True
            target.setdefault("observation", {"results": []})["results"].append(result)
            # An explicit call-ID result closes the implicit window; later
            # explicitly-identified results still resolve by their own ID.
            if call_id:
                implicit_target = None
            continue

        # ---- Tool-call assistant message --------------------------------
        if role == "assistant" and msg.tool_name:
            if pending_has_result and not (same_reply if msg.reply_id else msg.usage_carried):
                _flush_pending()
            if pending is None:
                # Start a new agent turn. Native tool-call formats emit the
                # assistant text and the call in one message, so seed the step
                # with that text instead of discarding it.
                pending = _new_pending(msg.content or "", msg.timestamp)
            elif msg.content:
                # Pending step exists (from an earlier text part of this turn);
                # keep the text carried by the tool-call message too.
                pending["message"] = (
                    f"{pending['message']}\n\n{msg.content}" if pending["message"] else msg.content
                )
            # This flag describes reasoning-only steps, not mixed replies.
            pending.get("extra", {}).pop("is_reasoning", None)
            identifier = msg.tool_call_id
            if not identifier:
                suffix = len(pending.get("tool_calls", [])) + 1
                identifier = f"norm-{pending['step_id']}-{suffix}"
                while identifier in source_call_ids or identifier in call_steps:
                    suffix += 1
                    identifier = f"norm-{pending['step_id']}-{suffix}"
            if identifier in call_steps:
                raise ValueError(f"Duplicate tool_call_id: {identifier}")
            call_steps[identifier] = pending
            pending.setdefault("tool_calls", []).append(
                {
                    "tool_call_id": identifier,
                    "function_name": msg.tool_name,
                    "arguments": msg.tool_input or {},
                }
            )
            if msg.usage:
                _accumulate_metrics(pending, msg.usage)
            if msg.model:
                pending["model_name"] = msg.model
            # A new call opens its own implicit result window, even when text
            # or an explicitly linked result previously changed the target.
            implicit_target = pending
            continue

        # ---- Plain text assistant message -------------------------------
        if role == "assistant":
            previous_pending = pending
            pending_was_empty = pending is None or (
                not pending["message"] and not pending.get("tool_calls")
            )
            if pending is not None and same_reply:
                # A continuing reply can emit text/reasoning after a tool result.
                pending["message"] = (pending["message"] + "\n" + msg.content).strip()
            elif pending is not None and not pending.get("tool_calls"):
                # No tool calls yet: set the text on the pending step rather
                # than emitting a new one (merges text + subsequent tool calls).
                if not pending["message"]:
                    pending["message"] = msg.content
                    if msg.timestamp and not pending.get("timestamp"):
                        pending["timestamp"] = msg.timestamp
                else:
                    # Second text message before any tool call — flush and restart.
                    # Preserve an earlier tool-owning target across text-only steps.
                    _flush_pending()
                    pending = _new_pending(
                        msg.content,
                        msg.timestamp,
                        update_implicit=implicit_target is None
                        or not implicit_target.get("tool_calls"),
                    )
            elif pending is not None and pending.get("tool_calls"):
                # Tool calls already accumulated: flush, then start a new text step.
                # Do NOT update implicit_target: unlinked results for calls in the
                # flushed step must still attach to it, not to this text-only step.
                _flush_pending()
                pending = _new_pending(msg.content, msg.timestamp, update_implicit=False)
            else:
                # Also reached after a model-change flush: keep a tool step that
                # still owns ID-less results.
                pending = _new_pending(
                    msg.content,
                    msg.timestamp,
                    update_implicit=implicit_target is None
                    or not implicit_target.get("tool_calls"),
                )
            if msg.is_reasoning and (pending is not previous_pending or pending_was_empty):
                pending.setdefault("extra", {})["is_reasoning"] = True
            elif not msg.is_reasoning:
                pending.get("extra", {}).pop("is_reasoning", None)
            if msg.usage:
                _accumulate_metrics(pending, msg.usage)
            if msg.model:
                pending["model_name"] = msg.model
            continue

        # ---- User / system messages ------------------------------------
        # Flush any pending agent turn, close the implicit window.
        _flush_pending()
        implicit_target = None

        source = "user" if role == "user" else "system"
        step: dict[str, Any] = {
            "step_id": len(steps) + 1,
            "source": source,
            "message": msg.content,
        }
        if msg.timestamp:
            step["timestamp"] = msg.timestamp
        steps.append(step)

    # Flush any pending agent turn at end of transcript.
    _flush_pending()

    # ATIF v1.7 `Agent` requires both `name` and `version`, and keeps the LLM
    # identity in `model_name`. Putting the model string in `version` (the old
    # behaviour) both dropped the model field and made consumers comparing
    # agent versions see a model id. `version` is the harness version, which a
    # transcript does not always carry; callers pass it via extra_agent_fields
    # (e.g. {"version": "0.35.1"}), otherwise "unknown" keeps the envelope valid.
    agent: dict[str, Any] = {"name": transcript.harness or "unknown", "version": "unknown"}
    if transcript.model:
        agent["model_name"] = transcript.model
    if extra_agent_fields:
        agent.update(extra_agent_fields)

    envelope: dict[str, Any] = {
        "schema_version": "ATIF-v1.7",
        "session_id": transcript.session_id,
        "agent": agent,
        "steps": steps,
    }
    if notes:
        envelope["notes"] = notes
    return envelope


def transcript_to_atif_json(
    transcript: SessionTranscript,
    *,
    indent: int | None = 2,
    **kwargs: Any,
) -> str:
    """Serialize a SessionTranscript to an ATIF v1.7 JSON string."""
    return json.dumps(
        session_transcript_to_atif(transcript, **kwargs),
        indent=indent,
        default=str,
    )


# ---------------------------------------------------------------------------
# ATIF v2.0 export (official atif.v2 models)
# ---------------------------------------------------------------------------

_GPTME_EXTENSION_NS = "org.gptme.sessions"


def _import_atif_v2() -> tuple[Any, Any]:
    """Lazily import ``atif`` and ``atif.v2`` so Python 3.10/3.11 readers stay unaffected."""
    try:
        import atif  # type: ignore[import-not-found]
        import atif.v2 as atif_v2  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "ATIF v2 export requires the optional 'atif' package (Python >=3.12): "
            "install with `pip install 'gptme-sessions[atif]'`."
        ) from exc
    return atif, atif_v2


def _accumulate_v2_metrics(cur: dict[str, Any], usage: dict[str, Any]) -> None:
    """Merge per-message token counts into an ATIF v2 ``StepMetrics`` dict.

    ATIF v2 ``input_tokens`` is inclusive of cache reads and cache writes, while
    gptme/Claude/Antigravity counters report uncached ``input_tokens`` separately.
    Cache counters are folded into ``input_tokens`` exactly once and also kept in
    ``cache_read_tokens`` / ``cache_write_tokens``. Unknown costs stay absent
    (never fabricated as 0.0).
    """
    cache_write = usage.get("cache_creation_tokens")
    if cache_write is None:
        cache_write = usage.get("cache_write_tokens")
    parts = (usage.get("input_tokens"), usage.get("cache_read_tokens"), cache_write)
    counts = {
        "input_tokens": sum(int(p) for p in parts if p is not None)
        if any(p is not None for p in parts)
        else None,
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": usage.get("cache_read_tokens"),
        "cache_write_tokens": cache_write,
        "reasoning_tokens": usage.get("reasoning_tokens"),
    }
    # A recorded zero is kept; a counter the harness did not report stays absent.
    for key, count in counts.items():
        if count is not None:
            cur[key] = int(cur.get(key) or 0) + int(count)

    cost = usage.get("cost")
    if cost is None:
        cost = usage.get("cost_usd")
    if cost is None:
        cur["_cost_incomplete"] = True
        cur.pop("cost_usd", None)
    elif not cur.get("_cost_incomplete"):
        cur["cost_usd"] = float(cur.get("cost_usd") or 0.0) + float(cost)


# Harness words for why the context was compacted -> ATIF ``CompactionTrigger``.
_COMPACTION_TRIGGERS = {"auto": "limit"}


def _compaction_v2(info: dict[str, Any]) -> dict[str, Any]:
    """Map a message's ``compaction`` annotation to ATIF ``CompactionInfo``.

    A summary that is its own message stays in the step's content only.
    """
    out: dict[str, Any] = {"boundary": "replace"}
    trigger = info.get("trigger")
    if trigger:
        out["trigger"] = _COMPACTION_TRIGGERS.get(trigger, trigger)
    for key in ("tokens_before", "tokens_after", "summary"):
        if info.get(key) is not None:
            out[key] = info[key]
    return out


def _normalizer_view(action: Any) -> Any:
    """The action as the ATIF normalizer should read it.

    A gptme call written as a fenced ``shell`` block records its command as
    ``content`` (``_block_input``), a key the normalizer does not read as a
    command. Its copy gets ``command`` too; the recorded arguments stay as they are.
    """
    args = action.arguments
    if (
        action.name == "shell"
        and isinstance(args, dict)
        and "command" not in args
        and isinstance(args.get("content"), str)
    ):
        return action.model_copy(update={"arguments": {**args, "command": args["content"]}})
    return action


def session_transcript_to_atif_v2(
    transcript: SessionTranscript,
    *,
    notes: str | None = None,
    extra_agent_fields: dict[str, Any] | None = None,
    trajectory_id: str | None = None,
) -> Any:
    """Convert a ``SessionTranscript`` to an official ``atif.v2.AtifTrajectoriesDocument``.

    Preserves the turn-grouping and call-ID linking contract of
    ``session_transcript_to_atif()``, while using official ATIF v2.0 models
    (first-class reasoning parts, ``actions[]``, cache-inclusive ``StepMetrics``,
    and reverse-DNS ``extensions``). One grouping difference: a reasoning message
    joins the text that follows it in one step, as a ``reasoning`` content part.

    Raises
    ------
    ImportError
        When the optional ``atif`` package (Python >=3.12) is not installed.
    ValueError
        Two tool invocations share a source call ID.
    """
    _, v2 = _import_atif_v2()
    from atif.normalization import BuiltinActionNormalizer  # type: ignore[import-not-found]

    raw_steps: list[dict[str, Any]] = []
    source_call_ids = {msg.tool_call_id for msg in transcript.messages if msg.tool_call_id}
    # Calls that some result names by ID; an ID-less result is never theirs.
    answered_ids = {
        msg.tool_call_id
        for msg in transcript.messages
        if msg.role == "tool_result" and msg.tool_call_id
    }
    # Maps action_id -> action dict (mutated in place as tool results arrive).
    action_by_id: dict[str, dict[str, Any]] = {}
    # Step dict that accepts the next unlinked tool_result.
    implicit_target: dict[str, Any] | None = None
    # Pending agent step accumulator.
    pending: dict[str, Any] | None = None
    # A tool result came in after the pending step was opened.
    pending_has_result = False

    def _flush_pending() -> None:
        nonlocal pending
        if pending is None:
            return
        raw_steps.append(pending)
        pending = None

    def _new_step(source: str, timestamp: str | None) -> dict[str, Any]:
        step: dict[str, Any] = {
            "step_id": len(raw_steps) + 1,
            "source": source,
            "content": [],
            "actions": [],
            "metrics": {},
            "extensions": {},
        }
        if timestamp:
            step["start_time"] = timestamp
        return step

    def _new_pending(timestamp: str | None, *, update_implicit: bool = True) -> dict[str, Any]:
        nonlocal implicit_target, pending_has_result
        pending_has_result = False
        step = _new_step("agent", timestamp)
        if update_implicit:
            implicit_target = step
        return step

    def _append_output(
        action: dict[str, Any], text: str, *, is_error: bool, ts: str | None
    ) -> None:
        action.setdefault("output", []).append({"type": "text", "text": text})
        if is_error:
            action["errored"] = True
            action["error"] = {"message": text}
        if ts:
            action["end_time"] = ts

    def _set_approval(action: dict[str, Any], msg: Any) -> None:
        # ATIF requires both; a decision with no known authority is not guessed.
        if msg.approval and {"decision", "authority"} <= msg.approval.keys():
            action["approval"] = dict(msg.approval)

    # Results with no owning step (truncated log start, or after a user/system turn).
    orphan_observations: list[dict[str, Any]] = []

    def _record_unlinked(step: dict[str, Any] | None, msg: Any, text: str) -> None:
        obs_entry: dict[str, Any] = {"content": text}
        if msg.timestamp:
            obs_entry["timestamp"] = msg.timestamp
        if msg.is_error:
            obs_entry["is_error"] = True
        if step is None:
            orphan_observations.append(obs_entry)
            return
        step["extensions"].setdefault(_GPTME_EXTENSION_NS, {}).setdefault(
            "unlinked_observations", []
        ).append(obs_entry)

    last_reply_id: str | None = None
    for msg in transcript.messages:
        role = msg.role
        same_reply = msg.reply_id is not None and msg.reply_id == last_reply_id
        reply_changed = msg.reply_id is not None and last_reply_id is not None and not same_reply
        if role == "assistant":
            last_reply_id = msg.reply_id
        elif role != "tool_result":
            last_reply_id = None

        compaction = msg.compaction or {}
        boundaries = list(compaction.get("earlier", []))
        if msg.compaction is not None and not compaction.get("is_summary"):
            boundaries.append(compaction)
        for info in boundaries:
            # Nothing in the transcript stands for this compaction: give it a step.
            _flush_pending()
            implicit_target = None
            boundary = _new_step("system", msg.timestamp)
            boundary["compaction"] = _compaction_v2(info)
            raw_steps.append(boundary)
        if (
            role == "assistant"
            and pending
            and (
                reply_changed
                or _changes_model(pending.get("model"), msg.model, bool(pending["actions"]))
            )
        ):
            # Known replies stay separate even before either call has a result.
            _flush_pending()

        # ---- Tool result -----------------------------------------------
        if role == "tool_result":
            pending_has_result = True
            call_id = msg.tool_call_id
            result_text = msg.tool_result if msg.tool_result is not None else msg.content
            if call_id:
                action = action_by_id.get(call_id)
                if action is not None:
                    _append_output(
                        action, result_text, is_error=bool(msg.is_error), ts=msg.timestamp
                    )
                    _set_approval(action, msg)
                else:
                    # The call was never parsed or fell outside a truncated log window.
                    _record_unlinked(implicit_target, msg, result_text)
                continue

            # ID-less results follow call order over the calls no result names by ID.
            # When calls with and without an ID are both open, the owner is unknown:
            # keep the result as an observation instead of guessing. The same goes
            # for a result with no open call left.
            if implicit_target is None:
                _record_unlinked(None, msg, result_text)
                continue
            unanswered = [
                a
                for a in implicit_target["actions"]
                if "output" not in a and a["action_id"] not in answered_ids
            ]
            if len({a["action_id"] in source_call_ids for a in unanswered}) == 1:
                _append_output(
                    unanswered[0],
                    result_text,
                    is_error=bool(msg.is_error),
                    ts=msg.timestamp,
                )
                _set_approval(unanswered[0], msg)
            else:
                _record_unlinked(implicit_target, msg, result_text)
            continue

        # ---- Tool-call assistant message --------------------------------
        if role == "assistant" and msg.tool_name:
            if pending_has_result and not (same_reply if msg.reply_id else msg.usage_carried):
                _flush_pending()
            if pending is None:
                pending = _new_pending(msg.timestamp)
            if msg.content:
                pending["content"].append({"type": "text", "text": msg.content})

            identifier = msg.tool_call_id
            if not identifier:
                suffix = len(pending["actions"]) + 1
                identifier = f"norm-{pending['step_id']}-{suffix}"
                while identifier in source_call_ids or identifier in action_by_id:
                    suffix += 1
                    identifier = f"norm-{pending['step_id']}-{suffix}"
            if identifier in action_by_id:
                raise ValueError(f"Duplicate tool_call_id: {identifier}")

            action_dict: dict[str, Any] = {
                "action_id": identifier,
                "type": "tool",
                "name": msg.tool_name,
                "arguments": msg.tool_input or {},
            }
            if msg.timestamp:
                action_dict["start_time"] = msg.timestamp
            action_by_id[identifier] = action_dict
            pending["actions"].append(action_dict)

            if not msg.usage_carried:
                _accumulate_v2_metrics(pending["metrics"], msg.usage or {})
            if msg.model:
                pending["model"] = msg.model
            implicit_target = pending
            continue

        # ---- Plain text / reasoning assistant message -------------------
        if role == "assistant":
            if pending is not None and pending["actions"] and not same_reply:
                # Tool calls already accumulated: flush and start a new text step
                # without stealing implicit_target from the flushed tool step.
                _flush_pending()
                pending = _new_pending(msg.timestamp, update_implicit=False)
            elif (
                pending is not None
                and not same_reply
                and any(p["type"] == "text" for p in pending["content"])
            ):
                # A message after finished text is its own step, as in v1.7. Keep an
                # earlier tool step as the target of ID-less results.
                _flush_pending()
                pending = _new_pending(
                    msg.timestamp,
                    update_implicit=implicit_target is None or not implicit_target["actions"],
                )
            elif pending is None:
                # Also reached after a model-change flush: keep a tool step that
                # still owns ID-less results.
                pending = _new_pending(
                    msg.timestamp,
                    update_implicit=implicit_target is None or not implicit_target["actions"],
                )
            elif msg.timestamp and "start_time" not in pending:
                pending["start_time"] = msg.timestamp

            if msg.is_reasoning:
                if msg.content:
                    pending["content"].append(
                        {"type": "reasoning", "reasoning": {"text": msg.content}}
                    )
            elif msg.content:
                pending["content"].append({"type": "text", "text": msg.content})

            if not msg.usage_carried:
                _accumulate_v2_metrics(pending["metrics"], msg.usage or {})
            if msg.model:
                pending["model"] = msg.model
            continue

        # ---- User / system messages ------------------------------------
        _flush_pending()
        implicit_target = None

        source = "user" if role == "user" else "system"
        step_dict = _new_step(source, msg.timestamp)
        if msg.content:
            step_dict["content"].append({"type": "text", "text": msg.content})
        if msg.compaction is not None and msg.compaction.get("is_summary"):
            step_dict["compaction"] = _compaction_v2(msg.compaction)
        if msg.usage:
            # Writing a compaction summary is a billed model call.
            _accumulate_v2_metrics(step_dict["metrics"], msg.usage)
        raw_steps.append(step_dict)

    _flush_pending()

    # Build official v2 Step models and roll up FinalMetrics.
    steps = []
    totals: dict[str, int] = {}
    tot_cost: float | None = None
    cost_complete = True
    has_any_metrics = False
    normalizer = BuiltinActionNormalizer()

    for rs in raw_steps:
        step_kwargs: dict[str, Any] = {
            "step_id": rs["step_id"],
            "source": rs["source"],
        }
        if rs.get("start_time"):
            step_kwargs["start_time"] = rs["start_time"]
        if rs["content"]:
            step_kwargs["content"] = [v2.ContentPart.model_validate(c) for c in rs["content"]]
        if rs["actions"]:
            actions = [v2.Action.model_validate(a) for a in rs["actions"]]
            for action in actions:
                # Derived from name and arguments, which stay as recorded.
                action.canonical = normalizer.normalize(_normalizer_view(action))
            step_kwargs["actions"] = actions
        if rs.get("model"):
            step_kwargs["model"] = v2.ModelMetadata(name=rs["model"])
        if rs.get("compaction"):
            step_kwargs["compaction"] = v2.CompactionInfo(**rs["compaction"])
        if rs["metrics"]:
            m = dict(rs["metrics"])
            if m.pop("_cost_incomplete", False) or "cost_usd" not in m:
                cost_complete = False
            has_any_metrics = has_any_metrics or bool(m)
            for key, count in m.items():
                if key.endswith("_tokens"):
                    totals[key] = totals.get(key, 0) + count
            if "cost_usd" in m:
                tot_cost = (tot_cost or 0.0) + float(m["cost_usd"])
            if m:
                step_kwargs["metrics"] = v2.StepMetrics.model_validate(m)
        if rs["extensions"]:
            step_kwargs["extensions"] = rs["extensions"]
        steps.append(v2.Step(**step_kwargs))

    agent_extra = dict(extra_agent_fields or {})
    agent_version = str(agent_extra.pop("version", "unknown"))
    model_name = agent_extra.pop("model_name", None) or transcript.model
    agent_kwargs: dict[str, Any] = {
        "name": transcript.harness or "unknown",
        "version": agent_version,
    }
    if model_name:
        agent_kwargs["model"] = v2.ModelMetadata(name=str(model_name))
    if agent_extra:
        agent_kwargs["extensions"] = {_GPTME_EXTENSION_NS: agent_extra}

    traj_kwargs: dict[str, Any] = {
        "agent": v2.AgentMetadata(**agent_kwargs),
        "step_count": len(steps),
    }
    if notes:
        traj_kwargs["notes"] = notes
    if has_any_metrics:
        fm_kwargs: dict[str, Any] = {"total_steps": len(steps)}
        fm_kwargs.update({f"total_{key}": count for key, count in totals.items()})
        if cost_complete and tot_cost is not None:
            fm_kwargs["total_cost_usd"] = tot_cost
        traj_kwargs["final_metrics"] = v2.FinalMetrics(**fm_kwargs)

    if transcript.parent_session_id:
        traj_kwargs["parent_trajectory_id"] = transcript.parent_session_id
        traj_kwargs["parent_reason"] = transcript.parent_reason

    # No trajectory_path: it names the user and folders, and exports get shared.
    traj_ext: dict[str, Any] = {}
    if transcript.harness:
        traj_ext["harness"] = transcript.harness
    if orphan_observations:
        traj_ext["unlinked_observations"] = orphan_observations
    if traj_ext:
        traj_kwargs["extensions"] = {_GPTME_EXTENSION_NS: traj_ext}

    session_id = transcript.session_id or "unknown"
    traj_id = trajectory_id or session_id

    return v2.AtifTrajectoriesDocument(
        meta=v2.DocumentMeta(schema_version="ATIF-v2.0", document_type="trajectories"),
        trajectories=[
            v2.TrajectoryWithSteps(
                session_id=session_id,
                trajectory_id=traj_id,
                trajectory=v2.Trajectory(**traj_kwargs),
                steps=steps,
            )
        ],
    )


def transcript_to_atif_v2_ndjson(
    transcript: SessionTranscript,
    **kwargs: Any,
) -> str:
    """Serialize a ``SessionTranscript`` to an ATIF v2.0 NDJSON string."""
    atif, _ = _import_atif_v2()
    doc = session_transcript_to_atif_v2(transcript, **kwargs)
    return str(atif.dumps(doc).decode("utf-8"))


def atif_v2_to_v1_dict(
    doc: Any,
    *,
    trajectory_id: str | None = None,
) -> dict[str, Any]:
    """Downgrade a single-root ATIF v2 document to a v1.7 dict via ``atif.downgrade_to_v1``.

    Enforces an explicit single-root contract rather than silently indexing ``[0]``.
    """
    atif, _ = _import_atif_v2()
    v1_list = atif.downgrade_to_v1(doc, trajectory_id=trajectory_id)
    if len(v1_list) != 1:
        raise ValueError(
            f"Expected exactly 1 downgraded v1 trajectory, got {len(v1_list)}; "
            "pass trajectory_id explicitly for multi-trajectory documents."
        )
    result: dict[str, Any] = v1_list[0].model_dump(mode="json", exclude_none=True)
    return result
