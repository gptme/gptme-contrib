"""Home-host claim verb (gptme/gptme-contrib#2797)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest
from gptme_coordination import cli
from gptme_coordination.remote import (
    EXIT_DENIED,
    EXIT_GRANTED,
    EXIT_UNREACHABLE,
    exit_code,
    request,
    serve_request,
)

KEY = "agent-msg:reply:20261206-erik-ask"


def _serve(db: Path, **payload: object) -> dict:
    return serve_request(json.dumps(payload), db, home="home")


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "coord.db"


def test_one_grant_then_denial_names_holder(db: Path) -> None:
    first = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    second = _serve(db, op="claim", key=KEY, agent="bob-workstation")
    assert first["ok"] and first["holder"] == "bob-laptop"
    assert not second["ok"] and second["reason"] == "held"
    assert second["holder"] == "bob-laptop"


def test_same_agent_retry_renews_with_same_fence(db: Path) -> None:
    first = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    retry = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    assert retry["ok"] and retry["fence"] == first["fence"]


def test_completed_reply_key_is_never_granted_again(db: Path) -> None:
    grant = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    done = _serve(db, op="complete", key=KEY, agent="bob-laptop", fence=grant["fence"])
    again = _serve(db, op="claim", key=KEY, agent="bob-workstation")
    assert done["ok"] and done["status"] == "completed"
    assert not again["ok"] and again["reason"] == "completed"


def test_stale_holder_cannot_complete_after_takeover(db: Path) -> None:
    """The laptop sleeps through its TTL; the workstation takes over."""
    old = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE work SET expires_at = datetime('now', '-1 minute') WHERE task_id = ?",
        (KEY,),
    )
    conn.commit()
    conn.close()
    expired = _serve(db, op="complete", key=KEY, agent="bob-laptop", fence=old["fence"])
    new = _serve(db, op="claim", key=KEY, agent="bob-workstation")
    late = _serve(db, op="complete", key=KEY, agent="bob-laptop", fence=old["fence"])
    assert not expired["ok"] and expired["reason"] == "expired"
    assert new["ok"] and new["fence"] == old["fence"] + 1
    assert not late["ok"] and late["reason"] == "not-holder"


def test_wrong_fence_is_refused(db: Path) -> None:
    grant = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    out = _serve(
        db, op="abandon", key=KEY, agent="bob-laptop", fence=grant["fence"] + 7
    )
    assert not out["ok"] and out["reason"] == "stale-fence"


@pytest.mark.parametrize(
    "payload, error",
    [
        ({"op": "claim", "key": "pr-branch:o/r#b", "agent": "bob"}, "namespaces"),
        ({"op": "claim", "key": KEY, "agent": "bob; rm -rf /"}, "plain token"),
        ({"op": "drop", "key": KEY, "agent": "bob"}, "op must be"),
        ({"op": "complete", "key": KEY, "agent": "bob"}, "fence"),
        ({"op": "claim", "key": KEY, "agent": "alice"}, "not bound"),
    ],
)
def test_requests_refused_before_db(db: Path, payload: dict, error: str) -> None:
    out = serve_request(
        json.dumps(payload), db, expected_agent_prefix="bob", home="home"
    )
    assert not out["ok"] and error in out["error"]
    assert not db.exists()


def test_oversized_and_non_json_requests_refused(db: Path) -> None:
    assert "larger" in serve_request(b"x" * 9000, db)["error"]
    assert "not JSON" in serve_request(b"{nope", db)["error"]


@pytest.mark.parametrize("char", ["ä", "€", "😀"])
def test_non_ascii_result_at_documented_limit_is_accepted(db: Path, char: str) -> None:
    """A result within the 1024-character limit must not trip the byte cap."""
    grant = request("local", {"op": "claim", "key": KEY, "agent": "bob"}, db_path=db)
    out = request(
        "local",
        {
            "op": "complete",
            "key": KEY,
            "agent": "bob",
            "fence": grant["fence"],
            "result": char * 1024,
        },
        db_path=db,
    )
    assert out["ok"], out


def test_non_ascii_result_is_sent_as_utf8_over_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict = {}

    def fake_run(argv, **kwargs):  # noqa: ANN001, ANN003
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    payload = {"op": "claim", "key": KEY, "agent": "bob", "result": "ä" * 700}
    request("home1", payload)
    assert seen["encoding"] == "utf-8"
    assert len(seen["input"].encode("utf-8")) < 2000  # not 6 bytes per char


@pytest.mark.parametrize("home", ["local", "claim-home"])
@pytest.mark.parametrize("field", ["result", "key", "agent"])
def test_unencodable_payload_fails_closed_before_transport(
    db: Path, home: str, field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Undecodable CLI bytes must not crash or look like claim contention."""

    def no_ssh(argv, **kwargs):  # noqa: ANN001, ANN003
        kwargs["input"].encode("utf-8")
        pytest.fail("an unencodable request must not start ssh")

    monkeypatch.setattr(subprocess, "run", no_ssh)
    payload = {"op": "claim", "key": KEY, "agent": "bob", field: "\udcff"}
    out = request(home, payload, db_path=db)
    assert not out["ok"] and out["unreachable"]
    assert exit_code(out) == EXIT_UNREACHABLE
    assert "UTF-8" in out["error"]
    assert not db.exists()


