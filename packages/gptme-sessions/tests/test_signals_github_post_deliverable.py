"""A comment or review posted on GitHub is a ``github_post`` deliverable.

Without it, a session whose only external action was a comment/review leaves
nothing but journal/task commits and classifies as maintenance_motion.
"""

import json

import pytest

from gptme_sessions.signals import extract_signals_cc

COMMENT_URL = "https://github.com/example/project/pull/7#issuecomment-123456"
REVIEW_URL = "https://github.com/example/project/pull/7#pullrequestreview-99"
REPLY_URL = "https://github.com/example/project/pull/7#discussion_r555"


def _session(cmd: str, output: str, *, is_error: bool = False) -> list[dict]:
    return [
        {
            "type": "assistant",
            "timestamp": "2026-12-22T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": cmd}}
                ],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-12-22T10:00:01.000Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "is_error": is_error,
                        "content": output,
                    }
                ],
            },
        },
    ]


def _posts(signals: dict) -> list[str]:
    return [d["value"] for d in signals["deliverable_details"] if d["kind"] == "github_post"]


@pytest.mark.parametrize(
    "cmd,output,expected",
    [
        ("gh pr comment 7 --repo example/project --body hi", COMMENT_URL + "\n", COMMENT_URL),
        ("gh issue comment 7 --repo example/project -b hi", COMMENT_URL, COMMENT_URL),
        (
            "gh api repos/example/project/pulls/7/reviews -f body=x -f event=COMMENT",
            json.dumps({"id": 99, "html_url": REVIEW_URL}),
            REVIEW_URL,
        ),
        (
            "gh api repos/example/project/pulls/7/reviews/99/events -f event=COMMENT",
            json.dumps({"id": 99, "html_url": REVIEW_URL}),
            REVIEW_URL,
        ),
        (
            "gh api repos/example/project/pulls/7/comments/55/replies -f body=x",
            json.dumps({"id": 555, "html_url": REPLY_URL}),
            REPLY_URL,
        ),
    ],
)
def test_successful_post_is_a_deliverable(cmd, output, expected):
    signals = extract_signals_cc(_session(cmd, output))
    assert _posts(signals) == [expected]
    assert expected in signals["deliverables"]
    detail = next(d for d in signals["deliverable_details"] if d["value"] == expected)
    assert detail["evidence"]["action"] == "gh_post"


def test_failed_post_is_not_a_deliverable():
    signals = extract_signals_cc(
        _session(
            "gh pr comment 7 --body hi",
            "HTTP 403: Resource not accessible\n" + COMMENT_URL,
            is_error=True,
        )
    )
    assert _posts(signals) == []


def test_post_without_permalink_is_not_a_deliverable():
    # `gh pr review` prints no URL; no evidence, no deliverable.
    signals = extract_signals_cc(_session("gh pr review 7 --comment --body x", ""))
    assert _posts(signals) == []


def test_read_listing_of_others_comments_is_not_a_deliverable():
    signals = extract_signals_cc(
        _session(
            "gh api repos/example/project/issues/7/comments",
            json.dumps([{"html_url": COMMENT_URL}]),
        )
    )
    assert _posts(signals) == []


def test_quoted_url_in_post_output_is_not_a_second_post():
    out = f"warning: see {REVIEW_URL} for context\n{COMMENT_URL}\n"
    signals = extract_signals_cc(_session("gh pr comment 7 --body hi", out))
    assert _posts(signals) == [COMMENT_URL]


def test_pr_create_is_not_a_github_post():
    signals = extract_signals_cc(
        _session(
            "gh pr create --repo example/project", "https://github.com/example/project/pull/8\n"
        )
    )
    assert _posts(signals) == []


LISTING = json.dumps([{"html_url": COMMENT_URL}, {"html_url": REVIEW_URL}])


