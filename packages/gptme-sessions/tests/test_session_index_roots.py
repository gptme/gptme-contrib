"""``index --root``: custom log roots replace one harness's default discovery."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import session_index
from gptme_sessions.cli import cli


def _gptme(root: Path, name: str, text: str) -> Path:
    path = root / name / "conversation.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"role": "user", "content": text, "timestamp": "2026-03-01T10:00:00+00:00"})
        + "\n"
    )
    return path


@pytest.fixture
def defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Each default discoverer returns one distinct session."""
    found = {
        key: _gptme(tmp_path / "default" / key, "2026-03-01-x", key)
        for key in session_index._DISCOVERERS
    }
    monkeypatch.setattr(
        session_index,
        "_DISCOVERERS",
        {key: (lambda start, end, p=path: [p.parent]) for key, path in found.items()},
    )
    return found


def test_root_replaces_only_that_harness(defaults: dict[str, Path], tmp_path: Path) -> None:
    run = _gptme(tmp_path / "runs" / "a", "2026-03-01-arena", "arena")
    found = session_index.discover_paths(roots={"gptme": [tmp_path / "runs" / "a"]})
    assert run.resolve() in found
    # The gptme defaults and GPTME_EXTRA_LOGS_DIRS are replaced; others stay.
    assert defaults["gptme"].resolve() not in found
    assert defaults["gptme-extra"].resolve() not in found
    assert defaults["claude-code"].resolve() in found
    assert len(found) == len(defaults) - 1


def test_copilot_cli_root_replaces_copilot_default(defaults: dict[str, Path]) -> None:
    found = session_index.discover_paths(roots={"copilot-cli": []})
    assert defaults["copilot"].resolve() not in found
    assert defaults["gptme"].resolve() in found


def test_no_roots_keeps_every_default(defaults: dict[str, Path]) -> None:
    assert session_index.discover_paths() == sorted(p.resolve() for p in defaults.values())


def test_cli_index_root(defaults: dict[str, Path], tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GPTME_SESSIONS_INDEX", str(tmp_path / "idx" / "index.db"))
    _gptme(tmp_path / "runs", "2026-03-01-arena", "arena")

    def run(*args: str):
        return CliRunner().invoke(cli, ["--sessions-dir", str(tmp_path / "store"), *args])

    built = run("index", "--json", "--root", f"gptme={tmp_path / 'runs'}")
    assert built.exit_code == 0, built.output
    assert json.loads(built.stdout)["discovered"] == len(defaults) - 1
    hits = json.loads(run("search", "arena", "--json").stdout)
    assert hits and "arena" in hits[0]["session_id"]

    bad = run("index", "--root", "nope=/tmp")
    assert bad.exit_code == 2 and "--root" in bad.output
