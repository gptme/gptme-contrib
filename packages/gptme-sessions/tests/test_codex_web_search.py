"""Codex built-in web searches (``web_search_call``) are tool calls in the transcript."""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from gptme_session_records.signals import extract_from_path
from gptme_session_records.tool_breakdown import extract_tool_breakdown
from gptme_sessions.transcript import read_transcript

SID = "bbbbbbbb-2222-4333-8444-555555555555"


def rollout(home, *items):
    """A Codex rollout holding *items* as ``response_item`` payloads."""
    ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    path = home / f".codex/sessions/2026/12/28/rollout-2026-12-28T10-00-00-{SID}.jsonl"
    path.parent.mkdir(parents=True)
    rows = [("session_meta", {"id": SID, "originator": "codex_exec", "cwd": "/work/app"})]
    rows += [("response_item", item) for item in items]
    path.write_text(
        "".join(json.dumps({"type": t, "timestamp": ts, "payload": d}) + "\n" for t, d in rows)
    )
    return path


# Shapes seen in a real rollout: search carries query and queries, open_page a
# url, and an open_page can carry nothing but its type.
SEARCH = {
    "type": "web_search_call",
    "id": "ws_1",
    "status": "completed",
    "action": {"type": "search", "query": "zebra facts", "queries": ["zebra facts", "zebras"]},
}
OPEN_PAGE = {
    "type": "web_search_call",
    "id": "ws_2",
    "status": "completed",
    "action": {"type": "open_page", "url": "https://example.org/zebra"},
}
BARE_OPEN_PAGE = {
    "type": "web_search_call",
    "id": "ws_3",
    "status": "completed",
    "action": {"type": "open_page"},
}


def test_codex_web_search_is_a_tool_call(tmp_path):
    path = rollout(tmp_path, SEARCH)
    env = {**os.environ, "HOME": str(tmp_path)}
    for k in ("CLAUDE_CONFIG_DIR", "GPTME_SESSIONS_DIR", "CODEX_HOME"):
        env.pop(k, None)
    out = subprocess.run(
        [sys.executable, "-m", "gptme_sessions", "transcript", str(path), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr
    assert "zebra facts" in out.stdout


def test_each_web_search_action_is_its_own_call(tmp_path):
    messages = read_transcript(rollout(tmp_path, SEARCH, OPEN_PAGE, BARE_OPEN_PAGE)).messages
    calls = [m for m in messages if m.tool_name]
    assert [(m.role, m.tool_name, m.tool_call_id) for m in calls] == [
        ("assistant", "web_search", "ws_1"),
        ("assistant", "web_search", "ws_2"),
        ("assistant", "web_search", "ws_3"),
    ]
    assert [m.tool_input for m in calls] == [
        SEARCH["action"],
        OPEN_PAGE["action"],
        BARE_OPEN_PAGE["action"],
    ]
    assert all(m.cwd == "/work/app" for m in calls)


def test_a_web_search_without_an_action_still_counts(tmp_path):
    (call,) = read_transcript(rollout(tmp_path, {"type": "web_search_call", "id": "ws_9"})).messages
    assert call.tool_name == "web_search"
    assert call.tool_input == {}


def test_a_failed_web_search_is_an_error(tmp_path):
    failed = {**SEARCH, "status": "failed"}
    ok, bad = read_transcript(rollout(tmp_path, SEARCH, {**failed, "id": "ws_f"})).messages
    assert not ok.is_error
    assert bad.is_error


def test_session_records_count_web_searches(tmp_path):
    """The records count the same calls as the transcript, under the same name."""
    path = rollout(tmp_path, SEARCH, OPEN_PAGE, BARE_OPEN_PAGE)
    with path.open("a") as f:  # a later turn that only repeats a record
        f.write(json.dumps({"type": "turn_context", "payload": {}}) + "\n")
        f.write(json.dumps({"type": "response_item", "payload": SEARCH}) + "\n")
    signals = extract_from_path(path)
    assert signals["tool_calls"] == {"web_search": 3}
    assert signals["steps"] == 1


@pytest.mark.parametrize(
    "action", [SEARCH["action"], OPEN_PAGE["action"], BARE_OPEN_PAGE["action"], None]
)
def test_session_records_count_failed_web_search_once(tmp_path, action):
    failed = {"type": "web_search_call", "id": "ws_failed", "status": "failed"}
    if action is not None:
        failed["action"] = action
    path = rollout(tmp_path, SEARCH, failed)
    with path.open("a") as f:
        f.write(json.dumps({"type": "turn_context", "payload": {}}) + "\n")
        f.write(json.dumps({"type": "response_item", "payload": failed}) + "\n")

    signals = extract_from_path(path)
    assert signals["tool_calls"] == {"web_search": 2}
    assert signals["steps"] == 1
    assert signals["error_count"] == 1


def test_session_records_count_later_web_search_failure_once(tmp_path):
    pending = {**SEARCH, "status": "in_progress"}
    failed = {**SEARCH, "status": "failed"}
    path = rollout(tmp_path, pending)
    with path.open("a") as f:
        f.write(json.dumps({"type": "turn_context", "payload": {}}) + "\n")
        for payload in (failed, failed):
            f.write(json.dumps({"type": "response_item", "payload": payload}) + "\n")

    signals = extract_from_path(path)
    assert signals["tool_calls"] == {"web_search": 1}
    assert signals["steps"] == 1
    assert signals["error_count"] == 1


def test_tool_breakdown_counts_each_web_search_once():
    records = [{"type": "response_item", "payload": p} for p in (SEARCH, OPEN_PAGE, SEARCH)]
    assert extract_tool_breakdown(records, "codex")["tool_calls"] == {"web_search": 2}
