"""Tests for gptodo ready --skip-claimed: filters out cascade-claimed tasks."""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.claims import get_claimed_task_ids
from gptodo.cli import cli


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def write_task(tasks_dir: Path, name: str, **metadata: object) -> None:
    lines = ["---"]
    for key, value in metadata.items():
        lines.append(f"{key}: {value}")
    lines.extend(["---", f"# {name}"])
    (tasks_dir / f"{name}.md").write_text("\n".join(lines))


def write_coord_db(db_path: Path, claims: list[dict]) -> None:
    """Write a minimal coordination DB with given claim rows."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS work (
                task_id TEXT NOT NULL,
                claimer TEXT,
                status TEXT NOT NULL,
                expires_at TEXT
            )"""
        )
        for c in claims:
            conn.execute(
                "INSERT INTO work (task_id, claimer, status, expires_at) VALUES (?,?,?,?)",
                (c["task_id"], c.get("claimer", "other-agent"), c["status"], c["expires_at"]),
            )


# ---------------------------------------------------------------------------
# get_claimed_task_ids unit tests
# ---------------------------------------------------------------------------


class TestGetClaimedTaskIds:
    def test_returns_empty_when_db_absent(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        assert get_claimed_task_ids(repo) == set()

    def test_strips_cascade_prefix(self, tmp_path: Path) -> None:
        db_path = tmp_path / "state" / "coordination" / "coord.db"
        write_coord_db(
            db_path,
            [
                {
                    "task_id": "cascade:task:my-task",
                    "status": "claimed",
                    "expires_at": "2099-01-01 00:00:00",
                }
            ],
        )
        result = get_claimed_task_ids(tmp_path)
        assert result == {"my-task"}

    def test_ignores_expired_claims(self, tmp_path: Path) -> None:
        db_path = tmp_path / "state" / "coordination" / "coord.db"
        write_coord_db(
            db_path,
            [
                {
                    "task_id": "cascade:task:expired-task",
                    "status": "claimed",
                    "expires_at": "2000-01-01 00:00:00",  # past
                }
            ],
        )
        assert get_claimed_task_ids(tmp_path) == set()

    def test_includes_null_expiry_claims(self, tmp_path: Path) -> None:
        """Claims with NULL expires_at are treated as non-expiring — still blocked."""
        db_path = tmp_path / "state" / "coordination" / "coord.db"
        write_coord_db(
            db_path,
            [
                {
                    "task_id": "cascade:task:no-expiry-task",
                    "status": "claimed",
                    "expires_at": None,  # type: ignore[arg-type]
                }
            ],
        )
        result = get_claimed_task_ids(tmp_path)
        assert "no-expiry-task" in result

    def test_includes_null_claimer_claims(self, tmp_path: Path, monkeypatch) -> None:
        """Claims with NULL claimer are blocked (unknown owner — treat as external)."""
        monkeypatch.setenv("AGENT_ID", "me")
        db_path = tmp_path / "state" / "coordination" / "coord.db"
        write_coord_db(
            db_path,
            [
                {
                    "task_id": "cascade:task:unknown-claimer-task",
                    "claimer": None,  # type: ignore[arg-type]
                    "status": "claimed",
                    "expires_at": "2099-01-01 00:00:00",
                }
            ],
        )
        result = get_claimed_task_ids(tmp_path)
        assert "unknown-claimer-task" in result

    def test_excludes_own_agent_claims(self, tmp_path: Path, monkeypatch) -> None:
        db_path = tmp_path / "state" / "coordination" / "coord.db"
        monkeypatch.delenv("CASCADE_COORDINATION_AGENT", raising=False)
        monkeypatch.setenv("AGENT_ID", "me")
        write_coord_db(
            db_path,
            [
                {
                    "task_id": "cascade:task:my-own-task",
                    "claimer": "me",
                    "status": "claimed",
                    "expires_at": "2099-01-01 00:00:00",
                }
            ],
        )
        assert get_claimed_task_ids(tmp_path) == set()


# ---------------------------------------------------------------------------
# gptodo ready --skip-claimed integration tests
# ---------------------------------------------------------------------------


class TestReadySkipClaimed:
    def _setup(self, tmp_path: Path) -> tuple[Path, Path]:
        repo = tmp_path / "repo"
        tasks_dir = repo / "tasks"
        tasks_dir.mkdir(parents=True)
        return repo, tasks_dir

    def test_skip_claimed_hides_claimed_task(self, tmp_path: Path) -> None:
        repo, tasks_dir = self._setup(tmp_path)
        write_task(tasks_dir, "free-task", state="backlog", created="2026-01-01T00:00:00")
        write_task(tasks_dir, "claimed-task", state="backlog", created="2026-01-01T00:00:00")
        db_path = repo / "state" / "coordination" / "coord.db"
        write_coord_db(
            db_path,
            [
                {
                    "task_id": "cascade:task:claimed-task",
                    "status": "claimed",
                    "expires_at": "2099-01-01 00:00:00",
                }
            ],
        )

        runner = CliRunner()
        result = runner.invoke(
            cli, ["--tasks-dir", str(tasks_dir), "ready", "--skip-claimed", "--jsonl"]
        )
        assert result.exit_code == 0, result.output
        names = [
            json.loads(line)["name"] for line in result.output.strip().splitlines() if line.strip()
        ]
        assert "free-task" in names
        assert "claimed-task" not in names

    def test_without_flag_shows_claimed_task(self, tmp_path: Path) -> None:
        repo, tasks_dir = self._setup(tmp_path)
        write_task(tasks_dir, "free-task", state="backlog", created="2026-01-01T00:00:00")
        write_task(tasks_dir, "claimed-task", state="backlog", created="2026-01-01T00:00:00")
        db_path = repo / "state" / "coordination" / "coord.db"
        write_coord_db(
            db_path,
            [
                {
                    "task_id": "cascade:task:claimed-task",
                    "status": "claimed",
                    "expires_at": "2099-01-01 00:00:00",
                }
            ],
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["--tasks-dir", str(tasks_dir), "ready", "--jsonl"])
        assert result.exit_code == 0, result.output
        names = [
            json.loads(line)["name"] for line in result.output.strip().splitlines() if line.strip()
        ]
        assert "claimed-task" in names

    def test_skip_claimed_degrades_without_db(self, tmp_path: Path) -> None:
        repo, tasks_dir = self._setup(tmp_path)
        write_task(tasks_dir, "my-task", state="backlog", created="2026-01-01T00:00:00")
        # No coord DB exists

        runner = CliRunner()
        result = runner.invoke(
            cli, ["--tasks-dir", str(tasks_dir), "ready", "--skip-claimed", "--jsonl"]
        )
        assert result.exit_code == 0, result.output
        names = [
            json.loads(line)["name"] for line in result.output.strip().splitlines() if line.strip()
        ]
        assert "my-task" in names


# ---------------------------------------------------------------------------
# Expiry spellings, unreadable databases and ``next --skip-claimed``
# ---------------------------------------------------------------------------

DB = Path("state") / "coordination" / "coord.db"


def claim(task: str, expires_at: object) -> dict:
    return {"task_id": f"cascade:task:{task}", "status": "claimed", "expires_at": expires_at}


def _spellings(delta: timedelta) -> dict[str, str]:
    utc = datetime.now(timezone.utc).replace(microsecond=0) + delta
    east = utc.astimezone(timezone(timedelta(hours=5, minutes=30)))
    west = utc.astimezone(timezone(-timedelta(hours=8)))
    return {
        "sqlite": utc.strftime("%Y-%m-%d %H:%M:%S"),
        "iso-naive": utc.strftime("%Y-%m-%dT%H:%M:%S"),
        "iso-utc": utc.isoformat(),
        "iso-z": utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "iso-east": east.isoformat(),
        "iso-west": west.isoformat(),
    }


@pytest.mark.parametrize(("minutes", "held"), [(-2, False), (2, True)])
def test_expiry_is_compared_as_an_instant(tmp_path: Path, minutes: int, held: bool) -> None:
    """Two minutes either side of now, so a text or wall-clock comparison fails."""
    spellings = _spellings(timedelta(minutes=minutes))
    write_coord_db(tmp_path / DB, [claim(name, value) for name, value in spellings.items()])
    assert get_claimed_task_ids(tmp_path) == (set(spellings) if held else set())


@pytest.mark.parametrize("value", ["soon", "", "2026-13-45T00:00:00"])
def test_malformed_expiry_counts_as_held_and_warns(tmp_path: Path, capsys, value: str) -> None:
    write_coord_db(tmp_path / DB, [claim("odd-task", value)])
    assert get_claimed_task_ids(tmp_path) == {"odd-task"}
    assert "odd-task" in capsys.readouterr().err


def _corrupt(path: Path) -> None:
    path.parent.mkdir(parents=True)
    path.write_bytes(b"this is not a database" * 50)


def _no_table(path: Path) -> None:
    path.parent.mkdir(parents=True)
    sqlite3.connect(str(path)).close()
    path.touch()


@pytest.mark.parametrize("breakage", [_corrupt, _no_table])
def test_unreadable_db_is_unknown_not_empty(tmp_path: Path, capsys, breakage) -> None:
    breakage(tmp_path / DB)
    assert get_claimed_task_ids(tmp_path) is None
    assert "cannot read claims" in capsys.readouterr().err


def _run(tasks_dir: Path, *args: str):
    result = CliRunner().invoke(cli, ["--tasks-dir", str(tasks_dir), *args])
    assert result.exit_code == 0, result.output
    return result


@pytest.fixture
def tasks_dir(tmp_path: Path) -> Path:
    path = tmp_path / "tasks"
    path.mkdir()
    write_task(path, "top", state="todo", priority="high", created="2026-01-01T00:00:00")
    write_task(path, "second", state="todo", priority="low", created="2026-01-01T00:00:00")
    return path


@pytest.mark.parametrize("command", ["ready", "next"])
def test_json_says_when_claims_are_unknown(tasks_dir: Path, command: str) -> None:
    assert "claims_unknown" not in json.loads(
        _run(tasks_dir, command, "--skip-claimed", "--json").stdout
    )
    _corrupt(tasks_dir.parent / DB)
    result = _run(tasks_dir, command, "--skip-claimed", "--json")
    assert json.loads(result.stdout)["claims_unknown"] is True
    assert "cannot read claims" in result.stderr


def test_next_skip_claimed_passes_over_a_claimed_task(tasks_dir: Path) -> None:
    write_coord_db(tasks_dir.parent / DB, [claim("top", "2099-01-01T00:00:00+00:00")])
    assert json.loads(_run(tasks_dir, "next", "--json").stdout)["next_task"]["name"] == "top"
    data = json.loads(_run(tasks_dir, "next", "--skip-claimed", "--json", "-n", "5").stdout)
    assert data["next_task"]["name"] == "second"
    assert data["alternatives"] == []
    assert data["reachable"] == 1


def test_next_skip_claimed_when_everything_is_claimed(tasks_dir: Path) -> None:
    write_coord_db(
        tasks_dir.parent / DB, [claim(name, "2099-01-01 00:00:00") for name in ("top", "second")]
    )
    data = json.loads(_run(tasks_dir, "next", "--skip-claimed", "--json").stdout)
    assert data["next_task"] is None
    assert "claimed" in data["error"]


@pytest.mark.parametrize("args", [["next"], ["ready"], ["ready", "--overdue"]])
@pytest.mark.parametrize("task_state", [None, "todo", "done"])
def test_json_says_claims_are_unknown_when_nothing_is_ready(
    tmp_path: Path, args, task_state: str | None
) -> None:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    if task_state is not None:
        write_task(
            tasks,
            "blocked",
            state=task_state,
            created="2026-01-01T00:00:00",
            waiting_for="x",
            wait="2026-01-02",
        )
    assert "claims_unknown" not in json.loads(_run(tasks, *args, "--skip-claimed", "--json").stdout)
    _corrupt(tmp_path / DB)
    result = _run(tasks, *args, "--skip-claimed", "--json")
    assert json.loads(result.stdout)["claims_unknown"] is True
    assert "cannot read claims" in result.stderr
    without_flag = _run(tasks, *args, "--json")
    assert "claims_unknown" not in json.loads(without_flag.stdout)
    assert "cannot read claims" not in without_flag.stderr
