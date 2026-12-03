"""Tests for harness failure_reason / error capture."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.failure_capture import (
    FAILURE_REASON_AUTH,
    FAILURE_REASON_INVALID_REQUEST,
    FAILURE_REASON_MODEL_STREAM_CRASH,
    FAILURE_REASON_NONZERO,
    FAILURE_REASON_PRE_RESPONSE,
    FAILURE_REASON_QUOTA,
    FAILURE_REASON_RATE_LIMIT,
    FAILURE_REASON_TIMEOUT,
    FAILURE_REASON_UPSTREAM_OVERLOADED,
    _extract_trajectory_error_line,
    _record_has_any_content,
    _structured_error_signals,
    _trajectory_has_assistant,
    capture_session_failure,
    classify_failure_reason,
)
from gptme_sessions.post_session import post_session
from gptme_sessions.store import SessionStore


def test_classify_pre_response_fast_fail():
    assert (
        classify_failure_reason(
            exit_code=1,
            duration_seconds=73,
            input_tokens=0,
            has_assistant_turn=False,
            error_text=None,
        )
        == FAILURE_REASON_PRE_RESPONSE
    )


def test_classify_timeout_exit_124():
    assert (
        classify_failure_reason(
            exit_code=124,
            duration_seconds=3600,
            input_tokens=1000,
            has_assistant_turn=True,
            error_text=None,
        )
        == FAILURE_REASON_TIMEOUT
    )


def test_classify_rate_limit_from_stderr():
    assert (
        classify_failure_reason(
            exit_code=1,
            duration_seconds=200,
            input_tokens=500,
            has_assistant_turn=True,
            error_text="HTTP 429 rate limit exceeded",
        )
        == FAILURE_REASON_RATE_LIMIT
    )


def test_capture_from_stderr_tail(tmp_path: Path):
    stderr = tmp_path / "stderr.log"
    stderr.write_text("line1\nOpenAI API error: connection reset\n", encoding="utf-8")
    reason, err = capture_session_failure(
        exit_code=1,
        duration_seconds=30,
        input_tokens=100,
        trajectory_path=None,
        harness_stderr_path=stderr,
    )
    assert reason is not None
    assert err is not None
    assert "connection reset" in err


def test_post_session_records_failure_on_nonzero_exit(tmp_path: Path):
    traj = tmp_path / "conversation.jsonl"
    traj.write_text(
        json.dumps({"role": "user", "content": "hi"}) + "\n",
        encoding="utf-8",
    )
    store = SessionStore(sessions_dir=tmp_path / "sessions")
    result = post_session(
        store=store,
        harness="gptme",
        model="gpt-5.5",
        exit_code=1,
        duration_seconds=82,
        trajectory_path=traj,
    )
    assert result.record.outcome == "failed"
    assert result.record.failure_reason == FAILURE_REASON_PRE_RESPONSE
    assert result.record.error is not None


def test_post_session_no_failure_fields_on_success(tmp_path: Path):
    store = SessionStore(sessions_dir=tmp_path / "sessions")
    result = post_session(
        store=store,
        harness="gptme",
        exit_code=0,
        duration_seconds=10,
    )
    assert result.record.failure_reason is None
    assert result.record.error is None


def test_post_session_records_grok_string_error(tmp_path: Path):
    """A native Grok error must not crash recording and trigger PM's fallback."""
    traj = tmp_path / "grok.jsonl"
    error = "API error (status 402 Payment Required): Grok Build usage balance exhausted"
    traj.write_text(
        json.dumps({"type": "available_commands", "tools": []})
        + "\n"
        + json.dumps({"type": "error", "message": f"Internal error: {error}"})
        + f"\nError: Internal error: {error}\n",
        encoding="utf-8",
    )
    store = SessionStore(sessions_dir=tmp_path / "sessions")
    result = post_session(
        store=store,
        harness="grok-build",
        model="grok-4.6",
        session_id="grok-quota-attempt",
        run_type="monitoring",
        category="pm-react",
        exit_code=1,
        duration_seconds=6,
        trajectory_path=traj,
    )
    records = store.load_all()
    assert len(records) == 1
    assert records[0].session_id == "grok-quota-attempt"
    assert records[0].outcome == "failed"
    assert records[0].failure_reason == FAILURE_REASON_QUOTA
    assert records[0].error is not None
    assert error in records[0].error
    assert result.record.error == records[0].error


def test_classify_not_pre_response_when_has_assistant_turn():
    """Zero input_tokens must not override a confirmed assistant turn (Greptile P1)."""
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=60,
        input_tokens=0,
        has_assistant_turn=True,
        error_text=None,
    )
    assert result == FAILURE_REASON_NONZERO


def test_trajectory_has_assistant_cc_nested_format(tmp_path: Path):
    """CC nested assistant records must be detected (Greptile P1)."""
    traj = tmp_path / "conversation.jsonl"
    cc_record = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "Hello, how can I help?"}],
        },
    }
    traj.write_text(json.dumps(cc_record) + "\n", encoding="utf-8")
    assert _trajectory_has_assistant(traj) is True


def test_trajectory_has_assistant_grok_string_message(tmp_path: Path):
    """Grok assistant records may carry their content directly in message."""
    traj = tmp_path / "grok.jsonl"
    traj.write_text(
        json.dumps({"type": "assistant", "message": "Hello from Grok"}) + "\n",
        encoding="utf-8",
    )
    assert _trajectory_has_assistant(traj) is True


