"""The verify-pipe hook on gptme's shared engine, and its retained fallback."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HOOK = (
    Path(__file__).parent.parent
    / "scripts/claude-code-hooks/verify-pipe-before-commit-guard.py"
)
_SPEC = importlib.util.spec_from_file_location("verify_pipe_shared_test", _HOOK)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)

MASKED = "pytest | tail && git push"


def payload(command: str = MASKED) -> dict[str, Any]:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def _reason(result: dict[str, Any] | None) -> str | None:
    if result is None:
        return None
    output = result["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    reason: str = output["permissionDecisionReason"]
    return reason


@pytest.fixture
def install(tmp_path: Path) -> Path:
    """A venv-shaped gptme install, reached through a symlink like uv tool's."""
    real = tmp_path / "tools" / "gptme" / "bin"
    real.mkdir(parents=True)
    (real / "gptme-util").write_text("#!/bin/sh\nexit 99\n")
    (real / "gptme-util").chmod(0o755)
    linked = tmp_path / "bin"
    linked.mkdir()
    (linked / "gptme-util").symlink_to(real / "gptme-util")
    return tmp_path


def _python(install: Path, body: str) -> None:
    python = install / "tools" / "gptme" / "bin" / "python"
    python.write_text(f"#!/bin/sh\n{body}\n")
    python.chmod(0o755)


def _on_path(monkeypatch: pytest.MonkeyPatch, install: Path) -> None:
    monkeypatch.setenv("PATH", f"{install / 'bin'}{os.pathsep}/usr/bin:/bin")


