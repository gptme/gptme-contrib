"""repo-status.sh without arguments: which repos it checks, and with which quota."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "github" / "repo-status.sh"

FAKE_GH = """#!/usr/bin/env bash
case "$1 $2" in
    "repo list")
        if [ -n "$GRAPHQL_SPENT" ]; then
            echo "GraphQL: API rate limit already exceeded" >&2
            exit 1
        fi
        echo '[{"nameWithOwner": "bob/from-graphql", "pushedAt": "2026-01-01T00:00:00Z"}]'
        exit ;;
    "run list") echo '[]'; exit ;;
    "workflow list") echo '[]'; exit ;;
esac
filter=.
for ((i = 1; i <= $#; i++)); do
    [ "${!i}" = "--jq" ] && { next=$((i + 1)); filter="${!next}"; }
done
case "$*" in
    "api user -q .login")
        if [ -n "$AUTH_LOOKUP_FAIL" ]; then
            echo "HTTP 503" >&2
            exit 1
        fi
        echo "${AUTH_USER:-bob}" ;;
    *orgs/gptme/repos*) jq -r "$filter" "$FIXTURES/org.json" ;;
    *"user/repos?affiliation=owner&"*)
        jq -r "$filter" "$FIXTURES/user.json"
        if [[ "$*" == *--paginate* ]] && [ -f "$FIXTURES/next_page.json" ]; then
            cat "$FIXTURES/next_page.json"
        fi ;;
    "api --paginate user/repos?affiliation=owner,collaborator&sort=pushed&per_page=100")
        if [ "$REST_FAIL" = "authenticated" ]; then
            echo "HTTP 503" >&2
            exit 1
        fi
        jq -r "$filter" "$FIXTURES/user.json"
        if [ -f "$FIXTURES/next_page.json" ]; then
            cat "$FIXTURES/next_page.json"
        fi ;;
    *users/*/repos*)
        if [ "$REST_FAIL" = "public" ]; then
            echo "HTTP 503" >&2
            exit 1
        fi
        jq -r "$filter" "$FIXTURES/other_user.json"
        if [[ "$*" == *--paginate* ]] && [ -f "$FIXTURES/other_next_page.json" ]; then
            cat "$FIXTURES/other_next_page.json"
        fi ;;
    *) echo master ;;
esac
"""


def _repo(name: str, **extra: object) -> dict[str, object]:
    return {
        "full_name": name,
        "owner": {"login": name.split("/")[0]},
        "archived": False,
        "fork": False,
        "pushed_at": "2026-01-01T00:00:00Z",
        **extra,
    }


ORG = [
    _repo("gptme/gptme"),
    _repo("gptme/old", archived=True),
    _repo("gptme/gptme-ghsa-24qw-3m8f-c6w6"),
]
USER = [
    _repo("Bob/private-one", private=True),
    _repo("Bob/a-fork", fork=True),
    _repo("Bob/archived", archived=True),
    _repo("someone/shared-with-bob"),
]


@pytest.mark.parametrize(
    ("spent", "personal"), [("", "bob/from-graphql"), ("1", "Bob/private-one")]
)
@pytest.mark.parametrize("auth_lookup_fail", ["", "1"])
def test_lists_repos_whether_or_not_graphql_has_quota(
    tmp_path: Path, spent: str, personal: str, auth_lookup_fail: str
) -> None:
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    (tmp_path / "org.json").write_text(json.dumps(ORG))
    (tmp_path / "user.json").write_text(json.dumps(USER))
    (tmp_path / "other_user.json").write_text(json.dumps([]))
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{gh.parent}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "GH_USER": "bob",
            "FIXTURES": str(tmp_path),
            "GRAPHQL_SPENT": spent,
            "AUTH_LOOKUP_FAIL": auth_lookup_fail,
        },
    )
    assert result.returncode == 0, result.stderr
    checked = {line.split()[1].rstrip(":") for line in result.stdout.splitlines()[2:]}
    assert checked == {"gptme/gptme", personal}


@pytest.mark.parametrize("auth_lookup_fail", ["", "1"])
def test_rest_fallback_queries_target_user_endpoint_when_gh_user_differs(
    tmp_path: Path, auth_lookup_fail: str
) -> None:
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    (tmp_path / "org.json").write_text(json.dumps(ORG))
    (tmp_path / "user.json").write_text(json.dumps(USER))
    (tmp_path / "other_user.json").write_text(json.dumps([_repo("alice/own-repo")]))
    # Private collaborator repos can be beyond the first authenticated page.
    # Include a duplicate public repo to verify the two sources are deduplicated.
    (tmp_path / "next_page.json").write_text(
        json.dumps(
            [
                _repo("alice/private-shared", private=True),
                _repo("alice/own-repo"),
                _repo("someone/unrelated"),
            ]
        )
    )
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{gh.parent}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "GH_USER": "alice",
            "AUTH_USER": "bob",
            "FIXTURES": str(tmp_path),
            "GRAPHQL_SPENT": "1",
            "AUTH_LOOKUP_FAIL": auth_lookup_fail,
        },
    )
    assert result.returncode == 0, result.stderr
    checked = {line.split()[1].rstrip(":") for line in result.stdout.splitlines()[2:]}
    assert checked == {"gptme/gptme", "alice/own-repo", "alice/private-shared"}
    assert result.stdout.count("alice/own-repo:") == 1


@pytest.mark.parametrize("target_user", ["bob", "alice"])
@pytest.mark.parametrize("auth_lookup_fail", ["", "1"])
@pytest.mark.parametrize("payload", ["normal", "large-response", "null-date"])
def test_rest_fallback_finds_source_repo_after_full_page_of_ineligible_repos(
    tmp_path: Path, target_user: str, auth_lookup_fail: str, payload: str
) -> None:
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    (tmp_path / "org.json").write_text(json.dumps(ORG))
    ineligible = [_repo(f"{target_user}/fork-{i}", fork=True) for i in range(50)] + [
        _repo(f"{target_user}/archived-{i}", archived=True) for i in range(50)
    ]
    eligible = [_repo(f"{target_user}/source-on-page-two")]
    if payload == "null-date":
        never_pushed = _repo(f"{target_user}/never-pushed")
        never_pushed["pushed_at"] = None
        eligible.append(never_pushed)
    authenticated = (
        ineligible if target_user == "bob" else [dict(repo) for repo in USER]
    )
    if payload == "large-response":
        # REST metadata must travel through stdin, not a Linux-limited argv item.
        authenticated[0]["description"] = "x" * (200 * 1024)
    # Another user's public source is not in the authenticated collaborations.
    # For our own account, the private source is only on authenticated page two.
    (tmp_path / "user.json").write_text(json.dumps(authenticated))
    (tmp_path / "other_user.json").write_text(
        json.dumps(ineligible if target_user == "alice" else [])
    )
    next_page = "next_page.json" if target_user == "bob" else "other_next_page.json"
    if target_user == "bob":
        eligible[0]["private"] = True
    (tmp_path / next_page).write_text(json.dumps(eligible))
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{gh.parent}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "GH_USER": target_user,
            "AUTH_USER": "bob",
            "FIXTURES": str(tmp_path),
            "GRAPHQL_SPENT": "1",
            "AUTH_LOOKUP_FAIL": auth_lookup_fail,
        },
    )
    assert result.returncode == 0, result.stderr
    checked = {line.split()[1].rstrip(":") for line in result.stdout.splitlines()[2:]}
    expected = {"gptme/gptme", f"{target_user}/source-on-page-two"}
    if payload == "null-date":
        expected.add(f"{target_user}/never-pushed")
    assert checked == expected


@pytest.mark.parametrize("auth_lookup_fail", ["", "1"])
@pytest.mark.parametrize("failed_endpoint", ["public", "authenticated"])
def test_rest_fallback_preserves_successful_listing_when_other_endpoint_fails(
    tmp_path: Path, auth_lookup_fail: str, failed_endpoint: str
) -> None:
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    (tmp_path / "org.json").write_text(json.dumps(ORG))
    (tmp_path / "user.json").write_text(json.dumps(USER))
    (tmp_path / "next_page.json").write_text(
        json.dumps([_repo("alice/private-shared", private=True)])
    )
    (tmp_path / "other_user.json").write_text(json.dumps([_repo("alice/public")]))
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{gh.parent}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "GH_USER": "alice",
            "AUTH_USER": "bob",
            "FIXTURES": str(tmp_path),
            "GRAPHQL_SPENT": "1",
            "AUTH_LOOKUP_FAIL": auth_lookup_fail,
            "REST_FAIL": failed_endpoint,
        },
    )
    assert result.returncode == 0, result.stderr
    checked = {line.split()[1].rstrip(":") for line in result.stdout.splitlines()[2:]}
    personal = "alice/private-shared" if failed_endpoint == "public" else "alice/public"
    assert checked == {"gptme/gptme", personal}
    assert "personal repository list may be incomplete" in result.stderr
