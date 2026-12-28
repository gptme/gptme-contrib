"""
Claude Code backend for journal summarization.

Uses the `claude -p` CLI to generate summaries instead of regex-based extraction.
This provides better quality summaries and saves tokens in the main gptme session.
"""

import json
import logging
import re
import shlex
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gptme_activity_summary.gptme_backend import call_gptme
from gptme_activity_summary.traces import create_trace_dir

logger = logging.getLogger(__name__)

# Retry configuration for empty CC responses (nesting detection, transient failures)
_MAX_RETRIES = 3
_RETRY_DELAY_S = 5
# The subscription fallback handles much larger prompts than ordinary Claude
# calls. A 391 KiB daily summary took 259 seconds on this route after exceeding
# 180 seconds under load. Keep a separate
# floor so a caller's shorter Claude timeout does not starve the fallback.
_GPTME_FALLBACK_TIMEOUT_S = 360

# Prompt size bounds. A fanout day can produce hundreds of journal entries
# (journal/2026-11-24: 600 files / 2.4 MB), which pushed the daily prompt past
# the 1M-token ceiling and failed every run with "prompt is too long". Bound the
# combined entry text and the reference context so the prompt stays well under
# the window regardless of journal volume.
# ~600k chars is ~150k tokens, leaving ample headroom for the prompt template.
DAILY_ENTRY_CHAR_BUDGET = 600_000
DAILY_CONTEXT_CHAR_BUDGET = 200_000


def _truncation_marker(omitted: int, total: int) -> str:
    return (
        f"\n\n[... truncated: {omitted:,} of {total:,} characters omitted "
        f"from this entry to fit the summary prompt budget ...]"
    )


# Upper bound on a marker's length (12-digit counts), reserved from the share so
# the bounded output never exceeds the budget because of marker text.
_MARKER_RESERVE = len(_truncation_marker(10**12, 10**12))

# How each entry is rendered into the daily prompt. Shared with
# ``summarize_daily_with_cc`` so the budget accounting cannot drift from the
# actual join: the header and separator count against the budget too.
_ENTRY_HEADER_TEMPLATE = "### Entry: {name}\n\n"
_ENTRY_SEPARATOR = "\n\n---\n\n"


def _entry_overhead(path: Path) -> int:
    """Rendered characters an entry costs beyond its own content."""
    return len(_ENTRY_HEADER_TEMPLATE.format(name=path.name)) + len(_ENTRY_SEPARATOR)


# Upper bound on the aggregate marker emitted when entries have to be omitted.
_AGGREGATE_MARKER_RESERVE = len(
    f"\n\n[... {10**6:,} entries, {10**12:,} characters omitted "
    f"from this summary prompt budget ...]"
)


def _bound_text(text: str, budget: int, label: str) -> str:
    """Truncate ``text`` to at most ``budget`` characters with a marker."""
    if len(text) <= budget:
        return text
    logger.warning(
        "%s is %d chars; truncating to %d to keep the prompt bounded",
        label,
        len(text),
        budget,
    )
    keep = max(0, budget - _MARKER_RESERVE)
    marker = _truncation_marker(len(text) - keep, len(text))
    if len(marker) > budget - keep:
        # Budget is smaller than a meaningful marker. Truncate plainly rather
        # than emit a clipped marker fragment that misstates what was omitted.
        return text[:budget]
    return text[:keep] + marker


def _bound_entries(entries: list[tuple[Path, str]], budget: int) -> list[tuple[Path, str]]:
    """Bound the rendered combined entry text to at most ``budget`` characters.

    The budget covers the rendered size — the ``### Entry:`` header and the
    separator count too, not just the journal text — so the assembled prompt
    stays under the ceiling however many entries the day produced.

    Short entries are kept whole; leftover budget is redistributed across the
    remaining (oversized) entries so no capacity is wasted. Every oversized
    entry keeps its head — which carries the heading, outcome and category —
    followed by an explicit truncation marker, so the model knows the content
    is partial rather than silently missing.

    The per-entry share can shrink below the marker length when the entry count
    is very large (``budget / _MARKER_RESERVE`` entries, ~5k at 600k). No
    per-entry representation fits then: whole entries are kept greedily and the
    remainder is omitted from the returned list, accounted for by one aggregate
    marker. Omitting them is deliberate — returning an empty body would read as
    a journal entry that genuinely had nothing in it.
    """
    overhead = [_entry_overhead(path) for path, _ in entries]
    max_overhead = max(overhead, default=0)
    total = sum(len(content) + oh for (_, content), oh in zip(entries, overhead))
    if total <= budget:
        return entries

    bounded: dict[int, str] = {}
    remaining = list(range(len(entries)))
    # Set aside room for the aggregate marker, and for the header of the entry
    # carrying it, before handing out any budget. Both the short-entry pass and
    # the greedy pass below would otherwise be free to spend it.
    remaining_budget = budget - _AGGREGATE_MARKER_RESERVE - max_overhead
    while remaining:
        share = remaining_budget // len(remaining)
        small = [i for i in remaining if len(entries[i][1]) + overhead[i] <= share]
        if small:
            for i in small:
                bounded[i] = entries[i][1]
                remaining_budget -= len(entries[i][1]) + overhead[i]
                remaining.remove(i)
            continue
        if share - max_overhead > _MARKER_RESERVE:
            keep = share - max_overhead - _MARKER_RESERVE
            for i in remaining:
                content = entries[i][1]
                bounded[i] = content[:keep] + _truncation_marker(len(content) - keep, len(content))
        else:
            # Degenerate: not even a truncation marker fits an equal share.
            # Keep whole entries greedily while they fit, then account for the
            # omitted tail with one aggregate marker in the room set aside above.
            dropped: list[int] = []
            for i in remaining:
                content = entries[i][1]
                if len(content) + overhead[i] <= remaining_budget:
                    bounded[i] = content
                    remaining_budget -= len(content) + overhead[i]
                else:
                    dropped.append(i)
            # A negative balance means the budget cannot even hold the marker:
            # emit nothing rather than a clipped fragment.
            if dropped and remaining_budget >= 0:
                omitted_chars = sum(len(entries[i][1]) for i in dropped)
                bounded[dropped[0]] = (
                    f"\n\n[... {len(dropped):,} entries, {omitted_chars:,} characters "
                    f"omitted from this summary prompt budget ...]"
                )
        break

    bounded_entries = [(entries[i][0], bounded[i]) for i in range(len(entries)) if i in bounded]
    logger.warning(
        "Daily entries total %d chars; bounded to %d (budget %d)",
        total,
        sum(len(content) + _entry_overhead(path) for path, content in bounded_entries),
        budget,
    )
    return bounded_entries