def test_undecodable_ssh_output_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def invalid_output(argv, **kwargs):  # noqa: ANN001, ANN003
        b"\xe9".decode("utf-8")

    monkeypatch.setattr(subprocess, "run", invalid_output)
    out = request("claim-home", {"op": "claim", "key": KEY, "agent": "bob"})
    assert not out["ok"] and out["unreachable"]
    assert exit_code(out) == EXIT_UNREACHABLE
    assert "ssh failed" in out["error"]


def test_racing_contenders_get_exactly_one_grant(db: Path) -> None:
    _serve(db, op="status", key=KEY, agent="bob")  # create schema up front
    for trial in range(20):
        key = f"{KEY}-{trial}"
        results: list[dict] = []
        barrier = threading.Barrier(4)

        def contend(agent: str, key: str = key) -> None:
            barrier.wait()
            results.append(_serve(db, op="claim", key=key, agent=agent))

        threads = [
            threading.Thread(target=contend, args=(f"bob-host{i}",)) for i in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(results) == len(threads), "a contender crashed without a response"
        winners = [r["agent"] for r in results if r["ok"]]
        assert len(winners) == 1
        assert {r["holder"] for r in results} == set(winners)


def test_local_request_and_exit_codes(db: Path) -> None:
    grant = request("local", {"op": "claim", "key": KEY, "agent": "bob-a"}, db_path=db)
    denied = request("local", {"op": "claim", "key": KEY, "agent": "bob-b"}, db_path=db)
    assert exit_code(grant) == EXIT_GRANTED
    assert exit_code(denied) == EXIT_DENIED
    assert "latency_ms" in grant


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs an ssh client")
def test_unreachable_home_fails_closed(db: Path) -> None:
    out = request(
        "claim-home.invalid",
        {"op": "claim", "key": KEY, "agent": "bob-laptop"},
        connect_timeout=1,
        timeout=10,
    )
    assert out["unreachable"] and not out["ok"]
    assert exit_code(out) == EXIT_UNREACHABLE


def test_cli_serve_round_trip(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    req = json.dumps({"op": "claim", "key": KEY, "agent": "bob-laptop"}).encode()
    monkeypatch.setattr(
        "sys.stdin", io.TextIOWrapper(io.BytesIO(req), encoding="utf-8")
    )
    assert cli.main(["--db", str(db), "claim-serve"]) == 0
    assert json.loads(capsys.readouterr().out)["holder"] == "bob-laptop"
    assert (
        cli.main(
            ["--db", str(db), "remote-claim", "--home", "local", "claim", KEY, "x"]
        )
        == EXIT_DENIED
    )


def test_completion_between_snapshot_and_cas_is_not_reclaimed(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Holder completes after B's snapshot but before B's CAS."""
    from gptme_coordination import work as work_mod

    grant = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    real_claim = work_mod.WorkClaimManager.claim

    def complete_before_claim(self, agent_id, task_id, **kwargs):  # type: ignore[no-untyped-def]
        # A separate connection completes after serve_request's snapshot,
        # immediately before the claimant starts its transaction.
        done = _serve(
            db, op="complete", key=KEY, agent="bob-laptop", fence=grant["fence"]
        )
        assert done["ok"]
        return real_claim(self, agent_id, task_id, **kwargs)

    monkeypatch.setattr(work_mod.WorkClaimManager, "claim", complete_before_claim)
    out = _serve(db, op="claim", key=KEY, agent="bob-workstation")
    assert not out["ok"] and out["reason"] == "completed"
    assert out["status"] == "completed" and out["fence"] == grant["fence"]


def test_claim_serve_refuses_without_explicit_db(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("COORDINATION_DB", raising=False)
    assert cli.main(["claim-serve"]) == 2
    assert "--db" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("home", ["local", "claim-home"])
def test_refusal_is_not_contention(
    db: Path, home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both transports preserve a pre-DB refusal as a client/config error."""
    import subprocess

    payload = {"op": "claim", "key": "outside:namespace", "agent": "bob"}
    refusal = serve_request(json.dumps(payload), db)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 1, stdout=json.dumps(refusal), stderr=""
        ),
    )
    out = request(home, payload, db_path=db)
    assert not out["ok"] and "namespaces" in out["error"]
    assert exit_code(out) == 2
    assert not db.exists()


def test_local_database_failure_is_unreachable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unusable SQLite path must not look like somebody holds the reply."""
    rc = cli.main(
        ["--db", str(tmp_path), "remote-claim", "--home", "local", "claim", KEY, "bob"]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == EXIT_UNREACHABLE
    assert out["unreachable"] and not out["ok"] and out["error"]


@pytest.mark.parametrize("op", ["complete", "abandon"])
def test_fence_is_checked_atomically_after_same_agent_reacquires(
    db: Path, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    from gptme_coordination.work import WorkClaimManager

    old = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    real_get = WorkClaimManager.get
    fired = False
    new = {}

    def snapshot_then_reacquire(self, task_id):  # type: ignore[no-untyped-def]
        nonlocal fired, new
        snapshot = real_get(self, task_id)
        if not fired:
            fired = True
            assert _serve(
                db, op="abandon", key=KEY, agent="bob-laptop", fence=old["fence"]
            )["ok"]
            other = _serve(db, op="claim", key=KEY, agent="bob-workstation")
            assert _serve(
                db, op="abandon", key=KEY, agent="bob-workstation", fence=other["fence"]
            )["ok"]
            new = _serve(db, op="claim", key=KEY, agent="bob-laptop")
            assert new["ok"] and new["fence"] > old["fence"]
        return snapshot

    monkeypatch.setattr(WorkClaimManager, "get", snapshot_then_reacquire)
    stale = _serve(db, op=op, key=KEY, agent="bob-laptop", fence=old["fence"])
    assert not stale["ok"]
    assert stale["status"] == "claimed" and stale["fence"] == new["fence"]


def test_oversized_numeric_ttl_is_refused_before_db(db: Path) -> None:
    out = _serve(db, op="claim", key=KEY, agent="bob", ttl_minutes=10**400)
    assert not out["ok"] and "ttl_minutes" in out["error"]
    assert exit_code(out) == 2 and not db.exists()


def test_trial_local_timeout_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse
    import importlib.util
    import subprocess

    path = Path(__file__).parents[1] / "scripts" / "remote_claim_trial.py"
    spec = importlib.util.spec_from_file_location("remote_trial", path)
    assert spec and spec.loader
    trial = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(trial)

    def timeout(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(args[0], 30)

    monkeypatch.setattr(subprocess, "run", timeout)
    out = trial.race(
        argparse.Namespace(
            trials=1, local=1, remote=0, home="home", home_local_command="claim"
        ),
        "timeout",
    )
    assert out["unreachable_responses"] == 1 and out["no_winner"] == 1


@pytest.mark.parametrize("ttl", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_ttl_is_refused_before_db(db: Path, ttl: float) -> None:
    out = _serve(db, op="claim", key=KEY, agent="bob", ttl_minutes=ttl)
    assert not out["ok"] and "ttl_minutes" in out["error"]
    assert exit_code(out) == 2 and not db.exists()


def test_completed_reply_survives_vacuum(db: Path) -> None:
    from gptme_coordination.db import CoordinationDB
    from gptme_coordination.work import WorkClaimManager

    grant = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    assert _serve(db, op="complete", key=KEY, agent="bob-laptop", fence=grant["fence"])[
        "ok"
    ]
    with CoordinationDB(db) as home:
        work = WorkClaimManager(home)
        assert work.claim("bob", "task:ordinary")
        assert work.complete("bob", "task:ordinary")
        home.conn.execute("UPDATE work SET completed_at=datetime('now', '-2 hours')")
        assert (
            work.vacuum_expired(completed_age_hours=1)["completed_older_than_1h"] == 1
        )
        assert work.get("task:ordinary") is None
    again = _serve(db, op="claim", key=KEY, agent="bob-workstation")
    assert not again["ok"] and again["reason"] == "completed"


def test_ssh_argv_ends_options_before_home(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    seen: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        seen.append(argv)
        payload = json.loads(str(kwargs["input"]))
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps({"ok": True, **payload}), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", run)
    payload = {"op": "status", "key": KEY, "agent": "bob"}
    assert request("home1", payload)["ok"]
    assert seen[0][seen[0].index("home1") - 1] == "--"
    out = request("-oProxyCommand=touch /tmp/x", payload)
    assert out["unreachable"] and len(seen) == 1


def test_mismatched_response_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    payload = {"op": "claim", "key": KEY, "agent": "bob"}
    other = {"ok": True, "op": "claim", "key": KEY, "agent": "bob-other"}
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a[0], 0, stdout=json.dumps(other), stderr=""
        ),
    )
    out = request("home1", payload)
    assert out["unreachable"] and exit_code(out) == EXIT_UNREACHABLE


def test_status_exits_nonzero_when_another_agent_holds(db: Path) -> None:
    _serve(db, op="claim", key=KEY, agent="bob-a")
    mine = request("local", {"op": "status", "key": KEY, "agent": "bob-a"}, db_path=db)
    theirs = request(
        "local", {"op": "status", "key": KEY, "agent": "bob-b"}, db_path=db
    )
    absent = request(
        "local", {"op": "status", "key": KEY + "x", "agent": "bob-b"}, db_path=db
    )
    assert exit_code(mine) == EXIT_GRANTED
    assert exit_code(theirs) == EXIT_DENIED
    assert exit_code(absent) == EXIT_GRANTED


@pytest.mark.parametrize("agent", ["bob-laptop", "bob-workstation"])
def test_status_reports_expired_lease_as_claimable(db: Path, agent: str) -> None:
    old = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE work SET expires_at = datetime('now', '-1 minute') WHERE task_id = ?",
            (KEY,),
        )
    status = request("local", {"op": "status", "key": KEY, "agent": agent}, db_path=db)
    assert status["status"] == "expired"
    assert status["holder"] == "bob-laptop"  # historical holder, not a grant
    assert exit_code(status) == EXIT_GRANTED
    grant = _serve(db, op="claim", key=KEY, agent=agent)
    assert grant["ok"] and grant["fence"] == old["fence"] + 1


@pytest.mark.parametrize(
    "seconds, expected", [(-1, "expired"), (0, "claimed"), (1, "claimed")]
)
def test_status_expiry_matches_sqlite_second_precision(
    db: Path, monkeypatch: pytest.MonkeyPatch, seconds: int, expected: str
) -> None:
    from datetime import datetime, timedelta, timezone

    from gptme_coordination import remote

    now = datetime(2026, 12, 6, 12, 0, 0, 500000, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def]
            return now.astimezone(tz)

    monkeypatch.setattr(remote, "datetime", Clock)
    _serve(db, op="claim", key=KEY, agent="bob-laptop")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE work SET expires_at = ? WHERE task_id = ?",
            ((now + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S"), KEY),
        )
    status = _serve(db, op="status", key=KEY, agent="bob-workstation")
    assert status["status"] == expected
    assert exit_code(status) == (EXIT_GRANTED if expected == "expired" else EXIT_DENIED)


@pytest.mark.parametrize("agent", ["bob-laptop", "bob-workstation"])
def test_status_completed_key_does_not_expire(db: Path, agent: str) -> None:
    grant = _serve(db, op="claim", key=KEY, agent="bob-laptop")
    assert _serve(db, op="complete", key=KEY, agent="bob-laptop", fence=grant["fence"])[
        "ok"
    ]
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE work SET expires_at = datetime('now', '-1 minute') WHERE task_id = ?",
            (KEY,),
        )
    status = _serve(db, op="status", key=KEY, agent=agent)
    assert status["status"] == "completed"
    assert exit_code(status) == (EXIT_GRANTED if agent == "bob-laptop" else EXIT_DENIED)
    assert not _serve(db, op="claim", key=KEY, agent=agent)["ok"]


@pytest.mark.parametrize(
    "preamble",
    [
        "Last login: Mon Dec  7 09:00:00 2026 from 10.0.0.2\n",
        "welcome\n\n{not json\n",
    ],
)
def test_shell_preamble_before_response_is_still_granted(
    monkeypatch: pytest.MonkeyPatch, preamble: str
) -> None:
    """A login-shell line printed before the JSON must not turn a grant into
    'unreachable' (gptme/gptme-contrib#2874)."""
    import subprocess

    payload = {"op": "claim", "key": KEY, "agent": "bob"}
    granted = {**payload, "ok": True, "status": "claimed", "holder": "bob", "fence": 1}
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a[0], 0, stdout=preamble + json.dumps(granted) + "\n", stderr=""
        ),
    )
    out = request("home1", payload)
    assert not out.get("unreachable"), out
    assert exit_code(out) == EXIT_GRANTED and out["fence"] == 1


