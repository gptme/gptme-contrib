"""A PR typechecks the packages it changed plus the packages that import them."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from typecheck_dependents import with_dependents  # noqa: E402


def _package(root: Path, name: str, code: str = "") -> None:
    src = root / name / "src" / name.replace("-", "_")
    src.mkdir(parents=True)
    (src / "__init__.py").write_text(code)


def test_includes_direct_and_indirect_importers(tmp_path):
    _package(tmp_path, "pkg-base")
    _package(tmp_path, "pkg-mid", "def f():\n    from pkg_base.x import y\n")
    _package(tmp_path, "pkg-top", "import json, pkg_mid\n")
    _package(tmp_path, "pkg-other", "import json\n")

    assert with_dependents(["pkg-base"], tmp_path) == ["pkg-base", "pkg-mid", "pkg-top"]
    assert with_dependents(["pkg-top"], tmp_path) == ["pkg-top"]


def test_import_cycle_ends(tmp_path):
    _package(tmp_path, "pkg-a", "import pkg_b\n")
    _package(tmp_path, "pkg-b", "import pkg_a\n")

    assert with_dependents(["pkg-a"], tmp_path) == ["pkg-a", "pkg-b"]


def test_relative_import_is_not_a_cross_package_edge(tmp_path):
    _package(tmp_path, "pkg-base")
    _package(tmp_path, "pkg-mid", "from .sibling import y\n")
    (tmp_path / "pkg-mid/src/pkg_mid/sibling.py").write_text("y = 1\n")

    assert with_dependents(["pkg-base"], tmp_path) == ["pkg-base"]


def test_dynamic_import_makes_the_caller_an_importer(tmp_path):
    _package(tmp_path, "pkg-base")
    _package(
        tmp_path,
        "pkg-dyn",
        "import importlib\nimportlib.import_module('pkg_base.cli')\n",
    )
    _package(tmp_path, "pkg-other", "__import__('pkg_base')\n")

    assert with_dependents(["pkg-base"], tmp_path) == [
        "pkg-base",
        "pkg-dyn",
        "pkg-other",
    ]


def test_nested_module_is_reached_through_its_top_level_name(tmp_path):
    _package(tmp_path, "pkg-base")
    _package(tmp_path, "pkg-deep")
    nested = tmp_path / "pkg-deep/src/pkg_deep/sub/mod.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("from pkg_base.x import y\n")

    assert with_dependents(["pkg-base"], tmp_path) == ["pkg-base", "pkg-deep"]


def test_duplicate_top_level_name_counts_as_every_owner(tmp_path):
    for name in ("pkg-one", "pkg-two"):
        (tmp_path / name / "src/shared_name").mkdir(parents=True)
        (tmp_path / name / "src/shared_name/__init__.py").write_text("")
    _package(tmp_path, "pkg-user", "import shared_name\n")

    # The importer is attached to every package that ships the name, not just
    # whichever one was read last.
    assert with_dependents(["pkg-one"], tmp_path) == ["pkg-one", "pkg-user"]
    assert with_dependents(["pkg-two"], tmp_path) == ["pkg-two", "pkg-user"]


def test_real_importer_is_found():
    assert "gptme-forum" in with_dependents(["gptme-agent-utils"], ROOT / "packages")


def test_makefile_typechecks_the_named_packages():
    """The PACKAGES argument is what the workflow passes; run make itself."""
    output = subprocess.run(
        [
            "make",
            "--no-print-directory",
            "-n",
            "typecheck-packages",
            "PACKAGES=gptodo gptme-rag",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "for pkg in packages/gptodo packages/gptme-rag; do" in output
    assert "$(PACKAGE_DIRS)" not in output


def test_workflow_typechecks_dependents():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/test-packages.yml").read_text()
    )
    steps = workflow["jobs"]["typecheck"]["steps"]
    run = next(s["run"] for s in steps if s.get("name") == "Run typecheck")
    assert "scripts/typecheck_dependents.py $CHANGED_PACKAGES" in run


@pytest.fixture
def isolated_git_config(tmp_path, monkeypatch):
    """Replay with global signing and a hook that must never run in fixtures."""
    hooks = tmp_path / "global-hooks"
    hooks.mkdir()
    hook = hooks / "prepare-commit-msg"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    config = tmp_path / "gitconfig"
    config.write_text(f"[commit]\n\tgpgsign = true\n[core]\n\thooksPath = {hooks}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
@pytest.mark.parametrize(
    ("renamed", "expected"),
    [
        # The test matrix leaves out packages without tests/; the typecheck must not.
        (False, "no-tests"),
        # The old module's importers can't be found any more.
        (True, "all"),
    ],
)
def test_discover_lists_packages_to_typecheck(
    tmp_path, isolated_git_config, event, renamed, expected
):
    repo = tmp_path / "repo"
    (repo / "packages/no-tests/src").mkdir(parents=True)
    (repo / "packages/no-tests/src/old.py").write_text("y = 1\n")
    (repo / "Makefile").write_text((ROOT / "Makefile").read_text())

    def git(*args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(
            ["git", *identity, *args], cwd=repo, check=True, capture_output=True
        )

    git("init", "-b", "master")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", str(tmp_path / "no-hooks"))
    git("add", ".")
    git("commit", "-m", "base")
    git("update-ref", "refs/remotes/origin/master", "HEAD")
    if renamed:
        git("mv", "packages/no-tests/src/old.py", "packages/no-tests/src/new.py")
    else:
        (repo / "packages/no-tests/src/mod.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-m", "change")

    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/test-packages.yml").read_text()
    )
    steps = workflow["jobs"]["changes"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "discover")
    script = script.replace("/tmp/all_packages", "all_packages")
    output = repo / "output"
    subprocess.run(
        [
            "bash",
            "-e",
            "-c",
            script.replace("/tmp/all_packages", f"{tmp_path}/all_packages"),
        ],
        cwd=repo,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": event,
            "BASE_REF": "master",
            "MERGE_GROUP_BASE": "refs/remotes/origin/master",
            "GITHUB_OUTPUT": "output",
        },
        check=True,
        capture_output=True,
    )
    lines = output.read_text().splitlines()
    assert lines[:2] == [
        "packages=[]",
        f"typecheck_packages={expected}",
    ]
    expected_install_all = "true" if expected == "all" else "false"
    assert f"install_size_all={expected_install_all}" in lines


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
@pytest.mark.parametrize("changed_path", ["pyproject.toml", "packages/README.md"])
def test_shared_config_pr_typechecks_every_package(
    tmp_path, isolated_git_config, event, changed_path
):
    """A uv.lock/pyproject change can break a package with no import edge."""
    repo = tmp_path / "repo"
    (repo / "packages/no-tests/src").mkdir(parents=True)
    (repo / "packages/no-tests/src/old.py").write_text("y = 1\n")
    (repo / "Makefile").write_text((ROOT / "Makefile").read_text())
    (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n")

    def git(*args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(
            ["git", *identity, *args], cwd=repo, check=True, capture_output=True
        )

    git("init", "-b", "master")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", str(tmp_path / "no-hooks"))
    git("add", ".")
    git("commit", "-m", "base")
    git("update-ref", "refs/remotes/origin/master", "HEAD")
    (repo / changed_path).write_text("changed shared input\n")
    git("add", ".")
    git("commit", "-m", "bump")

    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/test-packages.yml").read_text()
    )
    steps = workflow["jobs"]["changes"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "discover")
    script = script.replace("/tmp/all_packages", "all_packages")
    output = repo / "output"
    subprocess.run(
        [
            "bash",
            "-e",
            "-c",
            script.replace("/tmp/all_packages", f"{tmp_path}/all_packages"),
        ],
        cwd=repo,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": event,
            "BASE_REF": "master",
            "MERGE_GROUP_BASE": "refs/remotes/origin/master",
            "GITHUB_OUTPUT": "output",
        },
        check=True,
        capture_output=True,
    )
    assert "typecheck_packages=all" in output.read_text().splitlines()


@pytest.mark.parametrize(
    ("event", "changed", "expected"),
    [
        ("pull_request", "", ["typecheck-scripts"]),
        ("merge_group", "", ["typecheck-scripts"]),
        ("pull_request", "all", ["typecheck-packages", "typecheck-scripts"]),
        ("merge_group", "all", ["typecheck-packages", "typecheck-scripts"]),
        ("push", "", ["typecheck-packages", "typecheck-scripts"]),
        ("schedule", "", ["typecheck-packages", "typecheck-scripts"]),
        ("workflow_dispatch", "", ["typecheck-packages", "typecheck-scripts"]),
    ],
)
def test_typecheck_step_full_and_empty_selection(tmp_path, event, changed, expected):
    """Execute the workflow shell; record make calls instead of running mypy."""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/test-packages.yml").read_text()
    )
    script = next(
        step["run"]
        for step in workflow["jobs"]["typecheck"]["steps"]
        if step.get("name") == "Run typecheck"
    )
    calls = tmp_path / "calls"
    make = tmp_path / "make"
    make.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$MAKE_CALLS"\n')
    make.chmod(0o755)
    calls.touch()
    subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "MAKE_CALLS": str(calls),
            "EVENT_NAME": event,
            "CHANGED_PACKAGES": changed,
        },
        check=True,
        capture_output=True,
    )
    assert calls.read_text().splitlines() == expected


def test_module_file_and_package_directory_both_own_the_name(tmp_path):
    _package(tmp_path, "pkg-dir")
    (tmp_path / "pkg-dir/src/public_name").mkdir()
    (tmp_path / "pkg-dir/src/public_name/__init__.py").write_text("")
    _package(tmp_path, "pkg-file")
    (tmp_path / "pkg-file/src/public_name.py").write_text("")
    _package(tmp_path, "pkg-user", "import public_name\n")
    for changed in ("pkg-dir", "pkg-file"):
        assert with_dependents([changed], tmp_path) == [changed, "pkg-user"]
