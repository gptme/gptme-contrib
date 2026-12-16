"""Fail-opens erbot found at 176e5cd16a (gptme/gptme-contrib#3295).

1. ``_selector_urls`` split on spaces, so a multi-word quoted ``--body`` leaked
   its URL as the PR selector: a merge run from an out-of-scope checkout was
   allowed because the leaked URL named an allowlisted repo.
2. The parsed branch of ``_extract_gh_repo`` lost combined short flags
   (``-yR evil/x``), so a wrapped ``gh release delete`` was judged against the
   current directory.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks.scope_gate import check_scope_decision


def _checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str, scopes: dict
) -> Path:
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(yaml.dump({"violation_action": "block", "scopes": scopes}))
    monkeypatch.setenv("GPTME_SCOPE_MANIFEST", str(manifest))
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.delenv("GIT_DIR", raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(ws),
            "remote",
            "add",
            "origin",
            f"git@github.com:{origin}.git",
        ],
        check=True,
    )
    return ws


@pytest.fixture()
def evil_checkout(tmp_path, monkeypatch):
    """Checkout of ``evil/x``; only ``ErikBjare/bob`` may be merged into."""
    return _checkout(
        tmp_path, monkeypatch, "evil/x", {"merge_repos": ["ErikBjare/bob"]}
    )


@pytest.fixture()
def release_checkout(tmp_path, monkeypatch):
    """Checkout of the allowlisted ``acme/w`` with a non-empty release allowlist."""
    return _checkout(
        tmp_path,
        monkeypatch,
        "acme/w",
        {"merge_repos": ["acme/w"], "release_delete": ["acme/w"]},
    )


@pytest.mark.parametrize(
    "command",
    [
        # erbot's repro: the body's URL must not become the selector.
        "script -qc \"gh pr merge 5 --body 'See https://github.com/ErikBjare/bob/pull/1'\" /dev/null",
        "script -qc \"gh pr merge 5 --body 'See https://github.com/ErikBjare/bob/pull/1' --squash\" /dev/null",
        "script -qc \"gh pr merge 5 -b 'See https://github.com/ErikBjare/bob/pull/1'\" /dev/null",
    ],
)
def test_multiword_body_url_is_not_the_selector(evil_checkout, command):
    violation = check_scope_decision("shell", command, evil_checkout).violation
    assert violation is not None, "merges PR 5 in evil/x, must not be allowed"


def test_echo_gh_then_wrapped_merge_to_other_repo_is_denied(evil_checkout):
    command = 'echo gh; script -qc "gh pr merge 5 -R evil/x" /dev/null'
    violation = check_scope_decision("shell", command, evil_checkout).violation
    assert violation is not None


@pytest.mark.parametrize(
    "command",
    [
        "script -qc 'gh release delete v1 -yR evil/x' /dev/null",
        "gh release delete v1 -yR evil/x",
        "timeout 60 gh release delete v1 -yR evil/x",
    ],
)
def test_combined_short_flag_in_release_delete_names_its_repo(
    release_checkout, command
):
    violation = check_scope_decision("shell", command, release_checkout).violation
    assert violation is not None
    assert "evil/x" in violation or "unresolved" in violation
