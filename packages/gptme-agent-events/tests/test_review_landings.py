"""Review regressions use the command payloads that reach the event extractors."""

import pytest

from gptme_agent_events import ClaudeCodeExtractor
from gptme_sessions import shell_parse


@pytest.fixture(params=[True, False], ids=["tree-sitter", "fallback"])
def parser_mode(request, monkeypatch):
    if request.param and not shell_parse._TREE_SITTER_AVAILABLE:
        pytest.skip("tree-sitter not installed")
    monkeypatch.setattr(shell_parse, "_TREE_SITTER_AVAILABLE", request.param)


def shell_result(command, output=""):
    extractor = ClaudeCodeExtractor("review-regression")
    extractor.feed(
        {
            "type": "assistant",
            "message": {
                "id": "m1",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}
                ],
            },
        }
    )
    return extractor.feed(
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "is_error": False,
                        "content": output,
                    }
                ]
            },
        }
    )


@pytest.mark.parametrize(
    "command",
    [
        "timeout 300 gh pr create --fill",
        "env GH_TOKEN=x gh pr create --fill",
        "/usr/bin/gh pr create --fill",
        "env GH_TOKEN=x timeout 300 /usr/bin/gh pr create --fill",
        "cd /repo && timeout 300 gh pr create --fill",
        "git status && env GH_TOKEN=x gh pr create --fill",
    ],
)
def test_wrapped_pr_create(parser_mode, command):
    events = shell_result(command, "https://github.com/o/r/pull/13")
    assert [event.kind for event in events] == ["pr_open"]
    assert events[0].detail["url"] == "https://github.com/o/r/pull/13"


@pytest.mark.parametrize(
    "command",
    [
        "cat > t.sh <<'EOF'\ngh pr create --fill\nEOF",
        'cat > t.sh <<"EOF"\ngh pr create --fill\nEOF',
        "cat > t.sh <<EOF\ngh pr create --fill\nEOF",
        "cat > t.sh <<-EOF\n\tgh pr create --fill\n\tEOF",
    ],
)
def test_heredoc_data_is_not_a_pr(parser_mode, command):
    assert shell_result(command) == []


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title t --body-file - <<'EOF'\nbody\nEOF",
        "gh pr create --fill && gh pr checks --watch",
        "cat > t.sh <<'EOF'\ngh pr create --help\nEOF\ngh pr create --fill",
        "printf '%s' \"$(gh pr create --fill)\"",
        "timeout 300 gh pr create --title '--help' --body '--dry-run'",
        "cat url.txt && safe-pr-create.sh --title t",
        "cat url.txt && /tools/safe-pr-create.sh --title t",
        "make test && bash scripts/safe-pr-create.sh --title t",
        "cat url.txt && bash /h/safe-pr-create.sh --title t",
        "cat url.txt && sh /h/safe-pr-create.sh --title t",
        "cat url.txt && /bin/bash -e /h/safe-pr-create.sh --title t",
        "bash -c 'gh pr create --fill'",
        "cat url.txt && bash -lc 'gh pr create --fill'",
        "cat url.txt && sh -c 'safe-pr-create.sh --title t'",
        "env bash /h/safe-pr-create.sh --title t",
    ],
)
def test_real_pr_around_heredocs_and_substitutions(parser_mode, command):
    assert [event.kind for event in shell_result(command)] == ["pr_open"]


@pytest.mark.parametrize(
    "command",
    [
        'echo "git push origin main"',
        "printf '%s' 'git push origin main'",
        "grep 'git push' script.sh",
    ],
)
def test_push_mentions_do_not_land(parser_mode, command):
    assert shell_result(command) == []


@pytest.mark.parametrize(
    "command",
    [
        "git push '--dry-run' origin main",
        'git push "--dry-run" origin main',
        r"git push --dry\-run origin main",
        "git push --dry''-run origin main",
        "git commit '--dry-run'",
        'git commit "--dry-run"',
        "git commit '--short'",
        "git commit '--help'",
        "git-safe-commit '--dry-run'",
        "git push '-nf' origin main",
        "git commit --short",
        "git commit --porcelain",
        "git commit --long",
        "git commit -s",  # --signoff (a real commit), tested separately below
        "git push -nf origin main",
        "git push -fn origin main",
        "git push -qn origin main",
    ],
)
def test_git_preview_options(parser_mode, command):
    expected = ["commit"] if command == "git commit -s" else []
    assert [event.kind for event in shell_result(command)] == expected


@pytest.mark.parametrize(
    "command,kind",
    [
        ("git commit '-am' '--short'", "commit"),
        ("git commit -m 'a --help b'", "commit"),
        ("git commit -m 'a; --help b'", "commit"),
        ("git push '-o' '-nf' origin main", "push"),
        ("git commit '--' '--dry-run'", "commit"),
        ("git commit -am --short", "commit"),  # --short is the message
        ("git commit -m --porcelain", "commit"),
        ("git commit -m --long", "commit"),
        ("git push -o -nf origin main", "push"),  # -nf is a push-option value
        ("git push -on origin main", "push"),  # attached push-option value
    ],
)
def test_preview_like_values_still_land(parser_mode, command, kind):
    assert [event.kind for event in shell_result(command)] == [kind]


@pytest.mark.parametrize(
    "command,kind",
    [
        ("git commit -m x  # run with --dry-run", "commit"),
        ("git push origin main  # run with --dry-run", "push"),
    ],
)
def test_preview_flags_in_comments_are_not_options(parser_mode, command, kind):
    assert [event.kind for event in shell_result(command)] == [kind]


@pytest.mark.parametrize(
    "command",
    [
        "cat url.txt && bash -n /h/safe-pr-create.sh --title t",
        "cat url.txt && bash -o noexec /h/safe-pr-create.sh --title t",
        "cat url.txt && python /h/safe-pr-create.sh --title t",
        "cat url.txt && bash gh pr create --fill",
        "bash -n -c 'gh pr create --fill'",
        "bash -c 'echo gh pr create --fill'",
        "bash -c 'printf %s safe-pr-create.sh'",
        "cat url.txt && echo 'bash /h/safe-pr-create.sh --title t'",
    ],
)
def test_nonexecuting_wrapper_mentions_do_not_land(parser_mode, command):
    assert shell_result(command) == []


def test_pr_url_with_preview_like_values_is_linked(parser_mode):
    url = "https://github.com/o/r/pull/13"
    command = "gh pr create --title '--help' --body '--dry-run'"
    events = shell_result(command, url)
    assert [event.kind for event in events] == ["pr_open"]
    assert events[0].detail["url"] == url


@pytest.mark.parametrize(
    "command",
    [
        "gh pr view 12 --json url -q .url && gh pr create --fill 2>/dev/null || true",
        "gh pr view 12 --json url -q .url && timeout 300 gh pr create --fill",
        "cat url.txt && env GH_TOKEN=x gh pr create --fill",
        "env URL=$(cat url.txt) gh pr create --fill",
    ],
)
def test_single_foreign_pr_url_is_not_linked(parser_mode, command):
    events = shell_result(command, "https://github.com/o/r/pull/12\n")
    assert len(events) == 1
    assert "url" not in events[0].detail
