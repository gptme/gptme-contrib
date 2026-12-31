"""The workflows' 'open or update the PR' step, run as written with a fake gh."""

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

TEMPLATE = Path(__file__).parent / "resolve-workflow.template.yml"
DEPLOYED = Path(__file__).parents[2] / ".github/workflows/issue-resolver.yml"

needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")


def step(workflow: Path, job: str, name: str) -> dict:
    for item in yaml.safe_load(workflow.read_text())["jobs"][job]["steps"]:
        if item.get("name", "").startswith(name):
            return dict(item)
    raise AssertionError("step not found")


def test_deployed_publish_job_is_the_template_at_a_pinned_commit():
    template = yaml.safe_load(TEMPLATE.read_text())["jobs"]["publish"]
    deployed = yaml.safe_load(DEPLOYED.read_text())["jobs"]["publish"]
    pin = step(DEPLOYED, "publish", "Check out the trusted tools")["with"]["ref"]
    assert re.fullmatch(r"[0-9a-f]{40}", pin)
    assert (
        step(DEPLOYED, "generate", "Check out the trusted tools")["with"]["ref"] == pin
    )
    assert json.loads(json.dumps(template).replace("PIN-TOOLS-SHA", pin)) == deployed


def test_deployed_generate_job_gets_no_github_token():
    wf = yaml.safe_load(DEPLOYED.read_text())
    assert wf["permissions"] == {}
    generate = wf["jobs"]["generate"]
    assert generate["permissions"] == {"contents": "read"}
    text = json.dumps(generate)
    assert "github.token" not in text and "GITHUB_TOKEN" not in text
    checkouts = [s for s in generate["steps"] if "checkout@" in s.get("uses", "")]
    assert len(checkouts) == 2
    assert all(s["with"]["persist-credentials"] is False for s in checkouts)


@pytest.mark.parametrize(
    ("key", "model", "requested", "expected"),
    [
        ("sk-or-x", "", "7", "openrouter.ai /api deepseek/deepseek-v4-flash"),
        ("sk-or-x", "openrouter/a/b", "7", "openrouter.ai /api a/b"),
        ("sk-ant-x", "", "7", "api.anthropic.com  claude-sonnet-4-6"),
        ("sk-ant-x", "anthropic/claude-x", "7", "api.anthropic.com  claude-x"),
        ("sk-other", "", "7", None),
        ("", "", "7", None),
        ("sk-or-x", "", "8", None),
    ],
)
def test_deployed_generate_routes_by_key(tmp_path, key, model, requested, expected):
    out = tmp_path / "out"
    fake = tmp_path / "python3"
    fake.write_text(
        '#!/bin/sh\necho "$ISOLATED_RESOLVER_UPSTREAM_HOST'
        " $ISOLATED_RESOLVER_UPSTREAM_PATH_PREFIX"
        f' $ISOLATED_RESOLVER_MODELS" > {shlex.quote(str(out))}\n'
    )
    fake.chmod(0o755)
    proc = subprocess.run(
        ["bash", "-e", "-c", step(DEPLOYED, "generate", "Generate")["run"]],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_SHA": "0" * 40,
            "ISOLATED_RESOLVER_UPSTREAM_KEY": key,
            "MODEL": model,
            "REQUESTED_ISSUE": requested,
            "EVENT_ISSUE": "7",
        },
        capture_output=True,
    )
    assert (out.read_text().strip() if out.exists() else None) == expected
    assert (proc.returncode == 0) is (expected is not None)


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (None, []),
        ("", []),
        ("\n\n", []),
        ("README.md", ["--path=README.md"]),
        ("README.md\n\ndocs\n", ["--path=README.md", "--path=docs"]),
        (
            "docs/a b.md\nnotes/[draft]*.md",
            ["--path=docs/a b.md", "--path=notes/[draft]*.md"],
        ),
        ("-notes.md\nnotes\\draft.md", ["--path=-notes.md", "--path=notes\\draft.md"]),
    ],
)
def test_deployed_generate_passes_literal_export_paths(tmp_path, paths, expected):
    out = tmp_path / "argv.json"
    fake = tmp_path / "python3"
    fake.write_text(
        f"#!{shutil.which('python3')}\n"
        "import json, sys\n"
        f"open({str(out)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
    )
    fake.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_SHA": "0" * 40,
        "ISOLATED_RESOLVER_UPSTREAM_KEY": "sk-or-test",
        "MODEL": "",
        "REQUESTED_ISSUE": "7",
        "EVENT_ISSUE": "7",
    }
    if paths is not None:
        env["EXPORT_PATHS"] = paths
    proc = subprocess.run(
        [
            "bash",
            "-e",
            "-o",
            "pipefail",
            "-c",
            step(DEPLOYED, "generate", "Generate")["run"],
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    args = json.loads(out.read_text())
    end = args.index("--")
    assert args[:5] == [
        "-E",
        "-s",
        "contrib/scripts/github_isolated_resolver/jobs.py",
        "generate",
        "--checkout",
    ]
    assert [arg for arg in args[:end] if arg.startswith("--path=")] == expected
    assert "--path" not in args[:end]
    if expected:
        assert args[end - len(expected) : end] == expected
    assert args[end + 1 :] == [
        "/usr/local/lib/isolated-resolver-agent/bin/gptme",
        "--non-interactive",
        "--no-stream",
        "--model",
        "anthropic/deepseek/deepseek-v4-flash",
    ]


def test_deployed_export_paths_input_reaches_generate_environment():
    wf = yaml.safe_load(DEPLOYED.read_text())
    # PyYAML's YAML 1.1 loader reads the workflow's `on` key as True.
    inputs = wf[True]["workflow_call"]["inputs"]
    assert inputs["export-paths"]["type"] == "string"
    assert inputs["export-paths"]["required"] is False
    assert inputs["export-paths"]["default"] == ""
    generate = step(DEPLOYED, "generate", "Generate")
    assert generate["env"]["EXPORT_PATHS"] == "${{ inputs.export-paths }}"
    assert "${{ inputs.export-paths }}" not in generate["run"]


def run_step(
    tmp_path: Path, listed: list[dict], *, list_exit: int = 0, status: str = "published"
) -> list[str]:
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
                "status": status,
                "branch": "gptme-bot/issue-7",
                "pr_title": "t",
                "pr_body": "b",
            }
        )
    )
    subprocess.run(
        ["bash", "-e", "-c", step(TEMPLATE, "publish", "Open or update the PR")["run"]],
        cwd=tmp_path,
        check=True,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "gptme/gptme",
            "GITHUB_REPOSITORY_OWNER": "gptme",
            "FAKE_LIST": str(tmp_path / "list.json"),
            "FAKE_LIST_EXIT": str(list_exit),
            "FAKE_CALLS": str(calls),
        },
    )
    return calls.read_text().splitlines() if calls.exists() else []


