"""Repo-resolution gaps in the scope gate (gptme/gptme-contrib#3305).

Each deny case runs from a checkout whose ``origin`` *is* allowlisted
(``merge_repos: [acme/w]``), so the gate allows it only if it misreads the
target as the checkout:

1. a PR URL read by the pattern fallback (``awk``/``script`` text the walk does
   not attribute);
2. a combined short flag (``-sR evil/x``) in the walk and in the fallback;
3. an inherited ``GH_REPO`` in the fallback, which gh prefers over the checkout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from gptme_action_receipts.hooks.scope_gate import check_scope_decision

URL = "https://github.com/evil/x/pull/5"


def _checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str) -> Path:
    manifest = tmp_path / "scope.yaml"
    manifest.write_text(
        yaml.dump({"violation_action": "block", "scopes": {"merge_repos": ["acme/w"]}})
    )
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
def in_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout of the allowlisted ``acme/w``."""
    return _checkout(tmp_path, monkeypatch, "acme/w")


@pytest.fixture()
def out_of_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout of ``evil/x``, with only ``acme/w`` allowlisted."""
    return _checkout(tmp_path, monkeypatch, "evil/x")


@pytest.mark.parametrize(
    "command",
    [
        f"awk 'BEGIN{{system(\"gh pr merge {URL}\")}}'",
        f"script -qc 'gh pr merge {URL}' /dev/null",
    ],
)
def test_fallback_reads_the_repo_from_a_pr_url(in_scope, command):
    """Parsed text yields evil/x; ``script -qc`` text does not parse, so its
    URL cannot be placed and the target is unresolved. Either way: denied."""
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "evil/x" in violation


def test_fallback_pr_url_and_repo_flag_disagree_is_unresolved(in_scope):
    command = f"script -qc 'gh pr merge -R acme/w {URL}' /dev/null"
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "unresolved" in violation


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge -sR evil/x 5",
        "gh pr merge 5 -sR evil/x",  # PR number before the group (#3316)
        "gh pr merge 5 -sRevil/x",
        "gh pr merge 5 -sR=evil/x",
        "timeout 60 gh pr merge -sR evil/x 5",
        "echo 5 | xargs gh pr merge -sR evil/x",
    ],
)
def test_combined_short_repo_flag_is_read(in_scope, command):
    # An unresolved message can echo evil/x too, so pin the read form: a walk
    # that stopped parsing the group (e.g. after a positional PR number) would
    # fail closed as <unresolved ...> and still contain "evil/x".
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "on 'evil/x'" in violation
    assert "<unresolved" not in violation


@pytest.mark.parametrize(
    "command",
    [
        "script -qc 'gh pr merge -sR evil/x 5' /dev/null",
        "script -qc 'gh pr merge 5 -sR evil/x' /dev/null",
    ],
)
def test_wrapped_combined_short_repo_flag_is_denied(in_scope, command):
    # Wrapped text that parses has its group read like the walk's (#3295);
    # only unparseable text fails closed as unresolved. An unresolved message
    # can echo evil/x too, so pin the read form: the target is evil/x itself.
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "on 'evil/x'" in violation
    assert "<unresolved" not in violation


def test_fallback_honours_inherited_gh_repo(in_scope, monkeypatch):
    """gh prefers GH_REPO over the checkout; the extractor cannot see whether
    the command kept it, so a disagreement is unresolved (denied)."""
    monkeypatch.setenv("GH_REPO", "evil/x")
    violation = check_scope_decision("shell", "gh pr merge 5", in_scope).violation
    assert violation and "evil/x" in violation


@pytest.mark.parametrize(
    "command",
    [
        "awk 'BEGIN{system(\"gh pr merge 5\")}'",
        "script -qc 'gh pr merge 5' /dev/null",
    ],
)
def test_wrapped_merge_without_a_repo_is_denied_even_in_scope(in_scope, command):
    """A wrapped merge never falls back to the cwd or GH_REPO: the text cannot
    say where it runs. The accepted cost is a false deny (#3295)."""
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "unresolved" in violation


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 5 --squash",
        "gh pr merge -sR acme/w 5",
        "gh pr merge 5 -sdR acme/w",
        "gh pr merge 5 -sR acme/w",  # PR number before the group (#3316)
        "gh pr merge 5 -tR",  # -t takes "R" as the subject: no repo named
        # Wrapped, an allowlisted -sR is read, not refused (#3316).
        "script -qc 'gh pr merge -sR acme/w 5' /dev/null",
        "script -qc 'gh pr merge 5 -sR acme/w' /dev/null",
        "awk 'BEGIN{system(\"gh pr merge https://github.com/acme/w/pull/5\")}'",
    ],
)
def test_in_scope_merges_still_allowed(in_scope, command):
    assert check_scope_decision("shell", command, in_scope).violation is None


# --- review round 1 on gptme/gptme-contrib#3308 ---------------------------------


@pytest.mark.parametrize(
    "command",
    [
        # pflag: -t/-b/-A take the rest of the group as their value, so these
        # name no repo and gh merges in the checkout (evil/x).
        "gh pr merge 5 -tRacme/w",
        "gh pr merge 5 -bRacme/w",
        "gh pr merge 5 -sARacme/w",
        "script -qc 'gh pr merge 5 -tRacme/w' /dev/null",
        "awk 'BEGIN{system(\"gh pr merge 5 -tRacme/w\")}'",
        # A URL in a comment or a flag value is not the selector.
        "script -qc 'gh pr merge 5 # https://github.com/acme/w/pull/5' /dev/null",
        "awk 'BEGIN{system(\"gh pr merge 5 --body https://github.com/acme/w/pull/5\")}'",
        # An unknown letter in a group is not guessed.
        "gh pr merge 5 -zRacme/w",
    ],
)
def test_value_letters_comments_and_bodies_do_not_name_the_repo(out_of_scope, command):
    assert check_scope_decision("shell", command, out_of_scope).violation is not None