def test_trajectory_has_assistant_copilot_message(tmp_path: Path):
    """Copilot stores assistant output under data.content."""
    traj = tmp_path / "events.jsonl"
    traj.write_text(
        json.dumps(
            {
                "type": "assistant.message",
                "data": {
                    "turnId": "0",
                    "content": "I completed the task.",
                    "toolRequests": [],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert _trajectory_has_assistant(traj) is True


def test_capture_copilot_quota_event(tmp_path: Path):
    """Copilot session.error quota events must not look like opaque pre-response exits."""
    traj = tmp_path / "events.jsonl"
    records = [
        {"type": "assistant.turn_start", "data": {"turnId": "0"}},
        {"type": "assistant.turn_end", "data": {"turnId": "0"}},
        {
            "type": "session.error",
            "data": {
                "errorType": "quota",
                "message": "You have exceeded your monthly quota",
                "statusCode": 402,
                "errorCode": "quota_exceeded",
            },
        },
    ]
    traj.write_text(
        "".join(json.dumps(record) + "\n" for record in records),
        encoding="utf-8",
    )

    reason, err = capture_session_failure(
        exit_code=1,
        duration_seconds=50,
        input_tokens=None,
        trajectory_path=traj,
        harness_stderr_path=None,
    )

    assert reason == FAILURE_REASON_QUOTA
    assert err is not None
    assert "quota_exceeded" in err


def test_trajectory_has_assistant_cc_tool_use_only(tmp_path: Path):
    """CC assistant turns with only tool_use blocks must be detected (Greptile P1)."""
    traj = tmp_path / "conversation.jsonl"
    cc_record = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "toolu_abc", "name": "Bash", "input": {"cmd": "ls"}}
            ],
        },
    }
    traj.write_text(json.dumps(cc_record) + "\n", encoding="utf-8")
    assert _trajectory_has_assistant(traj) is True


def test_capture_cc_tool_use_only_not_pre_response(tmp_path: Path):
    """A CC assistant turn with only tool_use must not get pre_response_api_failure."""
    traj = tmp_path / "conversation.jsonl"
    cc_record = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "toolu_abc", "name": "Bash", "input": {}}],
        },
    }
    traj.write_text(json.dumps(cc_record) + "\n", encoding="utf-8")
    reason, _ = capture_session_failure(
        exit_code=1,
        duration_seconds=45,
        input_tokens=0,
        trajectory_path=traj,
        harness_stderr_path=None,
    )
    assert reason == FAILURE_REASON_NONZERO


def test_classify_auth_not_triggered_by_lesson_name():
    """'Auth Blueprint' in gptme startup lesson list must NOT classify as auth.

    Regression: 'auth' in lower matched lesson names like 'Auth Blueprint'
    injected into gptme stdout, causing valid deepseek 400 errors to be
    misclassified as failure_reason='auth'. (ErikBjare/bob#1116)
    """
    # Realistic gptme stderr that includes lesson list but no real auth error
    error_text = (
        "· Auto-included 20 lessons:\n"
        "- Autonomous Session Workflow\n"
        "- Ship\n"
        "- Auth Blueprint\n"  # ← was triggering the false positive
        "- Lesson Quality Standards\n"
        "· ERROR    provider_error_code: invalid_request_error"
    )
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=90,
        input_tokens=75000,
        has_assistant_turn=False,
        error_text=error_text,
    )
    assert (
        result != FAILURE_REASON_AUTH
    ), "lesson name 'Auth Blueprint' must not trigger auth classification"


def test_classify_invalid_request_deepseek_tool_calls():
    """deepseek 400 invalid_request_error (tool_calls) → FAILURE_REASON_INVALID_REQUEST."""
    error_text = (
        "{'error': {'message': 'tool calls must be followed by tool responses', "
        "'type': 'invalid_request_error', 'provider_error_code': 'invalid_request_error'}}"
    )
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=120,
        input_tokens=70000,
        has_assistant_turn=False,
        error_text=error_text,
    )
    assert result == FAILURE_REASON_INVALID_REQUEST


def test_classify_auth_real_401():
    """Real 401 Unauthorized error text → FAILURE_REASON_AUTH."""
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=0,
        has_assistant_turn=False,
        error_text="HTTP error: 401 Unauthorized — authentication failed",
    )
    assert result == FAILURE_REASON_AUTH


def test_classify_auth_unauthorized_text():
    """'unauthorized' in error text → FAILURE_REASON_AUTH even without '401'."""
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=0,
        has_assistant_turn=False,
        error_text="Error: Unauthorized access, check your API key",
    )
    assert result == FAILURE_REASON_AUTH


def test_classify_quota_grok_spending_limit():
    """Grok 403 spending-limit (run out of credits) → FAILURE_REASON_QUOTA, not auth."""
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=0,
        has_assistant_turn=False,
        error_text=(
            "Error code: 403 - {'code': 'personal-team-blocked:spending-limit', "
            "'error': 'You have run out of credits or need a Grok subscription. "
            "Add credits at https://console.x.ai'}"
        ),
    )
    assert result == FAILURE_REASON_QUOTA


@pytest.mark.parametrize(
    "message",
    [
        "Error code: 403 - Workspace daily budget of $10.00 exceeded.",
        "Error code: 403 - Workspace daily budget of\n$10.00 exceeded.",
        "Error code: 403 - {'error': {'message': 'Workspace daily budget of\n"
        "$10.00 exceeded.', 'metadata': {'limit_source':\n"
        "'openrouter_workspace_budget'}}}",
    ],
)
def test_capture_openrouter_workspace_budget_as_quota(tmp_path: Path, message: str):
    stderr = tmp_path / "stderr.log"
    stderr.write_text(message, encoding="utf-8")
    for trajectory, stderr_path in ((None, stderr), (tmp_path / "chat.jsonl", None)):
        if trajectory:
            trajectory.write_text(
                json.dumps({"role": "system", "content": message, "metadata": {"error": True}})
                + "\n",
                encoding="utf-8",
            )
        reason, _ = capture_session_failure(
            exit_code=76,
            duration_seconds=360,
            input_tokens=0,
            trajectory_path=trajectory,
            harness_stderr_path=stderr_path,
        )
        assert reason == FAILURE_REASON_QUOTA


