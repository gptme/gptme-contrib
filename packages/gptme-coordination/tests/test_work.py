"""Tests for CAS-based work (task) claiming."""

import contextlib
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from gptme_coordination.cli import main
from gptme_coordination.db import CoordinationDB
from gptme_coordination.remote import EXIT_ERROR
from gptme_coordination.work import WorkClaimManager


@pytest.fixture
def db(tmp_path: Path) -> CoordinationDB:
    return CoordinationDB(tmp_path / "test.db")


@pytest.fixture
def work(db: CoordinationDB) -> WorkClaimManager:
    return WorkClaimManager(db, default_ttl_minutes=60)


@pytest.mark.parametrize("commit", [False, True])
def test_nested_claim_waits_for_outer_transaction(
    work: WorkClaimManager, commit: bool
) -> None:
    import sqlite3

    conn = work.db.conn
    conn.execute("BEGIN IMMEDIATE")
    assert work.claim("agent", "pending")
    assert conn.in_transaction
    with sqlite3.connect(work.db.db_path) as observer:
        assert (
            observer.execute("SELECT * FROM work WHERE task_id='pending'").fetchone()
            is None
        )
        conn.execute("COMMIT" if commit else "ROLLBACK")
        row = observer.execute("SELECT * FROM work WHERE task_id='pending'").fetchone()
        assert (row is not None) == commit


def test_nested_dry_run_and_denial_preserve_outer_writes(
    work: WorkClaimManager,
) -> None:
    assert work.claim("sibling", "held")
    conn = work.db.conn
    conn.execute("BEGIN IMMEDIATE")
    assert work.claim("agent", "pending")
    assert work.claim("agent", "held") is None
    assert conn.in_transaction
    assert work.claim("agent", "preview", dry_run=True)
    assert conn.in_transaction
    assert work.get("pending") is not None
    assert work.get("preview") is None
    conn.execute("COMMIT")
    assert work.get("pending") is not None
    assert work.get("held").claimer == "sibling"


def test_nested_callback_error_preserves_outer_transaction(
    work: WorkClaimManager,
) -> None:
    assert work.claim("agent", "completed")
    assert work.complete("agent", "completed", result="retain me")
    before = work.get("completed")

    def broken_check(task_id, db_path):
        raise RuntimeError("callback failed")

    work.on_completed_check = broken_check
    conn = work.db.conn
    conn.execute("BEGIN IMMEDIATE")
    assert work.claim("agent", "pending")
    with pytest.raises(RuntimeError, match="callback failed"):
        work.claim("agent", "completed")
    assert conn.in_transaction
    assert work.get("pending") is not None
    assert work.get("completed") == before
    conn.execute("ROLLBACK")
    assert work.get("pending") is None
    assert work.get("completed") == before


class TestSubmit:
    def test_submit_new_task(self, work: WorkClaimManager) -> None:
        claim = work.submit("task-1")
        assert claim.task_id == "task-1"
        assert claim.status == "available"
        assert claim.claimer is None

    def test_submit_with_metadata(self, work: WorkClaimManager) -> None:
        claim = work.submit("task-1", metadata="fix bug in parser")
        assert claim.metadata == "fix bug in parser"

    def test_submit_idempotent(self, work: WorkClaimManager) -> None:
        work.submit("task-1", metadata="first")
        claim = work.submit("task-1", metadata="second")
        assert claim.status == "available"


