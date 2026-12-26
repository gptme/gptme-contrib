"""GPTODO_TASKS_PATH: `status` merges every store (gptme-contrib#2667)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli


def _task(directory: Path, name: str, state: str = "todo") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.md").write_text(
        f"---\nstate: {state}\ncreated: 2026-12-01T10:00:00+00:00\n---\n\n# {name}\n"
    )


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.delenv("TASKS_REPO_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    # Store directories need not be named tasks for reads.
    personal, team = tmp_path / "personal", tmp_path / "team-inbox"
    _task(personal, "write-report", state="active")
    _task(personal, "shared-name")
    _task(team, "shared-name")
    _task(team, "deploy", state="waiting")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"me={personal}{os.pathsep}team={team}")


def test_status_json_merges_stores_with_a_store_field(stores):
    result = CliRunner().invoke(cli, ["status", "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    tasks = json.loads(result.output)["tasks"]
    assert sorted((t["store"], t["name"]) for t in tasks) == [
        ("me", "shared-name"),
        ("me", "write-report"),
        ("team", "deploy"),
        ("team", "shared-name"),
    ]


def test_status_text_shows_store_prefixed_ids(stores):
    result = CliRunner().invoke(cli, ["status", "--full"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    for key in ("me:write-report", "me:shared-name", "team:shared-name", "team:deploy"):
        assert key in result.output


def test_single_store_status_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("GPTODO_TASKS_PATH", raising=False)
    tasks_dir = tmp_path / "tasks"
    _task(tasks_dir, "only")
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(tasks_dir))
    result = CliRunner().invoke(cli, ["status", "--json"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    (task,) = json.loads(result.output)["tasks"]
    assert task["name"] == "only" and "store" not in task
    text = CliRunner().invoke(cli, ["status"], catch_exceptions=False).output
    assert "  only (" in text and ":only" not in text


def test_check_waiting_fix_covers_every_store_and_writes_in_place(stores, tmp_path):
    team = tmp_path / "team-inbox"
    (team / "gated.md").write_text(
        "---\nstate: waiting\ncreated: 2026-12-01T10:00:00+00:00\n"
        "waiting_for:\n  - type: time\n    ref: '2020-01-01T00:00:00+00:00'\n"
        "---\n\n# gated\n"
    )
    result = CliRunner().invoke(cli, ["check-waiting", "--fix"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert "team:gated" in result.output
    assert "type: time" not in (team / "gated.md").read_text()
    assert not (tmp_path / "personal" / "gated.md").exists()


def test_status_github_counts_issues_tracked_in_any_store(stores, tmp_path, monkeypatch):
    """gptme-contrib#3075: an issue tracked by a non-default store is not untracked."""
    import gptodo.cli as gcli

    url = "https://github.com/o/r/issues/7"
    (tmp_path / "team-inbox" / "fix-login.md").write_text(
        f"---\nstate: todo\ncreated: 2026-12-01T10:00:00+00:00\ntracking: ['{url}']\n"
        "---\n\n# fix-login\n"
    )
    monkeypatch.setattr(
        gcli,
        "fetch_github_issues",
        lambda **kw: [{"number": 7, "title": "Login broken", "tracking_ref": url}],
    )
    result = CliRunner().invoke(
        cli, ["status", "--github", "--repo", "o/r"], catch_exceptions=False
    )
    assert result.exit_code == 0, result.output
    assert "all 1 open issues tracked" in result.output