def test_classify_quota_insufficient_quota():
    """OpenAI-style 429 insufficient_quota → FAILURE_REASON_QUOTA, not rate_limit.

    The status code matters: the generic `429` rate-limit branch runs before the
    auth branch, so a real OpenAI quota-exhaustion error (which carries both
    `429` and `insufficient_quota`) regressed to rate_limit until the quota
    markers were checked first. Keep the status in the fixture so the precedence
    stays covered.
    """
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=0,
        has_assistant_turn=False,
        error_text=(
            "Error code: 429 - {'error': {'message': 'You exceeded your current "
            "quota, please check your plan and billing details.', "
            "'type': 'insufficient_quota', 'code': 'insufficient_quota'}}"
        ),
    )
    assert result == FAILURE_REASON_QUOTA


def test_classify_quota_codex_usage_limit_exceeded():
    """Codex/ChatGPT subscription usage cap → FAILURE_REASON_QUOTA, not noop-hard.

    The recorder surfaces `codex_error_info:usage_limit_exceeded` when the
    ChatGPT subscription hits its usage limit. Before the marker existed this
    fell through to pre_response_api_failure/nonzero_exit_unclassified and was
    bucketed as `noop-hard`, polluting the code-family dispatch-realization
    readout with quota deaths (2026-11-30 session 7042).
    """
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=196,
        input_tokens=0,
        has_assistant_turn=False,
        error_text=(
            "error: codex_error_info:usage_limit_exceeded; You've hit your usage "
            "limit. Visit https://chatgpt.com/settings/usage to purchase more "
            "credits or try again at Dec 3rd, 2026 2:05 PM."
        ),
    )
    assert result == FAILURE_REASON_QUOTA


def test_classify_auth_body_is_not_quota():
    """A 401/403 credential body must not be masked as quota by the new markers."""
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=0,
        has_assistant_turn=False,
        error_text="HTTP/1.1 401 Unauthorized: invalid API key provided",
    )
    assert result != FAILURE_REASON_QUOTA


def test_classify_quota_http_402_insufficient_credits():
    """HTTP 402 credit exhaustion is deterministic quota failure, not retryable startup loss."""
    messages = (
        "Error code: 402 - Insufficient credits. Add more credits.",
        "API error (status 402 Payment Required): usage balance exhausted",
        "'previous_errors': [{'code': 402, 'message': 'can only afford 16 tokens'}]",
        '"http_status": 402',
        "API error status: 402",
        "copilot session.error type=other; status=402",
    )
    for message in messages:
        result = classify_failure_reason(
            exit_code=1,
            duration_seconds=41,
            input_tokens=0,
            has_assistant_turn=False,
            error_text=message,
        )
        assert result == FAILURE_REASON_QUOTA, message


def test_classify_bare_status_402_is_not_quota():
    """Whitespace-only ``status 402`` is not an HTTP status line.

    Guards the 402 matcher from the extra ``status 402`` alternative that
    classified incidental prose as quota. Delimited forms and the explicit
    ``402 Payment Required`` phrase stay quota (see the sibling test).
    """
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=41,
        input_tokens=0,
        has_assistant_turn=True,
        error_text="status 402 of the account is fine",
    )
    assert result != FAILURE_REASON_QUOTA


def test_classify_invalid_request_http_400_unsupported_model():
    """A precise API 400 is a bad request and must never enter first-response retry."""
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=59,
        input_tokens=0,
        has_assistant_turn=False,
        error_text=(
            "Codex API error 400: The gpt-5.4 model is not supported when using "
            "Codex with a ChatGPT account."
        ),
    )
    assert result == FAILURE_REASON_INVALID_REQUEST


def test_classify_quota_wins_over_http_400_marker():
    """A 400 status line that also carries a quota marker is billing, not bad request."""
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=0,
        has_assistant_turn=False,
        error_text="HTTP/1.1 400 Bad Request: quota_exceeded for this account",
    )
    assert result == FAILURE_REASON_QUOTA


def test_classify_quota_precedes_rate_limit_marker():
    """429 body that also says 'rate limit' of an account with no credits → quota."""
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=0,
        has_assistant_turn=False,
        error_text=(
            "HTTP 429 rate limit exceeded - insufficient_quota: You exceeded your current quota"
        ),
    )
    assert result == FAILURE_REASON_QUOTA


def test_classify_auth_with_incidental_billing_mention():
    """A 401 mentioning billing is auth, not quota.

    Guards the breadth of the quota branch. Because quota is checked before auth,
    any generic billing phrase would mask a credential failure: the bare
    "billing" substring matched "contact billing support", and "billing details"
    matched OpenAI's own 401 body ("Check your plan and billing details."), which
    describes an invalid API key. Neither phrase may appear in the quota markers.
    """
    for message in (
        "Invalid API key. Contact billing support if you believe this is an error.",
        "Incorrect API key provided. Check your plan and billing details.",
    ):
        result = classify_failure_reason(
            exit_code=1,
            duration_seconds=30,
            input_tokens=0,
            has_assistant_turn=False,
            error_text=f"Error code: 401 - {{'error': {{'message': '{message}'}}}}",
        )
        assert result == FAILURE_REASON_AUTH, message


def test_record_has_any_content_tool_use():
    """_record_has_any_content returns True for tool_use-only CC assistant turns."""
    rec = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "toolu_x", "name": "Read", "input": {}}],
        },
    }
    assert _record_has_any_content(rec) is True


