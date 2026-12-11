"""Guard: the package and plugin test matrices stay bundled into shards.

Both workflows used to run one job per package/plugin. A test there takes
~0.5 min, so most of each job was fixed per-job overhead (runner provisioning,
checkout, Python/uv setup), and every job held one of the gptme org's 20
shared concurrent job slots. `discover` now bundles the list into a few
shards and each `test` job loops over its shard. These tests fail if a later
edit (or a squash of an older branch) silently goes back to a per-item matrix,
or if the shard split drops or duplicates an item.
"""

import json
import math
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {
    "test-packages.yml": "packages",
    "test-plugins.yml": "plugins",
}


def _workflow(name: str) -> dict:
    workflow: dict = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
    return workflow


def _shard_script(name: str) -> str:
    steps = _workflow(name)["jobs"]["discover"]["steps"]
    step = next(step for step in steps if step.get("id") == "shard")
    script: str = step["run"]
    return script


def _run_shard_step(name: str, items: list[str], tmp_path: Path) -> list[dict]:
    output = tmp_path / "github_output"
    output.write_text("")
    subprocess.run(
        ["bash", "-e", "-c", _shard_script(name)],
        env={**os.environ, "ITEMS": json.dumps(items), "GITHUB_OUTPUT": str(output)},
        check=True,
        capture_output=True,
        text=True,
    )
    (line,) = output.read_text().splitlines()
    key, _, value = line.partition("=")
    assert key == "shards"
    shards: list[dict] = json.loads(value)
    return shards


@pytest.mark.parametrize("name", WORKFLOWS)
def test_test_matrix_is_shard_based(name):
    workflow = _workflow(name)
    kind = WORKFLOWS[name]
    discover = workflow["jobs"]["discover"]
    assert discover["outputs"]["shards"] == "${{ steps.shard.outputs.shards }}"
    test = workflow["jobs"]["test"]
    matrix = test["strategy"]["matrix"]
    assert set(matrix) == {"python-version", "shard"}, (
        "the test matrix must be python-version x shard, not one job per "
        f"{kind[:-1]}: {sorted(matrix)}"
    )
    assert matrix["shard"] == "${{ fromJson(needs.discover.outputs.shards) }}"
    assert test["strategy"]["fail-fast"] is False
    assert test["timeout-minutes"] == "${{ matrix.shard.timeout }}"
    assert "shard ${{ matrix.shard.id }}/${{ matrix.shard.of }}" in test["name"]
    loop = next(
        step for step in test["steps"] if "in the shard" in step.get("name", "")
    )
    assert loop["env"][f"SHARD_{kind.upper()}"] == f"${{{{ matrix.shard.{kind} }}}}"


def test_package_shard_runs_the_per_package_make_target():
    test = _workflow("test-packages.yml")["jobs"]["test"]
    loop = next(
        step for step in test["steps"] if "in the shard" in step.get("name", "")
    )
    assert 'make test-package PKG="$pkg"' in loop["run"]


def test_plugin_shard_installs_each_plugin_in_a_fresh_venv():
    test = _workflow("test-plugins.yml")["jobs"]["test"]
    loop = next(
        step for step in test["steps"] if "in the shard" in step.get("name", "")
    )
    assert 'python3 -m venv "$RUNNER_TEMP/venv-$1"' in loop["run"]
    assert '(test_plugin "$plugin")' in loop["run"]


@pytest.mark.parametrize("name", WORKFLOWS)
@pytest.mark.parametrize("n", [0, 1, 8, 9, 19, 35, 100])
def test_shards_cover_every_item_once(name, n, tmp_path):
    kind = WORKFLOWS[name]
    items = [f"item-{i:03d}" for i in range(n)]
    shards = _run_shard_step(name, list(reversed(items)), tmp_path)
    count = min(5, math.ceil(n / 8))
    assert len(shards) == count
    assert [shard["id"] for shard in shards] == list(range(1, count + 1))
    assert all(shard["of"] == count for shard in shards)
    members = [item for shard in shards for item in shard[kind].split()]
    assert sorted(members) == items, "every item must run in exactly one shard"
    # Round-robin over the sorted list: deterministic, and sizes differ by <= 1.
    for i, shard in enumerate(shards):
        assert shard[kind].split() == items[i::count]
        assert 10 < shard["timeout"] <= 25


def test_package_shard_keeps_going_and_names_failures(tmp_path):
    """Run the shard loop with a stand-in make that fails one package."""
    test = _workflow("test-packages.yml")["jobs"]["test"]
    loop = next(
        step for step in test["steps"] if "in the shard" in step.get("name", "")
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    make = bin_dir / "make"
    make.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$2" >> "$CALL_LOG"\n' '[ "$2" != "PKG=bad-pkg" ]\n'
    )
    make.chmod(0o755)
    log = tmp_path / "calls.log"
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        ["bash", "-e", "-c", loop["run"]],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CALL_LOG": str(log),
            "GITHUB_STEP_SUMMARY": str(summary),
            "SHARD_PACKAGES": "good-a bad-pkg good-b",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert log.read_text().split() == ["PKG=good-a", "PKG=bad-pkg", "PKG=good-b"]
    assert "::error::Package tests failed: bad-pkg" in result.stdout
    assert "::group::good-b" in result.stdout
    assert "bad-pkg" in summary.read_text()


