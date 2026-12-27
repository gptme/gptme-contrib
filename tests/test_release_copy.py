"""The editor's copy for a release: file format, waiting, and the release page."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

TWITTER = Path(__file__).resolve().parent.parent / "scripts" / "twitter"


def _load(name: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, TWITTER / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rc = _load("release_copy")
ra = _load("release_announce")

COPY = """Notes for whoever reads this file.

## Post

ActivityWatch 0.14.4 can hide categories you don't want in your charts.

## Summary

 - Hide a category in the Activity view
 - Faster start
"""


# --- the file -------------------------------------------------------------


def test_parse_copy_reads_the_sections_and_ignores_the_note():
    copy = rc.parse_copy(COPY)
    assert copy.post == (
        "ActivityWatch 0.14.4 can hide categories you don't want in your charts."
    )
    assert copy.summary == "- Hide a category in the Activity view\n - Faster start"
    assert copy.no_post is None
    assert copy.decided


def test_parse_copy_undecided_without_a_post_section():
    assert not rc.parse_copy("## Summary\n\n - x\n").decided
    assert not rc.parse_copy("## Post\n\n## Summary\n\n - x\n").decided


def test_parse_copy_keeps_other_headings_inside_a_section():
    copy = rc.parse_copy("## Summary\r\n\r\n - x\r\n\r\n### Thanks\r\n - @a\r\n")
    assert copy.summary == "- x\n\n### Thanks\n - @a"


@pytest.mark.parametrize(
    "text",
    ["## Post\n\na\n\n## Post\n\nb\n", "## Post\n\na\n\n## No post\n\nb\n"],
)
def test_parse_copy_refuses_contradictions(text):
    with pytest.raises(ValueError):
        rc.parse_copy(text)


@pytest.mark.parametrize(
    "text",
    [
        "## Post\nHello\n\n## Notes\nreviewer: tighten this\n",
        "## Notes\nx\n\n## Post\nHello\n",
        "## Post\nHello\n\n##Summary of the review\nx\n",
    ],
)
def test_parse_copy_refuses_an_unknown_section(text):
    with pytest.raises(ValueError, match="unknown section"):
        rc.parse_copy(text)


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_parse_copy_reads_no_sections_inside_code(fence):
    code = f"{fence}sh\n## install the new CLI\n## Post\npipx install x\n{fence}"
    copy = rc.parse_copy(f"{code}\n\n## Post\n\np\n\n## Summary\n\n{code}\n\n - y\n")
    assert (copy.post, copy.summary) == ("p", f"{code}\n\n - y")


def test_parse_copy_refuses_an_open_code_block():
    # GitHub renders the rest of the file as code, so the summary would be posted.
    with pytest.raises(ValueError, match="code block is not closed"):
        rc.parse_copy("## Post\n\np\n\n```\nx\n\n## Summary\n\n - y\n")


def test_parse_copy_reads_section_names_in_any_case():
    copy = rc.parse_copy("## SUMMARY\n\n- x\n\n## No Post\n\nfour small fixes\n")
    assert copy == rc.ReleaseCopy(summary="- x", no_post="four small fixes")
    with pytest.raises(ValueError, match="twice"):
        rc.parse_copy("## Post\n\na\n\n## post\n\nb\n")


def test_parse_copy_never_publishes_comments():
    copy = rc.parse_copy("## Post\nHello <!-- too\n## Notes\nlong? -->\n")
    assert copy == rc.ReleaseCopy(post="Hello")
    assert not rc.parse_copy("## Post\n<!-- to do -->\n").decided
    with pytest.raises(ValueError, match="not closed"):
        rc.parse_copy("## Post\nHello\n<!-- note\n")


def _gh(monkeypatch, answers: dict[str, tuple[int, str]]):
    """Answer ``gh api PATH`` from a dict; anything else is a 404."""

    def fake_run(cmd, **kw):
        assert cmd[:2] == ["gh", "api"]
        code, out = answers.get(cmd[2], (1, "gh: Not Found (HTTP 404)"))
        return subprocess.CompletedProcess(
            cmd, code, stdout=out if code == 0 else "", stderr="" if code == 0 else out
        )

    monkeypatch.setattr(rc.subprocess, "run", fake_run)


FOLDER = "repos/o/shared/contents/editorial/releases"


def test_fetch_copy_tells_not_written_from_not_readable(monkeypatch):
    _gh(monkeypatch, {FOLDER: (0, json.dumps([{"name": "README.md"}]))})
    assert rc.fetch_copy("o/shared:editorial/releases", "a/b", "v1.2.3") is None
    _gh(monkeypatch, {})
    with pytest.raises(rc.CopyUnavailable, match="404"):
        rc.fetch_copy("o/shared:editorial/releases", "a/b", "v1.2.3")


def test_fetch_copy_reads_the_file_of_this_release(monkeypatch):
    # The folder isn't listed: GitHub cuts a listing off at 1,000 files.
    _gh(monkeypatch, {f"{FOLDER}/a-b-v1.2.3.md": (0, COPY)})
    copy = rc.fetch_copy("o/shared:/editorial/releases/", "a/b", "v1.2.3")
    assert copy == rc.parse_copy(COPY)


def test_fetch_copy_reports_an_unusable_file(monkeypatch):
    text = "## Post\nHello\n\n## Notes\nx\n"
    _gh(monkeypatch, {f"{FOLDER}/a-b-v1.2.3.md": (0, text)})
    with pytest.raises(rc.CopyUnavailable, match="unknown section '## Notes'"):
        rc.fetch_copy("o/shared:editorial/releases", "a/b", "v1.2.3")


def test_fetch_copy_passes_on_other_errors(monkeypatch):
    _gh(
        monkeypatch,
        {FOLDER: (0, "[]"), f"{FOLDER}/a-b-v1.2.3.md": (1, "gh: HTTP 502")},
    )
    with pytest.raises(rc.CopyUnavailable, match="502"):
        rc.fetch_copy("o/shared:editorial/releases", "a/b", "v1.2.3")


PICTURE = "![The Filters menu (open) [new]](a-b-v1.2.3.png)"


def test_fetch_picture_saves_the_file_beside_the_text(monkeypatch, tmp_path):
    def fake_run(cmd, **kw):
        assert cmd[2] == f"{FOLDER}/a-b-v1.2.3.png" and not kw["text"]
        return subprocess.CompletedProcess(cmd, 0, stdout=b"\x89PNG", stderr=b"")

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    copy = rc.parse_copy(f"{COPY}\n\n## Picture\n\n{PICTURE}\n")
    path, alt = rc.fetch_picture("o/shared:editorial/releases", copy.picture, tmp_path)
    assert path == tmp_path / "a-b-v1.2.3.png" and path.read_bytes() == b"\x89PNG"
    assert alt == "The Filters menu (open) [new]"


@pytest.mark.parametrize(
    "section",
    [
        "a.png",
        "![](a.png)",
        "![x](../a.png)",
        "![x](pictures/a.png)",
        "![x](..)",
        "![x](https://example.com/a.png)",
        f"{PICTURE}\n\nand a sentence",
        "![Before](a.png) and ![After](b.png)",
    ],
)
def test_fetch_picture_takes_one_picture_beside_the_text(section, tmp_path):
    with pytest.raises(rc.CopyUnavailable, match="must be one line"):
        rc.fetch_picture("o/shared:editorial/releases", section, tmp_path)


def test_fetch_picture_reports_a_missing_file(monkeypatch, tmp_path):
    def not_found(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, b"", b"gh: Not Found (HTTP 404)")

    monkeypatch.setattr(rc.subprocess, "run", not_found)
    with pytest.raises(rc.CopyUnavailable, match="404"):
        rc.fetch_picture("o/shared:editorial/releases", PICTURE, tmp_path)


def test_insert_summary_goes_above_the_first_heading():
    body = "Notes for v1.\n\n**New?** See the README.\n\n# Installation\n\nx\n"
    new = rc.insert_summary(body, " - a")
    assert new.index("New?") < new.index("## Summary") < new.index("# Installation")
    assert rc.has_summary(new) and not rc.has_summary(body)
    assert rc.insert_summary("", " - a") == "## Summary\n\n - a\n\n"


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_insert_summary_ignores_headings_inside_code(fence):
    code = f"{fence}sh\n# install\n## Summary\npip install x\n{fence}\n"
    body = f"Notes\n\n{code}\n## Changes\n"
    assert not rc.has_summary(body)
    new = rc.insert_summary(body, " - a")
    assert new == f"Notes\n\n{code}\n## Summary\n\n - a\n\n## Changes\n"
    assert rc.has_summary(new)
    crlf = body.replace("\n", "\r\n")
    assert rc.insert_summary(crlf, " - a").index("## Summary\n\n") > crlf.index("pip")
    assert rc.insert_summary(code, " - a") == f"{code}\n## Summary\n\n - a\n\n"


def test_publish_summary_edits_the_page_as_it_is_now(monkeypatch):
    page = {"body": "Notes.\n\n# Installation\n"}
    edits: list[str] = []

    def fake_run(cmd, **kw):
        if cmd[2] == "view":
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(page))
        edits.append(kw["input"])
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    assert rc.publish_summary("a/b", "v1", " - a") == (True, "")
    assert edits == ["Notes.\n\n## Summary\n\n - a\n\n# Installation\n"]
    page["body"] = "## Summary\n\n - somebody was faster\n"
    assert rc.publish_summary("a/b", "v1", " - a")[0] and len(edits) == 1


def test_publish_summary_reports_a_refusal(monkeypatch):
    def refuse(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd, stderr="HTTP 403")

    monkeypatch.setattr(rc.subprocess, "run", refuse)
    assert rc.publish_summary("a/b", "v1", " - a") == (False, "HTTP 403")


@pytest.mark.parametrize(
    "stderr, refused",
    [
        ("HTTP 404: Not Found (https://api.github.com/repos/a/b/releases/1)", True),
        ("HTTP 403: Resource not accessible by personal access token", True),
        ("HTTP 403: API rate limit exceeded for user ID 1.", False),
        ("HTTP 502", False),
    ],
)
def test_publish_summary_tells_no_write_access_from_a_bad_moment(
    monkeypatch, stderr, refused
):
    def fake_run(cmd, **kw):
        if "edit" in cmd:
            raise subprocess.CalledProcessError(1, cmd, stderr=stderr)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"body": ""}), "")

    monkeypatch.setattr(rc.subprocess, "run", fake_run)
    if refused:
        with pytest.raises(rc.SummaryRefused, match=stderr[:8]):
            rc.publish_summary("a/b", "v1", " - a")
    else:
        assert rc.publish_summary("a/b", "v1", " - a") == (False, stderr)


# --- the announcer --------------------------------------------------------


@pytest.fixture
def run(monkeypatch, tmp_path):
    """Run the announcer against one release; returns (exit code, posts, page edits)."""
    posts: list[str] = []
    pages: list[str] = []
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "state.json")

    def fake_post(args, account=None):
        posts.append(args[1])
        return True, str(len(posts)), ""

    monkeypatch.setattr(ra, "_post", fake_post)

    def fake_publish(repo, tag, summary):
        pages.append(summary)
        return True, ""

    monkeypatch.setattr(ra, "publish_summary", fake_publish)

    def _run(copy, hours_old: float = 1, body: str = "# Installation\n", *extra: str):
        monkeypatch.setattr(
            ra,
            "latest_release",
            lambda repo, tag: {
                "tagName": "v1.2.3",
                "isPrerelease": False,
                "body": body,
                "url": "https://example/rel",
                "publishedAt": (
                    datetime.now(timezone.utc) - timedelta(hours=hours_old)
                ).isoformat(),
            },
        )

        def fake_fetch(source, repo, tag):
            if isinstance(copy, Exception):
                raise copy
            return copy

        monkeypatch.setattr(ra, "fetch_copy", fake_fetch)
        argv = ["release_announce.py", "--repo", "a/b", "--skip-quote"]
        argv += ["--copy-from", "o/shared:editorial/releases", *extra]
        monkeypatch.setattr(sys, "argv", argv)
        return ra.main(), posts, pages

    return _run


def _record():
    return ra.load_state().get("a/b#v1.2.3", {})


def test_new_release_waits_for_the_editor(run, capsys):
    code, posts, _ = run(None)
    assert (code, posts, _record()) == (0, [], {})
    assert "waiting for the editor until" in capsys.readouterr().out


def test_wait_ends_and_the_default_goes_out(run):
    code, posts, _ = run(None, 6.1)
    assert code == 0
    assert posts == [
        ra.compose_announcement("v1.2.3", "", "a/b"),
        "https://example/rel",
    ]
    assert _record()["copy"] == "default"


def test_editor_copy_goes_out_verbatim_without_waiting(run):
    code, posts, pages = run(rc.parse_copy(COPY), 0.1)
    assert code == 0
    assert posts == [rc.parse_copy(COPY).post, "https://example/rel"]
    assert pages == [rc.parse_copy(COPY).summary]
    assert _record()["copy"] == "editor" and _record()["announced_at"]


def test_a_link_in_the_post_is_not_repeated(run, monkeypatch, capsys):
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    messages: list[str] = []

    def fake_discord(channel, text):
        messages.append(text)
        return True, "5", None

    monkeypatch.setattr(ra, "_post_discord", fake_discord)
    copy = rc.ReleaseCopy(post="New: x.\n\nhttps://example/rel")
    assert run(copy, 1, "", "--dry-run")[:2] == (0, [])
    assert "link reply" not in capsys.readouterr().out
    for _ in range(2):  # the second run finds everything done
        code, posts, _pages = run(copy, 1, "", "--discord-channel", "1")
        assert (code, posts, messages) == (0, [copy.post], [copy.post])
    assert _record()["link_reply_id"] is None
    assert _record()["link_reply_skip_reason"] == "the post has the link"
    assert _record()["announced_at"]


def test_a_reply_left_unclear_by_an_older_version_stays_unclear(run):
    post = "New: x.\n\nhttps://example/rel"
    pending = {"org_tweet_id": "7", "text": post, "link_reply_pending_at": "2026-01-01"}
    ra.save_state({"a/b#v1.2.3": pending})
    assert run(rc.ReleaseCopy(post=post))[:2] == (1, [])
    assert "link_reply_id" not in _record()


def test_summary_is_added_once_and_alone_does_not_end_the_wait(run):
    only_summary = rc.ReleaseCopy(summary=" - a")
    assert run(only_summary)[1:] == ([], [" - a"])
    assert run(only_summary, 1, "## Summary\n\n - a\n")[1:] == ([], [" - a"])


def test_a_summary_somebody_else_wrote_stays_and_is_reported(run, capsys):
    copy = rc.ReleaseCopy(summary=" - a")
    assert run(copy, 1, "## Summary\r\n\r\n - theirs\r\n")[2] == []
    assert "has a summary already" in capsys.readouterr().out
    # Ours, published earlier: nothing to say.
    assert run(copy, 1, "## Summary\r\n\r\n - a\r\n")[2] == []
    assert "has a summary already" not in capsys.readouterr().out


def test_a_summary_inside_a_changelog_is_not_the_page_summary(run):
    body = "# Changes\n\n### Summary\n- feat: x\n"
    assert run(rc.ReleaseCopy(summary=" - a"), 1, body)[2] == [" - a"]


def test_late_summary_still_reaches_the_page(run):
    run(None, 7)
    _, posts, pages = run(rc.parse_copy(COPY), 9)
    assert len(posts) == 2 and pages == [rc.parse_copy(COPY).summary]


def test_editor_can_decide_against_a_post(run, capsys):
    code, posts, _ = run(rc.ReleaseCopy(no_post="Four small fixes, nothing to tell"))
    assert (code, posts) == (0, [])
    assert _record()["copy"] == "none"
    # Final: neither the deadline nor a vanished file brings the default back.
    assert run(None, 30)[:2] == (0, [])
    assert "nothing to tell" in capsys.readouterr().out


@pytest.mark.parametrize("decided_before", [True, False])
def test_force_overrides_the_editor(run, decided_before):
    no_post = rc.ReleaseCopy(no_post="reason")
    if decided_before:
        run(no_post)
    assert len(run(no_post, 1, "", "--force")[1]) == 2


def test_unreadable_folder_is_reported_and_never_blocks_for_good(run, capsys):
    broken = rc.CopyUnavailable("gh api x: HTTP 404")
    assert run(broken, 1)[:2] == (1, [])
    code, posts, _ = run(broken, 7)
    assert code == 1 and len(posts) == 2
    assert "editor's copy unusable" in capsys.readouterr().err


def test_trouble_with_the_copy_alarms_once_not_for_two_weeks(run):
    broken = rc.CopyUnavailable("gh api x: HTTP 404")
    assert run(broken, 7)[0] == 1  # the run that announces
    assert run(broken, 8)[0] == 0  # announced, and the trouble is known


def test_rate_limit_after_the_announcement_is_not_news(run):
    limited = rc.RateLimited("gh api x: gh: API rate limit exceeded (HTTP 403)")
    assert run(limited, 9)[0] == 1  # not announced yet: the editor's text was lost
    assert run(None, 9)[0] == 0
    assert run(limited, 9)[0] == 0  # announced: a blip, not a broken file
    broken = rc.CopyUnavailable("gh api x: HTTP 404")
    assert run(broken, 10)[0] == 1
    assert run(limited, 11)[0] == 0
    assert run(broken, 12)[0] == 0  # the blip did not forget that this is known


def test_rate_limit_at_the_deadline_does_not_lose_the_editors_text(run):
    limited = rc.RateLimited("gh api x: gh: API rate limit exceeded (HTTP 403)")
    assert run(limited, 6.5)[:2] == (1, [])
    code, posts, _ = run(rc.ReleaseCopy(post="The editor's words."), 7)
    assert code == 0 and posts[0].startswith("The editor's words.")


def test_rate_limit_never_holds_a_release_for_good(run):
    limited = rc.RateLimited("gh api x: gh: API rate limit exceeded (HTTP 403)")
    assert run(limited, 7.9)[1] == []
    assert len(run(limited, 8.1)[1]) == 2  # the default line, and the link


def test_only_githubs_answer_counts_as_a_rate_limit(monkeypatch):
    name = "a-b-v1.md"
    limit = "gh: API rate limit exceeded for user ID 1. (HTTP 403)"
    _gh(monkeypatch, {f"{FOLDER}/{name}": (1, limit)})
    with pytest.raises(rc.RateLimited):
        rc.fetch_copy("o/shared:editorial/releases", "a/b", "v1")
    # The editor's own words about rate limits are a broken file, not a refusal.
    _gh(monkeypatch, {f"{FOLDER}/{name}": (0, "## Rate limits\n\nx\n")})
    with pytest.raises(rc.CopyUnavailable) as caught:
        rc.fetch_copy("o/shared:editorial/releases", "a/b", "v1")
    assert not isinstance(caught.value, rc.RateLimited)


def test_a_late_summary_that_fails_alarms_once_each_time_it_starts(run, monkeypatch):
    late = rc.ReleaseCopy(summary=" - a")
    assert run(None, 7)[0] == 0
    works = ra.publish_summary
    monkeypatch.setattr(ra, "publish_summary", lambda *a: (False, "HTTP 403"))
    assert [run(late, hours)[0] for hours in (9, 10, 11)] == [1, 0, 0]
    monkeypatch.setattr(ra, "publish_summary", works)
    assert run(late, 12)[0] == 0
    assert _record()["copy_trouble"] == []
    monkeypatch.setattr(ra, "publish_summary", lambda *a: (False, "HTTP 403"))
    assert run(late, 13)[0] == 1


def test_a_second_kind_of_trouble_alarms_too(run, monkeypatch):
    long = rc.ReleaseCopy(post="x" * 271, summary=" - a")
    assert run(long, 7)[0] == 1
    assert run(long, 8)[0] == 0
    monkeypatch.setattr(ra, "publish_summary", lambda *a: (False, "HTTP 403"))
    assert [run(long, hours)[0] for hours in (9, 10)] == [1, 0]


def test_alternating_kinds_of_trouble_alarm_once_each(run, monkeypatch):
    late = rc.ReleaseCopy(summary=" - a")
    broken = rc.CopyUnavailable("gh api x: HTTP 502")
    assert run(None, 7)[0] == 0
    monkeypatch.setattr(ra, "publish_summary", lambda *a: (False, "HTTP 502"))
    copies = [late, broken, late, broken, late]
    assert [run(copy, 9)[0] for copy in copies] == [1, 1, 0, 0, 0]


def test_a_refused_summary_is_reported_once_and_not_tried_again(
    run, monkeypatch, capsys
):
    late = rc.ReleaseCopy(summary=" - a")
    tries = []

    def refuse(*args):
        tries.append(args)
        raise rc.SummaryRefused("HTTP 404: Not Found")

    monkeypatch.setattr(ra, "publish_summary", refuse)
    # The refusal comes while the release still waits for its post.
    assert [run(late, hours)[0] for hours in (1, 2)] == [1, 0]
    code, posts, _ = run(late, 7)
    assert code == 0 and len(posts) == 2 and len(tries) == 1
    assert _record()["summary_refused"] == "HTTP 404: Not Found"
    assert "refused: HTTP 404: Not Found" in capsys.readouterr().out


def test_until_the_release_is_announced_trouble_fails_every_run(run):
    broken = rc.CopyUnavailable("gh api x: HTTP 404")
    assert [run(broken, 1)[0] for _ in range(2)] == [1, 1]
    discord = ["--skip-x", "--discord-channel", "1"]
    assert [run(broken, 1, "", *discord)[0] for _ in range(2)] == [1, 1]


def test_a_finished_discord_only_release_alarms_once(run, monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    ra.save_state({"a/b#v1.2.3": {"discord_1_id": "5"}})
    broken = rc.CopyUnavailable("gh api x: HTTP 404")
    discord = ["--skip-x", "--discord-channel", "1"]
    assert [run(broken, 7, "", *discord)[0] for _ in range(3)] == [1, 0, 0]


def test_a_failed_post_fails_the_run(run, monkeypatch):
    monkeypatch.setattr(ra, "_post", lambda args, account=None: (False, None, "down"))
    assert run(rc.parse_copy(COPY))[0] == 1


@pytest.fixture
def x_refuses_after_discord(run, monkeypatch):
    """Run once: Discord takes the editor's post, X rejects it. Then X works again."""
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    messages: list[str] = []

    def fake_discord(channel, text):
        messages.append(text)
        return True, "5", None

    monkeypatch.setattr(ra, "_post_discord", fake_discord)
    works = ra._post
    refusal = (False, None, "HTTP 403: spend cap reached")
    monkeypatch.setattr(ra, "_is_post_never_created", lambda out: "spend cap" in out)
    monkeypatch.setattr(ra, "_post", lambda args, account=None: refusal)
    assert run(rc.parse_copy(COPY), 1, "", "--discord-channel", "1")[0] == 1
    monkeypatch.setattr(ra, "_post", works)
    return messages