def test_capture_cc_session_with_assistant_not_pre_response(tmp_path: Path):
    """A CC-format trajectory with assistant response must not get pre_response class."""
    traj = tmp_path / "conversation.jsonl"
    cc_record = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "Sure, I can do that."}],
        },
    }
    traj.write_text(json.dumps(cc_record) + "\n", encoding="utf-8")
    reason, _ = capture_session_failure(
        exit_code=1,
        duration_seconds=45,
        input_tokens=0,
        trajectory_path=traj,
        harness_stderr_path=None,
    )
    assert reason == FAILURE_REASON_NONZERO


def test_classify_cc_weekly_limit_copy():
    """CC user-facing weekly-limit copy has 'limit' but not 'rate'."""
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=53,
        input_tokens=0,
        has_assistant_turn=True,
        error_text="You've hit your weekly limit · resets Sep 1, 6pm (UTC)",
    )
    assert result == FAILURE_REASON_RATE_LIMIT


def test_capture_cc_weekly_limit_stream_json(tmp_path: Path):
    """CC seven_day weekly-limit stream-json must classify as rate_limit.

    Live 2026-08-31 email-run storm (13/13 surviving logs): synthetic assistant
    turn + rate_limit_event + api_error_status=429. Content-only extraction
    previously returned nonzero_exit_unclassified because has_assistant_turn
    blocked the pre_response fallback and the visible copy never said 'rate'.
    """
    traj = tmp_path / "conversation.jsonl"
    records = [
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "rejected",
                "rateLimitType": "seven_day",
                "overageStatus": "rejected",
            },
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "model": "<synthetic>",
                "content": [
                    {
                        "type": "text",
                        "text": "You've hit your weekly limit · resets Sep 1, 6pm (UTC)",
                    }
                ],
            },
            "error": "rate_limit",
            "is_api_error_message": True,
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "api_error_status": 429,
            "result": "You've hit your weekly limit · resets Sep 1, 6pm (UTC)",
            "num_turns": 1,
        },
    ]
    traj.write_text(
        "".join(json.dumps(rec) + "\n" for rec in records),
        encoding="utf-8",
    )
    reason, err = capture_session_failure(
        exit_code=1,
        duration_seconds=53,
        input_tokens=0,
        trajectory_path=traj,
        harness_stderr_path=None,
    )
    assert reason == FAILURE_REASON_RATE_LIMIT
    assert err is not None
    assert "429" in err or "rate_limit" in err or "weekly limit" in err.lower()


def test_capture_cc_camelcase_oauth_error_ignores_prompt_prose(tmp_path: Path):
    """Current CC OAuth errors outrank unrelated failure words in the prompt."""
    traj = tmp_path / "conversation.jsonl"
    records = [
        {
            "type": "attachment",
            "content": "If the selected lane failed, document the blocker.",
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "model": "<synthetic>",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Your organization has disabled Claude subscription "
                            "access for Claude Code"
                        ),
                    }
                ],
            },
            "error": "oauth_org_not_allowed",
            "isApiErrorMessage": True,
            "apiErrorStatus": 403,
            "apiErrorCode": "oauth_not_allowed_for_organization",
        },
        {
            "type": "attachment",
            "content": "A second claim denied means the selected lane failed.",
        },
    ]
    traj.write_text(
        "".join(json.dumps(rec) + "\n" for rec in records),
        encoding="utf-8",
    )

    reason, err = capture_session_failure(
        exit_code=1,
        duration_seconds=48,
        input_tokens=0,
        trajectory_path=traj,
        harness_stderr_path=None,
    )

    assert reason == FAILURE_REASON_AUTH
    assert err is not None
    assert "api_error_status:403" in err
    assert "oauth_not_allowed_for_organization" in err
    assert "selected lane failed" not in err


def test_capture_allowed_rate_limit_event_not_rate_limit(tmp_path: Path):
    """An informational allowed rate_limit_event must not classify a later exit."""
    traj = tmp_path / "conversation.jsonl"
    records = [
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "rateLimitType": "five_hour",
            },
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Sure, I can do that."}],
            },
        },
    ]
    traj.write_text(
        "".join(json.dumps(rec) + "\n" for rec in records),
        encoding="utf-8",
    )
    reason, _ = capture_session_failure(
        exit_code=1,
        duration_seconds=45,
        input_tokens=0,
        trajectory_path=traj,
        harness_stderr_path=None,
    )
    assert reason == FAILURE_REASON_NONZERO


RESPONSES_OVERLOAD = (
    "Responses stream error: server_is_overloaded: "
    "Our servers are currently overloaded. Please try again later."
)


@pytest.mark.parametrize("error", [RESPONSES_OVERLOAD, "server_is_overloaded"])
def test_classify_responses_overloaded(error: str):
    assert (
        classify_failure_reason(
            exit_code=1,
            duration_seconds=300,
            input_tokens=100,
            has_assistant_turn=True,
            error_text=error,
        )
        == FAILURE_REASON_UPSTREAM_OVERLOADED
    )


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("HTTP 429 Too Many Requests: ", FAILURE_REASON_RATE_LIMIT),
        ("insufficient_quota: ", FAILURE_REASON_QUOTA),
        ("HTTP 400 Bad Request: ", FAILURE_REASON_INVALID_REQUEST),
        ("llm_openai.py IndexError: list index out of range\n", FAILURE_REASON_MODEL_STREAM_CRASH),
        ("401 Unauthorized: ", FAILURE_REASON_UPSTREAM_OVERLOADED),
    ],
)
def test_responses_overload_preserves_specific_failure_precedence(prefix: str, expected: str):
    assert (
        classify_failure_reason(
            exit_code=1,
            duration_seconds=300,
            input_tokens=100,
            has_assistant_turn=True,
            error_text=prefix + RESPONSES_OVERLOAD,
        )
        == expected
    )