@pytest.mark.parametrize(
    "stdout",
    [
        "Last login: Mon Dec  7 09:00:00 2026\n",
        "",
        "Last login: today\n[1, 2]\n",
        # A banner cannot hide a response that answers a different request.
        'banner\n{"ok": true, "op": "claim", "key": "' + KEY + '", "agent": "x"}\n',
    ],
)
def test_shell_preamble_without_valid_response_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    import subprocess

    payload = {"op": "claim", "key": KEY, "agent": "bob"}
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=stdout, stderr=""),
    )
    out = request("home1", payload)
    assert out["unreachable"] and exit_code(out) == EXIT_UNREACHABLE


_FAKE_SSH = """\
# Fake ssh: ignore argv, read the request, answer as the home would.
import json, os, sys
req = json.loads(sys.stdin.read())
resp = {"ok": True, "op": req["op"], "key": req["key"], "agent": req["agent"],
        "home": "home1", "status": "claimed", "holder": req["agent"], "fence": 1,
        "expires_at": "2026-12-07T12:30:00"}
mode = os.environ.get("FAKE_SSH_MODE", "")
if mode in ("latin1-stderr", "latin1-stderr-no-json"):
    # e.g. a pre-auth Banner / ssh warning in a latin-1 locale
    sys.stderr.buffer.write("Willkommen auf dem Server \\u00e4\\u00f6\\u00fc\\n".encode("latin-1"))
if mode == "latin1-stderr-no-json":
    sys.exit(255)
if mode == "stdout-banner":
    # e.g. ~/.bashrc echo on the home account before the forced command runs
    sys.stdout.write("Last login: Mon Dec  7 09:00:00 2026\\n")
if mode == "title-escape":
    # e.g. ~/.bashrc setting the terminal title: no trailing newline
    sys.stdout.write("\\x1b]0;bob@home1\\x07")
sys.stdout.write(json.dumps(resp) + "\\n")
"""