@needs_jq
def test_fork_pr_with_same_branch_name_does_not_block_ours(tmp_path):
    fork_pr = {"number": 9, "headRepositoryOwner": {"login": "outsider"}}
    assert len(run_step(tmp_path, [fork_pr])) == 1


@needs_jq
def test_our_own_open_pr_is_updated_not_duplicated(tmp_path):
    own_pr = {"number": 9, "headRepositoryOwner": {"login": "gptme"}}
    assert run_step(tmp_path, [own_pr]) == []


@needs_jq
def test_no_pr_creates_one(tmp_path):
    assert len(run_step(tmp_path, [])) == 1


@needs_jq
def test_step_uses_jq_from_the_callers_path(tmp_path, monkeypatch):
    real_jq = shutil.which("jq")
    custom_bin = tmp_path / "custom-bin"
    custom_bin.mkdir()
    marker = tmp_path / "jq-called"
    jq = custom_bin / "jq"
    jq.write_text(
        f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\n"
        f'exec {shlex.quote(str(real_jq))} "$@"\n'
    )
    jq.chmod(jq.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{custom_bin}:{os.environ['PATH']}")

    work = tmp_path / "work"
    work.mkdir()
    assert len(run_step(work, [])) == 1
    assert marker.exists()


@needs_jq
def test_pr_list_failure_fails_step_without_creating_pr(tmp_path):
    with pytest.raises(subprocess.CalledProcessError) as exc:
        run_step(tmp_path, [], list_exit=17)
    assert exc.value.returncode == 17
    assert not (tmp_path / "calls").exists()


@needs_jq
def test_no_change_is_green_without_a_pr_and_other_statuses_fail(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert run_step(tmp_path / "a", [], status="no-change") == []
    with pytest.raises(subprocess.CalledProcessError):
        run_step(tmp_path / "b", [], status="other")
    assert not (tmp_path / "b" / "calls").exists()
