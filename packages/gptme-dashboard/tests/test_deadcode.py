"""The unused-function report exposes candidates; it never authorizes deletion."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

pytest.importorskip("vulture")

from gptme_dashboard.cli import main  # noqa: E402
from gptme_dashboard.deadcode import scan  # noqa: E402


def _repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    return root


def test_test_references_suppress_and_tests_are_never_reported(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "src/app.py": "def unused():\n    return 1\ndef used():\n    return 2\n"
            "def tested():\n    return 3\nused()\n",
            "tests/test_app.py": "from app import tested\ndef test_x():\n    tested()\n",
        },
    )
    report = scan(root)
    assert [(c["path"], c["name"]) for c in report["candidates"]] == [("src/app.py", "unused")]
    assert report["checked_files"] == 2
    assert report["min_confidence"] == 60


@pytest.mark.parametrize(
    "test_file",
    ["test/helpers.py", "pkg/test/helpers.py", "conftest.py", "src/test_support.py"],
)
def test_helpers_in_any_test_file_are_never_reported(tmp_path: Path, test_file: str) -> None:
    root = _repo(
        tmp_path,
        {
            "src/app.py": "def main():\n    return 1\nmain()\n",
            test_file: "def make_fixture_data():\n    return {}\n",
        },
    )
    assert scan(root)["candidates"] == []


def test_pathspecs_scope_the_scan_and_broken_files_are_visible(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "src/app.py": "def live():\n    return 1\n",
            "src/broken.py": "def broken(:\n",
            "archive/old.py": "def old():\n    return 2\nlive()\n",
        },
    )
    report = scan(root, ("src",))
    assert [c["name"] for c in report["candidates"]] == ["live"]
    assert report["unparsed"] == ["src/broken.py"]


def test_utf8_bom_file_is_parsed_and_its_calls_count(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "src/app.py": "def helper():\n    return 1\n",
            "src/bom.py": "\ufefffrom app import helper\nhelper()\n",
        },
    )
    report = scan(root)
    assert report["unparsed"] == []
    assert report["checked_files"] == 2
    assert report["candidates"] == []


def test_framework_callbacks_are_counted_not_reported(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "src/hooks.py": (
                "import ast\n"
                "from http.server import BaseHTTPRequestHandler\n"
                "def route(fn):\n    return fn\n"
                "@route\ndef registered():\n    return 1\n"
                "def __getattr__(name):\n    return name\n"
                "class Handler(BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n        return 2\n"
                "class Visitor(ast.NodeVisitor):\n"
                "    def visit_Name(self, node):\n        return 3\n"
                "class Local:\n    pass\n"
                "class Child(Local):\n"
                "    def dead_local(self):\n        return 4\n"
                "class Failure(ValueError):\n"
                "    def dead_error(self):\n        return 5\n"
                "Handler, Visitor, Child, Failure\n"
            ),
        },
    )
    report = scan(root)
    # Subclasses of in-tree or exception bases are ordinary code: still reported.
    assert {c["name"] for c in report["candidates"]} == {"dead_local", "dead_error"}
    assert report["skipped"] == {"dunder": 1, "decorated": 1, "external_override": 2}


def test_cli_json(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"src/app.py": "def orphan():\n    return 1\n"})
    result = CliRunner().invoke(main, ["deadcode", "--repo", str(root), "--json", "src"])
    assert result.exit_code == 0, result.output
    assert [c["name"] for c in json.loads(result.output)["candidates"]] == ["orphan"]


def test_cli_non_git_directory_is_a_clean_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in os.environ:
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    # Stop discovery above the test directory even when TMPDIR is in a checkout.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("LANGUAGE", "C")
    result = CliRunner().invoke(main, ["deadcode", "--repo", str(tmp_path)])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "git ls-files failed" in result.output
    assert "not a git repository" in result.output


def test_hooks_on_indirect_subclasses_are_not_dead(tmp_path: Path) -> None:
    source = """
import logging
from http.server import BaseHTTPRequestHandler

class Base(BaseHTTPRequestHandler):
    pass

class Api(Base):
    def do_GET(self):
        pass

class Formatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return ""

print(Api, Formatter)
"""
    root = _repo(tmp_path, {"a.py": source})
    assert [c["name"] for c in scan(root)["candidates"]] == []


def test_indirect_plain_and_cyclic_bases_stay_reportable(tmp_path: Path) -> None:
    source = """
class Plain(object):
    pass

class Child(Plain):
    def dead_child(self):
        pass

class A(B):
    def dead_cycle(self):
        pass

class B(A):
    pass

print(Child, A, B)
"""
    root = _repo(tmp_path, {"a.py": source})
    assert sorted(c["name"] for c in scan(root)["candidates"]) == ["dead_child", "dead_cycle"]