def _run_coverage_shard_step(
    cwd: Path, event_name: str, pr_packages: list[str], tmp_path: Path
) -> list[dict]:
    steps = _workflow("test-packages.yml")["jobs"]["discover"]["steps"]
    step = next(s for s in steps if s.get("id") == "coverage-shard")
    script: str = step["run"]
    assert "${{" not in script, "coverage-shard script expands an expression inline"
    output = tmp_path / f"github_output_{event_name}_{len(pr_packages)}"
    output.write_text("")
    subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=cwd,
        env={
            **os.environ,
            "EVENT_NAME": event_name,
            "PR_PACKAGES": json.dumps(pr_packages),
            "GITHUB_OUTPUT": str(output),
        },
        check=True,
        capture_output=True,
        text=True,
    )
    (line,) = output.read_text().splitlines()
    key, _, value = line.partition("=")
    assert key == "coverage_shards"
    shards: list[dict] = json.loads(value)
    return shards


def test_coverage_job_is_sharded_and_avoids_quadratic_reporting():
    workflow = _workflow("test-packages.yml")
    discover = workflow["jobs"]["discover"]
    assert (
        discover["outputs"]["coverage_shards"]
        == "${{ steps.coverage-shard.outputs.coverage_shards }}"
    )
    cov = workflow["jobs"]["coverage"]
    assert cov["strategy"]["fail-fast"] is False
    assert (
        cov["strategy"]["matrix"]["shard"]
        == "${{ fromJson(needs.discover.outputs.coverage_shards) }}"
    )
    assert "shard ${{ matrix.shard.id }}/${{ matrix.shard.of }}" in cov["name"]
    run_step = next(
        s for s in cov["steps"] if s.get("name") == "Run coverage for shard packages"
    )
    script = run_step["run"]
    assert "${{" not in script, "coverage run script expands an expression inline"
    assert run_step["env"]["SHARD_PACKAGES"] == "${{ matrix.shard.packages }}"
    code = "\n".join(
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    )
    # Guard against regressing to O(N^2) cumulative term-missing or per-pkg uv overlays.
    assert "--cov-append" not in code
    assert "--cov-report=term-missing" not in code
    assert "uv run --with" not in code
    assert "--cov-report=" in code
    assert 'COVERAGE_FILE=".coverage.$name"' in code
    assert ".venv/bin/coverage combine" in code
    assert ".venv/bin/coverage xml" in code


def test_coverage_shards_filter_eligible_packages_and_balance(tmp_path):
    ws = tmp_path / "ws"
    pkgs_dir = ws / "packages"
    pkgs_dir.mkdir(parents=True)

    # Create 18 eligible packages with varying test counts + 3 ineligible entries.
    expected_eligible = []
    for i in range(18):
        name = f"pkg-{i:02d}"
        expected_eligible.append(name)
        (pkgs_dir / name / "src").mkdir(parents=True)
        tests_dir = pkgs_dir / name / "tests"
        tests_dir.mkdir(parents=True)
        # First 3 packages are heavy (100 tests each); rest are light (2 tests each).
        n_tests = 100 if i < 3 else 2
        body = "\n".join(f"def test_{j}(): pass" for j in range(n_tests))
        (tests_dir / "test_mod.py").write_text(body + "\n")

    (pkgs_dir / "no-src" / "tests").mkdir(parents=True)
    (pkgs_dir / "no-tests" / "src").mkdir(parents=True)
    (pkgs_dir / "__pycache__" / "tests").mkdir(parents=True)
    (pkgs_dir / "__pycache__" / "src").mkdir(parents=True)
    (pkgs_dir / "symlink-pkg").symlink_to(pkgs_dir / "pkg-00")

    # Push/schedule/dispatch cover all 18 eligible packages across 3 shards.
    for event in ("push", "schedule", "workflow_dispatch"):
        shards = _run_coverage_shard_step(ws, event, ["pkg-00"], tmp_path)
        assert len(shards) == 3
        assert [s["id"] for s in shards] == [1, 2, 3]
        assert all(s["of"] == 3 for s in shards)
        members = [p for s in shards for p in s["packages"].split()]
        assert sorted(members) == expected_eligible
        # The 3 heavy packages must each land in a different shard.
        heavy_shards = {
            s["id"]
            for s in shards
            for p in ("pkg-00", "pkg-01", "pkg-02")
            if p in s["packages"].split()
        }
        assert heavy_shards == {1, 2, 3}

    # PR touching 2 packages runs 1 shard containing only those packages.
    pr_shards = _run_coverage_shard_step(
        ws, "pull_request", ["pkg-05", "pkg-01", "no-src"], tmp_path
    )
    assert pr_shards == [{"id": 1, "of": 1, "packages": "pkg-01 pkg-05"}]

    # PR with no eligible packages emits an empty shard list.
    assert _run_coverage_shard_step(ws, "pull_request", [], tmp_path) == []
    assert _run_coverage_shard_step(ws, "pull_request", ["no-src"], tmp_path) == []


def test_coverage_shards_on_real_workspace(tmp_path):
    shards = _run_coverage_shard_step(ROOT, "push", [], tmp_path)
    expected = sorted(
        d.name
        for d in (ROOT / "packages").iterdir()
        if d.is_dir()
        and not d.is_symlink()
        and d.name != "__pycache__"
        and (d / "tests").is_dir()
        and (d / "src").is_dir()
    )
    assert 1 <= len(shards) <= 4
    members = [p for s in shards for p in s["packages"].split()]
    assert sorted(members) == expected
