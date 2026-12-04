from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parent.parent / "scripts" / "github" / "pr-queue-health.py"
)
spec = importlib.util.spec_from_file_location("pr_queue_health", MODULE_PATH)
if spec is None or spec.loader is None:
    pytest.skip(f"Could not load module from {MODULE_PATH}", allow_module_level=True)
pr_queue_health = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pr_queue_health
spec.loader.exec_module(pr_queue_health)


def test_get_per_repo_limits_warns_on_invalid_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = {k: v for k, v in os.environ.items() if k != "GPTME_PR_LIMITS"}
    with patch.dict(os.environ, {**env, "GPTME_PR_LIMITS": "{invalid"}, clear=True):
        limits = pr_queue_health.get_per_repo_limits()

    assert limits == pr_queue_health.DEFAULT_PER_REPO_LIMITS
    captured = capsys.readouterr()
    assert "invalid gptme_pr_limits json" in captured.err.lower()


def test_fetch_prs_for_repo_requests_limit_100() -> None:
    with patch.object(pr_queue_health, "run_gh", return_value="[]") as mock_run_gh:
        result = pr_queue_health.fetch_prs_for_repo(
            "gptme/gptme-contrib", "TimeToBuildBob"
        )

    assert result == []
    args = mock_run_gh.call_args.args[0]
    assert "--limit" in args
    assert args[args.index("--limit") + 1] == str(pr_queue_health.PR_LIST_LIMIT)


def test_parse_datetime_invalid_returns_none() -> None:
    assert pr_queue_health.parse_datetime("") is None
    assert pr_queue_health.parse_datetime("not-a-timestamp") is None


def test_direct_python_invocation_loads_agent_utils_from_source_checkout(
    tmp_path: Path,
) -> None:
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(
        textwrap.dedent(
            """\
            #!/bin/sh
            case "$1 $2" in
              "api user") printf '%s\\n' 'TimeToBuildBob' ;;
              "pr list") printf '%s\\n' '[]' ;;
              *) exit 1 ;;
            esac
            """
        )
    )
    fake_gh.chmod(0o755)

    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(
        [sys.executable, "-I", str(MODULE_PATH), "--json"],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert isinstance(json.loads(result.stdout), dict)


def test_run_gh_warns_on_failure(capsys: pytest.CaptureFixture[str]) -> None:
    completed = subprocess.CompletedProcess(
        args=["gh", "pr", "list"],
        returncode=1,
        stdout="",
        stderr="boom",
    )
    with patch.object(pr_queue_health.subprocess, "run", return_value=completed):
        result = pr_queue_health.run_gh(["pr", "list"])

    assert result is None
    captured = capsys.readouterr()
    assert "gh pr list failed: boom" in captured.err


def test_main_returns_2_when_all_repo_fetches_fail(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(pr_queue_health, "get_gh_user", lambda: "TimeToBuildBob")
    monkeypatch.setattr(
        pr_queue_health,
        "get_tracked_repos",
        lambda: ["gptme/gptme", "gptme/gptme-contrib"],
    )
    monkeypatch.setattr(
        pr_queue_health, "fetch_prs_for_repo", lambda repo, author: None
    )

    with patch.object(sys, "argv", ["pr-queue-health.py"]):
        code = pr_queue_health.main()

    assert code == 2
    captured = capsys.readouterr()
    assert "failed to fetch prs for all tracked repositories" in captured.err.lower()


def _pr_with_checks(*conclusions: str) -> dict[str, object]:
    return {"statusCheckRollup": [{"conclusion": c} for c in conclusions]}


@pytest.mark.parametrize(
    "conclusions,expected",
    [
        ((), "none"),
        (("SUCCESS", "SUCCESS"), "passing"),
        (("SUCCESS", "SKIPPED"), "passing"),
        (("SUCCESS", "NEUTRAL"), "passing"),
        (("SKIPPED", "NEUTRAL"), "passing"),
        (("FAILURE", "SUCCESS"), "failing"),
        (("FAILURE", "SKIPPED"), "failing"),
        (("SUCCESS", "PENDING"), "pending"),
        (("SUCCESS", "IN_PROGRESS"), "pending"),
        (("SUCCESS", "ACTION_REQUIRED"), "mixed"),
    ],
)
def test_get_ci_status_treats_skipped_neutral_as_passing(
    conclusions: tuple[str, ...], expected: str
) -> None:
    assert pr_queue_health.get_ci_status(_pr_with_checks(*conclusions)) == expected