class TestClaim:
    def test_claim_available_task(self, work: WorkClaimManager) -> None:
        work.submit("task-1")
        claim = work.claim("agent-a", "task-1")
        assert claim is not None
        assert claim.claimer == "agent-a"
        assert claim.status == "claimed"

    def test_claim_nonexistent_auto_submits(self, work: WorkClaimManager) -> None:
        claim = work.claim("agent-a", "task-new")
        assert claim is not None
        assert claim.status == "claimed"

    def test_claim_held_by_other_denied(self, work: WorkClaimManager) -> None:
        work.claim("agent-a", "task-1")
        claim = work.claim("agent-b", "task-1")
        assert claim is None

    def test_claim_own_extends_ttl(self, work: WorkClaimManager) -> None:
        c1 = work.claim("agent-a", "task-1")
        assert c1 is not None
        c2 = work.claim("agent-a", "task-1")
        assert c2 is not None
        assert c2.claimer == "agent-a"

    def test_completed_task_reclaim_default_allowed(
        self, work: WorkClaimManager
    ) -> None:
        work.claim("agent-a", "task-1")
        work.complete("agent-a", "task-1")
        # No on_completed_check → allow reclaiming
        claim = work.claim("agent-b", "task-1")
        assert claim is not None
        assert claim.claimer == "agent-b"

    def test_completed_task_reclaim_blocked_by_callback(self, tmp_path: Path) -> None:
        db = CoordinationDB(tmp_path / "cb.db")
        work_cb = WorkClaimManager(db, on_completed_check=lambda tid, dbp: False)
        work_cb.claim("agent-a", "task-x")
        work_cb.complete("agent-a", "task-x")
        claim = work_cb.claim("agent-b", "task-x")
        assert claim is None

    def test_completed_task_reclaim_allowed_by_callback(self, tmp_path: Path) -> None:
        db = CoordinationDB(tmp_path / "cb.db")
        work_cb = WorkClaimManager(db, on_completed_check=lambda tid, dbp: True)
        work_cb.claim("agent-a", "task-x")
        work_cb.complete("agent-a", "task-x")
        claim = work_cb.claim("agent-b", "task-x")
        assert claim is not None


class TestComplete:
    def test_complete_claimed_task(self, work: WorkClaimManager) -> None:
        work.claim("agent-a", "task-1")
        ok = work.complete("agent-a", "task-1", result="done")
        assert ok
        claim = work.get("task-1")
        assert claim is not None
        assert claim.status == "completed"
        assert claim.result == "done"

    def test_complete_not_held(self, work: WorkClaimManager) -> None:
        work.submit("task-1")
        ok = work.complete("agent-a", "task-1")
        assert not ok

    def test_complete_after_expiry_is_denied(self, work: WorkClaimManager) -> None:
        """An expired claim must not be completable (ghost-complete prevention)."""
        work.claim("agent-a", "task-1")
        work.db.conn.execute(
            "UPDATE work SET expires_at = datetime('now', '-1 seconds') WHERE task_id = ?",
            ("task-1",),
        )
        ok = work.complete("agent-a", "task-1")
        assert not ok
        # Task should remain in claimed state, reclaimable by another agent
        claim = work.get("task-1")
        assert claim is not None
        assert claim.status == "claimed"


class TestAbandon:
    def test_abandon_claimed_task(self, work: WorkClaimManager) -> None:
        work.claim("agent-a", "task-1")
        ok = work.abandon("agent-a", "task-1")
        assert ok
        claim = work.get("task-1")
        assert claim is not None
        assert claim.status == "abandoned"


class TestList:
    def test_list_all(self, work: WorkClaimManager) -> None:
        work.submit("t1")
        work.submit("t2")
        work.claim("agent-a", "t2")
        all_claims = work.list_all()
        assert len(all_claims) == 2

    def test_list_available(self, work: WorkClaimManager) -> None:
        work.submit("t1")
        work.submit("t2")
        work.claim("agent-a", "t2")
        available = work.list_available()
        assert len(available) == 1
        assert available[0].task_id == "t1"

    def test_list_claimed(self, work: WorkClaimManager) -> None:
        work.claim("agent-a", "t1")
        work.claim("agent-b", "t2")
        claimed = work.list_claimed()
        assert len(claimed) == 2
        claimed_a = work.list_claimed(agent_id="agent-a")
        assert len(claimed_a) == 1


class TestVacuumExpired:
    def test_vacuum_completed_uses_completed_at(self, work: WorkClaimManager) -> None:
        """vacuum_expired for completed tasks must age by completed_at, not claimed_at."""
        work.claim("agent-a", "task-old")
        work.complete("agent-a", "task-old")

        # Backdating claimed_at to > 24h ago while completed_at is recent
        work.db.conn.execute(
            "UPDATE work SET claimed_at = datetime('now', '-48 hours') WHERE task_id = ?",
            ("task-old",),
        )
        work.db.conn.commit()

        # Should NOT delete — completed_at is recent (< 24h)
        counts = work.vacuum_expired(completed_age_hours=24)
        assert counts.get("completed_older_than_24h", 0) == 0
        assert work.get("task-old") is not None

    def test_vacuum_completed_respects_completed_at_age(
        self, work: WorkClaimManager
    ) -> None:
        """Tasks completed long ago ARE swept when completed_at is old enough."""
        work.claim("agent-a", "task-old")
        work.complete("agent-a", "task-old")

        # Backdate completed_at
        work.db.conn.execute(
            "UPDATE work SET completed_at = datetime('now', '-48 hours') WHERE task_id = ?",
            ("task-old",),
        )
        work.db.conn.commit()

        counts = work.vacuum_expired(completed_age_hours=24)
        assert counts.get("completed_older_than_24h", 0) == 1
        assert work.get("task-old") is None