# Truly permanent subscription failures — quota resets require waiting until
# the next billing period; org blocks require admin action. Retrying the same
# slot is futile. Keep prefixes narrow so transient errors use the normal retry path.
_PERMANENT_SUBSCRIPTION_FAILURE_MARKERS = (
    "you've hit your weekly limit",
    "you've reached your fable limit",
    "your organization has disabled claude subscription access",
    "claude code can't use your claude subscription",
)

# OAuth session expiry is distinct from permanent failures: the session CAN be
# refreshed via /login. In automated contexts that cannot re-authenticate
# interactively, retrying the same slot is still futile — but the distinction
# is preserved so callers that can trigger re-auth may catch
# ClaudeAuthExpiredError specifically rather than being forced into the
# ClaudeQuotaExhaustedError path.
_AUTH_FAILURE_MARKERS = ("failed to authenticate: oauth session expired",)

# Combined set used for skip-retry detection.
_ALL_SKIP_RETRY_MARKERS = _PERMANENT_SUBSCRIPTION_FAILURE_MARKERS + _AUTH_FAILURE_MARKERS

# Every structured summary produced by this module has one of these narrative
# fields. Requiring one prevents a JSON-shaped provider error from being treated
# as a successful summary and silently filled out with empty defaults.
_SUMMARY_NARRATIVE_KEYS = ("narrative", "month_narrative")


class ClaudeQuotaExhaustedError(subprocess.CalledProcessError):
    """The active Claude Code slot has a permanent subscription failure.

    Raised immediately (without the usual retry loop) when ``claude -p`` prints
    a known quota- or subscription-access marker, since retrying the same slot
    is futile. The historical name is retained for compatibility.
    Subclasses :class:`subprocess.CalledProcessError` so existing callers that
    catch the base type keep working; callers that can switch to a different slot
    should catch this subtype specifically.
    """


class ClaudeAuthExpiredError(ClaudeQuotaExhaustedError):
    """OAuth session has expired on the active Claude Code slot.

    Unlike quota exhaustion (which requires waiting for a reset period), auth
    expiry can be resolved by re-authenticating via ``/login`` or similar.
    Automated invocations cannot re-authenticate interactively, so retries on
    the same slot are skipped — but callers that can trigger re-auth should
    catch this subtype specifically and attempt recovery before falling back.
    """


def _try_with_credential_file(
    cmd: list[str],
    prompt: str,
    cred_path: Path,
    base_env: dict,
    timeout: int,
) -> subprocess.CompletedProcess:
    """Run ``claude -p`` with a specific credential file via an isolated CLAUDE_CONFIG_DIR.

    Creates a durable directory initially containing only a ``.credentials.json`` symlink
    pointing at *cred_path*, sets ``CLAUDE_CONFIG_DIR`` to that directory, and
    runs *cmd* (which is expected to be ``["claude", "-p", "-", ...]``).  The
    credential symlink is removed after the call; session artifacts are retained.

    This avoids mutating the shared live symlink (``~/.claude/.credentials.json``),
    making it safe to call from concurrent sessions.
    """
    tmpdir = create_trace_dir("claude-slot-")
    logger.warning("Claude fallback slot traces retained in %s", tmpdir)
    cred_link = tmpdir / ".credentials.json"
    try:
        cred_link.symlink_to(cred_path.resolve())
        slot_env = dict(base_env)
        slot_env["CLAUDE_CONFIG_DIR"] = str(tmpdir)
        return subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=slot_env,
        )
    finally:
        cred_link.unlink(missing_ok=True)