@pytest.fixture
def fake_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    import os
    import sys

    bindir = tmp_path / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    ssh.write_text(f"#!{sys.executable}\n{_FAKE_SSH}")
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    return monkeypatch


def test_non_utf8_ssh_stderr_does_not_turn_grant_into_denial(
    fake_ssh: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """gptme/gptme-contrib#2872: a latin-1 ssh banner on stderr must not crash.

    A strict UTF-8 decode raised UnicodeDecodeError after the home granted, and
    the traceback exited 1 == EXIT_DENIED.
    """
    fake_ssh.setenv("FAKE_SSH_MODE", "latin1-stderr")
    rc = cli.main(["remote-claim", "--home", "home1", "claim", KEY, "bob-laptop"])
    assert rc == EXIT_GRANTED
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["holder"] == "bob-laptop"


def test_non_utf8_ssh_stderr_without_response_is_unreachable(
    fake_ssh: pytest.MonkeyPatch,
) -> None:
    fake_ssh.setenv("FAKE_SSH_MODE", "latin1-stderr-no-json")
    out = request("home1", {"op": "claim", "key": KEY, "agent": "bob-laptop"})
    assert exit_code(out) == EXIT_UNREACHABLE
    assert "Willkommen" in out["error"]


def test_remote_claim_client_exception_is_unreachable_not_denied(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Any uncaught client exception used to exit 1, which reads as denied."""
    from gptme_coordination import remote

    def boom(*args: object, **kwargs: object) -> dict:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(remote, "request", boom)
    rc = cli.main(["remote-claim", "--home", "home1", "claim", KEY, "bob-laptop"])
    assert rc == EXIT_UNREACHABLE
    out = json.loads(capsys.readouterr().out)
    assert out["unreachable"] and not out["ok"]
    assert "RuntimeError" in out["error"]
    assert exit_code(out) == rc


@pytest.mark.parametrize("mode", ["stdout-banner", "title-escape"])
def test_shell_stdout_preamble_end_to_end_is_granted(
    fake_ssh: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    """gptme/gptme-contrib#2874 through a real ssh subprocess and the CLI:
    the home granted, so the caller must not be told unreachable."""
    fake_ssh.setenv("FAKE_SSH_MODE", mode)
    out = request("home1", {"op": "claim", "key": KEY, "agent": "bob-laptop"})
    assert exit_code(out) == EXIT_GRANTED, out
    rc = cli.main(["remote-claim", "--home", "home1", "claim", KEY, "bob-laptop"])
    assert rc == EXIT_GRANTED
    assert json.loads(capsys.readouterr().out)["holder"] == "bob-laptop"


@pytest.mark.parametrize(
    "preamble",
    ["welcome", "\x1b]0;bob@home1\x07", "half {open brace ", 'prior {"a": 1} '],
)
def test_unterminated_preamble_on_response_line_is_still_granted(
    monkeypatch: pytest.MonkeyPatch, preamble: str
) -> None:
    import subprocess

    payload = {"op": "claim", "key": KEY, "agent": "bob"}
    granted = {**payload, "ok": True, "status": "claimed", "holder": "bob", "fence": 1}
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a[0], 0, stdout=preamble + json.dumps(granted) + "\n", stderr=""
        ),
    )
    out = request("home1", payload)
    assert exit_code(out) == EXIT_GRANTED and out["fence"] == 1, out


@pytest.mark.parametrize(
    "stdout",
    [
        # The object must end the line: trailing text means no response.
        'welcome{"ok": true, "op": "claim", "key": "'
        + KEY
        + '", "agent": "bob"} bye\n',
        "welcome[1, 2]\n",
        "welcome{not json\n",
        # An embedded response for another agent is still refused.
        'welcome{"ok": true, "op": "claim", "key": "' + KEY + '", "agent": "x"}\n',
    ],
)
def test_unterminated_preamble_without_valid_response_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    import subprocess

    payload = {"op": "claim", "key": KEY, "agent": "bob"}
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=stdout, stderr=""),
    )
    out = request("home1", payload)
    assert out["unreachable"] and exit_code(out) == EXIT_UNREACHABLE
