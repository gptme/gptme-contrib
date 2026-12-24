"""Row numbers and --limit must not depend on the directory's listing order (#3775)."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli

NAMES = ["aa", "bb", "cc", "dd"]


@pytest.fixture
def run(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    for name in NAMES:
        (tasks / f"{name}.md").write_text(f"---\nstate: todo\ncreated: 2026-12-01\n---\n# {name}\n")
    monkeypatch.chdir(tmp_path)
    glob = Path.glob

    def run(order, *args):
        def listed(self, pattern, **kwargs):
            found = list(glob(self, pattern, **kwargs))
            if self.name != "tasks":
                return iter(found)
            return iter(sorted(found, key=lambda p: order.index(p.stem)))

        with monkeypatch.context() as patch:
            patch.setattr(Path, "glob", listed)
            result = CliRunner().invoke(cli, list(args), catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return result.output

    return run


@pytest.mark.parametrize(
    "args",
    [["list", "--sort", "date", "--limit", "2"], ["show", "1"], ["status"], ["ready", "--json"]],
    ids=lambda args: args[0],
)
def test_tied_dates_keep_one_order(run, args):
    assert run(NAMES, *args) == run(NAMES[::-1], *args)
