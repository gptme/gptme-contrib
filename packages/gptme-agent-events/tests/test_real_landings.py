"""Only what really happened is an event: not previews, mentions, or background and stopped commands."""

from __future__ import annotations

import os
import subprocess

import pytest

from gptme_agent_events import ClaudeCodeExtractor, GptmeExtractor
from gptme_agent_events.classify import landing_kinds
from gptme_agent_events.extractors import landing_detail
from gptme_sessions import shell_parse


@pytest.mark.parametrize(
    "command, expected",
    [
        ('grep -rn "gh pr create" docs/', []),
        ("echo 'gh pr create'", []),
        ("cat > t.py <<'PY'\ns = 'gh pr create'\nPY", []),
        ("gh pr create --title t --body 'supports --dry-run'", ["pr_open"]),
        ("gh pr create --fill", ["pr_open"]),
        ("gh pr create --fill --dry-run", []),
        ("make test && gh pr create --fill", ["pr_open"]),
        ("make test && gh pr create --help", []),
    ],
)
@pytest.mark.parametrize("tree_sitter", [True, False])
def test_pr_open_needs_a_real_gh_pr_create(monkeypatch, tree_sitter, command, expected):
    if not tree_sitter:  # an optional extra, so a plain install runs without it
        monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", False)
    assert landing_kinds(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "git commit --dry-run",
        "git commit -a --dry-run",
        "git commit --help",
        "git-safe-commit --help",
        "git push --dry-run",
        "git push -n origin master",
    ],
)
def test_commands_that_land_nothing(command):
    assert landing_kinds(command) == []


def test_message_that_mentions_dry_run_is_still_a_commit():
    assert landing_kinds('git commit -m "support --dry-run"') == ["commit"]
    assert landing_kinds("git commit -n -m x") == ["commit"]  # -n is --no-verify here


@pytest.mark.parametrize(
    "notice",
    [
        "Command running in background with ID: b1. Output is being written to: /tmp/b1.output.",
        "Command did not complete within its 120s timeout and was moved to the background"
        " (ID: b1). Output is being written to: /tmp/b1.output.",
        "Command was moved to the background (ID: b1) so that a message that arrived while it"
        " was running could be handled.",
    ],
)
def test_background_launch_is_not_a_landing(notice):
    x = ClaudeCodeExtractor("s")
    args = {"command": "git commit -m x", "run_in_background": True}
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": args}
    x.feed({"type": "assistant", "message": {"id": "m1", "content": [call]}})
    result = {"type": "tool_result", "tool_use_id": "t1", "is_error": False}
    result["content"] = notice
    assert x.feed({"type": "user", "message": {"content": [result]}}) == []


def test_foreground_output_that_quotes_the_notice_still_lands():
    x = ClaudeCodeExtractor("s")
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git commit -m x"}}
    x.feed({"type": "assistant", "message": {"id": "m1", "content": [call]}})
    result = {"type": "tool_result", "tool_use_id": "t1", "is_error": False}
    result["content"] = "[m abc1234] x\nCommand running in background with ID: b1."
    events = x.feed({"type": "user", "message": {"content": [result]}})
    assert [e.kind for e in events] == ["commit"]


@pytest.mark.parametrize("start", ["Promoted to", "Started"])
def test_gptme_background_job_is_not_a_landing(start):
    x = GptmeExtractor("s")
    x.feed({"role": "assistant", "content": '@shell(c1): {"command": "git commit -m x"}'})
    result = {"role": "system", "call_id": "c1"}
    result["content"] = f"{start} background shell job #1: `git commit -m x`"
    assert x.feed(result) == []
    assert not x.has_open_calls


@pytest.mark.parametrize(
    "status", ["Command timed out (after 8.0s)", "Command killed (output exceeded 10 MiB cap)"]
)
def test_a_stopped_command_is_an_error(status):
    x = GptmeExtractor("s")
    x.feed({"role": "assistant", "content": '@shell(c1): {"command": "git commit -m x"}'})
    result = {"role": "system", "call_id": "c1"}
    result["content"] = f"{status}: `git commit -m x`\n\nNo output before timeout\n"
    assert [e.kind for e in x.feed(result)] == ["error"]


