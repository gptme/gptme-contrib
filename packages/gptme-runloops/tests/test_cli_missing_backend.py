"""A backend that isn't installed gives a readable error, not a traceback."""

from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_runloops.cli import main


@pytest.mark.parametrize(
    ("args", "backend"),
    [
        (["autonomous"], "gptme"),
        (["email"], "gptme"),
        (["team"], "gptme"),
        (["monitoring"], "claude-code"),
        (["run", "hello"], "gptme"),
    ],
)
def test_missing_backend_is_named(
    args: list[str], backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AGENT_BACKEND", raising=False)
    result = CliRunner().invoke(main, [*args, "--workspace", str(tmp_path)])
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 1
    assert f"Backend '{backend}' is not available" in result.output
    assert "--backend" in result.output
