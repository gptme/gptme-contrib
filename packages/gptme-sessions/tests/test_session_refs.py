"""Tests for session_refs indexing, INDEX_VERSION=4 rebuild, content_digest, and refs CLI."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from gptme_sessions import session_index
from gptme_sessions.cli import cli


def _write_cc_session(
    path: Path, session_id: str, commands: list[tuple[str, str, bool]], cwd: str = "/tmp"
) -> None:
    lines: list[str] = []
    for idx, (cmd, output, is_err) in enumerate(commands):
        cid = f"tu_{idx}"
        ts = f"2026-12-10T10:00:{idx * 2:02d}Z"
        ts2 = f"2026-12-10T10:00:{idx * 2 + 1:02d}Z"
        lines.append(
            json.dumps(
                {
                    "type": "assistant",
                    "sessionId": session_id,
                    "timestamp": ts,
                    "cwd": cwd,
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": cid,
                                "name": "Bash",
                                "input": {"command": cmd},
                            }
                        ]
                    },
                }
            )
        )
        lines.append(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": session_id,
                    "timestamp": ts2,
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": cid,
                                "content": output,
                                "is_error": is_err,
                            }
                        ]
                    },
                }
            )
        )
    path.write_text("\n".join(lines) + "\n")


def test_index_version_4_rebuild_and_incremental_equivalence(tmp_path: Path) -> None:
    assert session_index.INDEX_VERSION == 4
    assert "session_refs" in session_index.PUBLIC_TABLES

    s1 = tmp_path / "sess1.jsonl"
    s2 = tmp_path / "sess2.jsonl"
    _write_cc_session(
        s1,
        "sess1",
        [
            (
                "gh pr create --title 't' --body 'Closes #10'",
                "https://github.com/gptme/gptme/pull/42\n",
                False,
            ),
            ("gh pr checks 42 -R gptme/gptme", "pass", False),
        ],
    )
    _write_cc_session(
        s2,
        "sess2",
        [
            ("gh pr review 42 -R gptme/gptme --approve", "approved", False),
            ("gh pr view 99", "ok", False),  # unresolved repo
        ],
        cwd=str(tmp_path / "missing-dir"),
    )

    db_inc = tmp_path / "inc.db"
    # Seed a recognizable version-3 database and confirm it rebuilds cleanly.
    session_index.build_index(path=db_inc, paths=[s1])
    with sqlite3.connect(db_inc) as conn:
        conn.execute("UPDATE meta SET value = '3' WHERE key = 'version'")
        conn.execute("DROP TABLE session_refs")
        conn.commit()

    session_index.build_index(path=db_inc, paths=[s1])
    # Incremental add of s2.
    session_index.build_index(path=db_inc, paths=[s1, s2])

    db_full = tmp_path / "full.db"
    session_index.build_index(path=db_full, paths=[s1, s2], rebuild=True)

    with sqlite3.connect(db_inc) as c_inc, sqlite3.connect(db_full) as c_full:
        assert session_index.content_digest(c_inc) == session_index.content_digest(c_full)

    # Forward lookup
    fwd = session_index.refs_for("gptme/gptme#42", path=db_inc)
    assert fwd.ref == "gptme/gptme#42"
    assert len(fwd.sessions) == 2
    assert fwd.sessions[0].strongest_action == "created"
    assert fwd.sessions[1].strongest_action == "reviewed"
    assert fwd.unresolved_total == 1

    # Reverse lookup
    rev = session_index.refs_of("sess1", path=db_inc)
    assert rev.session_id == "sess1"
    refs_summary = {(r.repo, r.number, r.strongest_action) for r in rev.refs}
    assert ("gptme/gptme", 42, "created") in refs_summary
    assert ("gptme/gptme", 10, "linked") in refs_summary


def test_refs_cli_forward_reverse_json_and_gh(tmp_path: Path, monkeypatch) -> None:
    s1 = tmp_path / "sess1.jsonl"
    _write_cc_session(
        s1,
        "sess1",
        [
            ("gh pr view 123 -R gptme/gptme", "ok", False),
            ("gh pr merge 123 -R gptme/gptme --squash", "merged", False),
        ],
    )
    db = tmp_path / "index.db"
    session_index.build_index(path=db, paths=[s1])
    monkeypatch.setenv(session_index.INDEX_ENV, str(db))

    runner = CliRunner()
    res = runner.invoke(cli, ["refs", "https://github.com/gptme/gptme/pull/123/files", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ref"] == "gptme/gptme#123"
    assert len(data["sessions"]) == 1
    assert data["sessions"][0]["strongest_action"] == "merged"
    assert data["sessions"][0]["action_counts"] == {"viewed": 1, "merged": 1}
    assert "claude --resume" in (data["sessions"][0]["resume_hint"] or "")

    res_rev = runner.invoke(cli, ["refs", "--session", "sess1", "--json"])
    assert res_rev.exit_code == 0, res_rev.output
    rev_data = json.loads(res_rev.output)
    assert rev_data["session_id"] == "sess1"
    assert rev_data["refs"][0]["strongest_action"] == "merged"

    with patch.object(session_index, "_fetch_pr_head_branch", return_value="feat/x") as mock_gh:
        res_gh = runner.invoke(cli, ["refs", "gptme/gptme#123", "--gh", "--json"])
        assert res_gh.exit_code == 0, res_gh.output
        assert mock_gh.called
        assert json.loads(res_gh.output)["branches"] == ["feat/x"]