def test_post_session_records_gptme_responses_terminal_overload(tmp_path: Path):
    """Use the native terminal system record, not an invented type=error shape."""
    traj = tmp_path / "conversation.jsonl"
    records = [
        {"role": "user", "content": "Do some work"},
        {"role": "assistant", "content": "Partial work before provider failure"},
        {
            "role": "system",
            "content": "error: generic\n" + RESPONSES_OVERLOAD,
            "metadata": {"error": True, "error_class": "generic", "exit_code": 1},
        },
    ]
    traj.write_text("".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")
    store = SessionStore(sessions_dir=tmp_path / "sessions")
    result = post_session(
        store=store,
        harness="gptme",
        exit_code=1,
        duration_seconds=300,
        trajectory_path=traj,
    )
    assert result.record.failure_reason == FAILURE_REASON_UPSTREAM_OVERLOADED
    assert result.record.outcome == "failed"
    assert result.record.exit_code == 1
    assert _trajectory_has_assistant(traj)
    assert result.record.error is not None
    assert RESPONSES_OVERLOAD in result.record.error
    assert store.load_all()[0].failure_reason == FAILURE_REASON_UPSTREAM_OVERLOADED


@pytest.mark.parametrize("has_assistant", [False, True])
@pytest.mark.parametrize("exit_code", [0, 1, 124])
def test_capture_responses_overload_stderr(tmp_path: Path, has_assistant: bool, exit_code: int):
    traj = tmp_path / "conversation.jsonl"
    traj.write_text(
        json.dumps({"role": "assistant" if has_assistant else "user", "content": "hello"}) + "\n",
        encoding="utf-8",
    )
    stderr = tmp_path / "harness.stderr"
    stderr.write_text(RESPONSES_OVERLOAD, encoding="utf-8")
    reason, detail = capture_session_failure(
        exit_code=exit_code,
        duration_seconds=30,
        input_tokens=100 if has_assistant else 0,
        trajectory_path=traj,
        harness_stderr_path=stderr,
    )
    if exit_code == 0:
        assert (reason, detail) == (None, None)
    else:
        expected = (
            FAILURE_REASON_TIMEOUT if exit_code == 124 else FAILURE_REASON_UPSTREAM_OVERLOADED
        )
        assert reason == expected
        assert detail == RESPONSES_OVERLOAD


@pytest.mark.parametrize("role", ["user", "system"])
@pytest.mark.parametrize("metadata", [{}, {"error": False}, {"error": "true"}])
def test_responses_overload_in_prompt_is_not_failure_evidence(
    tmp_path: Path, role: str, metadata: dict
):
    traj = tmp_path / "conversation.jsonl"
    traj.write_text(
        json.dumps(
            {"role": role, "content": "Quoted example: " + RESPONSES_OVERLOAD, "metadata": metadata}
        )
        + "\n",
        encoding="utf-8",
    )
    assert _extract_trajectory_error_line(traj) is None
    reason, detail = capture_session_failure(
        exit_code=1,
        duration_seconds=300,
        input_tokens=100,
        trajectory_path=traj,
        harness_stderr_path=None,
    )
    assert reason == FAILURE_REASON_NONZERO
    assert detail is None


def test_classify_upstream_overloaded():
    """Provider model-capacity errors classify distinctly from a generic crash."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=443,
        input_tokens=3_695_970,
        has_assistant_turn=False,
        error_text=(
            "error: codex_error_info:server_overloaded; "
            "Selected model is at capacity. Please try a different model."
        ),
    )
    assert reason == FAILURE_REASON_UPSTREAM_OVERLOADED


def test_classify_model_stream_crash():
    """gptme's OpenAI stream IndexError classifies distinctly from a generic crash."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=63,
        input_tokens=142_000,
        has_assistant_turn=True,
        error_text=(
            "Traceback (most recent call last):\n"
            '  File "gptme/llm/llm_openai.py", line 901, in stream\n'
            "IndexError: list index out of range"
        ),
    )
    assert reason == FAILURE_REASON_MODEL_STREAM_CRASH


def test_list_index_error_without_stream_context_stays_unclassified():
    """An unrelated IndexError must not be mislabeled as a model stream crash."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=63,
        input_tokens=142_000,
        has_assistant_turn=True,
        error_text="IndexError: list index out of range",
    )
    assert reason == FAILURE_REASON_NONZERO


def test_classify_quota_precedes_model_stream_crash():
    """Quota exhaustion still wins when the same blob also has a stream IndexError."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=63,
        input_tokens=142_000,
        has_assistant_turn=True,
        error_text=(
            "Error code: 429 - {'error': {'type': 'insufficient_quota'}}\n"
            "Traceback (most recent call last):\n"
            '  File "gptme/llm/llm_openai.py", line 901, in stream\n'
            "IndexError: list index out of range"
        ),
    )
    assert reason == FAILURE_REASON_QUOTA


def test_classify_traceback_line_429_does_not_swallow_stream_crash():
    """Traceback ``line 429`` is not an HTTP 429; the stream crash still wins."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=63,
        input_tokens=142_000,
        has_assistant_turn=True,
        error_text=(
            "Traceback (most recent call last):\n"
            '  File "gptme/llm/llm_openai.py", line 429, in stream\n'
            "IndexError: list index out of range"
        ),
    )
    assert reason == FAILURE_REASON_MODEL_STREAM_CRASH


def test_classify_http_429_precedes_model_stream_crash():
    """A genuine HTTP 429 is still a rate limit even if the parser also crashed."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=63,
        input_tokens=142_000,
        has_assistant_turn=True,
        error_text=(
            "HTTP/1.1 429 Too Many Requests\n"
            "Traceback (most recent call last):\n"
            '  File "gptme/llm/llm_openai.py", line 901, in stream\n'
            "IndexError: list index out of range"
        ),
    )
    assert reason == FAILURE_REASON_RATE_LIMIT


