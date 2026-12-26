"""Local-date bucketing tests for /api/activity."""

import time
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip("flask", reason="Flask required for dashboard server tests")

from gptme_dashboard.server import create_app  # noqa: E402


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset()")
@pytest.mark.parametrize("naive", [False, True], ids=["offset", "naive"])
@pytest.mark.parametrize(
    "tz,local_time",
    [
        ("Etc/GMT+12", "23:00"),  # UTC date is one day ahead of local
        ("Etc/GMT-14", "00:30"),  # UTC date is one day behind local
    ],
)
def test_api_activity_buckets_utc_timestamps_by_local_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tz: str, local_time: str, naive: bool
):
    """Test /api/activity converts UTC record timestamps to the local date grid."""
    pytest.importorskip("gptme_sessions")
    from gptme_sessions.record import SessionRecord
    from gptme_sessions.store import SessionStore

    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        today = date.today()
        local = datetime.fromisoformat(f"{today.isoformat()}T{local_time}:00")
        utc = local.astimezone(timezone.utc)
        assert utc.date() != today
        SessionStore(sessions_dir=tmp_path / "state" / "sessions").append(
            SessionRecord(timestamp=(utc.replace(tzinfo=None) if naive else utc).isoformat())
        )

        app = create_app(tmp_path, site_dir=tmp_path / "site")
        resp = app.test_client().get("/api/activity?days=7")
        assert resp.status_code == 200
        counts = {e["date"]: e["count"] for e in resp.get_json()["days"]}
        assert counts[today.isoformat()] == 1
        assert sum(counts.values()) == 1
    finally:
        monkeypatch.undo()
        time.tzset()
