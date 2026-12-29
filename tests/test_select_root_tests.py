"""Tests for scripts/select_root_tests.py and single-job CI wiring."""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import select_root_tests  # noqa: E402


def _make_repo(tmp_path: Path) -> Path:
    (tmp_path / "packages/alpha/src/alpha_pkg").mkdir(parents=True)
    (tmp_path / "packages/alpha/src/alpha_pkg/__init__.py").write_text("")
    (tmp_path / "packages/beta/src/beta_pkg").mkdir(parents=True)
    (tmp_path / "packages/beta/src/beta_pkg/__init__.py").write_text(
        "import alpha_pkg\n"
    )
    (tmp_path / "packages/gamma/src/gamma_pkg").mkdir(parents=True)
    (tmp_path / "packages/gamma/src/gamma_pkg/__init__.py").write_text("")
    (tmp_path / "plugins/plug_a/src/plug_a").mkdir(parents=True)
    (tmp_path / "plugins/plug_a/src/plug_a/__init__.py").write_text("")

    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/use_beta.py").write_text("import beta_pkg\n")
    (tmp_path / "scripts/unrelated_tool.sh").write_text(
        "#!/usr/bin/env bash\n# comment mentioning alpha_pkg\necho hi\n"
    )

    (tmp_path / "tests/integration").mkdir(parents=True)
    (tmp_path / "tests/test_use_beta.py").write_text(
        "from pathlib import Path\nSCRIPT = 'scripts/use_beta.py'\n"
    )
    (tmp_path / "tests/test_direct_gamma.py").write_text("import gamma_pkg\n")
    (tmp_path / "tests/test_unrelated.py").write_text(
        "SCRIPT = 'scripts/unrelated_tool.sh'\ndef test_ok(): pass\n"
    )
    (tmp_path / "tests/test_repo_scanner.py").write_text(
        "PACKAGES_DIR = ROOT / 'packages'\ndef test_scan(): pass\n"
    )
    (tmp_path / "tests/test_package_licenses.py").write_text("def test_lic(): pass\n")
    (tmp_path / "tests/test_plugin_entrypoints_resolve.py").write_text(
        "def test_ep(): pass\n"
    )
    (tmp_path / "tests/integration/test_git_hooks.py").write_text(
        "def test_hook(): pass\n"
    )
    return tmp_path


def test_empty_diff_selects_nothing(tmp_path):
    repo = _make_repo(tmp_path)
    assert select_root_tests.select_root_tests([], [], repo) == []


def test_non_member_change_returns_all(tmp_path):
    repo = _make_repo(tmp_path)
    assert (
        select_root_tests.select_root_tests(["scripts/unrelated_tool.sh"], [], repo)
        == "ALL"
    )
    assert select_root_tests.select_root_tests(["uv.lock"], [], repo) == "ALL"
    assert (
        select_root_tests.select_root_tests(["packages/README.md"], [], repo) == "ALL"
    )


def test_deleted_member_file_returns_all(tmp_path):
    repo = _make_repo(tmp_path)
    assert (
        select_root_tests.select_root_tests(
            ["packages/gamma/src/gamma_pkg/a.py"],
            ["packages/gamma/src/gamma_pkg/old.py"],
            repo,
        )
        == "ALL"
    )


def test_package_change_includes_transitive_dependents_and_global_scanners(tmp_path):
    repo = _make_repo(tmp_path)
    selected = select_root_tests.select_root_tests(
        ["packages/alpha/src/alpha_pkg/__init__.py"], [], repo
    )
    assert isinstance(selected, list)
    # beta imports alpha -> scripts/use_beta.py imports beta -> tests/test_use_beta.py
    assert "tests/test_use_beta.py" in selected
    # global scanner and always-global package invariant included
    assert "tests/test_repo_scanner.py" in selected
    assert "tests/test_package_licenses.py" in selected
    # unrelated script test (whose script only mentioned alpha_pkg in a comment) excluded
    assert "tests/test_unrelated.py" not in selected
    assert "tests/test_direct_gamma.py" not in selected
    assert "tests/integration/test_git_hooks.py" not in selected


def _select_alpha(repo: Path) -> str | list[str]:
    return select_root_tests.select_root_tests(
        ["packages/alpha/src/alpha_pkg/__init__.py"], [], repo
    )


def test_python_script_running_a_package_command_is_followed(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "packages/alpha/pyproject.toml").write_text(
        '[project]\nname = "alpha"\n[project.scripts]\nalphactl = "alpha_pkg:main"\n'
        '[tool.other]\nunrelated_tool = "x"\n'
    )
    (repo / "scripts/run_it.py").write_text('subprocess.run(["alphactl", "list"])\n')
    (repo / "tests/test_run_it.py").write_text("SCRIPT = 'scripts/run_it.py'\n")
    selected = _select_alpha(repo)
    assert "tests/test_run_it.py" in selected
    assert "tests/test_unrelated.py" not in selected


def test_script_reached_through_other_scripts_is_followed(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "scripts/middle.sh").write_text("python3 scripts/use_beta.py\n")
    (repo / "scripts/outer.sh").write_text("exec ./middle.sh\n")
    (repo / "tests/test_outer.py").write_text("SCRIPT = 'scripts/outer.sh'\n")
    assert "tests/test_outer.py" in _select_alpha(repo)


def test_plugin_importing_a_changed_package_is_followed(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "plugins/plug_a/src/plug_a/__init__.py").write_text("import beta_pkg\n")
    (repo / "tests/test_names_plugin.py").write_text("PLUGIN = 'plug_a'\n")
    assert "tests/test_names_plugin.py" in _select_alpha(repo)


