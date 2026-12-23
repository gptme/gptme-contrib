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
    names = [{"name": "a-b-v1.2.2.md"}, {"name": "a-b-v1.2.3.md"}]
    _gh(
        monkeypatch,
        {FOLDER: (0, json.dumps(names)), f"{FOLDER}/a-b-v1.2.3.md": (0, COPY)},
    )
    copy = rc.fetch_copy("o/shared:/editorial/releases/", "a/b", "v1.2.3")
    assert copy == rc.parse_copy(COPY)


def test_insert_summary_goes_above_the_first_heading():
    body = "Notes for v1.\n\n**New?** See the README.\n\n# Installation\n\nx\n"
    new = rc.insert_summary(body, " - a")
    assert new.index("New?") < new.index("## Summary") < new.index("# Installation")
    assert rc.has_summary(new) and not rc.has_summary(body)
    assert rc.insert_summary("", " - a") == "## Summary\n\n - a\n\n"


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

    def fake_publish(repo, tag, body, summary):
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


def test_summary_is_added_once_and_alone_does_not_end_the_wait(run):
    only_summary = rc.ReleaseCopy(summary=" - a")
    assert run(only_summary)[1:] == ([], [" - a"])
    assert run(only_summary, 1, "## Summary\n\n - a\n")[1:] == ([], [" - a"])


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


def test_too_long_post_is_not_cut_or_sent(run, capsys):
    long = rc.ReleaseCopy(post="x" * 271)
    assert run(long, 1)[:2] == (1, [])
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
