"""Tests for the ``gptodo watch --interval`` validation (#3087)."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli


def _run(tasks_dir: Path, *args: str):
    return CliRunner().invoke(cli, ["watch", *args], env={"GPTODO_TASKS_DIR": str(tasks_dir)})


@pytest.mark.parametrize("interval", ["0", "-1", "-300"])
def test_non_positive_interval_is_refused(tmp_path: Path, interval: str) -> None:
    """0 and negative values used to busy-loop, one check per iteration."""
    # --once keeps a regression on the old code failing fast instead of hanging
    # in the busy-loop this issue is about.
    result = _run(tmp_path / "tasks", "--interval", interval, "--once")

    assert result.exit_code == 2, result.output
    assert "interval must be a positive number of seconds" in result.output
    assert interval in result.output
    # The daemon banner prints only after validation, so its absence proves that
    # no check ran before the value was refused.
    assert "monitoring waiting conditions" not in result.output


def test_positive_interval_still_runs_once(tmp_path: Path) -> None:
    result = _run(tmp_path / "tasks", "--interval", "1", "--once")

    assert result.exit_code == 0, result.output
    assert "monitoring waiting conditions" in result.output