class TestHMACStaleOnReclaim:
    def test_reclaim_without_secret_clears_hmac(self, work: WorkClaimManager) -> None:
        """Reclaiming a task without a secret must clear any stale HMAC."""
        secret = b"mysecret"
        work.claim("agent-a", "task-1", secret=secret)
        work.complete("agent-a", "task-1")

        # Reclaim without a secret — stale HMAC must be cleared
        reclaimed = work.claim("agent-b", "task-1")
        assert reclaimed is not None
        assert (
            reclaimed.hmac is None
        ), "stale HMAC should be cleared on secretless reclaim"
        assert reclaimed.verified is False

    @pytest.mark.parametrize(("first", "second"), [(240, 60), (60, 240)])
    def test_renewal_keeps_the_later_expiry(
        self, work: WorkClaimManager, first: int, second: int
    ) -> None:
        a = work.claim("agent-1", "task-a", ttl_minutes=first)
        b = work.claim("agent-1", "task-a", ttl_minutes=second)
        assert a and b and a.expires_at and b.expires_at
        assert b.epoch == a.epoch
        if first > second:
            assert b.expires_at == a.expires_at
        else:
            assert b.expires_at > a.expires_at

    def test_renewal_repairs_a_claim_without_expiry(
        self, work: WorkClaimManager
    ) -> None:
        assert work.claim("agent-1", "task-a")
        work.db.conn.execute("UPDATE work SET expires_at = NULL")
        work.db.conn.commit()
        renewed = work.claim("agent-1", "task-a", ttl_minutes=60)
        assert renewed is not None
        assert renewed.expires_at is not None
        assert work.complete("agent-1", "task-a")

    def test_shorter_renewal_with_secret_still_verifies(
        self, work: WorkClaimManager
    ) -> None:
        secret = b"k"
        assert work.claim("agent-1", "task-a", ttl_minutes=240, secret=secret)
        assert work.claim("agent-1", "task-a", ttl_minutes=60, secret=secret)
        row = work.db.conn.execute("SELECT * FROM work").fetchone()
        assert row["hmac"] == work.compute_hmac(
            "agent-1", "task-a", row["epoch"], row["expires_at"], secret
        )

    def test_reclaim_with_secret_refreshes_hmac(self, work: WorkClaimManager) -> None:
        """Reclaiming with a secret computes a fresh HMAC over the new claim fields."""
        secret = b"mysecret"
        work.claim("agent-a", "task-1", secret=secret)
        work.complete("agent-a", "task-1")

        new_secret = b"newsecret"
        reclaimed = work.claim("agent-b", "task-1", secret=new_secret)
        assert reclaimed is not None
        assert reclaimed.hmac is not None

    def test_extend_without_secret_clears_hmac(self, work: WorkClaimManager) -> None:
        """Extending our own claim without a secret must not keep the stale HMAC."""
        secret = b"mysecret"
        work.claim("agent-a", "task-1", secret=secret)

        # Extend without a secret
        extended = work.claim("agent-a", "task-1")
        assert extended is not None
        assert (
            extended.hmac is None
        ), "stale HMAC should be cleared on secretless extend"

    def test_verified_false_on_read(self, work: WorkClaimManager) -> None:
        """Claims read from DB are never marked verified=True; only verify_claim() does that."""
        secret = b"mysecret"
        work.claim("agent-a", "task-1", secret=secret)
        claim = work.get("task-1")
        assert claim is not None
        assert claim.verified is False

    def test_abandon_clears_hmac(self, work: WorkClaimManager) -> None:
        """abandon() must clear the HMAC so the row doesn't carry a stale signature."""
        secret = b"mysecret"
        work.claim("agent-a", "task-1", secret=secret)

        # Verify the HMAC was stored
        claimed = work.get("task-1")
        assert claimed is not None
        assert claimed.hmac is not None

        # Abandon the task
        assert work.abandon("agent-a", "task-1") is True

        # HMAC must be cleared on the abandoned row
        abandoned = work.get("task-1")
        assert abandoned is not None
        assert abandoned.status == "abandoned"
        assert abandoned.hmac is None, "abandon() must clear stale HMAC"