@pytest.mark.parametrize(
    "cmd,output",
    [
        # a force push or a post beside a read that lists other people's comments
        (
            "git push --force-with-lease && gh api repos/o/r/issues/7/comments --jq '.[].html_url'",
            COMMENT_URL + "\n" + REVIEW_URL + "\n",
        ),
        (
            "gh pr comment 7 -b x; gh api repos/o/r/pulls/7/comments --jq '.[].html_url'",
            COMMENT_URL + "\n" + REVIEW_URL + "\n",
        ),
        ("gh pr comment 7 -b x && gh pr view 7 --comments", COMMENT_URL + "\n"),
        # edits print an existing comment's permalink
        ("gh pr comment 7 --edit-last -b x", COMMENT_URL + "\n"),
        # non-POST writes to an endpoint that does match a creating path: only
        # the method gate rejects these (issues/comments/N would be rejected by
        # the endpoint pattern first and so never reach it)
        (
            "gh api -X PUT repos/o/r/pulls/7/reviews/99/events -f event=COMMENT",
            json.dumps({"id": 99, "html_url": REVIEW_URL}),
        ),
        (
            "gh api --method PATCH repos/o/r/issues/7/comments -f body=x",
            json.dumps({"html_url": COMMENT_URL}),
        ),
        # GET with -f is a query that lists existing comments, not a creation
        (
            "gh api --method GET repos/o/r/issues/7/comments -f per_page=100 --jq '.[].html_url'",
            COMMENT_URL + "\n" + REVIEW_URL + "\n",
        ),
        (
            "gh api -X GET repos/o/r/issues/7/comments -f per_page=1 --jq '.[].html_url'",
            COMMENT_URL + "\n",
        ),
        # a non-gh segment that prints other permalinks beside the post
        ("gh pr comment 7 -b x && cat notes.md", COMMENT_URL + "\n" + REVIEW_URL + "\n"),
        (
            "gh pr comment 7 -b x && grep -h '#issuecomment' journal/*.md",
            COMMENT_URL + "\n" + COMMENT_URL.replace("123456", "1") + "\n",
        ),
        # a failed post beside a reader that prints one foreign permalink
        ("gh pr comment 7 -b x; cat notes.md", "HTTP 403\n" + REVIEW_URL + "\n"),
        (
            "gh pr comment 7 -b x; curl -s https://api.github.com/x | jq -r '.[0].html_url'",
            "HTTP 403\n" + REVIEW_URL + "\n",
        ),
        ("gh pr comment 7 -b x; head -5 notes.md", "HTTP 403\n" + REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x && tail journal/today.md", "HTTP 403\n" + REVIEW_URL + "\n"),
        # one foreign permalink: the command gate, not the multi-URL rule, must reject
        (
            "gh pr comment 7 -b x; gh api repos/o/r/pulls/7/comments --jq '.[0].html_url'",
            "HTTP 403\n" + REVIEW_URL + "\n",
        ),
        ("gh pr comment 7 -b x; gh pr view 7 --comments", "HTTP 403\n" + REVIEW_URL + "\n"),
        # -R/--repo is persistent on pr/issue, so it can sit between group and verb
        (
            "gh pr comment 7 -b x; gh pr -R o/r view 7 --comments",
            "HTTP 403\n" + REVIEW_URL + "\n",
        ),
        (
            "gh issue comment 7 -b x; gh issue --repo o/r list --json url",
            "HTTP 403\n" + REVIEW_URL + "\n",
        ),
        # a review created without `event` stays PENDING: nothing is published
        (
            "gh api repos/o/r/pulls/7/reviews -f body=x",
            json.dumps({"id": 99, "html_url": REVIEW_URL}),
        ),
        (
            "gh api repos/o/r/pulls/7/reviews -f body=x -f event=PENDING",
            json.dumps({"id": 99, "html_url": REVIEW_URL}),
        ),
        # two creating posts in one command: undercount rather than guess. One
        # permalink only (the second post failed), so the url-count check cannot
        # reject it and only the command gate's `posts == 1` rule can
        ("gh pr comment 7 -b a && gh pr comment 8 -b b", COMMENT_URL + "\n"),
        # a failed post beside something that can still print a foreign permalink
        ("gh pr comment 7 -b x 2>/dev/null; grep '>' notes.md", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; cat notes.md 2>/dev/null", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; cat notes.md >&2", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; cat notes.md > /dev/stderr", REVIEW_URL + "\n"),
        ('gh pr comment 7 -b x; echo "$LAST_URL"', REVIEW_URL + "\n"),
        (f"gh pr comment 7 -b x; echo {REVIEW_URL}", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; coordination work-list", REVIEW_URL + "\n"),
        (
            "gh pr comment 7 -b x; gh api repos/o/r/issues/comments/1 --jq '{body}|.body'",
            REVIEW_URL + "\n",
        ),
        (
            "gh pr comment 7 -b x; gh api repos/o/r/issues/comments/1 --jq '{html_url}'",
            json.dumps({"html_url": REVIEW_URL}),
        ),
        (
            "gh pr comment 7 -b x; gh api repos/o/r/issues/comments/1",
            json.dumps({"html_url": REVIEW_URL}),
        ),
        ("gh pr comment 7 -b x; cat notes.md > /dev/fd/1", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; cat notes.md >/tmp/f >&2", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; cat notes.md > /tmp/f 1>&2", REVIEW_URL + "\n"),
        ('gh pr comment 7 -b x; cat notes.md > "$OUT"', REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; bash -c 'cat notes.md >&2' >/dev/null", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; cat notes.md > '/proc/self/fd/1'", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; bash -c 'cat notes.md 1>/dev/stderr' >/tmp/f", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; python3 show.py >/tmp/f", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; ./tool.sh >/tmp/log", REVIEW_URL + "\n"),
        ('gh pr comment 7 -b x; echo "$(cat notes.md > /dev/stderr)" >/tmp/f', REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; cat notes.md >/tmp/f >& 2", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; cat notes.md >/tmp/f >&/dev/stdout", REVIEW_URL + "\n"),
        ("gh pr comment 7 -b x; cat notes.md >/tmp/f >/dev/stderr", REVIEW_URL + "\n"),
        (
            "gh pr comment 7 -b x; gh api repos/o/r/issues/7/comments "
            "--jq '.[] | {b: .body} | .b, {}'",
            REVIEW_URL + "\n",
        ),
        (
            "gh pr comment 7 -b x; gh api repos/o/r/issues/7/comments --jq '{b: .body} | .b // {}'",
            REVIEW_URL + "\n",
        ),
        # the post's own output is hidden, so the permalink is not from it
        ("gh pr comment 7 -b x > posted.txt; gh pr checks 7", REVIEW_URL + "\n"),
        (
            "gh api repos/o/r/issues/7/comments -f body=x --silent",
            json.dumps({"html_url": COMMENT_URL}),
        ),
        # a write wrapper that is not a recognised creating post
        ("comment-from-stdin.sh o/r 7", COMMENT_URL + "\n"),
    ],
)
def test_ambiguous_or_non_creating_commands_record_nothing(cmd, output):
    assert _posts(extract_signals_cc(_session(cmd, output))) == []


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr comment 7 --repo example/project --body-file - <<'EOF'\nbody\nEOF",
        "gh pr comment 7 --repo example/project -b hi 2>&1 | tail -3",
        "cd /tmp && gh pr comment 7 -b hi",
    ],
)
def test_single_post_in_a_pipeline_or_heredoc_still_counts(cmd):
    assert _posts(extract_signals_cc(_session(cmd, COMMENT_URL + "\n"))) == [COMMENT_URL]


@pytest.mark.parametrize(
    "cmd",
    [
        "cd /repo || exit 1; gh pr comment 7 -b hi",
        # claim, read the thread, write the body, post, release
        'cd /repo || exit 1; A=me; uv run --no-sync coordination work-claim "$A" k --ttl 30 && '
        "gh api repos/o/r/issues/7/comments --jq '.[-1] | {user:.user.login,created_at}'; "
        "cat > /tmp/reply.md <<'EOF'\nDone.\nEOF\n"
        'gh pr comment 7 --body-file /tmp/reply.md 2>&1 | tail -1; echo "rc=$?"; '
        'uv run coordination work-complete "$A" k 2>&1 | tail -1',
        "mkdir -p /tmp/x; if true; then gh pr comment 7 -b hi; fi; rm -f /tmp/x/f",
    ],
)
def test_post_inside_a_compound_of_quiet_commands_counts(cmd):
    output = f"claimed github:o/r#7\n{COMMENT_URL}\nrc=0\n"
    assert _posts(extract_signals_cc(_session(cmd, output))) == [COMMENT_URL]