def call_claude_code(
    prompt: str,
    timeout: int = 120,
    max_retries: int = _MAX_RETRIES,
    diagnostic_dir: Path | None = None,
    narrative_key: str | None = None,
    content_keys: tuple[str, ...] = (),
) -> str:
    """
    Call Claude Code CLI with a prompt, retrying on non-zero exit or empty responses.

    Retries with linear backoff (delay = _RETRY_DELAY_S * attempt_number) on:
    - Non-zero exit codes (transient CC service failures)
    - Empty stdout responses (nesting detection or transient failures)

    Args:
        prompt: The prompt to send to Claude Code
        timeout: Maximum time to wait for response (seconds)
        max_retries: Maximum number of retry attempts per failure type
        diagnostic_dir: Directory for Claude debug logs. Defaults to
            ~/.local/state/gptme-activity-summary so failures retain diagnostics.
        narrative_key: Expected top-level JSON key for the narrative field in
            the response (e.g. ``"narrative"`` or ``"month_narrative"``). When
            set, the gptme fallback accepts this exact key or any other key in
            ``_SUMMARY_NARRATIVE_KEYS``, remapping alternate keys to
            ``narrative_key`` before returning so the caller always finds the
            key it expects; when ``None``, any key from
            ``_SUMMARY_NARRATIVE_KEYS`` is accepted without remapping.
        content_keys: Caller-specific summary fields accepted in addition to a
            narrative. Use the same keys as the caller's failed-reply gate.

    Returns:
        The response text from Claude Code

    Raises:
        subprocess.TimeoutExpired: If the command times out
        subprocess.CalledProcessError: If non-zero exit persists after all retries
    """
    import os

    env = os.environ.copy()
    # Clear parent identity and give each attempt its own persisted session.
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    env.pop("CC_SESSION_ID", None)
    env.pop("CC_MODEL", None)
    # Tag the subprocess so agent Stop hooks can distinguish it from a real
    # autonomous run. Each `claude -p` call still writes an ai-title entry to
    # ~/.claude/projects/, which fires Stop hooks and would otherwise be tagged
    # as run_type=autonomous (default), polluting session-records.jsonl with
    # 0-duration noops. Agent hooks should check GPTME_SUBPROCESS=1 to detect
    # subprocess sessions (the generic cross-agent signal).
    env["GPTME_SUBPROCESS"] = "1"

    # Fallback credential paths for permanent subscription failures. When the
    # active slot is unavailable, call_claude_code tries each path in order via
    # an isolated CLAUDE_CONFIG_DIR. Extract here (before the subprocess env is locked)
    # and strip from the env so the subprocess never sees it (prevents recursion).
    # Format: colon-separated absolute paths to credential files.
    # Example: /home/bob/.claude/.credentials.json.alice:/home/bob/.claude/.credentials.json.erik
    _fallback_creds_env = env.pop("GPTME_CC_FALLBACK_CREDS", "").strip()
    _fallback_cred_paths: list[Path] = (
        [Path(p.strip()) for p in _fallback_creds_env.split(":") if p.strip()]
        if _fallback_creds_env
        else []
    )

    # Optional command prefix, e.g. to route `claude` through a per-slot
    # credential wrapper. Env var is a single string, shlex-split so callers can
    # pass arguments (e.g. "path/to/wrapper --slot alice --"). Generic hook —
    # nothing here is slot/credential-specific. Strip it from the child env so a
    # wrapper that invokes this backend cannot recursively apply itself.
    prefix_env = env.pop("GPTME_CC_CMD_PREFIX", "").strip()
    if prefix_env:
        try:
            prefix = shlex.split(prefix_env)
        except ValueError as exc:
            raise ValueError(f"Invalid GPTME_CC_CMD_PREFIX: {exc}") from exc
        cmd = prefix + ["claude", "-p", "-"]
    else:
        cmd = ["claude", "-p", "-"]

    if diagnostic_dir is None:
        try:
            diagnostic_dir = Path.home() / ".local" / "state" / "gptme-activity-summary"
        except RuntimeError as exc:
            logger.debug("Cannot resolve home directory (%s); debug file disabled", exc)
    invocation_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    attempt = 1
    plain_retry_pending = False

    while attempt <= max_retries or plain_retry_pending:
        debug_file: Path | None = None
        attempt_cmd = [*cmd, "--session-id", str(uuid.uuid4())]
        # Keep the healthy path compatible with Claude versions that predate
        # --debug-file. Enable tracing only after an actual failure triggered a
        # retry, and make diagnostics best-effort so they cannot block Claude.
        if attempt > 1 and diagnostic_dir is not None:
            try:
                diagnostic_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.debug(
                    "Cannot create diagnostic dir %s (%s); debug file disabled",
                    diagnostic_dir,
                    exc,
                )
                diagnostic_dir = None
            else:
                debug_file = diagnostic_dir / f"claude-{invocation_id}-attempt-{attempt}.log"
                attempt_cmd.extend(["--debug-file", str(debug_file)])
        result = subprocess.run(
            attempt_cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        if result.returncode != 0:
            # If --debug-file is not supported by this claude build, the flag itself
            # can turn a recoverable transient failure into a permanent one. Detect
            # by looking for the flag name in error output and disable for future retries.
            if debug_file is not None:
                combined_out = (result.stderr or "") + (result.stdout or "")
                if "debug-file" in combined_out.lower():
                    logger.debug("--debug-file appears unsupported; retrying without diagnostics")
                    diagnostic_dir = None
                    plain_retry_pending = True
            combined_out = (result.stdout or "") + (result.stderr or "")
            combined_out_lower = combined_out.lower()
            # Subscription failures are permanent and slot-scoped: retrying the
            # same slot is futile and just burns ~N*delay seconds + token budget.
            # Signal them distinctly so a caller can switch slots or backends.
            if any(marker in combined_out_lower for marker in _ALL_SKIP_RETRY_MARKERS):
                logger.warning(
                    "claude -p subscription unavailable (attempt %d/%d): %s",
                    attempt,
                    max_retries,
                    result.stdout.strip()[:200] if result.stdout else result.stderr.strip()[:200],
                )
                # Attempt fallback slots (GPTME_CC_FALLBACK_CREDS) before raising.
                last_non_subscription_error: subprocess.CalledProcessError | None = None
                saw_empty_response = False
                saw_fallback_auth_failure = False
                for fb_cred in _fallback_cred_paths:
                    if not fb_cred.exists():
                        logger.debug("Fallback cred file %s not found, skipping", fb_cred)
                        continue
                    logger.info(
                        "Active slot subscription unavailable; trying fallback slot: %s",
                        fb_cred.name,
                    )
                    for fb_attempt in range(1, max_retries + 1):
                        try:
                            fb_result = _try_with_credential_file(
                                [*cmd, "--session-id", str(uuid.uuid4())],
                                prompt,
                                fb_cred,
                                env,
                                timeout,
                            )
                        except (OSError, subprocess.TimeoutExpired) as exc:
                            logger.warning("Fallback slot %s failed to run: %s", fb_cred.name, exc)
                            break
                        if fb_result.returncode == 0:
                            fb_out = (fb_result.stdout or "").strip()
                            if fb_out:
                                logger.info("Fallback slot %s succeeded", fb_cred.name)
                                return fb_out
                            saw_empty_response = True
                            logger.warning(
                                "Fallback slot %s returned empty response (attempt %d/%d)",
                                fb_cred.name,
                                fb_attempt,
                                max_retries,
                            )
                            if fb_attempt < max_retries:
                                time.sleep(_RETRY_DELAY_S * fb_attempt)
                                continue
                            break
                        # Check whether this fallback slot is also unavailable.
                        fb_combined = (fb_result.stdout or "") + (fb_result.stderr or "")
                        fb_combined_lower = fb_combined.lower()
                        if any(marker in fb_combined_lower for marker in _ALL_SKIP_RETRY_MARKERS):
                            logger.warning(
                                "Fallback slot %s also has a subscription failure",
                                fb_cred.name,
                            )
                            # Track auth failures from fallback slots so the signal is not
                            # lost when the primary slot failed with a different (quota)
                            # error — callers catching ClaudeAuthExpiredError to trigger
                            # re-auth must see the correct exception type.
                            if any(marker in fb_combined_lower for marker in _AUTH_FAILURE_MARKERS):
                                saw_fallback_auth_failure = True
                            # Clear any prior non-subscription error so the caller receives
                            # ClaudeQuotaExhaustedError (or ClaudeAuthExpiredError, if the
                            # fallback also expired) rather than a stale CalledProcessError
                            # from an earlier fallback that failed for a different reason.
                            last_non_subscription_error = None
                            break
                        logger.warning(
                            "Fallback slot %s failed (rc=%d, attempt %d/%d): stdout=%s stderr=%s",
                            fb_cred.name,
                            fb_result.returncode,
                            fb_attempt,
                            max_retries,
                            (fb_result.stdout or "")[:200],
                            (fb_result.stderr or "")[:200],
                        )
                        last_non_subscription_error = subprocess.CalledProcessError(
                            fb_result.returncode,
                            cmd,
                            fb_result.stdout,
                            fb_result.stderr,
                        )
                        if fb_attempt < max_retries:
                            time.sleep(_RETRY_DELAY_S * fb_attempt)
                            continue
                        break
                # All Claude slots failed (subscription failures, non-subscription
                # errors, and/or empty responses). Before surfacing any permanent
                # failure, try the gptme fallback so summary generation does not
                # hard-fail on quota days (ErikBjare/bob issue: 5 auto-resolve
                # flips in 8 days). The gptme adapter is best-effort and returns
                # "" on any failure, so the original error path is preserved when
                # no fallback is available.
                #
                # The gptme fallback is attempted BEFORE raising
                # last_non_subscription_error so that a misconfigured fallback
                # credential slot (e.g. stale auth, returncode=2) does not
                # prevent gptme from producing a summary when the primary slot is
                # subscription-exhausted.
                gptme_response = call_gptme(prompt, timeout=max(timeout, _GPTME_FALLBACK_TIMEOUT_S))
                if gptme_response:
                    gptme_result = extract_json_from_response(gptme_response)

                    # Check for the exact requested key first.  If an alternate
                    # recognised key is present instead, remap it so the caller
                    # always finds the key it asked for.  Without the remap,
                    # accepting "narrative" when the caller wants "month_narrative"
                    # lets the validation pass but the caller then defaults the
                    # narrative to "" — a silent empty summary on quota days.
                    def _is_nonempty_str(v: object) -> bool:
                        return isinstance(v, str) and bool(v.strip())

                    if narrative_key and not _is_nonempty_str(gptme_result.get(narrative_key)):
                        for alt_key in _SUMMARY_NARRATIVE_KEYS:
                            if alt_key != narrative_key and _is_nonempty_str(
                                gptme_result.get(alt_key)
                            ):
                                gptme_result[narrative_key] = gptme_result.pop(alt_key)
                                gptme_response = json.dumps(gptme_result)
                                break
                    if _is_summary_reply(gptme_result, narrative_key, content_keys):
                        logger.warning(
                            "Claude subscriptions unavailable; gptme fallback produced a summary"
                        )
                        return gptme_response
                    logger.warning(
                        "Claude subscriptions unavailable; gptme fallback response did not "
                        "contain a recognized summary schema; ignoring"
                    )
                if last_non_subscription_error is not None:
                    # Preserve the auth-expiry signal from the primary slot even
                    # when a fallback slot produced a non-subscription error.
                    # Also check saw_fallback_auth_failure: if a fallback slot hit
                    # OAuth-expiry before another fallback slot hit a non-subscription
                    # error, the combined_out_lower only holds the primary's output
                    # and would miss the fallback's auth marker.
                    if (
                        any(marker in combined_out_lower for marker in _AUTH_FAILURE_MARKERS)
                        or saw_fallback_auth_failure
                    ):
                        raise ClaudeAuthExpiredError(
                            result.returncode, attempt_cmd, result.stdout, result.stderr
                        )
                    raise last_non_subscription_error
                if saw_empty_response:
                    # Even when a fallback slot returned empty, surface the
                    # auth-expiry signal from the primary OR any fallback slot so
                    # callers can trigger re-auth instead of silently falling back
                    # to empty defaults.  saw_fallback_auth_failure covers the case
                    # where the auth marker appeared in a fallback slot's output
                    # (combined_out_lower only holds the primary's output).
                    if (
                        any(marker in combined_out_lower for marker in _AUTH_FAILURE_MARKERS)
                        or saw_fallback_auth_failure
                    ):
                        raise ClaudeAuthExpiredError(
                            result.returncode, attempt_cmd, result.stdout, result.stderr
                        )
                    logger.error(
                        "Fallback slots returned empty responses after %d attempts",
                        max_retries,
                    )
                    return ""
                logger.error(
                    "Claude subscriptions unavailable and gptme fallback produced no summary; "
                    "raising"
                )
                _exc_cls = (
                    ClaudeAuthExpiredError
                    if (
                        any(marker in combined_out_lower for marker in _AUTH_FAILURE_MARKERS)
                        or saw_fallback_auth_failure
                    )
                    else ClaudeQuotaExhaustedError
                )
                raise _exc_cls(result.returncode, attempt_cmd, result.stdout, result.stderr)
            stderr_preview = result.stderr.strip()[:500] if result.stderr else "(none)"
            stdout_preview = result.stdout.strip()[:500] if result.stdout else "(none)"
            logger.warning(
                "claude -p exited %d (attempt %d/%d). stderr: %s; stdout: %s; debug_file: %s",
                result.returncode,
                attempt,
                max_retries,
                stderr_preview,
                stdout_preview,
                debug_file,
            )
            if attempt < max_retries or plain_retry_pending:
                # Retry all non-zero codes without discrimination. This addresses transient
                # CC service failures (rate limits, temporary unavailability). Permanent errors
                # (e.g., command-not-found, auth failure) will exhaust the retry window and
                # then raise, which is acceptable since they're rare in normal operation.
                time.sleep(_RETRY_DELAY_S * attempt)  # linear backoff
                if plain_retry_pending:
                    plain_retry_pending = False
                else:
                    attempt += 1
                continue
            raise subprocess.CalledProcessError(
                result.returncode, attempt_cmd, result.stdout, result.stderr
            )

        output = result.stdout.strip()
        if output:
            return output

        # Empty response — likely nesting detection or transient failure
        logger.warning(
            "claude -p returned empty response (attempt %d/%d). stderr: %s",
            attempt,
            max_retries,
            result.stderr.strip()[:200] if result.stderr else "(none)",
        )

        if attempt < max_retries:
            time.sleep(_RETRY_DELAY_S * attempt)  # linear backoff
            attempt += 1
        else:
            break

    # All retries exhausted — return empty string (callers handle gracefully)
    logger.error(
        "claude -p returned empty response after %d attempts. "
        "This usually means CC nesting detection blocked the subprocess. "
        "Prompt length: %d chars",
        max_retries,
        len(prompt),
    )
    return ""


def _has_text(value: Any) -> bool:
    if isinstance(value, list):
        return any(_has_text(item) for item in value)
    return bool(value.strip() if isinstance(value, str) else value)


def _is_summary_reply(
    result: dict[str, Any],
    narrative_key: str | None,
    content_keys: tuple[str, ...] = (),
) -> bool:
    """Accept only renderable narrative/structured fields the requesting caller uses."""
    keys = (narrative_key,) if narrative_key else _SUMMARY_NARRATIVE_KEYS
    for key in content_keys:
        if key not in result:
            continue
        value = result[key]
        if key in keys:
            if not isinstance(value, str):
                return False
        else:
            item_type = dict if key == "projects_active" else str
            if not isinstance(value, list) or not all(
                isinstance(item, item_type) for item in value
            ):
                return False
    return any(isinstance(result.get(key), str) and result[key].strip() for key in keys) or any(
        _has_text(result.get(key)) for key in content_keys if key not in keys
    )


def _flag_failed_reply(result: dict[str, Any], *content_keys: str) -> None:
    """Mark a reply with no text in the fields that make it a summary.

    That is what an empty reply, prose, or cut-off JSON leaves.
    """
    if not _is_summary_reply(result, content_keys[0], content_keys):
        result["_cc_failed"] = True


def extract_json_from_response(response: str) -> dict[str, Any]:
    """
    Extract JSON from Claude Code response.

    Claude Code may include markdown code blocks or explanatory text.
    This function extracts the JSON portion.
    """
    # Try to find JSON in code blocks first
    json_match = re.search(r"```(?:json)?\s*\n?([\s\S]*?)\n?```", response)
    if json_match:
        try:
            result = json.loads(json_match.group(1))
            if isinstance(result, dict):
                return result
        except json.JSONDecodeError:
            pass

    # Try to parse the whole response as JSON
    try:
        result = json.loads(response)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    # Try to find JSON object in the response using raw_decode to avoid
    # the greedy-regex trap where <think>content with {braces}</think>
    # followed by {"narrative": "..."} causes the regex to match too broadly.
    # raw_decode finds all valid top-level JSON objects; prefer the last one
    # with a recognised summary key (handles preamble-then-answer patterns).
    decoder = json.JSONDecoder()
    pos = 0
    json_objects: list[dict[str, Any]] = []
    while pos < len(response):
        start = response.find("{", pos)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(response, start)
            if isinstance(obj, dict):
                json_objects.append(obj)
            pos = end
        except json.JSONDecodeError:
            pos = start + 1
    if json_objects:
        _narrative_keys = ("narrative", "month_narrative")
        candidate: dict[str, Any]
        for candidate in reversed(json_objects):
            if any(candidate.get(k) for k in _narrative_keys):
                return candidate
        return json_objects[-1]

    # Return empty dict if no JSON found
    return {}


def summarize_journal_with_cc(
    content: str,
    entry_date: str,
    extra_context: str = "",
    timeout: int = 120,
) -> dict[str, Any]:
    """
    Summarize a journal entry using Claude Code.

    Args:
        content: The journal entry content
        entry_date: The date of the entry (for context)
        extra_context: Additional context (GitHub activity, session data) to inject
        timeout: Maximum time to wait for response

    Returns:
        Dictionary with extracted summary data
    """
    context_section = ""
    if extra_context:
        bounded_context = _bound_text(
            extra_context, DAILY_CONTEXT_CHAR_BUDGET, "journal extra context"
        )
        context_section = f"""
The following real data is available for reference. DO NOT count or estimate metrics — those are provided separately.

{bounded_context}
"""

    prompt = f"""Analyze this journal entry from {entry_date} and extract structured information.
{context_section}
Return ONLY valid JSON (no explanation) with this exact structure:
{{
    "accomplishments": ["list of things completed or achieved"],
    "decisions": [
        {{"topic": "what the decision was about", "decision": "what was decided", "rationale": "why"}}
    ],
    "blockers": [
        {{"issue": "description of blocker", "status": "active|resolved|deferred"}}
    ],
    "themes": ["main themes or topics worked on"],
    "work_in_progress": ["items started but not finished"],
    "narrative": "2-3 sentence prose summary of the entry",
    "interactions": [
        {{"type": "github_review|github_issue|social_post|conversation|discord", "person": "who", "summary": "what happened", "url": ""}}
    ],
    "external_signals": [
        {{"source": "RSS|Hacker News|Twitter|journal|podcast", "title": "headline", "relevance": "why it matters", "url": ""}}
    ]
}}

Guidelines:
- accomplishments: Clear, actionable items that were completed
- decisions: Important choices made with reasoning
- blockers: Issues preventing progress (active = still blocking)
- themes: High-level topics (e.g., "security", "infrastructure", "documentation")
- narrative: A concise prose summary capturing the essence of the day's work
- interactions: Human/social interactions — PR reviews, conversations with Erik, social media posts, Discord chats
- external_signals: News, model releases, ecosystem developments, research findings, podcast mentions — anything from outside that informs strategy
- Reference PRs and issues using full owner/repo#NNN format (e.g. gptme/gptme#1265) so they can be hyperlinked
- DO NOT include a "metrics" field — metrics are tracked separately from real data

Journal Entry:
---
{content}
---

Return ONLY the JSON, no additional text."""

    content_keys = ("narrative", "accomplishments")
    response = call_claude_code(
        prompt, timeout=timeout, narrative_key="narrative", content_keys=content_keys
    )
    if not response:
        logger.warning("CC returned empty for journal summary (%s), using defaults", entry_date)
    result = extract_json_from_response(response)

    # Ensure all expected keys exist with defaults
    defaults: dict[str, Any] = {
        "accomplishments": [],
        "decisions": [],
        "blockers": [],
        "themes": [],
        "work_in_progress": [],
        "narrative": "",
        "interactions": [],
        "external_signals": [],
    }

    for key, default in defaults.items():
        if key not in result:
            result[key] = default

    _flag_failed_reply(result, *content_keys)

    return result


def summarize_daily_with_cc(
    entries: list[tuple[Path, str]],
    target_date: str,
    extra_context: str = "",
    timeout: int = 180,
) -> dict[str, Any]:
    """
    Generate a daily summary from multiple journal entries using Claude Code.

    Args:
        entries: List of (filepath, content) tuples for the day's entries
        target_date: The date being summarized
        extra_context: Additional context (GitHub activity, session data) to inject
        timeout: Maximum time to wait for response

    Returns:
        Aggregated summary dictionary
    """
    if not entries:
        return {
            "accomplishments": [],
            "decisions": [],
            "blockers": [],
            "themes": [],
            "work_in_progress": [],
            "narrative": "",
        }

    # Combine all entries for the day, bounded so a high-volume journal day
    # cannot overflow the model's context window.
    bounded_entries = _bound_entries(entries, DAILY_ENTRY_CHAR_BUDGET)
    combined_content = _ENTRY_SEPARATOR.join(
        [
            _ENTRY_HEADER_TEMPLATE.format(name=filepath.name) + content
            for filepath, content in bounded_entries
        ]
    )

    context_section = ""
    if extra_context:
        bounded_context = _bound_text(
            extra_context, DAILY_CONTEXT_CHAR_BUDGET, "daily extra context"
        )
        context_section = f"""
The following real data is available for reference. DO NOT count or estimate metrics — those are provided separately.

{bounded_context}
"""

    prompt = f"""Analyze these journal entries from {target_date} and create a unified daily summary.
{context_section}
Return ONLY valid JSON (no explanation) with this structure:
{{
    "accomplishments": ["consolidated list of achievements"],
    "decisions": [
        {{"topic": "topic", "decision": "decision", "rationale": "reason"}}
    ],
    "blockers": [
        {{"issue": "description", "status": "active|resolved|deferred"}}
    ],
    "themes": ["main themes across all entries"],
    "work_in_progress": ["items still in progress"],
    "narrative": "2-3 sentence prose summary of the day's work",
    "key_insight": "most important learning or insight from the day",
    "interactions": [
        {{"type": "github_review|github_issue|social_post|conversation|discord", "person": "who", "summary": "what happened", "url": ""}}
    ],
    "external_signals": [
        {{"source": "RSS|Hacker News|Twitter|journal|podcast", "title": "headline", "relevance": "why it matters", "url": ""}}
    ]
}}

Guidelines:
- Deduplicate accomplishments across entries
- Consolidate related decisions
- Update blocker statuses (if resolved later in day, mark as resolved)
- Identify overarching themes
- Extract the single most valuable insight
- interactions: Human/social interactions — PR reviews, conversations with Erik, social media posts, Discord chats
- external_signals: News, model releases, ecosystem developments, research findings, podcast mentions
- Reference PRs and issues using full owner/repo#NNN format (e.g. gptme/gptme#1265) so they can be hyperlinked
- DO NOT include a "metrics" field — metrics are tracked separately from real data
- The FIRST non-empty assistant message must be the final JSON object with a top-level "narrative" field. Do not emit any thinking preamble or reasoning text before the JSON — output the JSON object as the very first assistant message.

Journal Entries ({len(entries)} total):
---
{combined_content}
---

Return ONLY the JSON."""

    content_keys = ("narrative", "accomplishments")
    response = call_claude_code(
        prompt, timeout=timeout, narrative_key="narrative", content_keys=content_keys
    )
    if not response:
        logger.warning("CC returned empty for daily summary (%s), using defaults", target_date)
    result = extract_json_from_response(response)

    # Ensure defaults
    defaults: dict[str, Any] = {
        "accomplishments": [],
        "decisions": [],
        "blockers": [],
        "themes": [],
        "work_in_progress": [],
        "narrative": "",
        "key_insight": "",
        "interactions": [],
        "external_signals": [],
    }

    for key, default in defaults.items():
        if key not in result:
            result[key] = default

    _flag_failed_reply(result, *content_keys)

    return result


def _format_daily_summary(s: dict[str, Any], heading: str = "###") -> str:
    """Render a daily summary for a prompt, with decisions, blockers and WIP."""
    return (
        f"{heading} {s.get('date', 'Unknown date')}\n"
        f"Accomplishments: {', '.join(s.get('accomplishments', []))}\n"
        f"Decisions: {json.dumps(s.get('decisions', []))}\n"
        f"Blockers: {json.dumps(s.get('blockers', []))}\n"
        f"Work in progress: {', '.join(s.get('work_in_progress', []))}\n"
        f"Themes: {', '.join(s.get('themes', []))}\n"
        f"Key insight: {s.get('key_insight') or s.get('narrative') or 'N/A'}"
    )


def _format_weekly_summary(s: dict[str, Any]) -> str:
    """Render a week for the monthly prompt, from its days if it has no summary yet."""
    heading = f"### Week {s.get('week', 'Unknown')}"
    if "daily_summaries" in s:
        days = [_format_daily_summary(day, "####") for day in s["daily_summaries"]]
        note = "No weekly summary yet. These are its daily summaries within the month."
        return "\n\n".join([f"{heading}\n{note}", *days])
    return (
        f"{heading}\n"
        f"Top accomplishments: {', '.join(s.get('top_accomplishments', s.get('milestones', []))[:7])}\n"
        f"Key decisions: {json.dumps(s.get('key_decisions', []))}\n"
        f"Themes: {', '.join(s.get('themes', s.get('recurring_themes', [])))}\n"
        f"Patterns: {', '.join(s.get('patterns', s.get('trends', [])))}\n"
        f"Narrative: {s.get('narrative') or s.get('weekly_insight') or 'N/A'}"
    )


def summarize_weekly_with_cc(
    daily_summaries: list[dict[str, Any]],
    week_id: str,
    extra_context: str = "",
    timeout: int = 180,
) -> dict[str, Any]:
    """
    Generate a weekly summary from daily summaries using Claude Code.

    Args:
        daily_summaries: List of daily summary dictionaries
        week_id: Week identifier (e.g., "2025-W01")
        extra_context: Additional context (GitHub activity, session data) to inject
        timeout: Maximum time to wait for response

    Returns:
        Weekly summary dictionary
    """
    if not daily_summaries:
        return {
            "top_accomplishments": [],
            "key_decisions": [],
            "themes": [],
            "narrative": "",
            "weekly_insight": "",
        }

    summaries_text = "\n\n".join(_format_daily_summary(s) for s in daily_summaries)

    context_section = ""
    if extra_context:
        bounded_context = _bound_text(
            extra_context, DAILY_CONTEXT_CHAR_BUDGET, "weekly extra context"
        )
        context_section = f"""
The following real data is available for reference. DO NOT count or estimate metrics — those are provided separately.

{bounded_context}
"""

    prompt = f"""Synthesize these daily summaries into a weekly summary for {week_id}.
{context_section}
Return ONLY valid JSON with this structure:
{{
    "top_accomplishments": ["top 5-7 most significant achievements"],
    "key_decisions": [
        {{"topic": "topic", "decision": "decision", "impact": "expected impact"}}
    ],
    "themes": ["major themes for the week"],
    "patterns": ["recurring patterns or observations"],
    "narrative": "2-3 sentence prose summary of the week",
    "weekly_insight": "key learning or strategic insight from the week"
}}

Guidelines:
- Focus on impact and significance, not just listing everything
- Identify patterns across days
- Reference PRs and issues using full owner/repo#NNN format (e.g. gptme/gptme#1265) so they can be hyperlinked
- DO NOT include a "metrics" field — metrics are tracked separately from real data

Daily Summaries:
---
{summaries_text}
---

Return ONLY the JSON."""

    content_keys = ("narrative", "top_accomplishments")
    response = call_claude_code(
        prompt, timeout=timeout, narrative_key="narrative", content_keys=content_keys
    )
    if not response:
        logger.warning("CC returned empty for weekly summary (%s), using defaults", week_id)
    result = extract_json_from_response(response)

    # Ensure defaults
    defaults: dict[str, Any] = {
        "top_accomplishments": [],
        "key_decisions": [],
        "themes": [],
        "patterns": [],
        "narrative": "",
        "weekly_insight": "",
    }

    for key, default in defaults.items():
        if key not in result:
            result[key] = default

    _flag_failed_reply(result, *content_keys)

    return result


def summarize_github_activity_with_cc(
    github_context: str,
    username: str,
    period: str,
    timeout: int = 120,
) -> dict[str, Any]:
    """
    Summarize GitHub activity for a human user using Claude Code.

    Args:
        github_context: Formatted GitHub activity markdown
        username: GitHub username
        period: Human-readable period description (e.g., "2026-02-10 to 2026-02-17")
        timeout: Maximum time to wait for response

    Returns:
        Dictionary with structured activity summary
    """
    prompt = f"""Analyze this GitHub activity for user @{username} during {period} and create a structured summary.

{github_context}

Return ONLY valid JSON (no explanation) with this structure:
{{
    "highlights": ["top 3-5 most notable contributions or achievements"],
    "projects_active": [
        {{"repo": "owner/name", "description": "what they worked on", "prs": 0, "issues": 0}}
    ],
    "themes": ["main areas of focus"],
    "narrative": "2-3 sentence summary of the person's GitHub activity during this period",
    "stats": {{
        "total_prs": 0,
        "total_issues": 0,
        "total_commits": 0,
        "repos_active": 0
    }}
}}

Guidelines:
- Focus on what the person accomplished, not internal tool/agent details
- Identify themes and patterns in their work
- Keep the narrative human-readable and suitable for a profile or newsletter
- Group related work into coherent project descriptions

Return ONLY the JSON."""

    content_keys = ("narrative", "highlights", "projects_active")
    response = call_claude_code(
        prompt, timeout=timeout, narrative_key="narrative", content_keys=content_keys
    )
    if not response:
        logger.warning(
            "CC returned empty for GitHub summary (%s/%s), using defaults", username, period
        )
    result = extract_json_from_response(response)

    defaults: dict[str, Any] = {
        "highlights": [],
        "projects_active": [],
        "themes": [],
        "narrative": "",
        "stats": {
            "total_prs": 0,
            "total_issues": 0,
            "total_commits": 0,
            "repos_active": 0,
        },
    }

    for key, default in defaults.items():
        if key not in result:
            result[key] = default

    # Structured fields count too: a reply that carries the projects but no
    # narrative is a report, and `_run_human_summary` would otherwise abort it.
    _flag_failed_reply(result, *content_keys)

    return result


def summarize_human_day_with_cc(
    context: str,
    username: str,
    day: str,
    timeout: int = 120,
) -> dict[str, Any]:
    """
    Summarize a human's day using multi-source context (AW + GitHub).

    Args:
        context: Combined context string (AW time tracking + GitHub activity)
        username: Username or display name for the person
        day: Date string (YYYY-MM-DD)
        timeout: Maximum time to wait for response

    Returns:
        Dictionary with structured daily summary
    """
    prompt = f"""Analyze this activity data for {username} on {day} and create a daily summary.

{context}

Return ONLY valid JSON (no explanation) with this structure:
{{
    "narrative": "2-3 sentence summary of what {username} worked on today",
    "highlights": ["top 3-5 most notable activities or achievements"],
    "time_breakdown": ["Category: Xh (description)", ...],
    "themes": ["main focus areas or themes for the day"]
}}

Guidelines:
- Focus on what the person worked on and accomplished
- For time tracking data, identify categories (coding, communication, browsing, etc.)
- Keep the narrative concise and human-readable
- If both time tracking and GitHub data are present, synthesize them together

Return ONLY the JSON."""

    content_keys = ("narrative", "highlights", "time_breakdown")
    response = call_claude_code(
        prompt, timeout=timeout, narrative_key="narrative", content_keys=content_keys
    )
    if not response:
        logger.warning(
            "CC returned empty for human day summary (%s/%s), using defaults", username, day
        )
    result = extract_json_from_response(response)

    defaults: dict[str, Any] = {
        "narrative": "",
        "highlights": [],
        "time_breakdown": [],
        "themes": [],
    }

    for key, default in defaults.items():
        if key not in result:
            result[key] = default

    # The time breakdown is the report for a day; do not refuse it for a missing
    # narrative and lose what `_run_human_summary` would have printed.
    _flag_failed_reply(result, *content_keys)

    return result


def summarize_monthly_with_cc(
    weekly_summaries: list[dict[str, Any]],
    month: str,
    extra_context: str = "",
    timeout: int = 240,
) -> dict[str, Any]:
    """
    Generate a monthly summary from weekly summaries using Claude Code.

    Args:
        weekly_summaries: List of weekly summary dictionaries. A week without a
            summary can be given as ``{"week": ..., "daily_summaries": [...]}``
        month: Month identifier (e.g., "2025-01")
        extra_context: Additional context (GitHub activity, session data) to inject
        timeout: Maximum time to wait for response

    Returns:
        Monthly summary dictionary
    """
    if not weekly_summaries:
        return {
            "major_achievements": [],
            "strategic_decisions": [],
            "monthly_themes": [],
            "capability_growth": [],
            "month_narrative": "",
            "key_learnings": [],
        }

    summaries_text = "\n\n".join(_format_weekly_summary(s) for s in weekly_summaries)

    context_section = ""
    if extra_context:
        bounded_context = _bound_text(
            extra_context, DAILY_CONTEXT_CHAR_BUDGET, "monthly extra context"
        )
        context_section = f"""
The following real data is available for reference. DO NOT count or estimate metrics — those are provided separately.

{bounded_context}
"""

    prompt = f"""Synthesize these weekly summaries into a monthly summary for {month}.
{context_section}
Return ONLY valid JSON with this structure:
{{
    "major_achievements": ["top 5-10 most significant achievements for the month"],
    "strategic_decisions": [
        {{"topic": "topic", "decision": "decision", "strategic_impact": "long-term impact"}}
    ],
    "monthly_themes": ["dominant themes across the month"],
    "capability_growth": ["new capabilities or skills developed"],
    "patterns": ["recurring patterns across weeks"],
    "month_narrative": "2-3 sentence narrative summary of the month",
    "key_learnings": ["most important learnings from the month"]
}}

Guidelines:
- Focus on strategic significance and long-term impact
- Identify capability growth and learning arcs
- Reference PRs and issues using full owner/repo#NNN format (e.g. gptme/gptme#1265) so they can be hyperlinked
- DO NOT include a "metrics" field — metrics are tracked separately from real data

Weekly Summaries:
---
{summaries_text}
---

Return ONLY the JSON."""

    content_keys = ("month_narrative", "major_achievements")
    response = call_claude_code(
        prompt, timeout=timeout, narrative_key="month_narrative", content_keys=content_keys
    )
    if not response:
        logger.warning("CC returned empty for monthly summary (%s), using defaults", month)
    result = extract_json_from_response(response)

    # Ensure defaults
    defaults: dict[str, Any] = {
        "major_achievements": [],
        "strategic_decisions": [],
        "monthly_themes": [],
        "capability_growth": [],
        "patterns": [],
        "month_narrative": "",
        "key_learnings": [],
    }

    for key, default in defaults.items():
        if key not in result:
            result[key] = default

    _flag_failed_reply(result, *content_keys)

    return result