class TestExpiryHmacCoherence:
    """The stored HMAC must always verify against the stored expires_at.

    Regression test for a bug where the HMAC was computed over a
    Python-clock expiry string, while a *separate* SQLite-evaluated
    ``datetime('now', ...)`` call computed the stored ``expires_at``. When
    the two clock reads straddled a second boundary, the stored HMAC could
    never verify against the stored row. This held only probabilistically
    before the fix (two clock reads) and holds by construction after it
    (single clock read reused for both).
    """

    def test_fresh_claim_hmac_matches_stored_expiry(
        self, work: WorkClaimManager
    ) -> None:
        from gptme_coordination.auth import verify_hmac

        secret = b"s"
        claim = work.claim("agent-x", "task-fresh", ttl_minutes=60, secret=secret)
        assert claim is not None

        row = work.db.conn.execute(
            "SELECT expires_at, epoch, hmac FROM work WHERE task_id = ?",
            ("task-fresh",),
        ).fetchone()
        assert verify_hmac(
            secret,
            row["hmac"],
            "agent-x",
            "task-fresh",
            row["epoch"],
            row["expires_at"],
        )

    def test_reclaim_of_expired_claim_hmac_matches_stored_expiry(
        self, work: WorkClaimManager
    ) -> None:
        from gptme_coordination.auth import verify_hmac

        secret = b"s"
        work.claim("agent-a", "task-expired", ttl_minutes=60, secret=secret)
        # Manually backdate expires_at to force the CAS "expired claim" path.
        work.db.conn.execute(
            "UPDATE work SET expires_at = datetime('now', '-1 seconds') WHERE task_id = ?",
            ("task-expired",),
        )

        claim = work.claim("agent-b", "task-expired", ttl_minutes=60, secret=secret)
        assert claim is not None
        assert claim.claimer == "agent-b"

        row = work.db.conn.execute(
            "SELECT expires_at, epoch, hmac FROM work WHERE task_id = ?",
            ("task-expired",),
        ).fetchone()
        assert verify_hmac(
            secret,
            row["hmac"],
            "agent-b",
            "task-expired",
            row["epoch"],
            row["expires_at"],
        )

    def test_reclaim_of_completed_task_hmac_matches_stored_expiry(
        self, work: WorkClaimManager
    ) -> None:
        from gptme_coordination.auth import verify_hmac

        secret = b"s"
        work.claim("agent-a", "task-completed", ttl_minutes=60, secret=secret)
        work.complete("agent-a", "task-completed")

        claim = work.claim("agent-b", "task-completed", ttl_minutes=60, secret=secret)
        assert claim is not None
        assert claim.claimer == "agent-b"

        row = work.db.conn.execute(
            "SELECT expires_at, epoch, hmac FROM work WHERE task_id = ?",
            ("task-completed",),
        ).fetchone()
        assert verify_hmac(
            secret,
            row["hmac"],
            "agent-b",
            "task-completed",
            row["epoch"],
            row["expires_at"],
        )

    def test_extend_own_claim_hmac_matches_stored_expiry(
        self, work: WorkClaimManager
    ) -> None:
        from gptme_coordination.auth import verify_hmac

        secret = b"s"
        work.claim("agent-a", "task-extend", ttl_minutes=60, secret=secret)

        claim = work.claim("agent-a", "task-extend", ttl_minutes=60, secret=secret)
        assert claim is not None
        assert claim.claimer == "agent-a"

        row = work.db.conn.execute(
            "SELECT expires_at, epoch, hmac FROM work WHERE task_id = ?",
            ("task-extend",),
        ).fetchone()
        assert verify_hmac(
            secret,
            row["hmac"],
            "agent-a",
            "task-extend",
            row["epoch"],
            row["expires_at"],
        )