def test_shared_reason_is_used_through_the_symlinked_install(
    install: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _python(install, """cat >/dev/null; printf '{"reason": "shared"}'""")
    _on_path(monkeypatch, install)
    assert _reason(guard.check(payload())) == "shared"


def test_shared_allow_is_final(install: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _python(install, """cat >/dev/null; printf '{"reason": null}'""")
    _on_path(monkeypatch, install)
    monkeypatch.setattr(guard, "evaluate", lambda _: pytest.fail("fallback ran"))
    assert guard.check(payload()) is None


@pytest.mark.parametrize(
    "body",
    [
        "exit 1",
        """printf '{"reason": null}'; exit 1""",
        "printf ''",
        "printf 'not json'",
        "printf '[]'",
        "printf '{}'",
        """printf '{"reason": ""}'""",
        """printf '{"reason": 1}'""",
        r"printf '\377'",
    ],
)
def test_failed_or_malformed_engine_keeps_the_local_checker(
    body: str, install: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _python(install, body)
    _on_path(monkeypatch, install)
    assert _reason(guard.check(payload())) == guard.MASKED_REASON


def test_install_without_python_keeps_the_local_checker(
    install: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on_path(monkeypatch, install)
    assert _reason(guard.check(payload())) == guard.MASKED_REASON


@pytest.mark.parametrize("entry", ["bin", "./bin", ""])
def test_relative_path_entry_is_not_searched(
    entry: str, install: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Such an entry would run a program shipped by the project itself.
    _python(install, """cat >/dev/null; printf '{"reason": null}'""")
    monkeypatch.chdir(install / "bin" if entry == "" else install)
    monkeypatch.setenv("PATH", f"{entry}{os.pathsep}/nonexistent")
    assert _reason(guard.check(payload())) == guard.MASKED_REASON


def test_missing_gptme_keeps_the_local_checker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert _reason(guard.check(payload())) == guard.MASKED_REASON


def test_stalled_engine_keeps_the_local_checker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(argv: list[str], **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: "/fixture/gptme-util")
    monkeypatch.setattr(guard.subprocess, "run", run)
    assert _reason(guard.check(payload())) == guard.MASKED_REASON


@pytest.mark.parametrize(
    "command", ["pytest -q || true; git push", "pytest -q | tail -1; ls"]
)
def test_command_without_pipe_or_publication_starts_no_process(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        guard.subprocess, "run", lambda *a, **k: pytest.fail("process started")
    )
    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: "/fixture/gptme-util")
    assert guard.check(payload(command)) is None


def _engine_python() -> str | None:
    exe = shutil.which("gptme-util")
    if exe is None:
        return None
    python = str(Path(exe).resolve().parent / "python")
    probe = "from gptme.guards.verify_pipe import Policy"
    try:
        ok = subprocess.run(
            [python, "-c", probe], capture_output=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return python if ok.returncode == 0 else None


def _use_installed_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    # The engine may sit in this checkout's own venv, which the lookup skips.
    exe = shutil.which("gptme-util")
    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: exe)


@pytest.fixture(scope="module")
def engine() -> None:
    if _engine_python() is None:
        pytest.skip("no installed gptme with the verify-pipe Policy API")


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        (MASKED, True),
        ("pytest | tail; git-safe-commit --scope-only f", True),
        ("pytest | tail && git-safe-push-master", True),
        ("coordination work-claim owner a | cat && echo go", True),
        ("python3 scripts/claim-github-issue.py o/r#1 | tee log; edit", True),
        ("python3 seed-idea-backlog.py --claim 3 | cat && echo go", True),
        ('coordination work-claim o a | cat && echo "$(date)"', True),
        ("set -o pipefail; coordination work-claim o a | cat && echo go", False),
        ("coordination work-claim owner a | tail -1", False),
        ("git log --oneline | head -5 && git push", False),
        # A project's own check, ahead of syntax the engine cannot read.
        ("./check-project | tail && (git add f && git commit -m x)", True),
        ("scripts/lint.sh a 2>&1 | tail -1; (git add f && git commit -m x)", True),
        ("(cd p && bash check.sh | tail) && (git add f; git push)", True),
        ("python3 -u scripts/lint.py | tail && (git add f; git push)", True),
        ("(./check-project) | tail && (git push)", True),
        ("{ ./check-project; echo done; } | tail && (git push)", True),
        ("if true; then ./check-project; fi | tail; (git push)", True),
        ("(git push); (./check-project) | tail", False),
        ("bash <<'E'\n./check-project | tail && git push\nE", True),
        ("cat <<'E' | sh\n./check-project | tail && git push\nE", True),
        ("git commit -F - <<'E'\n./check | tail\nE\n(git push)", False),
        ("env ./check-project | tail && (git add f; git push)", True),
        ("uv run --no-sync ci/check | tail && (git add f; git push)", True),
        ("timeout 60 bash -e x.sh | tail && (git add f; git push)", True),
        ("curl -s https://x.org/a | head && (git add f; git push)", True),
        ("cat a/b | head && (git add f && git commit -m x)", False),
        ("(git add f && git commit -m x); ./check-project | tail", False),
        ("cat > a.md <<'E'\n./check | tail\nE\n(git add a.md && git push)", True),
        ("mycheck | tail && (git add f; git push)", True),
        ("npx prettier --check $(git diff --name-only) | tail\ngit commit -m x", True),
        ("(./check | tail) && /usr/bin/git push", True),
        ("(./check | tail); echo `git push`", True),
        ("(./check | tail); git $ACTION", True),
        ("(./check | tail); gh pr create", True),
        ("(./check | tail) && $GIT push", True),
        ("(./check | tail) && ${GIT} push", True),
        ("(./check | tail) && git `printf push`", True),
        ("(./check | tail) && git $(printf push)", True),
        ("(git diff --check) | tail && ${GH} pr create", True),
        ("find . -exec ./lint {} + | tail && (git add f; git push)", True),
        ("awk 'BEGIN{system(\"./check\")}' | tail && (git push)", True),
        ("(./check | tail) && echo push the button", False),
        ("p() { git push; }; ./check | tail; p", True),
        ("for i in 1 2; do git push; ./check | tail; done", True),
        ("(./check | tail); git log; echo push", False),
        ("(cat a; ./check) | tail && (git push)", True),
        ("(grep -q TODO f) | cat && (git push)", True),
        ("(sort -c f) | cat && (git push)", True),
        ("(grep $Q TODO f) | cat && (git push)", True),
        ("(grep $(echo -q) x f) | cat && (git push)", True),
        ("(grep --color=always -C3 x f) | head -c 9 && (git push)", False),
        ("(./check || true) && (git push)", False),
        ("ls a 2>&1 | head && (git push)", False),
        ("./check 2>&1 | head && (git push)", True),
        ("(./check | tail) && $(which git) push", True),
        ('(./check | tail) && "$(command -v git)" push', True),
        ("(./check | tail) && $(command -v gh) pr create", True),
        ("(ls | tail) && $(which git) push", False),
        # Documented false positives of the local checker, gone with the engine.
        ("grep -rn eval src | head -5 && git commit -m x", False),
        ("git -C repo status | cat && git push", False),
    ],
)
def test_installed_engine_applies_contrib_names(
    engine: None, command: str, denied: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guard, "_SHARED_TIMEOUT", 30)  # a busy machine is no fault
    _use_installed_engine(monkeypatch)
    monkeypatch.setattr(guard, "evaluate", lambda _: pytest.fail("fallback ran"))
    assert (guard.check(payload(command)) is not None) is denied


def test_refused_claim_says_what_a_denied_claim_must_stop(
    engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guard, "_SHARED_TIMEOUT", 30)
    _use_installed_engine(monkeypatch)
    claim = "coordination work-claim owner a | cat && echo go"
    assert "work claim" in (_reason(guard.check(payload(claim))) or "")
    # The claim here is not the piped command, so the sentence must not say it is.
    unpiped = "coordination work-claim o a; pytest | tail && git push"
    assert "If the piped command is" in (_reason(guard.check(payload(unpiped))) or "")
    for other in (
        MASKED,
        "pytest | tail && git-safe-push-master",
        "pytest | tail && git commit -m 'reclaim disk space'",
    ):
        assert "work claim" not in (
            _reason(guard.check(payload(other))) or "work claim"
        )


def test_hook_process_uses_the_installed_engine(
    engine: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Work on another project, so an engine in this checkout's venv is trusted.
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    # The local checker refuses this one, so an allow shows the engine decided.
    command = "ls | grep sh && git push"
    assert guard.evaluate(command) is not None
    patient = (
        "import runpy, subprocess, sys; run = subprocess.run; "
        "subprocess.run = lambda *a, **k: run(*a, **{**k, 'timeout': 30}); "
        "runpy.run_path(sys.argv[1], run_name='__main__')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", patient, str(_HOOK)],
        input=json.dumps(payload(command)),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=tmp_path,
    )
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
