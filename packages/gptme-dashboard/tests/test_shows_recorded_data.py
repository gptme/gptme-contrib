"""The dashboard shows what its own APIs and the workspace's files record."""

import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import gptme_dashboard
import pytest
from gptme_dashboard.generate import collect_workspace_data
from gptme_dashboard.server import create_app


def _org_card(tmp_path, services, sessions):
    """The /api/org card of one peer that answers like the real API."""
    (tmp_path / "gptme.toml").write_text('[agent]\nname = "Bob"\n')
    org = tmp_path / "org.toml"
    org.write_text('[[agents]]\nname = "bob"\napi = "http://peer"\n')

    def fetch(url, timeout=5):
        if "/api/services" in url:
            return {"services": services}
        if "/api/sessions" in url:
            return {"sessions": sessions, "total": len(sessions)}
        return {} if "/api/tasks" not in url else []

    with patch("gptme_dashboard.server._fetch_json", side_effect=fetch):
        app = create_app(tmp_path, site_dir=tmp_path / "_site", org_config=org)
        return app.test_client().get("/api/org").get_json()["agents"][0]


def test_org_card_lists_only_running_services(tmp_path):
    states = {
        "ok": "active",
        "agent-session": "activating",  # a oneshot unit during its run
        "stopped": "inactive",
        "crashed": "failed",
    }
    services = [{"name": name, "active": state} for name, state in states.items()]
    assert _org_card(tmp_path, services, [])["running_services"] == ["ok", "agent-session"]


def test_org_card_shows_last_session(tmp_path):
    sessions = [{"timestamp": "2026-12-28T00:00:00+00:00"}]
    assert _org_card(tmp_path, [], sessions)["last_session"] == "2026-12-28T00:00:00+00:00"


@pytest.fixture
def store_client(tmp_path):
    pytest.importorskip("gptme_sessions")
    from gptme_sessions.record import SessionRecord
    from gptme_sessions.store import SessionStore

    (tmp_path / "gptme.toml").write_text('[agent]\nname = "Bob"\n')
    store = SessionStore(sessions_dir=tmp_path / "state" / "sessions")
    now = datetime.now(timezone.utc).isoformat()
    for i, (model, harness) in enumerate(
        [
            ("anthropic/claude-sonnet-4-6", "gptme"),
            ("claude-sonnet-4-6", "claude-code"),
            ("openrouter/openai/gpt-5", "gptme"),
            (None, None),
        ]
    ):
        store.append(SessionRecord(session_id=f"s{i}", model=model, harness=harness, timestamp=now))
    return create_app(tmp_path, site_dir=tmp_path / "_site").test_client()


@pytest.mark.parametrize("name", ["model", "harness"])
def test_every_filter_option_finds_its_sessions(store_client, name):
    stats = store_client.get("/api/sessions/stats").get_json()[f"by_{name}"]
    found = {
        option: store_client.get("/api/sessions", query_string={name: option}).get_json()["total"]
        for option in stats
    }
    assert found == {option: s["total"] for option, s in stats.items()}


def test_model_filter_still_accepts_the_full_name(store_client):
    query = {"model": "anthropic/claude-sonnet-4-6"}
    assert store_client.get("/api/sessions", query_string=query).get_json()["total"] == 1


def test_readme_is_not_a_summary(tmp_path):
    daily = tmp_path / "knowledge" / "summaries" / "daily"
    daily.mkdir(parents=True)
    (daily / "README.md").write_text("# About this folder\n")
    (daily / "2026-12-27.md").write_text("Did things\n")
    data = collect_workspace_data(tmp_path)
    assert [s["period"] for s in data["summaries"]] == ["2026-12-27"]
    assert data["stats"]["total_summaries"] == 1


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize(
    "timestamp,shown",
    [
        ("2026-12-28", r"2026-12-28"),
        # The order and separators depend on Node's locale data
        ("2026-12-28T12:00:00+00:00", r"(?=.*28).*\b0?7:00:00.*"),
        ("", ""),
    ],
)
def test_session_time_west_of_utc(timestamp, shown):
    """A bare date (sent when there is no session store) must keep its day."""
    page = Path(gptme_dashboard.__file__).parent / "templates" / "index.html"
    match = re.search(r"const time = s\.timestamp.*;", page.read_text(encoding="utf-8"))
    assert match
    script = f'const s = {{timestamp: "{timestamp}"}}; {match.group(0)} console.log(time)'
    node = shutil.which("node")
    assert node
    out = subprocess.run(
        [node, "-e", script],
        env={"TZ": "America/New_York", "LANG": "en_US.UTF-8"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert re.fullmatch(shown, out.strip()), out


def test_log_scan_does_not_make_up_a_time(tmp_path):
    """A gptme log folder's name has only a date."""
    from gptme_dashboard.server import _scan_gptme_logs_basic

    today = datetime.now().strftime("%Y-%m-%d")
    session = tmp_path / "logs" / f"{today}-brave-fox"
    session.mkdir(parents=True)
    (session / "conversation.jsonl").write_text("{}\n")
    with patch("gptme_dashboard.server._gptme_logs_dir", return_value=tmp_path / "logs"):
        assert [s["date"] for s in _scan_gptme_logs_basic(tmp_path)] == [today]