class TestExpiryHandoff:
    """A holder's expired claim can be taken over by another agent, and the
    original holder loses the ability to complete it — the two invariants
    together (deny stale complete, allow live reclaim) are what make expiry
    handoff safe. Combines the effects covered separately by
    ``TestComplete.test_complete_after_expiry_is_denied`` (#1198) and
    ``TestExpiryHmacCoherence`` (#1265) into one end-to-end scenario.
    """

    def test_second_agent_claims_over_expired_claim_and_original_holder_cannot_complete(
        self, work: WorkClaimManager
    ) -> None:
        first = work.claim("agent-a", "task-1")
        assert first is not None
        assert first.epoch == 1

        # Backdate expires_at to simulate a TTL that has elapsed.
        work.db.conn.execute(
            "UPDATE work SET expires_at = datetime('now', '-1 seconds') WHERE task_id = ?",
            ("task-1",),
        )

        second = work.claim("agent-b", "task-1")
        assert second is not None
        assert second.claimer == "agent-b"
        assert second.epoch == 2, "reclaim of an expired claim must bump the epoch"

        # The original holder's complete() must fail now that agent-b holds it.
        assert work.complete("agent-a", "task-1") is False

        # The new holder can complete normally.
        assert work.complete("agent-b", "task-1") is True
        claim = work.get("task-1")
        assert claim is not None
        assert claim.status == "completed"


class TestAuthCompatibility:
    def test_verify_hmac_matches_work_claim_manager(
        self, work: WorkClaimManager
    ) -> None:
        """auth.verify_hmac must validate signatures produced by WorkClaimManager."""
        from gptme_coordination.auth import verify_hmac

        secret = b"testsecret"
        work.claim("agent-a", "task-1", secret=secret)
        claim = work.get("task-1")
        assert claim is not None
        assert claim.hmac is not None

        # auth.verify_hmac uses the same JSON encoding as WorkClaimManager.compute_hmac;
        # epoch is int and expires_at is str (as stored in the managers)
        expires_at_str = (
            claim.expires_at.strftime("%Y-%m-%d %H:%M:%S") if claim.expires_at else None
        )
        assert verify_hmac(
            secret, claim.hmac, "agent-a", "task-1", claim.epoch, expires_at_str
        ), "auth.verify_hmac encoding must match WorkClaimManager.compute_hmac"


def test_cli_work_list_agent_filter_without_claimed(tmp_path, capsys) -> None:
    from gptme_coordination.cli import main as cli_main

    """`work-list --agent X` documents 'Filter by agent ID' but lists all."""
    db = str(tmp_path / "c.db")
    assert cli_main(["--db", db, "work-claim", "alice", "task-a"]) == 0
    assert cli_main(["--db", db, "work-claim", "bob", "task-b"]) == 0
    capsys.readouterr()
    assert cli_main(["--db", db, "work-list", "--agent", "alice"]) == 0
    out = capsys.readouterr().out
    assert "task-a" in out, out
    assert "task-b" not in out, out


def test_cli_work_list_agent_filter_with_available(tmp_path, capsys) -> None:
    """`--agent` also narrows `--available` (expired claims keep their claimer)."""
    from gptme_coordination.cli import main as cli_main

    db = str(tmp_path / "c.db")
    for agent, task in (("alice", "task-a"), ("bob", "task-b")):
        assert cli_main(["--db", db, "work-claim", agent, task, "--ttl", "1"]) == 0
    with CoordinationDB(db) as cdb:
        cdb.conn.execute("UPDATE work SET expires_at = datetime('now', '-1 minute')")
        cdb.conn.commit()
    capsys.readouterr()
    assert cli_main(["--db", db, "work-list", "--available", "--agent", "alice"]) == 0
    out = capsys.readouterr().out
    assert "task-a" in out, out
    assert "task-b" not in out, out


@pytest.mark.parametrize("ttl", [0, -5])
def test_claim_rejects_non_positive_ttl(work: WorkClaimManager, ttl: int) -> None:
    """A non-positive TTL must not take over a claim or silently become the default."""
    held = work.claim("agent-a", "task-ttl")
    assert held is not None
    with pytest.raises(ValueError, match="ttl_minutes must be positive"):
        work.claim("agent-a", "task-ttl", ttl_minutes=ttl)
    assert work.get("task-ttl") == held


@pytest.mark.parametrize("ttl", ["0", "-5"])
def test_cli_work_claim_rejects_non_positive_ttl(tmp_path, capsys, ttl: str) -> None:
    from gptme_coordination.cli import main as cli_main

    db = str(tmp_path / "c.db")
    with pytest.raises(SystemExit) as exc:
        cli_main(["--db", db, "work-claim", "alice", "t1", "--ttl", ttl])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert "claimed" not in captured.out
    assert "must be a positive number of minutes" in captured.err