def test_in_streaming_mode_indexerror_without_llm_openai_stays_unclassified():
    """Bare ``in stream`` must not label an unrelated IndexError as a gptme crash."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=63,
        input_tokens=142_000,
        has_assistant_turn=True,
        error_text="IndexError: list index out of range in streaming mode",
    )
    assert reason == FAILURE_REASON_NONZERO


def test_capture_model_stream_crash_from_harness_stderr(tmp_path: Path):
    """The live f6d3 stderr signature survives the capture path."""
    stderr = tmp_path / "harness.stderr"
    stderr.write_text(
        "ERROR Fatal error occurred\n"
        "ERROR list index out of range\n"
        "ERROR at /opt/gptme/gptme/llm/llm_openai.py:1679 in stream\n",
        encoding="utf-8",
    )

    reason, detail = capture_session_failure(
        exit_code=1,
        duration_seconds=63,
        input_tokens=142_000,
        trajectory_path=None,
        harness_stderr_path=stderr,
    )

    assert reason == FAILURE_REASON_MODEL_STREAM_CRASH
    assert detail is not None
    assert "list index out of range" in detail


def test_classify_rate_limit_precedes_overload():
    """A genuine 429 body that also mentions overload stays rate_limit."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=100,
        has_assistant_turn=True,
        error_text="429 Too Many Requests: server overloaded",
    )
    assert reason == FAILURE_REASON_RATE_LIMIT


def test_capture_codex_task_complete_overload(tmp_path: Path):
    """Codex nests the failure under payload.error on an event_msg record.

    Regression: the message body has no error keyword and the machine code lives
    in payload.error.codex_error_info, so the session previously recorded as
    nonzero_exit_unclassified with error=None — hiding an arm that was simply
    at provider capacity.
    """
    traj = tmp_path / "rollout.jsonl"
    records = [
        {"type": "session_meta", "payload": {"id": "x"}},
        {"type": "event_msg", "payload": {"type": "task_started"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "working on it"}],
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "error": {
                    "message": "Selected model is at capacity. Please try a different model.",
                    "codex_error_info": "server_overloaded",
                },
            },
        },
    ]
    traj.write_text(
        "".join(json.dumps(rec) + "\n" for rec in records),
        encoding="utf-8",
    )

    reason, err = capture_session_failure(
        exit_code=1,
        duration_seconds=443,
        input_tokens=3_695_970,
        trajectory_path=traj,
        harness_stderr_path=None,
    )

    assert reason == FAILURE_REASON_UPSTREAM_OVERLOADED
    assert err is not None
    assert "server_overloaded" in err
    assert "Selected model is at capacity" in err


def test_classify_overload_beats_loose_rate_limit_substring():
    """A capacity body that also says 'rate'/'limit' is not an account rate limit."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=100,
        has_assistant_turn=True,
        error_text=(
            "error: codex_error_info:server_overloaded; "
            "The model is at capacity due to rate limit constraints upstream"
        ),
    )
    assert reason == FAILURE_REASON_UPSTREAM_OVERLOADED


def test_structured_error_signals_extracts_codex_payload_error():
    """Pin the exact signal produced from a Codex payload.error record."""
    rec = {
        "type": "event_msg",
        "payload": {
            "type": "task_complete",
            "error": {
                "message": "Selected model is at capacity. Please try a different model.",
                "codex_error_info": "server_overloaded",
            },
        },
    }
    assert _structured_error_signals(rec) == [
        "error: codex_error_info:server_overloaded; "
        "Selected model is at capacity. Please try a different model."
    ]


@pytest.mark.parametrize("indicator", ["model is at capacity", "server_is_overloaded"])
def test_structured_error_signals_keeps_overload_past_truncation(indicator: str):
    """An overload phrase beyond the stored cut still classifies as overload."""
    rec = {
        "type": "event_msg",
        "payload": {
            "type": "task_complete",
            "error": {"message": ("x" * 600) + " " + indicator},
        },
    }
    signals = _structured_error_signals(rec)
    assert any(FAILURE_REASON_UPSTREAM_OVERLOADED in signal for signal in signals)
    # The marker alone must drive classification when the phrase itself was cut
    # — including after the extractor's 500-char cut of the joined signal.
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=60,
        input_tokens=100,
        has_assistant_turn=True,
        error_text="; ".join(signals)[:500],
    )
    assert reason == FAILURE_REASON_UPSTREAM_OVERLOADED


def test_error_line_prefers_http_status_over_numeric_substring(tmp_path: Path):
    """A trailing numeric field containing "402" must not mask the real error.

    Grok trajectories end with usage metadata (``"costUsdTicks": 402322000``).
    The bare ``402`` alternation matched it and "last match wins" shadowed the
    earlier ``402 Payment Required`` line, so an infrastructure death
    classified as ``nonzero_exit_unclassified`` instead of quota — the judge
    then scored the pre-work death as a low but numeric reward.
    """
    traj = tmp_path / "grok.jsonl"
    traj.write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": (
                    "HTTP/1.1 402 Payment Required): " "Grok Build usage balance exhausted"
                ),
            }
        )
        + "\n"
        + json.dumps({"type": "assistant", "message": '{"costUsdTicks": 402322000}'})
        + "\n",
        encoding="utf-8",
    )
    err = _extract_trajectory_error_line(traj)
    assert err is not None and "402 Payment Required" in err
    assert (
        classify_failure_reason(
            exit_code=1,
            duration_seconds=60,
            input_tokens=0,
            has_assistant_turn=True,
            error_text=err,
        )
        == FAILURE_REASON_QUOTA
    )


def test_error_line_regex_requires_status_code_boundaries():
    from gptme_sessions.failure_capture import _ERROR_LINE_RE

    # Numeric substrings of larger fields are not HTTP status codes.
    assert _ERROR_LINE_RE.search('"costUsdTicks": 402322000') is None
    assert _ERROR_LINE_RE.search('"http_status": 402') is not None
    # Decimal/comma-separated numeric fields are not status codes either
    # (\b does not treat '.' or ',' as word characters).
    assert _ERROR_LINE_RE.search("status: 402") is not None
    assert _ERROR_LINE_RE.search('"costUsd": 402.5') is None
    assert _ERROR_LINE_RE.search('"rate": 429,500') is None
    assert _ERROR_LINE_RE.search("HTTP/1.1 402 Payment Required") is not None
    # Alphanumeric adjacency is not a standalone code either.
    assert _ERROR_LINE_RE.search("402abc") is None
    assert _ERROR_LINE_RE.search("abc402") is None
    assert _ERROR_LINE_RE.search('"costUsdTicks402322000"') is None
    # Thousands-separated values are not codes.
    assert _ERROR_LINE_RE.search("1,402") is None
    # ...but a JSON value followed by a field comma IS a real code.
    assert _ERROR_LINE_RE.search('"http_status": 402,') is not None
    assert _ERROR_LINE_RE.search('{"http_status": 429, "quota": true}') is not None
    # A comma-separated list of statuses still matches.
    assert _ERROR_LINE_RE.search("401, 402") is not None


def test_classify_scattered_rate_and_limit_substrings_not_rate_limit():
    """'rate' from 'Auto-generated' + 'limit' from a gh echo is not a rate limit."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=106,
        input_tokens=30536,
        has_assistant_turn=False,
        error_text=(
            "Auto-generated conversation name: Backlog triage\n"
            "gh pass-through: gh issue list --limit 200\n"
            "ERROR Provider stream for openai-subscription/gpt-6.1-sol ended without any output"
        ),
    )
    assert reason != FAILURE_REASON_RATE_LIMIT


