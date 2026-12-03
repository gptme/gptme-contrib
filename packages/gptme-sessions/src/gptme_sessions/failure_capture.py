"""Capture harness failure reason and error detail for session records."""

from __future__ import annotations

import json
import re
from pathlib import Path

# Coarse taxonomy for operator-pulse / bandit post-mortems.
FAILURE_REASON_AUTH = "auth"
FAILURE_REASON_INVALID_REQUEST = "invalid_request"
FAILURE_REASON_MODEL_STREAM_CRASH = "model_stream_crash"
FAILURE_REASON_NONZERO = "nonzero_exit_unclassified"
FAILURE_REASON_PRE_RESPONSE = "pre_response_api_failure"
FAILURE_REASON_PROVIDER_REFUSAL = "provider_refusal"
FAILURE_REASON_QUOTA = "quota"
FAILURE_REASON_RATE_LIMIT = "rate_limit"
FAILURE_REASON_TIMEOUT = "timeout"
FAILURE_REASON_UPSTREAM_OVERLOADED = "upstream_overloaded"

# Provider-side model-capacity phrases. Shared by extraction (so a long message
# cannot hide the indicator past the stored truncation) and classification. The
# classification marker itself is included so a signal carrying only the marker
# (message truncated before the phrase) still classifies as overload.
_OVERLOAD_MARKERS = (
    "server_overloaded",
    "server_is_overloaded",
    "at capacity",
    "model is overloaded",
    FAILURE_REASON_UPSTREAM_OVERLOADED,
)


