"""Run push-passed-in-queue.sh against a fake Actions API, and check who obeys it."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/github/push-passed-in-queue.sh"
MULTI_JOB_WORKFLOWS = ("test-packages.yml", "test-plugins.yml")
SINGLE_JOB_WORKFLOWS = (
    ("test-integration.yml", "required"),
    ("pre-commit.yml", "pre-commit"),
)

GH = """#!/usr/bin/env python3
import json, os, subprocess, sys
from urllib.parse import parse_qs, urlsplit

api = json.load(open(os.environ["API"]))
url = urlsplit(sys.argv[2])
query = {k: v[0] for k, v in parse_qs(url.query).items()}
key = "compare" if "/compare/" in url.path else query["event"]
if key == api["broken"]:
    sys.exit("HTTP 502")
if key == "compare":
    assert url.path.endswith("/compare/base...c2"), url.path
    data = api["compare"]
else:
    assert url.path.endswith("/actions/workflows/test-packages.yml/runs"), url.path
    assert query["status"] == "success"
    data = {"workflow_runs": api[key]}
sys.exit(subprocess.run(
    ["jq", "-r", sys.argv[sys.argv.index("--jq") + 1]],
    input=json.dumps(data), text=True,
).returncode)
"""


def _run(sha: str, run_id: int = 5) -> dict:
    return {"id": run_id, "conclusion": "success", "head_sha": sha}


@pytest.mark.skipif(shutil.which("jq") is None, reason="requires jq")
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, "true"),
        # Pushed directly, or merged around the queue.
        ({"merge_group": [_run("c2")]}, "false"),
        ({"merge_group": []}, "false"),
        # No earlier green push; a newer one says nothing about this push.
        ({"push": []}, "false"),
        ({"push": [_run("base", 11)]}, "false"),
        ({"push": [_run("newer", 11), _run("base")]}, "true"),
        ({"compare": {"status": "diverged"}}, "false"),
        (
            {"compare": {"status": "identical", "total_commits": 0, "commits": []}},
            "false",
        ),
        # The API returned only part of a long range.
        ({"compare": {"total_commits": 300}}, "false"),
        ({"broken": "push"}, "false"),
        ({"broken": "compare"}, "false"),
        ({"broken": "merge_group"}, "false"),
    ],
)
def test_only_a_fully_queue_tested_push_passes(tmp_path, change, expected):
    api: dict[str, Any] = {
        "broken": None,
        "push": [_run("base")],
        "merge_group": [_run("c2"), _run("c1"), _run("base")],
        "compare": {
            "status": "ahead",
            "total_commits": 2,
            "commits": [{"sha": "c1"}, {"sha": "c2"}],
        },
    }
    for key, value in change.items():
        api[key] = {**api[key], **value} if key == "compare" else value
    (tmp_path / "api.json").write_text(json.dumps(api))
    gh = tmp_path / "gh"
    gh.write_text(GH)
    gh.chmod(0o755)
    result = subprocess.run(
        [str(SCRIPT), "test-packages.yml"],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "API": str(tmp_path / "api.json"),
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_REF_NAME": "master",
            "GITHUB_RUN_ID": "10",
            "GITHUB_SHA": "c2",
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode, result.stdout) == (0, f"{expected}\n"), result.stderr


@pytest.mark.parametrize("workflow", MULTI_JOB_WORKFLOWS)
def test_master_skips_exactly_the_jobs_the_queue_runs(workflow):
    """`required` gates the queue, so its jobs are the ones the queue has run."""
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    changes = jobs["changes"]
    assert changes["permissions"]["actions"] == "read"
    (step,) = (s for s in changes["steps"] if s.get("id") == "queue")
    assert step["if"] == "github.event_name == 'push'"
    assert f"push-passed-in-queue.sh {workflow})" in step["run"]

    skipped = {
        name
        for name, job in jobs.items()
        if job.get("if", "").startswith(
            "needs.changes.outputs.queue_passed != 'true' && "
        )
    }
    for name in skipped:
        assert "changes" in jobs[name]["needs"], name
    assert skipped == set(jobs["required"]["needs"]) - {"changes"}


@pytest.mark.parametrize(("workflow", "job_name"), SINGLE_JOB_WORKFLOWS)
def test_single_job_workflow_skips_work_steps_when_queue_passed(workflow, job_name):
    """Single-job required workflows skip all test/lint steps after queue_passed."""
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    assert list(jobs) == [job_name]
    job = jobs[job_name]
    assert job["permissions"]["actions"] == "read"
    steps = job["steps"]
    queue_idx = next(i for i, s in enumerate(steps) if s.get("id") == "queue")
    queue_step = steps[queue_idx]
    assert queue_step["if"] == "github.event_name == 'push'"
    assert f"push-passed-in-queue.sh {workflow})" in queue_step["run"]
    # Every step after `queue` that does real work must respect queue_passed
    # (either directly or via `steps.select.outputs.mode` which is gated by it).
    # The path filter never runs on a push, so it needs no guard; its condition
    # is compared whole, because one that adds `push` must fail here.
    never_on_push = (
        "github.event.pull_request.draft != true && "
        "(github.event_name == 'pull_request' || github.event_name == 'merge_group')"
    )
    for step in steps[queue_idx + 1 :]:
        cond = step.get("if", "")
        assert (
            "steps.queue.outputs.passed != 'true'" in cond
            or "steps.select.outputs." in cond
            or cond == never_on_push
        ), f"{workflow} step {step.get('name')!r} missing queue_passed guard: {cond!r}"