@pytest.mark.parametrize(
    "error_text",
    [
        "Rate limit reached for requests",
        "rate-limited by upstream",
        "error type: rate_limit_error",
        "RateLimit exceeded",
        "Too Many Requests",
    ],
)
def test_classify_rate_limit_phrases(error_text: str):
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=30,
        input_tokens=100,
        has_assistant_turn=True,
        error_text=error_text,
    )
    assert reason == FAILURE_REASON_RATE_LIMIT


def test_classify_empty_provider_stream_as_model_stream_crash():
    """gptme's EmptyStreamError: the provider stream ended without output (#1890)."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=106,
        input_tokens=30536,
        has_assistant_turn=False,
        error_text=(
            "gh pass-through: gh issue list --limit 200\n"
            "ERROR Provider stream for openai-subscription/gpt-6.1-sol ended without any output"
        ),
    )
    assert reason == FAILURE_REASON_MODEL_STREAM_CRASH


@pytest.mark.parametrize("input_tokens", [0, None])
def test_empty_provider_stream_before_any_tokens_stays_pre_response(input_tokens: int | None):
    """A fast empty stream before any token is accounted is a pre-response API failure.

    It must keep entering the pre_response startup-loss bucket; only an empty
    stream after the request was accounted is a model_stream_crash.
    """
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=20,
        input_tokens=input_tokens,
        has_assistant_turn=False,
        error_text="ERROR Provider stream for openai/gpt-5 ended without any output",
    )
    assert reason == FAILURE_REASON_PRE_RESPONSE


@pytest.mark.parametrize(
    ("provider_error", "expected"),
    [
        (
            "Responses stream error: server_is_overloaded: try later",
            FAILURE_REASON_UPSTREAM_OVERLOADED,
        ),
        (
            "Selected model is at capacity. Please try a different model.",
            FAILURE_REASON_UPSTREAM_OVERLOADED,
        ),
        ("Rate limit reached for requests", FAILURE_REASON_RATE_LIMIT),
        ("HTTP/1.1 429 Too Many Requests", FAILURE_REASON_RATE_LIMIT),
        ("401 Unauthorized: invalid credentials", FAILURE_REASON_AUTH),
    ],
)
def test_classify_provider_failure_precedes_empty_stream(provider_error: str, expected: str):
    """EmptyStreamError is a terminal symptom: a provider overload/rate-limit/auth
    failure in the same stderr tail is the root cause and must win."""
    reason = classify_failure_reason(
        exit_code=1,
        duration_seconds=106,
        input_tokens=30536,
        has_assistant_turn=False,
        error_text=(
            f"{provider_error}\n"
            "ERROR Provider stream for openai-subscription/gpt-6.1-sol ended without any output"
        ),
    )
    assert reason == expected


def test_empty_stream_is_not_auth_when_401_only_appears_inside_a_number():
    """A digit run like `1403` in the stderr tail is not an HTTP 401.

    The auth branch was a bare substring test, so `gh issue view 1403` (or a
    count, or a model id with a 20240401 date) short-circuited an empty-stream
    exit into FAILURE_REASON_AUTH and misled every post-mortem keyed on it.
    """
    result = classify_failure_reason(
        exit_code=1,
        duration_seconds=106,
        input_tokens=30536,
        has_assistant_turn=False,
        error_text=(
            "gh issue view 1403\n" "ERROR Provider stream for openai/gpt-5 ended without any output"
        ),
    )
    assert result == FAILURE_REASON_MODEL_STREAM_CRASH


@pytest.mark.parametrize(
    "error_text",
    [
        "Error code: 401 - {'error': {'message': 'Invalid API key'}}",
        "HTTP error: 401 Unauthorized — authentication failed",
        "status: 403",
        "401 Unauthorized: invalid credentials",
    ],
)
def test_real_401_and_403_texts_still_classify_as_auth(error_text: str):
    assert (
        classify_failure_reason(
            exit_code=1,
            duration_seconds=30,
            input_tokens=0,
            has_assistant_turn=False,
            error_text=error_text,
        )
        == FAILURE_REASON_AUTH
    )


_REFUSAL = (
    "This content was flagged for possible cybersecurity risk. If this seems wrong, "
    "try rephrasing your request."
)


def _classify(error_text: str, exit_code: int = 1) -> str:
    return classify_failure_reason(
        exit_code=exit_code,
        duration_seconds=400,
        input_tokens=1000,
        has_assistant_turn=True,
        error_text=error_text,
    )


@pytest.mark.parametrize(
    "error_text",
    [
        f"Responses stream error: cyber_policy: {_REFUSAL}",
        f"error: generic\nResponses stream error: cyber_policy: {_REFUSAL}",
        f"error: codex_error_info:cyber_policy; {_REFUSAL}",
        f"ERROR: {_REFUSAL}",
        f"stderr tail\n---\nERROR: {_REFUSAL}",
    ],
)
def test_classify_provider_refusal(error_text):
    assert _classify(error_text) == "provider_refusal"


@pytest.mark.parametrize(
    "error_text",
    [
        f'grep: state/x.md:12: "Responses stream error: cyber_policy: {_REFUSAL}"',
        f"- the worker died on `ERROR: {_REFUSAL}`",
        "Responses stream error: server_error: cyber_policy docs not found",
        "error: no test named test_cyber_policy",
    ],
)
def test_mentioning_a_refusal_is_not_one(error_text):
    assert _classify(error_text) == "nonzero_exit_unclassified"


@pytest.mark.parametrize(
    ("exit_code", "extra", "expected"),
    [
        (124, "", "timeout"),
        (1, "error: insufficient_quota", "quota"),
        (1, "HTTP/1.1 429 Too Many Requests", "rate_limit"),
    ],
)
def test_capacity_causes_win_over_refusal(exit_code, extra, expected):
    assert _classify(f"ERROR: {_REFUSAL}\n{extra}", exit_code) == expected


@pytest.mark.parametrize(
    "terminal",
    [
        {
            "role": "system",
            "content": f"error: generic\nResponses stream error: cyber_policy: {_REFUSAL}",
            "metadata": {"error": True, "error_class": "generic", "exit_code": 1},
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "error": {"message": _REFUSAL, "codex_error_info": "cyber_policy"},
            },
        },
    ],
)
def test_capture_provider_refusal_from_trajectory(tmp_path, terminal):
    path = tmp_path / "conversation.jsonl"
    records = [{"role": "assistant", "content": "working"}, terminal]
    path.write_text("\n".join(json.dumps(r) for r in records))
    reason, detail = capture_session_failure(
        exit_code=1,
        duration_seconds=400,
        input_tokens=1000,
        trajectory_path=path,
        harness_stderr_path=None,
    )
    assert reason == "provider_refusal"
    assert detail and "cyber_policy" in detail


@pytest.mark.parametrize("prefix", ["ERROR ", "ERROR: ", "error\t"])
@pytest.mark.parametrize("with_trajectory", [False, True])
def test_capture_provider_refusal_from_harness_stderr(tmp_path, prefix, with_trajectory):
    message = f"Responses stream error: cyber_policy: {_REFUSAL}"
    stderr = tmp_path / "stderr.log"
    stderr.write_text(f"{prefix}{message}\n")
    trajectory = tmp_path / "conversation.jsonl"
    trajectory.write_text(
        json.dumps({"role": "system", "content": message, "metadata": {"error": True}}) + "\n"
    )
    reason, detail = capture_session_failure(
        exit_code=1,
        duration_seconds=400,
        input_tokens=1000,
        trajectory_path=trajectory if with_trajectory else None,
        harness_stderr_path=stderr,
    )
    assert reason == "provider_refusal"
    assert detail == f"{prefix}{message}"


@pytest.mark.parametrize(
    "assistant",
    [
        {
            "role": "assistant",
            "content": f"Example:\n```text\nResponses stream error: cyber_policy: {_REFUSAL}\n```",
        },
        {"role": "assistant", "content": f"Responses stream error: cyber_policy: {_REFUSAL}"},
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": f"ERROR: {_REFUSAL}"}]},
        },
    ],
)
@pytest.mark.parametrize("stderr_text", [None, "ERROR llm_openai: list index out of range\n"])
def test_assistant_refusal_example_is_not_failure_evidence(tmp_path, assistant, stderr_text):
    trajectory = tmp_path / "conversation.jsonl"
    trajectory.write_text(json.dumps(assistant) + "\n")
    stderr = tmp_path / "stderr.log"
    if stderr_text:
        stderr.write_text(stderr_text)
    reason, detail = capture_session_failure(
        exit_code=1,
        duration_seconds=400,
        input_tokens=1000,
        trajectory_path=trajectory,
        harness_stderr_path=stderr if stderr_text else None,
    )
    assert reason == ("model_stream_crash" if stderr_text else "nonzero_exit_unclassified")
    assert detail == (stderr_text.strip() if stderr_text else None)


@pytest.mark.parametrize("message", [_REFUSAL, f"error: {_REFUSAL}"])
@pytest.mark.parametrize("source", ["system", "result"])
def test_capture_bare_refusal_from_explicit_error_record(tmp_path, message, source):
    trajectory = tmp_path / "conversation.jsonl"
    record = (
        {"role": "system", "content": message, "metadata": {"error": True}}
        if source == "system"
        else {"type": "result", "is_error": True, "result": message}
    )
    trajectory.write_text(json.dumps(record) + "\n")
    reason, detail = capture_session_failure(
        exit_code=1,
        duration_seconds=400,
        input_tokens=1000,
        trajectory_path=trajectory,
        harness_stderr_path=None,
    )
    assert reason == "provider_refusal"
    assert detail == message
