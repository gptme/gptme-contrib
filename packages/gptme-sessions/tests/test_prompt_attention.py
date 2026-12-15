import json
import sqlite3

import pytest

from gptme_sessions.prompt_attention import Attention


def ts(second: int) -> str:
    return f"2026-01-01T10:00:{second:02d}Z"


def test_intersections_and_conflicts():
    attention = Attention(
        [
            ("currentwindow", ts(5), 10, "Ghostty"),
            ("currentwindow", ts(8), 3, "Ghostty"),
            ("currentwindow", ts(11), 1, "Browser"),
            ("currentwindow", ts(15), 10, "Browser"),
            ("afkstatus", ts(0), 20, "not-afk"),
            ("afkstatus", ts(20), 8, "afk"),
        ]
    )
    assert attention.match(None) == "unknown"
    assert attention.match("2026-01-01T10:00:06") == "unknown"
    assert attention.match("2026-01-01T11:00:06+01:00") == "active-terminal"
    assert attention.match(ts(11)) == "unknown"
    assert attention.match(ts(15)) == "active-other"
    assert attention.match(ts(20)) == "afk"
    assert attention.match(ts(28)) == "unknown"
    assert attention.active_seconds(ts(0), ts(50)) == 9
    assert attention.active_seconds(ts(6), ts(12)) == 5
    assert attention.active_seconds(ts(15), ts(20)) == 0
    assert attention.active_seconds(ts(28), ts(35)) is None


def test_export_requires_one_matching_device(tmp_path):
    path = tmp_path / "export.json"
    buckets = {}
    for host in ("one", "two"):
        for kind in ("afkstatus", "currentwindow"):
            buckets[host + kind] = {
                "type": kind,
                "hostname": host,
                "events": [
                    {
                        "timestamp": ts(0),
                        "duration": 10,
                        "data": {"status": "not-afk" if host == "one" else "afk", "app": "kitty"},
                    }
                ],
            }
    path.write_text(json.dumps({"buckets": buckets}))
    with pytest.raises(ValueError):
        Attention.from_file(path)
    assert Attention.from_file(path, "one").match(ts(5)) == "active-terminal"
    assert Attention.from_file(path, "two").match(ts(5)) == "afk"
    del buckets["oneafkstatus"], buckets["twocurrentwindow"]
    path.write_text(json.dumps({"buckets": buckets}))
    with pytest.raises(ValueError):
        Attention.from_file(path)


def test_database(tmp_path):
    path = tmp_path / "local.db"
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE bucketmodel(key INTEGER, type TEXT, hostname TEXT);
    CREATE TABLE eventmodel(bucket_id INTEGER, timestamp TEXT, duration REAL, datastr TEXT);
    INSERT INTO bucketmodel VALUES(1,'currentwindow','laptop'), (2,'afkstatus','laptop');
    """)
    db.executemany(
        "INSERT INTO eventmodel VALUES (?,?,?,?)",
        [
            (1, ts(0), 2, '{"app":"Other"}'),
            (1, ts(2), 18, '{"app":"Terminal"}'),
            (2, ts(0), 15, '{"status":"not-afk"}'),
        ],
    )
    db.commit()
    db.close()
    aw = Attention.from_file(path, since=ts(8))
    assert aw.match(ts(1)) == "unknown"
    assert aw.match(ts(8)) == "active-terminal"
    assert aw.match(ts(15)) == "unknown"