@pytest.mark.parametrize(
    "later",
    [None, rc.CopyUnavailable("HTTP 502"), rc.ReleaseCopy(post="Rewritten since")],
)
def test_every_channel_gets_the_words_the_first_one_got(
    run, x_refuses_after_discord, later
):
    post = rc.parse_copy(COPY).post
    _, posts, _ = run(later, 2, "", "--discord-channel", "1")
    assert x_refuses_after_discord == [f"{post}\n\nhttps://example/rel"]
    assert posts == [post, "https://example/rel"]
    assert _record()["copy"] == "editor"


def test_a_release_announced_by_an_older_version_stays_as_recorded(run, monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    old = {"org_tweet_id": "7", "discord_1_id": "5", "announced_at": "2026-01-01"}
    ra.save_state({"a/b#v1.2.3": dict(old)})
    assert run(rc.parse_copy(COPY), 9, "", "--discord-channel", "1")[:2] == (0, [])
    assert _record() == old


def test_until_a_channel_has_it_the_text_can_still_change(run, monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setattr(ra, "_post_discord", lambda *a: (False, None, 429))
    works = ra._post
    monkeypatch.setattr(ra, "_is_post_never_created", lambda out: True)
    monkeypatch.setattr(ra, "_post", lambda args, account=None: (False, None, "403"))
    assert run(None, 7, "", "--discord-channel", "1")[0] == 1
    monkeypatch.setattr(ra, "_post", works)
    late = rc.ReleaseCopy(post="Late, but in time")
    assert run(late, 8, "", "--discord-channel", "1")[1][0] == "Late, but in time"
    assert _record()["copy"] == "editor"


def test_too_long_post_is_not_cut_or_sent(run, capsys):
    long = rc.ReleaseCopy(post="x" * 271)
    assert run(long, 1)[:2] == (1, [])
    assert "too long (271 of 270)" in capsys.readouterr().err
    # The default goes out after the wait, and that run fails too.
    code, posts, _ = run(long, 7)
    assert code == 1 and posts[0] == ra.compose_announcement("v1.2.3", "", "a/b")
    assert "too long (271 of 270)" in capsys.readouterr().err


def test_announcing_by_hand_does_not_wait(run):
    assert len(run(None, 1, "", "--tag", "v1.2.3")[1]) == 2


def test_a_started_announcement_is_finished_without_waiting(run, tmp_path):
    ra.save_state({"a/b#v1.2.3": {"org_tweet_id": "77"}})
    code, posts, _ = run(None, 1)
    assert code == 0 and posts == ["https://example/rel"]


def test_dry_run_changes_nothing(run, capsys):
    code, posts, pages = run(rc.parse_copy(COPY), 1, "", "--dry-run")
    assert (code, posts, pages, _record()) == (0, [], [], {})
    out = capsys.readouterr().out
    assert "hide categories" in out and "summary for the release page" in out


# --- the picture ----------------------------------------------------------


@pytest.fixture
def run_picture(run, monkeypatch):
    """Like ``run``, for a post with a picture; returns (exit code, twitter.py's calls)."""
    copy = rc.ReleaseCopy(post="Hide categories.", picture=PICTURE)

    def _run(output="", picture=None, *extra):
        calls = []

        def fake_picture(source, section, target):
            if isinstance(picture, Exception):
                raise picture
            return target / "a.png", "-- a menu"

        def fake_post(args, account=None):
            calls.append(args)
            return True, str(len(calls)), output

        monkeypatch.setattr(ra, "fetch_picture", fake_picture)
        monkeypatch.setattr(ra, "_post", fake_post)
        return run(copy, 1, "", *extra)[0], calls

    return _run


def test_picture_goes_with_the_post_and_only_with_it(run_picture):
    code, (post, link) = run_picture()
    assert code == 0 and post[:2] == ["post", "Hide categories."]
    assert post[2].startswith("--media=") and post[2].endswith("/a.png")
    assert post[3:] == ["--alt=-- a menu", "--media-optional"]
    assert link == ["post", "https://example/rel", "--reply-to", "1"]
    assert _record()["picture"] == "posted"


def test_post_goes_out_without_a_picture_that_cannot_be_read(run_picture, capsys):
    code, calls = run_picture(picture=rc.CopyUnavailable("a.png: HTTP 404"))
    assert code == 0 and calls[0] == ["post", "Hide categories."]
    assert _record()["picture"] == "left out: a.png: HTTP 404"
    assert "without its picture: a.png: HTTP 404" in capsys.readouterr().err


def test_a_picture_twitter_py_left_out_is_reported(run_picture, capsys):
    run_picture("Left out the picture: X answered 403\nTweet ID: 1\n")
    assert _record()["picture"] == "left out: X answered 403"
    assert "without its picture: X answered 403" in capsys.readouterr().err


def test_picture_never_goes_out_with_other_words(run, run_picture, tmp_path):
    record = {"text": "The words Discord got", "discord_1_id": "5"}
    (tmp_path / "state.json").write_text(json.dumps({"a/b#v1.2.3": record}))
    assert run_picture()[1][0] == ["post", "The words Discord got"]
    assert "picture" not in _record()


def test_dry_run_shows_the_picture(run_picture, capsys):
    assert run_picture("", None, "--dry-run") == (0, [])
    assert "/a.png --alt=-- a menu" in capsys.readouterr().out


def test_a_failure_with_the_picture_left_out_still_looks_unclear():
    """The reason must not read as "X refused the post", or a retry could post twice."""
    out = "Left out the picture: X refused the post with it: 400 Bad Request\n"
    assert not ra._is_post_never_created(out + "requests.exceptions.ReadTimeout")