@pytest.mark.parametrize("failure", ["corrupt-db", "huge-ttl"])
def test_cli_work_claim_error_is_not_denied(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    """A failed claim attempt must not exit 1, which callers read as DENIED."""
    db_path = tmp_path / "coord.db"
    argv = ["--db", str(db_path), "work-claim", "alice", "task"]
    if failure == "corrupt-db":
        db_path.write_text("not a database\n" * 100)
    else:
        argv += ["--ttl", "99999999999"]

    assert main(argv) == EXIT_ERROR
    assert capsys.readouterr().err.startswith("ERROR — work-claim task failed: ")


def test_cli_work_claim_db_close_failure_is_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the claim is committed, a later failure must not report it as failed."""

    def fail(*args: object) -> None:
        raise OSError

    db = str(tmp_path / "coord.db")
    with monkeypatch.context() as patch:
        patch.setattr(CoordinationDB, "__exit__", fail)
        assert main(["--db", db, "work-claim", "alice", "task"]) == 0

    with CoordinationDB(db) as cdb:
        held = WorkClaimManager(cdb).get("task")
    assert held is not None and held.claimer == "alice"


def test_cli_work_claim_closed_pipe_is_success(tmp_path: Path) -> None:
    """A real process: the flush at interpreter exit must not fail either."""
    db = str(tmp_path / "coord.db")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    argv = ["--db", db, "work-claim", "alice", "task"]
    code = "import sys; from gptme_coordination.cli import main; sys.exit(main())"
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code, *argv],
            stdout=write_fd,
            stderr=subprocess.PIPE,
            env=env,
            timeout=60,
        )
    finally:
        os.close(write_fd)

    assert (proc.returncode, proc.stderr) == (0, b"")
    with CoordinationDB(db) as cdb:
        held = WorkClaimManager(cdb).get("task")
    assert held is not None and held.claimer == "alice"


@pytest.mark.parametrize(
    ("setup", "task"),
    [
        ("", "tâche"),  # strict ASCII stdout: UnicodeEncodeError
        ("sys.stdout.close(); ", "task"),  # ValueError: I/O on closed file
    ],
    ids=["unencodable", "closed"],
)
def test_cli_work_claim_unwritable_stdout_is_success(
    tmp_path: Path, setup: str, task: str
) -> None:
    db = str(tmp_path / "coord.db")
    env = {**os.environ, "PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"}
    code = (
        f"import sys; from gptme_coordination.cli import main; {setup}sys.exit(main())"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, "--db", db, "work-claim", "alice", task],
        capture_output=True,
        env=env,
        timeout=60,
    )

    assert (proc.returncode, proc.stderr) == (0, b"")
    if task == "tâche":
        assert proc.stdout.startswith(b"claimed t\\xe2che (expires ")
    with CoordinationDB(db) as cdb:
        held = WorkClaimManager(cdb).get(task)
    assert held is not None and held.claimer == "alice"


def test_cli_work_claim_broken_stdout_keeps_the_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main() is callable in-process: it must not repoint the caller's fd."""
    db = str(tmp_path / "coord.db")
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    stdout = open(
        write_fd, "w", encoding="utf-8"
    )  # owns write_fd, like an ordinary stream
    try:
        monkeypatch.setattr(sys, "stdout", stdout)
        assert main(["--db", db, "work-claim", "alice", "task"]) == 0
        assert not stdout.closed
        assert stat.S_ISFIFO(os.fstat(write_fd).st_mode)
    finally:
        # The unwritten line is still buffered, so close() reports the pipe again.
        with contextlib.suppress(BrokenPipeError):
            stdout.close()


def test_cli_work_claim_error_with_unwritable_stderr_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unwritable stderr must not turn a claim error into an uncaught exit 1."""
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    broken_stderr = open(write_fd, "w", buffering=1, encoding="utf-8")
    try:
        monkeypatch.setattr(sys, "stderr", broken_stderr)
        assert (
            main(["--db", str(tmp_path), "work-claim", "alice", "task"]) == EXIT_ERROR
        )
        assert not broken_stderr.closed
    finally:
        with contextlib.suppress(BrokenPipeError):
            broken_stderr.close()

    closed_stderr = open(os.devnull, "w", encoding="utf-8")
    closed_stderr.close()
    monkeypatch.setattr(sys, "stderr", closed_stderr)
    assert main(["--db", str(tmp_path), "work-claim", "alice", "task"]) == EXIT_ERROR


def test_cli_work_claim_error_closed_stderr_pipe_exits_2(tmp_path: Path) -> None:
    """A real process: flushing a broken stderr pipe at exit must not turn rc into 120."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    argv = ["--db", str(tmp_path), "work-claim", "alice", "task"]
    code = "import sys; from gptme_coordination.cli import main; sys.exit(main())"
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code, *argv],
            stdout=subprocess.PIPE,
            stderr=write_fd,
            env=env,
            timeout=60,
        )
    finally:
        os.close(write_fd)

    assert (proc.returncode, proc.stdout) == (EXIT_ERROR, b"")


