"""The session totals say which period they cover."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from gptme_dashboard.server import create_app


def _day(age: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=age)).isoformat()


@pytest.fixture
def store(tmp_path):
    pytest.importorskip("gptme_sessions")
    from gptme_sessions.record import SessionRecord
    from gptme_sessions.store import SessionStore

    (tmp_path / "gptme.toml").write_text('[agent]\nname = "Bob"\n')
    store = SessionStore(sessions_dir=tmp_path / "state" / "sessions")
    for age in (100, 60, 20, 1):
        store.append(SessionRecord(session_id=f"s{age}", model="opus", timestamp=_day(age)))
    return store


@pytest.fixture
def stats(tmp_path, store):
    client = create_app(tmp_path, site_dir=tmp_path / "_site").test_client()
    return lambda query="": client.get("/api/sessions/stats" + query).get_json()


def test_totals_without_archives_cover_everything(stats):
    assert stats()["total"] == 4
    assert stats()["period"] is None


def test_totals_that_leave_out_archives_say_so(store, stats):
    store.rotate(keep_days=30)
    assert stats()["total"] == 2
    assert stats()["period"] == {"oldest": store.load_all()[0].timestamp}


def test_oldest_session_is_the_earliest_instant(store, stats):
    from gptme_sessions.record import SessionRecord

    store.rotate(keep_days=30)
    # Both dates read 2026-12-08, but in UTC the second was on the 7th.
    for n, when in enumerate(["2026-12-08T01:00:00Z", "2026-12-08T03:00:00+09:00", "bad"]):
        store.append(SessionRecord(session_id=f"t{n}", model="opus", timestamp=when))
    with patch.object(type(store), "load_all", return_value=store.load_all()[-3:]):
        assert stats()["period"] == {"oldest": "2026-12-08T03:00:00+09:00"}


def test_day_filter_reads_archives_and_is_named(store, stats):
    store.rotate(keep_days=30)
    assert stats("?days=365")["total"] == 4
    assert stats("?days=365")["period"] == {"days": 365}
    assert stats("?days=0")["period"] == {"days": 30}


def test_log_scan_names_its_default_period(tmp_path):
    scanned = [{"date": "2026-12-28", "model": "opus", "harness": "gptme", "outcome": "noop"}]
    with patch("gptme_dashboard.generate.scan_recent_sessions", return_value=scanned):
        client = create_app(tmp_path, site_dir=tmp_path / "_site").test_client()
        assert client.get("/api/sessions/stats").get_json()["period"] == {"days": 30}


def test_archived_store_without_dated_records_still_says_so(store, stats):
    from gptme_sessions.record import SessionRecord

    store.rotate(keep_days=0)
    store.append(SessionRecord(session_id="undated", model="opus", timestamp="bad"))
    body = stats()
    assert body["total"] == 1
    assert body["period"] == {"oldest": None}


def test_empty_log_scan_still_names_its_period(tmp_path):
    with patch("gptme_dashboard.generate.scan_recent_sessions", return_value=[]):
        client = create_app(tmp_path, site_dir=tmp_path / "_site").test_client()
        body = client.get("/api/sessions/stats?days=365").get_json()
    assert body == {"total": 0, "period": {"days": 365}}