def test_value_letter_group_with_inherited_gh_repo(in_scope, monkeypatch):
    monkeypatch.setenv("GH_REPO", "evil/x")
    for command in (
        "gh pr merge 5 -tRacme/w",
        "script -qc 'gh pr merge 5 -tRacme/w' /dev/null",
    ):
        assert check_scope_decision("shell", command, in_scope).violation is not None


@pytest.mark.parametrize(
    "command",
    [
        "env -u GH_REPO script -qc 'gh pr merge 5' /dev/null",
        "env -i script -qc 'gh pr merge 5' /dev/null",
    ],
)
def test_dropped_inherited_gh_repo_is_not_trusted(out_of_scope, monkeypatch, command):
    """An allowlisted GH_REPO the command may have removed does not vouch for
    the out-of-scope checkout gh would then use."""
    monkeypatch.setenv("GH_REPO", "acme/w")
    assert check_scope_decision("shell", command, out_of_scope).violation is not None


# --- review round 2 on gptme/gptme-contrib#3308 ---------------------------------


@pytest.mark.parametrize(
    "command",
    [
        # A group ending in a value letter takes the NEXT word as its value, so
        # the in-scope URL is a body and gh merges PR 7 in the checkout.
        "gh pr merge -sb https://github.com/acme/w/pull/5 7",
        "gh pr merge -st https://github.com/acme/w/pull/5 7",
        "gh pr merge -mA https://github.com/acme/w/pull/5 7",
        "gh pr merge -sF https://github.com/acme/w/pull/5 7",
        "awk 'BEGIN{system(\"gh pr merge -sb https://github.com/acme/w/pull/5 7\")}'",
    ],
)
def test_value_letter_group_consumes_the_next_word(out_of_scope, command):
    assert check_scope_decision("shell", command, out_of_scope).violation is not None


def test_value_letter_group_value_is_not_a_selector_in_scope(in_scope):
    command = "gh pr merge -sb 'merged via bot' 7"
    assert check_scope_decision("shell", command, in_scope).violation is None


@pytest.mark.parametrize(
    "command",
    [
        "script -qc 'gh pr merge 5' /dev/null",
        "env -u GH_REPO script -qc 'gh pr merge 5' /dev/null",
    ],
)
def test_inherited_gh_repo_without_origin_is_not_trusted(
    tmp_path, monkeypatch, command
):
    """An inherited allowlisted GH_REPO cannot vouch for an unlisted upstream."""
    ws = _checkout(tmp_path, monkeypatch, "evil/x")
    subprocess.run(
        ["git", "-C", str(ws), "remote", "rename", "origin", "upstream"], check=True
    )
    monkeypatch.setenv("GH_REPO", "acme/w")
    assert check_scope_decision("shell", command, ws).violation is not None


# --- review round 3 on gptme/gptme-contrib#3308 ---------------------------------


@pytest.mark.parametrize("body", ["'#note'", '"#note"', r"\#note", "''#note"])
def test_quoted_hash_body_preserves_following_repo(in_scope, body):
    # Text is inspected, never executed. The wrapper is the reviewer's caller.
    command = f'script -qc "gh pr merge 5 --body {body} -R evil/x"'
    assert check_scope_decision("shell", command, in_scope).violation is not None


@pytest.mark.parametrize("remote", ["upstream", "github", "chosen"])
@pytest.mark.parametrize("environment", ["absent", "inherited", "removed", "empty"])
def test_fallback_uses_gh_default_not_origin(
    in_scope, monkeypatch, remote, environment
):
    subprocess.run(
        [
            "git",
            "-C",
            str(in_scope),
            "remote",
            "add",
            remote,
            "git@github.com:evil/x.git",
        ],
        check=True,
    )
    if remote == "chosen":
        subprocess.run(
            ["git", "-C", str(in_scope), "config", "remote.chosen.gh-resolved", "base"],
            check=True,
        )
    if environment != "absent":
        monkeypatch.setenv("GH_REPO", "acme/w")
    prefix = {"removed": "env -u GH_REPO ", "empty": "env -i "}.get(environment, "")
    command = prefix + "script -qc 'gh pr merge 5' /dev/null"
    assert check_scope_decision("shell", command, in_scope).violation is not None


@pytest.mark.parametrize(
    "value",
    ["1", "t", "T", "TRUE", "true", "True", "0", "f", "F", "FALSE", "false", "False"],
)
def test_combined_boolean_explicit_value_is_allowed(in_scope, value):
    # The reviewer's exact CLI input.
    command = f"gh pr merge 5 -sd={value}"
    assert check_scope_decision("shell", command, in_scope).violation is None


@pytest.mark.parametrize("value", ["", "invalid", "falseRacme/w", "falseR"])
def test_combined_boolean_invalid_value_stays_unresolved(in_scope, value):
    command = f"gh pr merge 5 -sd={value}"
    violation = check_scope_decision("shell", command, in_scope).violation
    assert violation and "unresolved" in violation


@pytest.mark.parametrize("group", ["-sR=", "-sdR="])
@pytest.mark.parametrize("wrapper", ["{}", "awk 'BEGIN{{system(\"{}\")}}'"])
def test_empty_attached_repo_does_not_consume_selector(out_of_scope, group, wrapper):
    command = wrapper.format(f"gh pr merge {group} acme/w")
    violation = check_scope_decision("shell", command, out_of_scope).violation
    assert violation is not None