def test_cli_work_claim_denied_with_unwritable_stderr_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unwritable stderr must not turn a DENIED exit 1 into an uncaught exception."""
    db = str(tmp_path / "coord.db")
    assert main(["--db", db, "work-claim", "alice", "task"]) == 0

    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    broken_stderr = open(write_fd, "w", buffering=1, encoding="utf-8")
    try:
        monkeypatch.setattr(sys, "stderr", broken_stderr)
        assert main(["--db", db, "work-claim", "bob", "task"]) == 1
        assert not broken_stderr.closed
    finally:
        with contextlib.suppress(BrokenPipeError):
            broken_stderr.close()

    closed_stderr = open(os.devnull, "w", encoding="utf-8")
    closed_stderr.close()
    monkeypatch.setattr(sys, "stderr", closed_stderr)
    assert main(["--db", db, "work-claim", "bob", "task"]) == 1


def test_cli_work_claim_denied_closed_stderr_pipe_exits_1(tmp_path: Path) -> None:
    """A real process: flushing a broken stderr pipe on DENIED must not turn rc into 120."""
    db = str(tmp_path / "coord.db")
    assert main(["--db", db, "work-claim", "alice", "task"]) == 0

    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    argv = ["--db", db, "work-claim", "bob", "task"]
    code = "import sys; from gptme_coordination.cli import main; sys.exit(main())"
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code, *argv],
            stdout=subprocess.PIPE,
            stderr=write_fd,
            env=env,
            timeout=60,
        )
    finally:
        os.close(write_fd)

    assert (proc.returncode, proc.stdout) == (1, b"")


@pytest.mark.parametrize("command", ["work-complete", "work-abandon"])
def test_finishing_a_claim_exits_2_when_the_database_fails(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 1 means "you hold no active claim"; a broken database says nothing about that."""
    db = tmp_path / "coord.db"
    db.write_text("not a database" * 100)
    assert main(["--db", str(db), command, "agent-a", "task-1"]) == EXIT_ERROR
    err = capsys.readouterr().err
    assert f"ERROR — {command} task-1 failed: DatabaseError" in err


@pytest.mark.parametrize(
    ("command", "status"),
    [("work-complete", "completed"), ("work-abandon", "abandoned")],
)
def test_finishing_a_claim_succeeds_even_if_closing_the_database_fails(
    command: str, status: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "coord.db")
    assert main(["--db", db, "work-claim", "agent-a", "task-1"]) == 0
    with monkeypatch.context() as patch:

        def fail_on_exit(self: CoordinationDB, *args: object) -> None:
            raise OSError("disk I/O error")

        patch.setattr(CoordinationDB, "__exit__", fail_on_exit)
        assert main(["--db", db, command, "agent-a", "task-1"]) == 0
    with CoordinationDB(db) as reopened:
        claim = WorkClaimManager(reopened).get("task-1")
    assert claim is not None and claim.status == status
    # Nothing left to finish: still the plain "no active claim" exit.
    assert main(["--db", db, command, "agent-a", "task-1"]) == 1


@pytest.mark.parametrize("command", ["work-complete", "work-abandon"])
def test_finishing_a_claim_with_a_closed_stdout_is_success(
    command: str, tmp_path: Path
) -> None:
    db = str(tmp_path / "coord.db")
    assert main(["--db", db, "work-claim", "agent-a", "task-1"]) == 0
    code = "import sys; from gptme_coordination.cli import main; sys.stdout.close(); sys.exit(main())"
    proc = subprocess.run(
        [sys.executable, "-c", code, "--db", db, command, "agent-a", "task-1"],
        capture_output=True,
        timeout=60,
    )
    assert (proc.returncode, proc.stderr) == (0, b"")
