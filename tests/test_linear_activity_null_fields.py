"""Regression tests for null nested JSON fields in linear-activity.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT_DIR = Path(__file__).parent.parent / "scripts" / "linear"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

LINEAR_ACTIVITY_PATH = SCRIPT_DIR / "linear-activity.py"


def load_activity_module() -> Any:
    """Import linear-activity.py as a module."""
    spec = importlib.util.spec_from_file_location(
        "linear_activity_null_test", LINEAR_ACTIVITY_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_emit_activity_null_create_raises_api_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = load_activity_module()
    monkeypatch.setattr(
        mod, "_graphql_request", lambda *a, **kw: {"agentActivityCreate": None}
    )
    with pytest.raises(mod.APIError):
        mod.emit_activity("sess-1", "hello")


def test_emit_activity_null_agent_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = load_activity_module()
    monkeypatch.setattr(
        mod,
        "_graphql_request",
        lambda *a, **kw: {
            "agentActivityCreate": {"success": True, "agentActivity": None}
        },
    )
    assert mod.emit_activity("sess-1", "hello") == "unknown"


def test_get_issue_null_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = load_activity_module()
    issue_data = {
        "id": "1",
        "identifier": "ENG-1",
        "title": "Test issue",
        "url": "https://linear.app/test/issue/ENG-1",
        "state": {"name": "Todo", "type": "unstarted"},
        "labels": None,
    }
    monkeypatch.setattr(mod, "_graphql_request", lambda *a, **kw: {"issue": issue_data})
    result = mod.get_issue("ENG-1")
    assert result["identifier"] == "ENG-1"


def test_get_comments_null_comments_and_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = load_activity_module()
    monkeypatch.setattr(
        mod,
        "_graphql_request",
        lambda *a, **kw: {
            "issue": {"identifier": "ENG-1", "title": "T", "comments": None}
        },
    )
    assert mod.get_comments("ENG-1") == []

    monkeypatch.setattr(
        mod,
        "_graphql_request",
        lambda *a, **kw: {
            "issue": {"identifier": "ENG-1", "title": "T", "comments": {"nodes": None}}
        },
    )
    assert mod.get_comments("ENG-1") == []


def test_get_states_null_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = load_activity_module()
    monkeypatch.setattr(
        mod,
        "_graphql_request",
        lambda *a, **kw: {"team": {"name": "Eng", "states": None}},
    )
    assert mod.get_states(team_key="ENG") == []

    monkeypatch.setattr(
        mod, "_graphql_request", lambda *a, **kw: {"workflowStates": None}
    )
    assert mod.get_states() == []

    monkeypatch.setattr(
        mod,
        "_graphql_request",
        lambda *a, **kw: {
            "workflowStates": {
                "nodes": [
                    {
                        "id": "s1",
                        "name": "Todo",
                        "type": "unstarted",
                        "team": None,
                        "position": 0,
                    }
                ]
            }
        },
    )
    states = mod.get_states()
    assert len(states) == 1
    assert states[0]["id"] == "s1"


def test_get_notifications_null_notifications(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = load_activity_module()
    monkeypatch.setattr(
        mod, "_graphql_request", lambda *a, **kw: {"notifications": None}
    )
    assert mod.get_notifications() == []


def test_list_users_null_users(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = load_activity_module()
    monkeypatch.setattr(mod, "_graphql_request", lambda *a, **kw: {"users": None})
    assert mod.list_users() == []


def test_get_user_issues_null_users_and_assigned_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = load_activity_module()
    monkeypatch.setattr(mod, "_graphql_request", lambda *a, **kw: {"users": None})
    with pytest.raises(mod.NotFoundError):
        mod.get_user_issues("alice")

    responses = iter(
        [
            {
                "users": {
                    "nodes": [{"id": "u1", "name": "Alice", "displayName": "Alice"}]
                }
            },
            {"user": {"name": "Alice", "assignedIssues": None}},
        ]
    )
    monkeypatch.setattr(mod, "_graphql_request", lambda *a, **kw: next(responses))
    assert mod.get_user_issues("alice") == []


def test_update_issue_null_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = load_activity_module()

    responses = iter(
        [
            {"issue": {"id": "i1", "identifier": "ENG-1"}},
            {"issueUpdate": None},
        ]
    )
    monkeypatch.setattr(mod, "_graphql_request", lambda *a, **kw: next(responses))
    with pytest.raises(mod.APIError):
        mod.update_issue("ENG-1", state_id="s1")

    responses = iter(
        [
            {"issue": {"id": "i1", "identifier": "ENG-1"}},
            {"issueUpdate": {"success": True, "issue": None}},
        ]
    )
    monkeypatch.setattr(mod, "_graphql_request", lambda *a, **kw: next(responses))
    assert mod.update_issue("ENG-1", state_id="s1") == {}

    responses = iter(
        [
            {"issue": {"id": "i1", "identifier": "ENG-1"}},
            {
                "issueUpdate": {
                    "success": True,
                    "issue": {"identifier": "ENG-1", "state": None, "assignee": None},
                }
            },
        ]
    )
    monkeypatch.setattr(mod, "_graphql_request", lambda *a, **kw: next(responses))
    updated = mod.update_issue("ENG-1", state_id="s1", assignee_id="u1")
    assert updated["identifier"] == "ENG-1"


def test_add_comment_null_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = load_activity_module()

    responses = iter(
        [
            {"issue": {"id": "i1", "identifier": "ENG-1"}},
            {"commentCreate": None},
        ]
    )
    monkeypatch.setattr(mod, "_graphql_request", lambda *a, **kw: next(responses))
    with pytest.raises(mod.APIError):
        mod.add_comment("ENG-1", "hi")

    responses = iter(
        [
            {"issue": {"id": "i1", "identifier": "ENG-1"}},
            {"commentCreate": {"success": True, "comment": None}},
        ]
    )
    monkeypatch.setattr(mod, "_graphql_request", lambda *a, **kw: next(responses))
    assert mod.add_comment("ENG-1", "hi") == {}