@pytest.mark.parametrize("tracking_list", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("store_name", [None, "team"])
def test_import_github_skips_issues_tracked_in_any_store(
    stores, tmp_path, monkeypatch, tracking_list, dry_run, store_name
):
    """The import suggested by status must not duplicate another store's issue."""
    import gptodo.cli as gcli

    # Writes use the same tasks-directory contract as `add --store`.
    personal = tmp_path / "me" / "tasks"
    team = tmp_path / "team" / "tasks"
    personal.mkdir(parents=True)
    team.mkdir(parents=True)
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"me={personal}{os.pathsep}team={team}")
    tracked_url = "https://github.com/o/r/issues/7"
    new_url = "https://github.com/o/r/issues/8"
    tracking = f"['{tracked_url}']" if tracking_list else tracked_url
    tracked_path = team / "fix-login.md"
    content = (
        "---\nstate: todo\ncreated: 2026-12-01T10:00:00+00:00\n"
        f"tracking: {tracking}\n---\n\n# fix-login\n"
    )
    tracked_path.write_text(content)
    monkeypatch.setattr(
        gcli,
        "fetch_github_issues",
        lambda *args, **kw: [
            {"number": 7, "title": "Login broken", "tracking_ref": tracked_url, "url": tracked_url},
            {"number": 8, "title": "New issue", "tracking_ref": new_url, "url": new_url},
        ],
    )
    runner = CliRunner()
    status = runner.invoke(cli, ["status", "--github", "--repo", "o/r"], catch_exceptions=False)
    assert status.exit_code == 0, status.output
    assert "1 untracked, 1 already in tasks" in status.output
    assert "Import with: gptodo import --source github --repo o/r" in status.output

    args = ["import", "--source", "github", "--repo", "o/r", "--json"]
    if dry_run:
        args.append("--dry-run")
    if store_name:
        args.extend(["--store", store_name])
    result = runner.invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert [issue["tracking_ref"] for issue in data["imported"]] == [new_url]
    assert [issue["tracking_ref"] for issue in data["skipped"]] == [tracked_url]
    assert tracked_path.read_text() == content
    destination = team if store_name == "team" else personal
    created = [path for path in destination.glob("*.md") if path != tracked_path]
    assert len(created) == (0 if dry_run else 1)
    assert not (tmp_path / "tasks").exists()
    if created:
        assert new_url in created[0].read_text()

    status = runner.invoke(cli, ["status", "--github", "--repo", "o/r"], catch_exceptions=False)
    assert status.exit_code == 0, status.output
    if dry_run:
        assert "1 untracked, 1 already in tasks" in status.output
    else:
        assert "all 2 open issues tracked" in status.output
        # A title change must not let the same URL be imported a second time.
        monkeypatch.setattr(
            gcli,
            "fetch_github_issues",
            lambda *args, **kw: [
                {"number": 8, "title": "Renamed issue", "tracking_ref": new_url, "url": new_url}
            ],
        )
        again = runner.invoke(cli, args, catch_exceptions=False)
        assert again.exit_code == 0, again.output
        assert json.loads(again.output)["imported"] == []
        assert json.loads(again.output)["skipped_count"] == 1


@pytest.mark.parametrize(
    ("invalid_stores", "expected"),
    [
        ("foo", "entry 'foo' must be NAME=DIR"),
        (f"me=/a/tasks{os.pathsep}me=/b/tasks", "store name 'me' is listed twice"),
    ],
    ids=["no-name", "duplicate-name"],
)
def test_import_reports_malformed_stores_as_usage_error(
    tmp_path, monkeypatch, invalid_stores, expected
):
    """Invalid store configuration must not escape as a ValueError traceback."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GPTODO_TASKS_PATH", invalid_stores)
    result = CliRunner().invoke(
        cli, ["import", "--source", "github", "--repo", "o/r"], catch_exceptions=False
    )
    assert result.exit_code == 2, result.output
    assert "Error:" in result.output
    assert expected in result.output
    assert not (tmp_path / "tasks").exists()


@pytest.mark.parametrize("field", ["related", "blocks"])
@pytest.mark.parametrize("as_list", [False, True])
@pytest.mark.parametrize("multi_store", [False, True])
def test_status_and_import_agree_a_reference_is_not_tracking(
    tmp_path, monkeypatch, field, as_list, multi_store
):
    """gptme-contrib#3155: a related/blocks URL references an issue, it does not own it.

    status --github must report the issue untracked, import must create its
    task, and afterwards status must count it tracked.
    """
    import gptodo.cli as gcli

    monkeypatch.delenv("TASKS_REPO_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    if multi_store:
        tasks_dir = tmp_path / "team" / "tasks"
        tasks_dir.mkdir(parents=True)
        (tmp_path / "me" / "tasks").mkdir(parents=True)
        monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
        monkeypatch.setenv(
            "GPTODO_TASKS_PATH",
            f"me={tmp_path / 'me' / 'tasks'}{os.pathsep}team={tasks_dir}",
        )
    else:
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        monkeypatch.delenv("GPTODO_TASKS_PATH", raising=False)
        monkeypatch.setenv("GPTODO_TASKS_DIR", str(tasks_dir))

    url = "https://github.com/o/r/issues/7"
    value = f"['{url}']" if as_list else url
    (tasks_dir / "umbrella.md").write_text(
        f"---\nstate: todo\ncreated: 2026-12-01T10:00:00+00:00\n{field}: {value}\n"
        "---\n\n# umbrella\n"
    )
    monkeypatch.setattr(
        gcli,
        "fetch_github_issues",
        lambda *args, **kw: [
            {"number": 7, "title": "Login broken", "tracking_ref": url, "url": url}
        ],
    )
    runner = CliRunner()
    status = runner.invoke(cli, ["status", "--github", "--repo", "o/r"], catch_exceptions=False)
    assert status.exit_code == 0, status.output
    assert "1 untracked, 0 already in tasks" in status.output

    args = ["import", "--source", "github", "--repo", "o/r", "--json"]
    if multi_store:
        args.extend(["--store", "team"])
    result = runner.invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert [i["tracking_ref"] for i in json.loads(result.output)["imported"]] == [url]

    status = runner.invoke(cli, ["status", "--github", "--repo", "o/r"], catch_exceptions=False)
    assert status.exit_code == 0, status.output
    assert "all 1 open issues tracked" in status.output
