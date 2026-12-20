"""Tests for /api/sessions pagination and fallback scan behavior."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from gptme_dashboard.server import create_app


def test_api_sessions_fallback_scan_is_not_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The fallback scan reports all sessions, not only the static page's newest 50."""
    pytest.importorskip("gptme_sessions")
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "gptme.toml").write_text('[agent]\nname = "Busy"\n')
    logs = tmp_path / "logs"
    today = date.today().isoformat()
    for i in range(60):
        session_dir = logs / f"{today}-session-{i:02d}"
        session_dir.mkdir(parents=True)
        (session_dir / "conversation.jsonl").write_text(
            json.dumps({"role": "user", "content": "hi"}) + "\n"
        )
        (session_dir / "config.toml").write_text(f'[chat]\nworkspace = "{ws.as_posix()}"\n')
    monkeypatch.setenv("GPTME_LOGS_DIR", str(logs))
    monkeypatch.setenv("HOME", str(tmp_path))

    app = create_app(ws, site_dir=tmp_path / "site")
    app.config["TESTING"] = True

    with app.test_client() as c:
        assert c.get("/api/sessions/stats").get_json()["total"] == 60

        data = c.get("/api/sessions?limit=50").get_json()
        assert data["total"] == 60
        assert data["has_more"] is True

        data = c.get("/api/sessions?limit=50&offset=50").get_json()
        assert len(data["sessions"]) == 10
        assert data["has_more"] is False


def test_api_sessions_basic_fallback_scan_is_not_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The lightweight _scan_gptme_logs_basic fallback is not capped at 100 sessions."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "gptme.toml").write_text('[agent]\nname = "Busy"\n')
    logs = tmp_path / "xdg" / "gptme" / "logs"
    today = date.today().isoformat()
    for i in range(120):
        session_dir = logs / f"{today}-session-{i:03d}"
        session_dir.mkdir(parents=True)
        (session_dir / "conversation.jsonl").write_text(
            json.dumps({"role": "user", "content": "hi"}) + "\n"
        )
        (session_dir / "config.toml").write_text(f'workspace = "{ws.as_posix()}"\n')
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("gptme_dashboard.server._store_importable", False)
    monkeypatch.setattr("gptme_dashboard.generate.scan_recent_sessions", lambda *a, **kw: [])

    app = create_app(ws, site_dir=tmp_path / "site")
    app.config["TESTING"] = True

    with app.test_client() as c:
        assert c.get("/api/sessions/stats").get_json()["total"] == 120

        data = c.get("/api/sessions?limit=50&offset=50").get_json()
        assert data["total"] == 120
        assert len(data["sessions"]) == 50
        assert data["has_more"] is True

        data = c.get("/api/sessions?limit=50&offset=100").get_json()
        assert len(data["sessions"]) == 20
        assert data["has_more"] is False


def test_api_sessions_basic_fallback_skips_workspace_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A gptme session whose workspace is a parent of this one is not counted."""
    ws = tmp_path / "home" / "workspace"
    ws.mkdir(parents=True)
    (ws / "gptme.toml").write_text('[agent]\nname = "Busy"\n')
    logs = tmp_path / "xdg" / "gptme" / "logs"
    today = date.today().isoformat()
    for name, session_ws in [("own", ws), ("sub", ws / "sub"), ("parent", ws.parent)]:
        session_dir = logs / f"{today}-session-{name}"
        session_dir.mkdir(parents=True)
        (session_dir / "conversation.jsonl").write_text(
            json.dumps({"role": "user", "content": "hi"}) + "\n"
        )
        (session_dir / "config.toml").write_text(f'workspace = "{session_ws.as_posix()}"\n')
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr("gptme_dashboard.server._store_importable", False)
    monkeypatch.setattr("gptme_dashboard.generate.scan_recent_sessions", lambda *a, **kw: [])

    app = create_app(ws, site_dir=tmp_path / "site")
    app.config["TESTING"] = True

    with app.test_client() as c:
        assert c.get("/api/sessions/stats").get_json()["total"] == 2