def test_printing_a_timeout_line_is_not_a_timeout():
    x = GptmeExtractor("s")
    x.feed({"role": "assistant", "content": '@shell(c1): {"command": "git commit -m x"}'})
    result = {"role": "system", "call_id": "c1"}
    result["content"] = "Ran command\n\n```stdout\nCommand timed out (after 8s)\n```"
    assert [e.kind for e in x.feed(result)] == ["commit"]


@pytest.mark.parametrize(
    "content", ["All done.\n\n```complete\n```", "All done.\n@complete(c1): {}"]
)
def test_complete_ends_the_turn(content):
    record = {"role": "assistant", "content": content, "timestamp": "2026-12-28T10:00:00"}
    assert [e.kind for e in GptmeExtractor("s").feed(record)] == ["tool", "turn_end"]


def test_pr_that_already_exists_is_not_opened():
    x = ClaudeCodeExtractor("s")
    args = {"command": "gh pr create --fill 2>&1 || true"}
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": args}
    x.feed({"type": "assistant", "message": {"id": "m1", "content": [call]}})
    result = {"type": "tool_result", "tool_use_id": "t1", "is_error": False}
    result["content"] = (
        'a pull request for branch "fix" into branch "master" already exists:\n'
        "https://github.com/o/r/pull/5"
    )
    assert x.feed({"type": "user", "message": {"content": [result]}}) == []


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
def test_quiet_push_says_where_it_went(tmp_path, monkeypatch):
    """The follower may only take it for a late report of a push to the same remote."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    url = "https://example.com/o/r.git"

    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    def where(command):
        detail = landing_detail("push", command, str(tmp_path), "")
        return {k: v for k, v in detail.items() if k != "dir"}

    subprocess.run(["git", "init", "-q", "-b", "main", tmp_path], check=True)
    git("remote", "add", "origin", url)
    assert where("git push -q https://example.com/other.git main") == {"ref": ""}
    assert where("git push -q -o ci.skip 'https://u:p@example.com/other.git' main") == {"ref": ""}
    assert where("git push -q origin main") == {"ref": "origin/main"}
    # A URL names an anonymous remote: no fetch refspecs, so no refs/remotes entry,
    # even when a configured remote has the same URL.
    assert where(f"git push -q {url} main") == {"ref": ""}
    for unknown in ('git push -q "$URL" main', "git push -q --repo=x", "git push -q"):
        assert where(unknown) == {}, unknown

    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("branch", "-q", "--set-upstream-to=origin/main")
    assert where("git push -q") == {"ref": "origin/main"}
    # Pushes that write no refs/remotes reflog entry must not be paired with
    # (and so dropped for) an earlier branch push's receipt.
    git("tag", "v1")
    for command in (
        "git push -q origin v1",
        "git push -q origin --tags",
        "git push -q origin --delete main",
        "git push -q origin :main",
        "git push -q origin HEAD:refs/for/main",
        "git push -q origin '--tags'",
        "git push -q origin \\--tags",
        "git push -qd origin main",
        "git push -q origin --del main",
        "git push -q origin 'HEAD:refs/for/main'",
    ):
        assert where(command) == {}, command
    assert where("git push -q origin HEAD:main") == {"ref": "origin/main"}
    assert where("git push -q origin +main:main") == {"ref": "origin/main"}
    assert where("git push -q origin HEAD") == {"ref": "origin/main"}
    assert where("git push -q origin main other") == {"refs": "origin/main origin/other"}


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
def test_quiet_push_of_an_untracked_branch_leaves_no_receipt(tmp_path, monkeypatch):
    """A single-branch clone updates no refs/remotes entry for any other branch."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    def where(command):
        detail = landing_detail("push", command, str(tmp_path), "")
        return {k: v for k, v in detail.items() if k != "dir"}

    subprocess.run(["git", "init", "-q", "-b", "main", tmp_path], check=True)
    git("remote", "add", "-t", "main", "origin", "https://example.com/o/r.git")
    git("checkout", "-q", "-b", "feature")
    assert where("git push -q origin feature") == {"ref": ""}
    assert where("git push -q origin HEAD") == {"ref": ""}
    assert where("git push -q origin feature:feature2") == {"ref": ""}
    assert where("git push -q origin feature:main") == {"ref": "origin/main"}
    assert where("git push -q origin main feature") == {"ref": "origin/main"}
    # Wildcard and renamed tracking namespaces map the branch where git stores it.
    git("config", "--replace-all", "remote.origin.fetch", "+refs/heads/rel/*:refs/remotes/o/r-*")
    assert where("git push -q origin rel/1") == {"ref": "o/r-1"}
    assert where("git push -q origin feature") == {"ref": ""}
    git("config", "--unset-all", "remote.origin.fetch")
    assert where("git push -q origin feature") == {"ref": ""}


