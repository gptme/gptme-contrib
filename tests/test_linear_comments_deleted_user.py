"""Linear returns user: null for comments from integrations or removed users."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent.parent / "scripts" / "linear"
sys.path.insert(0, str(SCRIPT_DIR))

spec = importlib.util.spec_from_file_location(
    "linear_activity_comments", SCRIPT_DIR / "linear-activity.py"
)
assert spec is not None and spec.loader is not None
linear_activity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(linear_activity)


def test_get_comments_null_user(monkeypatch, capsys):
    comment = {
        "id": "c1",
        "body": "hello",
        "createdAt": "2026-01-01T00:00:00Z",
        "user": None,
    }
    issue = {"identifier": "ENG-1", "title": "T", "comments": {"nodes": [comment]}}
    monkeypatch.setattr(
        linear_activity, "_graphql_request", lambda *a, **k: {"issue": issue}
    )

    assert linear_activity.get_comments("ENG-1") == [comment]
    assert "--- Unknown (2026-01-01) ---" in capsys.readouterr().out
