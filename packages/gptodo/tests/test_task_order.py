"""Row numbers and --limit must not depend on the directory's listing order (#3775)."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.utils import build_dependency_universe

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


def test_check_resolves_a_duplicate_archived_stem_in_path_order(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    for sub in ("a", "b"):
        (tasks / "archive" / sub).mkdir(parents=True)
        (tasks / "archive" / sub / "x.md").write_text(
            "---\nstate: done\ncreated: 2026-12-01\n---\n# x\n"
        )
    glob = Path.glob
    monkeypatch.setattr(
        Path, "glob", lambda self, pattern: iter(sorted(glob(self, pattern), reverse=True))
    )

    universe = build_dependency_universe({}, tasks, preserve_load_order=True)

    assert universe["x"].path == tasks / "archive" / "a" / "x.md"


def test_recursive_load_lists_a_directorys_files_before_its_subdirectories(tmp_path):
    """A live task beats an archived copy of the same stem, whatever the names sort like."""
    from gptodo.utils import load_tasks

    tasks = tmp_path / "tasks"
    (tasks / "archive" / "2025").mkdir(parents=True)
    body = "---\nstate: todo\ncreated: 2026-12-01\n---\n# t\n"
    for rel in ["alpha.md", "zeta.md", "archive/alpha.md", "archive/2025/alpha.md"]:
        (tasks / rel).write_text(body)

    loaded = [t.path.relative_to(tasks).as_posix() for t in load_tasks(tasks, recursive=True)]

    assert loaded == ["alpha.md", "zeta.md", "archive/alpha.md", "archive/2025/alpha.md"]
