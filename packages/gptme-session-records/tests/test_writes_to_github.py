"""``writes_to_github``: does one shell command push or change GitHub?"""

import pytest
from gptme_session_records.github_writes import merges_pr, writes_to_github


@pytest.mark.parametrize(
    "cmd",
    [
        "timeout 300 git push origin HEAD",
        "bash -lc 'git push'",
        'TOKEN="a b" git push',
        'env A="" B=1 git push',
        "git -C /x push",
        "git -c a.b=c push",
        "if true; then\n  git push\nfi",
        "gh api -X POST repos/o/r/pulls/5/comments/1/replies -f body=x",
        "gh api -X PATCH repos/o/r/issues/comments/9 -f body=x",
        "python3 s/ai-review-dispose.py o/r 5 --reply x",
        "uv run python3 /a/pm-review-and-push.py o/r 5 -- origin HEAD",
        "gh pr edit 5 --body x",
        "gh pr ready 5",
        "timeout 9 gh pr ready 5",
        "gh api graphql -f query='mutation { resolveReviewThread(input:{}){ thread{id} } }'",
        "gh api graphql -f query='\nmutation($t:ID!){ x }' -F t=1",
    ],
)
def test_a_write_is_found(cmd: str) -> None:
    assert writes_to_github(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "git stash push -m x",
        "git push --dry-run",
        "timeout 9 git push -n",
        "git log push",
        "gh api repos/o/r/pulls/5/comments --jq '.[].body'",
        "gh api repos/o/r/issues/5/comments --paginate",
        "python3 s/ai-review-dispose.py o/r 5 --list",
        "cat s/pm-review-and-push.py",
        "pm-review-and-push.py o/r 5 --dry-run",
        "python3 s/pm-review-and-push.py --help",
        "python3 s/reply-to-thread.py --help",
        "echo a\\; git push",
        "git commit -m 'fix; git push'",
        "# git push\nls",
        "cat <<'E'\ngit push\nE",
        "gh pr view 5",
        "bash -c 'gh pr view 5'",
        "gh api graphql -f query='{ repository { id } }'",
        "rg 'gh pr ready'",
    ],
)
def test_a_read_or_a_mention_is_not_a_write(cmd: str) -> None:
    assert not writes_to_github(cmd)


def test_merges_pr() -> None:
    assert merges_pr("cd /x && gh pr merge 5 --squash")
    assert not merges_pr("rg 'gh pr merge' docs")