def test_shared_test_helper_is_followed(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "tests/alpha_standin.py").write_text("import alpha_pkg\n")
    (repo / "tests/test_with_helper.py").write_text("from alpha_standin import x\n")
    assert "tests/test_with_helper.py" in _select_alpha(repo)


def test_real_repo_nested_script_dependency_is_selected():
    """match-lessons reaches gptme-sessions only through other scripts."""
    selected = select_root_tests.select_root_tests(
        ["packages/gptme-sessions/src/gptme_sessions/cli.py"], [], REPO_ROOT
    )
    assert "tests/test_cc_match_lessons.py" in selected


def test_plugin_change_selects_plugin_invariants_only(tmp_path):
    repo = _make_repo(tmp_path)
    selected = select_root_tests.select_root_tests(
        ["plugins/plug_a/src/plug_a/__init__.py"], [], repo
    )
    assert isinstance(selected, list)
    assert "tests/test_plugin_entrypoints_resolve.py" in selected
    assert "tests/test_unrelated.py" not in selected


def test_real_repo_voice_change_excludes_unrelated_activity_gate_tests():
    selected = select_root_tests.select_root_tests(
        ["packages/gptme-voice/src/gptme_voice/realtime/browser_call.py"],
        [],
        REPO_ROOT,
    )
    assert isinstance(selected, list)
    assert "tests/test_package_licenses.py" in selected
    assert "tests/test_ci_matrix_package_coverage.py" in selected
    assert "tests/test_activity_gate_notif_actor_class.py" not in selected
    assert "tests/test_git_safe_push_materialization.py" not in selected


def test_real_repo_review_change_keeps_self_merge_tests():
    selected = select_root_tests.select_root_tests(
        ["packages/gptme-review/src/gptme_review/check.py"],
        [],
        REPO_ROOT,
    )
    assert isinstance(selected, list)
    assert "tests/test_self_merge_check.py" in selected
    assert "tests/test_self_merge_ai_review_p2.py" in selected


def test_pre_commit_folds_zizmor_into_required_job():
    wf = yaml.safe_load((REPO_ROOT / ".github/workflows/pre-commit.yml").read_text())
    assert list(wf["jobs"]) == ["pre-commit"]
    steps = wf["jobs"]["pre-commit"]["steps"]
    zizmor_steps = [s for s in steps if "zizmor" in s.get("name", "").lower()]
    assert len(zizmor_steps) == 1
    assert "zizmor@" in zizmor_steps[0]["run"]


def test_install_size_step_scopes_to_changed_packages_and_handles_all(
    tmp_path: Path,
) -> None:
    """Replay the test-packages.yml install-size shell step with a recording python3."""
    import os
    import subprocess

    wf = yaml.safe_load((REPO_ROOT / ".github/workflows/test-packages.yml").read_text())
    step = next(
        s
        for s in wf["jobs"]["install-size"]["steps"]
        if s.get("name") == "Run install-size check"
    )
    script = step["run"]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_python = sys.executable
    calls_log = tmp_path / "calls.log"
    wrapper = bin_dir / "python3"
    wrapper.write_text(
        f"#!/bin/sh\n"
        f'if [ "$1" = "scripts/check_install_size.py" ]; then\n'
        f'  printf "%s\\n" "$*" >> "$CALL_LOG"\n'
        f"  exit 0\n"
        f"fi\n"
        f'exec "{real_python}" "$@"\n'
    )
    wrapper.chmod(0o755)

    def run_case(event: str, changed: str, install_all: str) -> list[str]:
        calls_log.write_text("")
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script],
            cwd=REPO_ROOT,
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "CALL_LOG": str(calls_log),
                "EVENT_NAME": event,
                "CHANGED_PACKAGES": changed,
                "INSTALL_SIZE_ALL": install_all,
            },
            check=True,
            capture_output=True,
            text=True,
        )
        return calls_log.read_text().splitlines()

    # Scoped PR touching one package passes --package gptme-voice
    scoped = run_case("pull_request", "gptme-voice", "false")
    assert scoped == ["scripts/check_install_size.py --verbose --package gptme-voice"]

    # Deleted module sets CHANGED_PACKAGES=all -> must still run full check even if INSTALL_SIZE_ALL=false
    all_from_changed = run_case("pull_request", "all", "false")
    assert all_from_changed == ["scripts/check_install_size.py --verbose"]

    # Shared config / script edit sets INSTALL_SIZE_ALL=true -> full check
    all_from_flag = run_case("merge_group", "", "true")
    assert all_from_flag == ["scripts/check_install_size.py --verbose"]

    # Scripts-only PR with no affected packages skips the package loop
    empty_pr = run_case("pull_request", "", "false")
    assert empty_pr == []

    # Schedule / push always runs full check
    push_run = run_case("schedule", "", "false")
    assert push_run == ["scripts/check_install_size.py --verbose"]


def test_makefile_test_unit_handles_empty_unit_tests_env():
    """An empty UNIT_TESTS env var must not make pytest collect the whole repo."""
    import os
    import subprocess

    # CI runs this under `make test-unit UNIT_TESTS=...`, and make hands that
    # override to every nested make through MAKEFLAGS.
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS")}
    result = subprocess.run(
        ["make", "-n", "test-unit"],
        cwd=REPO_ROOT,
        env={**env, "UNIT_TESTS": ""},
        check=True,
        capture_output=True,
        text=True,
    )
    assert "pytest tests/ --ignore=tests/integration/" in result.stdout

    scoped = subprocess.run(
        ["make", "-n", "test-unit", "UNIT_TESTS=tests/test_select_root_tests.py"],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "pytest tests/test_select_root_tests.py " in scoped.stdout