def test_pr_url_with_a_rival_is_not_linked():
    old, new = (f"https://github.com/o/r/pull/{n}" for n in (12, 13))
    command = "gh pr view 12 --json url -q .url && gh pr create --fill"
    assert landing_detail("pr_open", command, None, f"{old}\n{new}\n") == {}
    assert landing_detail("pr_open", command, None, f"{new}\n") == {}
    assert landing_detail("pr_open", "gh pr create --fill", None, f"{new}\n")["url"] == new


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
@pytest.mark.parametrize("mode", ["current", "simple", "upstream", "tracking"])
@pytest.mark.parametrize("tracked", [False, True])
@pytest.mark.parametrize("command", ["git push -q origin", "git push -q"])
def test_quiet_default_push_without_an_existing_tracking_ref(
    tmp_path, monkeypatch, mode, tracked, command
):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.run(
            ["git", "-C", tmp_path, *args], check=True, capture_output=True, text=True
        )

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    git("init", "-q", "-b", "feature")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x", "--allow-empty")
    git("remote", "add", "-t", "*" if tracked else "main", "origin", str(remote))
    git("config", "branch.feature.remote", "origin")
    git("config", "branch.feature.merge", "refs/heads/feature")
    git("config", "push.default", mode)
    assert git("for-each-ref", "refs/remotes").stdout == ""
    result = git(*command.split()[1:])
    assert result.stderr == ""
    # Inference must not depend on a ref object existing at extraction time.
    git("update-ref", "-d", "refs/remotes/origin/feature")
    detail = landing_detail("push", command, str(tmp_path), result.stderr)
    assert detail == {"dir": str(tmp_path), "ref": "origin/feature" if tracked else ""}


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
@pytest.mark.parametrize(
    "settings,destination",
    [
        ({"push.default": "current"}, "feature"),
        ({"push.default": "simple", "branch.feature.merge": "refs/heads/renamed"}, "feature"),
        (
            {
                "push.default": "upstream",
                "branch.feature.remote": "publish",
                "branch.feature.merge": "refs/heads/renamed",
            },
            "renamed",
        ),
        ({"remote.publish.push": "HEAD:refs/heads/renamed"}, "renamed"),
    ],
)
@pytest.mark.parametrize("selector", ["branch.feature.pushRemote", "remote.pushDefault"])
def test_quiet_default_push_uses_the_selected_remote_and_destination(
    tmp_path, monkeypatch, settings, destination, selector
):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.run(
            ["git", "-C", tmp_path, *args], check=True, capture_output=True, text=True
        )

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    git("init", "-q", "-b", "feature")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x", "--allow-empty")
    git("remote", "add", "origin", str(remote))
    git("remote", "add", "publish", str(remote))
    git("config", "branch.feature.remote", "origin")
    git("config", "branch.feature.merge", "refs/heads/feature")
    if selector == "branch.feature.pushRemote":
        git("config", "remote.pushDefault", "origin")
    git("config", selector, "publish")
    for key, value in settings.items():
        git("config", key, value)
    result = git("push", "-q")
    assert result.stderr == ""
    assert landing_detail("push", "git push -q", str(tmp_path), result.stderr) == {
        "dir": str(tmp_path),
        "ref": f"publish/{destination}",
    }


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
@pytest.mark.parametrize("destination", ["HEAD", "refs/heads/HEAD"])
def test_quiet_push_to_a_branch_literally_named_head(tmp_path, monkeypatch, destination):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.run(
            ["git", "-C", tmp_path, *args], check=True, capture_output=True, text=True
        )

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x", "--allow-empty")
    git("remote", "add", "origin", str(remote))
    command = f"git push -q origin main:{destination}"
    result = git(*command.split()[1:])
    assert result.stderr == ""
    assert git("rev-parse", "refs/remotes/origin/HEAD").stdout == git("rev-parse", "main").stdout
    assert landing_detail("push", command, str(tmp_path), result.stderr) == {
        "dir": str(tmp_path),
        "ref": "origin/HEAD",
    }


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
@pytest.mark.parametrize("mode", ["current", "simple", "upstream"])
@pytest.mark.parametrize(
    "command",
    [
        "git push -q origin",
        "git push -q",
        "git push -q origin HEAD",
        "git push -q origin heads/main",
        "git push -q origin refs/heads/main",
    ],
)
def test_quiet_push_when_a_tag_shares_the_branch_name(tmp_path, monkeypatch, mode, command):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.run(
            ["git", "-C", tmp_path, *args], check=True, capture_output=True, text=True
        )

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x", "--allow-empty")
    git("tag", "main")
    git("remote", "add", "origin", str(remote))
    git("config", "branch.main.remote", "origin")
    git("config", "branch.main.merge", "refs/heads/main")
    git("config", "push.default", mode)
    # The bare command must also honor the branch-specific push remote, even
    # though rev-parse --abbrev-ref HEAD calls the branch "heads/main".
    if command == "git push -q":
        git("remote", "add", "publish", str(remote))
        git("config", "branch.main.pushRemote", "publish")
        git("config", "remote.pushDefault", "origin")
        if mode == "upstream":
            git("config", "branch.main.remote", "publish")
        expected = "publish/main"
    else:
        expected = "origin/main"
    result = git(*command.split()[1:])
    assert result.stderr == ""
    assert (
        git("rev-parse", f"refs/remotes/{expected}").stdout
        == git("rev-parse", "refs/heads/main").stdout
    )
    assert landing_detail("push", command, str(tmp_path), result.stderr) == {
        "dir": str(tmp_path),
        "ref": expected,
    }


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
@pytest.mark.parametrize("source", ["main", "refs/heads/main", "HEAD", "heads/main"])
@pytest.mark.parametrize(
    "mapping,destination",
    [
        ("refs/heads/main:refs/heads/published", "published"),
        ("main:published", "published"),
        ("refs/heads/*:refs/heads/published-*", "published-main"),
    ],
)
@pytest.mark.parametrize("explicit_destination", [False, True])
def test_quiet_push_source_without_destination_uses_configured_mapping(
    tmp_path, monkeypatch, source, mapping, destination, explicit_destination
):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.run(
            ["git", "-C", tmp_path, *args], check=True, capture_output=True, text=True
        )

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x", "--allow-empty")
    git("remote", "add", "origin", str(remote))
    git("config", "remote.origin.push", mapping)
    if explicit_destination:
        source += ":refs/heads/explicit"
        destination = "explicit"
    elif source == "HEAD" or mapping == "main:published":
        # Git matches the full source ref, not symbolic HEAD or a short config key.
        destination = "main"
    command = f"git push -q origin {source}"
    result = git(*command.split()[1:])
    actual = git("for-each-ref", "--format=%(refname)", "refs/remotes/origin").stdout.strip()
    assert actual == f"refs/remotes/origin/{destination}"
    assert landing_detail("push", command, str(tmp_path), result.stderr) == {
        "dir": str(tmp_path),
        "ref": f"origin/{destination}",
    }


@pytest.mark.skipif(not shell_parse._TREE_SITTER_AVAILABLE, reason="unknown without tree-sitter")
def test_quiet_push_to_a_remotes_url_names_the_ref_only_if_it_moved(tmp_path, monkeypatch):
    """Git 2.43 leaves origin/main alone when pushing to origin's URL; 2.56 moves it."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.run(
            ["git", "-C", tmp_path, *args], check=True, capture_output=True, text=True
        )

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x", "--allow-empty")
    git("remote", "add", "origin", str(remote))
    git("push", "-q", "origin", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "y", "--allow-empty")
    before = git("rev-parse", "refs/remotes/origin/main").stdout
    command = f"git push -q {remote} main"
    result = git(*command.split()[1:])
    assert result.stderr == ""
    if git("rev-parse", "refs/remotes/origin/main").stdout == before:
        detail = landing_detail("push", command, str(tmp_path), result.stderr)
        assert detail == {"dir": str(tmp_path), "ref": ""}
        # What the newer git records.
        git("update-ref", "-m", "update by push", "refs/remotes/origin/main", "main")
    assert landing_detail("push", command, str(tmp_path), result.stderr) == {
        "dir": str(tmp_path),
        "ref": "origin/main",
    }
