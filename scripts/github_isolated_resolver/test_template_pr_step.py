"""The template's 'open or update the PR' step, run as written with a fake gh."""

import json
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

TEMPLATE = Path(__file__).parent / "resolve-workflow.template.yml"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")


def step_script() -> str:
    wf = yaml.safe_load(TEMPLATE.read_text())
    for step in wf["jobs"]["publish"]["steps"]:
        if step.get("name", "").startswith("Open or update the PR"):
            return str(step["run"])
    raise AssertionError("step not found")


def run_step(tmp_path: Path, listed: list[dict], *, list_exit: int = 0) -> list[str]:
    """Run the step; return the `gh pr create` calls it made."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    fake = bin_dir / "gh"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2" = "pr list" ]; then\n'
        '  [ "$FAKE_LIST_EXIT" = 0 ] || exit "$FAKE_LIST_EXIT"\n'
        '  cat "$FAKE_LIST"; exit 0\n'
        "fi\n"
        'echo "$@" >> "$FAKE_CALLS"\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "list.json").write_text(json.dumps(listed))
    (tmp_path / "publish.json").write_text(
        json.dumps(
            {
                "status": "published",
                "branch": "gptme-bot/issue-7",
                "pr_title": "t",
                "pr_body": "b",
            }
        )
    )
    subprocess.run(
        ["bash", "-e", "-c", step_script()],
        cwd=tmp_path,
        check=True,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "GITHUB_REPOSITORY": "gptme/gptme",
            "GITHUB_REPOSITORY_OWNER": "gptme",
            "FAKE_LIST": str(tmp_path / "list.json"),
            "FAKE_LIST_EXIT": str(list_exit),
            "FAKE_CALLS": str(calls),
        },
    )
    return calls.read_text().splitlines() if calls.exists() else []


def test_fork_pr_with_same_branch_name_does_not_block_ours(tmp_path):
    fork_pr = {"number": 9, "headRepositoryOwner": {"login": "outsider"}}
    assert len(run_step(tmp_path, [fork_pr])) == 1


def test_our_own_open_pr_is_updated_not_duplicated(tmp_path):
    own_pr = {"number": 9, "headRepositoryOwner": {"login": "gptme"}}
    assert run_step(tmp_path, [own_pr]) == []


def test_no_pr_creates_one(tmp_path):
    assert len(run_step(tmp_path, [])) == 1


def test_pr_list_failure_fails_step_without_creating_pr(tmp_path):
    with pytest.raises(subprocess.CalledProcessError) as exc:
        run_step(tmp_path, [], list_exit=17)
    assert exc.value.returncode == 17
    assert not (tmp_path / "calls").exists()