# The provider's safety policy stopped the session. Match harness error shapes,
# not inline mentions. Trajectory extraction separately excludes assistant prose
# so a standalone quoted refusal cannot become harness failure evidence.
_PROVIDER_REFUSAL_RE = re.compile(
    r"^\s*(?:error(?:\s*:\s*|\s+))?(?:"
    r"responses stream error: cyber_policy\b"
    r"|codex_error_info:cyber_policy\b"
    r"|this content was flagged for possible cybersecurity risk\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)


def _mentions_overload(text: str) -> bool:
    lower = text.lower()
    return any(marker in lower for marker in _OVERLOAD_MARKERS)


# HTTP/API 429 as a status, not a Python traceback ``line 429``.
_HTTP_429_RE = re.compile(
    r"(?:"
    r"error\s*code\s*[:=]\s*429\b"
    r"|status(?:\s*code)?\s*[:=]\s*429\b"
    r"|api_error_status\s*[:=]\s*429\b"
    r"|http(?:/\d+\.\d+)?\s+429\b"
    r"|\b429\s+too many requests\b"
    r"|\berror:\s*429\b"
    r")",
    re.IGNORECASE,
)

# A rate-limit *phrase*. Two independent substrings are not enough: gptme's
# "Auto-generated conversation name" plus any `gh ... --limit 200` echo would
# satisfy `"rate" in lower and "limit" in lower` on every nonzero exit.
_RATE_LIMIT_PHRASE_RE = re.compile(r"rate[\s_-]?limit|too many requests", re.IGNORECASE)
_OPENROUTER_WORKSPACE_BUDGET_RE = re.compile(
    r"\b(?:openrouter_workspace_budget|workspace\s+daily\s+budget\s+of"
    r"\s+\$\d+(?:\.\d+)?\s+exceeded)\b",
    re.IGNORECASE,
)


# HTTP/API 402 as a status. Require a delimiter (`status: 402`, `status=402`)
# so incidental prose like ``status 402 of the account`` cannot classify as
# quota. Grok's production line ``status 402 Payment Required`` is covered by
# the phrase alternative, not the whitespace-only status form.
_HTTP_402_RE = re.compile(
    r"(?:"
    r"error\s*code\s*[:=]\s*402\b"
    r"|status(?:\s*code)?\s*[:=]\s*402\b"
    r"|http(?:/\d+\.\d+)?\s+402\b"
    r"|\b402\s+payment required\b"
    r"|[\"']code[\"']\s*:\s*402\b"
    r"|[\"']?http_status[\"']?\s*:\s*402\b"
    r")",
    re.IGNORECASE,
)


_HTTP_400_RE = re.compile(
    r"(?:"
    r"error\s*code\s*[:=]\s*400\b"
    r"|api\s+error\s+400\b"
    r"|status(?:\s*code)?\s*[:=]\s*400\b"
    r"|http(?:/\d+\.\d+)?\s+400\b"
    r"|\b400\s+bad request\b"
    r"|[\"']?http_status[\"']?\s*:\s*400\b"
    r")",
    re.IGNORECASE,
)


def _mentions_http_429(error_text: str) -> bool:
    """True for an HTTP/API 429, not a traceback ``line 429``."""
    return _HTTP_429_RE.search(error_text) is not None


# HTTP/API 401/403 as a status, not an incidental digit run. The bare
# ``"401" in error_text`` test fired on `gh issue view 1403`, a count like
# 14030, or a model id with a 20240401 date — any of which turned an unrelated
# failure (e.g. an empty provider stream) into a credential failure.
_HTTP_AUTH_RE = re.compile(
    r"(?:"
    r"error\s*code\s*[:=]\s*40[13]\b"
    r"|status(?:\s*code)?\s*[:=]\s*40[13]\b"
    r"|api_error_status\s*[:=]\s*40[13]\b"
    r"|http(?:/\d+\.\d+)?\s+(?:error:\s*)?40[13]\b"
    r"|\b40[13]\s+(?:unauthorized|forbidden)\b"
    r"|\berror:\s*40[13]\b"
    r"|[\"']?http_status[\"']?\s*:\s*40[13]\b"
    r")",
    re.IGNORECASE,
)


def _mentions_http_auth(error_text: str) -> bool:
    """True for an HTTP/API 401/403, not an incidental number in the tail."""
    return _HTTP_AUTH_RE.search(error_text) is not None


def _mentions_http_402(error_text: str) -> bool:
    """True for an HTTP/API 402 payment failure."""
    return _HTTP_402_RE.search(error_text) is not None


def _mentions_http_400(error_text: str) -> bool:
    """True for an HTTP/API 400 bad request, not an incidental number."""
    return _HTTP_400_RE.search(error_text) is not None


def _mentions_model_stream_crash(lower: str) -> bool:
    """gptme OpenAI-stream IndexError — a harness/parser crash.

    ``llm_openai`` is the observed marker (module path in the traceback /
    harness stderr). A bare ``in stream`` substring also matches "in streaming
    mode" / "requests in stream" and is not used.
    """
    return "list index out of range" in lower and "llm_openai" in lower


def _mentions_empty_provider_stream(lower: str) -> bool:
    """gptme ``EmptyStreamError``: "Provider stream for MODEL ended without any output".

    A terminal symptom that commonly follows a provider-side failure (overload,
    throttling, credentials) in the same stderr tail, so it is checked only
    after those more specific causes.
    """
    return "provider stream for " in lower and "ended without any output" in lower


# HTTP status codes must stand alone: a bare ``402`` alternation matched the
# numeric substring of trailing usage metadata (``"costUsdTicks": 402322000``)
# and, because the last match wins, shadowed the real ``402 Payment Required``
# error line — recording an infra death as ``nonzero_exit_unclassified``.
#
# ``\b`` rejects word-adjacent matches (``402322000``, ``402abc``) but treats
# ``.``/``,`` as boundaries, so a decimal (``402.5``) or thousands separator
# (``429,500``) still slips through. Excluding ``.``/``,`` outright would drop
# legitimate JSON values whose field is followed by a comma (``"http_status":
# 402,``). A status code is therefore a maximal digit run: forbid adjacency to
# a word character, and forbid a ``.``/``,`` that merely continues a number.
# ``402,`` / ``402.`` (separator not followed by a digit) still match.
_ERROR_LINE_RE = re.compile(
    r"(?i)(error|exception|traceback|failed|rate.?limit|weekly.?limit|"
    r"(?<!\d[.,])\b(?:400|401|402|403|429)\b(?![.,]\d)|authentication|quota|payment required)"
)
_ASSISTANT_ROLES = frozenset({"assistant"})


def _read_tail(path: Path, *, max_bytes: int = 16_000, max_lines: int = 40) -> str | None:
    if not path.is_file():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not data:
        return None
    text = data[-max_bytes:].decode("utf-8", errors="replace")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    tail = "\n".join(lines[-max_lines:])
    return tail[:4000] if len(tail) > 4000 else tail


def _record_is_assistant(rec: dict) -> bool:
    """Return True for gptme, Claude Code, Grok, and Copilot assistant records."""
    # Flat format: {"role": "assistant", "content": "..."}
    if rec.get("role") in _ASSISTANT_ROLES:
        return True
    # Both CC and Grok use type=assistant; only CC nests the role in message.
    # Copilot emits ``assistant.message`` with content under ``data``.
    return rec.get("type") in {"assistant", "assistant.message"}


def _record_content_text(rec: dict) -> str:
    """Extract text from flat records, Grok messages, or CC nested records."""
    # Flat format
    content = rec.get("content") or rec.get("text") or ""
    if content:
        return str(content)
    data = rec.get("data") or {}
    if isinstance(data, dict) and data.get("content"):
        return str(data["content"])
    msg = rec.get("message") or {}
    if isinstance(msg, str):
        return msg
    # CC nested: message.content is a list of typed blocks — extract text blocks only
    msg_content = msg.get("content") or ""
    if isinstance(msg_content, list):
        parts = [block.get("text") or "" for block in msg_content if isinstance(block, dict)]
        return " ".join(p for p in parts if p)
    return str(msg_content)


def _record_has_any_content(rec: dict) -> bool:
    """Return True if the record has any content (text or tool-use blocks).

    Unlike _record_content_text, this treats tool_use-only assistant turns as
    non-empty — the model already responded even if it only issued tool calls.
    """
    if rec.get("content") or rec.get("text"):
        return True
    data = rec.get("data") or {}
    if isinstance(data, dict) and (data.get("content") or data.get("toolRequests")):
        return True
    msg = rec.get("message") or {}
    if isinstance(msg, str):
        return bool(msg)
    msg_content = msg.get("content")
    if isinstance(msg_content, list):
        return bool(msg_content)
    return bool(msg_content)


def _trajectory_has_assistant(trajectory_path: Path | None) -> bool:
    if trajectory_path is None or not trajectory_path.is_file():
        return False
    try:
        with trajectory_path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if _record_is_assistant(rec) and _record_has_any_content(rec):
                    return True
    except OSError:
        return False
    return False


def _structured_error_signals(rec: dict) -> list[str]:
    """Pull CC stream-json error fields that never appear in assistant text.

    Claude Code weekly-limit deaths look like a synthetic assistant turn whose
    visible copy is ``You've hit your weekly limit``. The actual classifier
    signals live on sibling fields: ``type=rate_limit_event``,
    ``error=rate_limit``, ``api_error_status=429``. Scanning only
    ``message.content`` misses all three, so the session records as
    ``nonzero_exit_unclassified``.
    """
    signals: list[str] = []
    rec_type = rec.get("type")
    if rec_type == "session.error":
        data = rec.get("data")
        if isinstance(data, dict):
            copilot_parts = []
            error_type = data.get("errorType")
            if error_type:
                copilot_parts.append(f"type={error_type}")
            status = data.get("statusCode")
            if status is not None:
                copilot_parts.append(f"status={status}")
            code = data.get("errorCode")
            if code:
                copilot_parts.append(f"code={code}")
            message = data.get("message")
            if message:
                copilot_parts.append(str(message)[:500])
            if copilot_parts:
                signals.append("error: copilot session.error " + "; ".join(copilot_parts))
    if rec_type == "rate_limit_event":
        info = rec.get("rate_limit_info")
        info_dict = info if isinstance(info, dict) else {}
        status = info_dict.get("status")
        # Informational "allowed" windows must not stamp a later unrelated
        # nonzero exit as rate_limit (Greptile P1 on gptme-contrib#1582).
        if status == "rejected":
            limit_type = info_dict.get("rateLimitType")
            signals.append(f"rate_limit_event status={status} type={limit_type}")
    err = rec.get("error")
    if isinstance(err, str) and err.strip():
        signals.append(err.strip())
    # Claude Code changed these fields from snake_case to camelCase in its
    # stream-json output.  Accept both spellings: current OAuth failures carry
    # only the camelCase form, so missing it leaves the synthetic assistant
    # turn looking like a normal model response.
    status = rec.get("api_error_status")
    if status is None:
        status = rec.get("apiErrorStatus")
    if status is not None:
        signals.append(f"api_error_status:{status}")
    code = rec.get("api_error_code") or rec.get("apiErrorCode")
    if isinstance(code, str) and code.strip():
        signals.append(f"api_error_code:{code.strip()}")
    result = rec.get("result")
    if (rec.get("is_error") or rec.get("isError")) and isinstance(result, str) and result.strip():
        signals.append(result.strip()[:500])
    # Codex rollout records nest structured failures under ``payload.error`` on
    # ``event_msg`` records (e.g. ``task_complete``): the provider reports
    # ``{"message": "Selected model is at capacity...", "codex_error_info":
    # "server_overloaded"}``. Neither field appears at the top level, so without
    # this the exit records as ``nonzero_exit_unclassified`` with an empty
    # ``error`` — indistinguishable from an opaque crash. Prefix with ``error:``
    # so the ``_ERROR_LINE_RE`` indicator matches even when the message body has
    # no error keyword of its own.
    payload = rec.get("payload")
    if isinstance(payload, dict):
        payload_error = payload.get("error")
        if isinstance(payload_error, dict):
            parts: list[str] = []
            codex_info = payload_error.get("codex_error_info")
            if isinstance(codex_info, str) and codex_info.strip():
                parts.append(f"codex_error_info:{codex_info.strip()}")
            message = payload_error.get("message")
            if isinstance(message, str) and message.strip():
                msg = message.strip()
                parts.append(msg[:500])
                # The stored body is truncated (and the joined signal is later
                # cut to 500 chars); if an overload indicator appears anywhere in
                # the full message and no earlier signal already carries it, put
                # the canonical marker first so it survives the cut and
                # classification is not lossy.
                if _mentions_overload(msg) and not _mentions_overload("; ".join(parts)):
                    parts.insert(0, FAILURE_REASON_UPSTREAM_OVERLOADED)
            if parts:
                signals.append("error: " + "; ".join(parts))
    return signals


def _extract_trajectory_error_line(trajectory_path: Path | None) -> str | None:
    if trajectory_path is None or not trajectory_path.is_file():
        return None
    last_structured_match: str | None = None
    last_content_match: str | None = None
    try:
        with trajectory_path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                structured = _structured_error_signals(rec)
                if structured:
                    detail = "; ".join(structured)
                    if _ERROR_LINE_RE.search(detail) or _PROVIDER_REFUSAL_RE.search(detail):
                        last_structured_match = detail[:500]

                # Prompt/attachment records contain the full injected session
                # instructions, including words such as "failed", "403", and
                # "authentication".  They are input, not failure evidence.
                # Only inspect prose emitted by an assistant or explicit error
                # result after structured fields have been considered.
                is_error_record = rec.get("type") in {"error", "result"}
                is_error_record = bool(is_error_record or rec.get("is_error") or rec.get("isError"))
                # gptme marks terminal system errors in metadata, not type/is_error.
                # Ordinary system prompts must remain excluded from failure evidence.
                metadata = rec.get("metadata")
                if (
                    rec.get("role") == "system"
                    and isinstance(metadata, dict)
                    and metadata.get("error") is True
                ):
                    is_error_record = True
                if _record_is_assistant(rec) or is_error_record:
                    content = _record_content_text(rec)
                    for part in (part.strip() for part in content.splitlines()):
                        # A provider refusal is a harness signal, not something
                        # inferred from assistant prose (including code examples).
                        # Explicit error records still carry genuine failures.
                        refusal_match = _PROVIDER_REFUSAL_RE.search(part)
                        if refusal_match and not is_error_record:
                            continue
                        if part and (refusal_match or _ERROR_LINE_RE.search(part)):
                            last_content_match = part[:500]
                    budget_match = _OPENROUTER_WORKSPACE_BUDGET_RE.search(content)
                    if budget_match:
                        last_content_match = budget_match.group()[:500]
    except OSError:
        return None
    return last_structured_match or last_content_match


def classify_failure_reason(
    *,
    exit_code: int,
    duration_seconds: int,
    input_tokens: int | None,
    has_assistant_turn: bool,
    error_text: str | None,
) -> str:
    if exit_code == 124:
        return FAILURE_REASON_TIMEOUT
    if error_text:
        lower = error_text.lower()
        # Check quota/spending-limit FIRST — before the 400/invalid_request, generic
        # 429/rate-limit, and auth checks — so a status line like
        # `HTTP/1.1 400 Bad Request: quota_exceeded` classifies as quota, not a bad
        # request. Quota markers are unconditionally specific (see below), so this
        # ordering cannot mask a genuine 400/credential failure.
        # checks: an account that ran out of credits (Grok
        # `personal-team-blocked:spending-limit`, "You have run out of credits",
        # OpenAI `insufficient_quota`) is a billing/quota failure, not a
        # credential failure and not a transient rate limit. OpenAI reports
        # insufficient_quota with HTTP 429 and a "check your plan and billing
        # details" body, so the bare `429` branch below would otherwise swallow
        # it as rate_limit and the `403` auth check would mislabel the Grok
        # form — both pollute friction/bandit post-mortems.
        #
        # Keep the markers unconditionally specific to quota exhaustion. This
        # branch runs before the auth/rate-limit checks, so any generic term
        # ("billing", "billing details") can match an incidental mention in a
        # 401/403 body and mask a credential failure as quota — the same class
        # of misclassification this classifier exists to prevent. Only phrases
        # that cannot describe an auth failure belong here.
        if (
            _mentions_http_402(error_text)
            or _OPENROUTER_WORKSPACE_BUDGET_RE.search(error_text)
            or "spending-limit" in lower
            or "spending_limit" in lower
            or "run out of credits" in lower
            or "insufficient_quota" in lower
            or "quota_exceeded" in lower
            or "exceeded your monthly quota" in lower
            or "usage balance exhausted" in lower
            or "exceeded your current quota" in lower
            or "billing hard limit" in lower
            # Codex/ChatGPT subscription usage cap: the recorder surfaces
            # `codex_error_info:usage_limit_exceeded` ("You've hit your usage
            # limit... try again at <date>"). That is an account quota
            # exhaustion, not a transient rate limit or a credential failure, so
            # it must land in quota — otherwise the session is bucketed as
            # `noop-hard` and pollutes dispatch-realization supply readouts.
            or "usage_limit_exceeded" in lower
        ):
            return FAILURE_REASON_QUOTA
        # Check invalid_request_error BEFORE auth: a 400 bad-request from a
        # provider (e.g. deepseek rejecting tool_calls format) is NOT an auth
        # failure even if the error blob contains lesson names like "Auth Blueprint".
        if "invalid_request_error" in lower or _mentions_http_400(error_text):
            return FAILURE_REASON_INVALID_REQUEST
        # Explicit rate-limit signals are authoritative: a genuine HTTP 429
        # (status-code form, not traceback ``line 429``), an explicit weekly-
        # limit message, or a structured rate_limit_event. These win over a
        # stream IndexError in the same blob — a throttled request is still a
        # rate limit even if the parser also crashed. Overload still loses to
        # a genuine 429; those are the same capacity/throttling family.
        if _mentions_http_429(error_text) or "weekly limit" in lower or "rate_limit_event" in lower:
            return FAILURE_REASON_RATE_LIMIT
        # A policy refusal says nothing about the model's quality or the
        # account's capacity, and sending the same work back to the same
        # provider tends to end the same way.
        if _PROVIDER_REFUSAL_RE.search(error_text):
            return FAILURE_REASON_PROVIDER_REFUSAL
        # gptme OpenAI-stream IndexError is a harness/parser crash. Checked
        # after quota and after a precise HTTP 429 so billing and real 429s
        # still win, and after the old greedy ``"429" in error_text`` was
        # replaced so traceback line numbers cannot swallow the crash.
        if _mentions_model_stream_crash(lower):
            return FAILURE_REASON_MODEL_STREAM_CRASH
        # Provider-side model capacity / overload (Codex ``server_overloaded``,
        # "Selected model is at capacity. Please try a different model.") is a
        # transient upstream failure — not a rate limit on our account and not a
        # billing quota. Classify it distinctly so the operator pulse and bandit
        # can tell "retry later / deprioritize this arm" apart from an opaque
        # crash. Checked before the loose "rate"+"limit" substring heuristic so a
        # capacity message that happens to contain both words is not misread as
        # an account rate limit; the explicit branch above still wins for a
        # genuine 429/weekly-limit body.
        if _mentions_overload(lower):
            return FAILURE_REASON_UPSTREAM_OVERLOADED
        if _RATE_LIMIT_PHRASE_RE.search(lower):
            return FAILURE_REASON_RATE_LIMIT
        if "authentication" in lower or "unauthorized" in lower or _mentions_http_auth(error_text):
            return FAILURE_REASON_AUTH
    # has_assistant_turn is definitive: if the trajectory has a response, model ran.
    # input_tokens==0 alone can't override it — token accounting can be missing on CC.
    no_model_tokens = not has_assistant_turn and (input_tokens == 0 or input_tokens is None)
    if exit_code != 0 and no_model_tokens and duration_seconds < 120:
        return FAILURE_REASON_PRE_RESPONSE
    # An empty provider stream is usually the terminal symptom of a
    # provider-side failure, so it only classifies once quota, 429, overload,
    # rate-limit and auth causes have been ruled out. It also yields to the
    # pre-response bucket above: a fast empty stream before any token was
    # accounted is a pre-response API failure, not a model-stream crash.
    if error_text and _mentions_empty_provider_stream(error_text.lower()):
        return FAILURE_REASON_MODEL_STREAM_CRASH
    return FAILURE_REASON_NONZERO


def capture_session_failure(
    *,
    exit_code: int,
    duration_seconds: int,
    input_tokens: int | None,
    trajectory_path: Path | None,
    harness_stderr_path: Path | None,
) -> tuple[str | None, str | None]:
    """Return ``(failure_reason, error)`` for failed harness exits.

    ``None`` pair when ``exit_code`` is zero (success).
    """
    if exit_code == 0:
        return None, None

    has_assistant = _trajectory_has_assistant(trajectory_path)
    stderr_tail = _read_tail(harness_stderr_path) if harness_stderr_path else None
    traj_error = _extract_trajectory_error_line(trajectory_path)
    error_text = stderr_tail or traj_error
    if stderr_tail and traj_error and traj_error not in stderr_tail:
        error_text = f"{stderr_tail}\n---\n{traj_error}"

    reason = classify_failure_reason(
        exit_code=exit_code,
        duration_seconds=duration_seconds,
        input_tokens=input_tokens,
        has_assistant_turn=has_assistant,
        error_text=error_text,
    )
    detail = error_text
    if detail is None and reason == FAILURE_REASON_PRE_RESPONSE:
        detail = "exit before first assistant response (input_tokens=0)"
    return reason, detail
