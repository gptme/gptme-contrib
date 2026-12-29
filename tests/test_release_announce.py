"""Tests for scripts/twitter/release_announce.py (compose + state logic)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "release_announce", REPO_ROOT / "scripts" / "twitter" / "release_announce.py"
)
assert _spec and _spec.loader
ra = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("release_announce", ra)
_spec.loader.exec_module(ra)


def _fresh_published_at() -> str:
    from datetime import datetime, timedelta, timezone

    return (
        (datetime.now(timezone.utc) - timedelta(days=1))
        .isoformat()
        .replace("+00:00", "Z")
    )


NOTES = """## What's Changed
* feat(cli): add `gptme explain` for offline concept answers by @Bob in https://github.com/gptme/gptme/pull/3542
* feat(tools): add read-only audit preset by @Bob in #3543
* fix(grok-subscription): enable native tools API and add grok-4.6 by @TimeToBuildBob in #3571
* feat(autocompact): add keep_head to protect task context from compaction (#3567)
* chore: bump version to 0.33.0
* feat(prompts): end responses with a concrete next step by @x in #3559
* feat(webui): add trajectory copy commands by @y in #3491
* feat(review): artifact mode + structured handoff for review-watch (#3442) by @z in #3449

**Full Changelog**: https://github.com/gptme/gptme/compare/v0.32.1...v0.33.0
"""


def test_extract_features_strips_attribution_and_caps():
    feats = ra.extract_features(NOTES)
    assert len(feats) == 5
    assert feats[0] == "add `gptme explain` for offline concept answers"
    assert feats[1] == "add read-only audit preset"
    # fixes and chores are not features
    assert not any("grok-subscription" in f or "bump version" in f for f in feats)
    # no PR refs / authors leak through
    assert not any("#" in f or "@" in f or "http" in f for f in feats)


def test_extract_features_strips_mid_description_pr_ref():
    notes = "* feat(review): structured handoff (#3442) by @z in #3449"
    assert ra.extract_features(notes) == ["structured handoff"]


def test_extract_features_strips_standalone_trailing_author():
    notes = "* feat(cache): improve caching by @alice"
    assert ra.extract_features(notes) == ["improve caching"]


def test_extract_features_strips_multiple_trailing_authors():
    notes = "* feat(cache): improve caching by @alice and @bob (#100)"
    assert ra.extract_features(notes) == ["improve caching"]


def test_extract_features_preserves_description_url():
    notes = "* feat(docs): add guide at https://example.com/guide"
    assert ra.extract_features(notes) == ["add guide at https://example.com/guide"]


def test_extract_features_strips_github_pr_url():
    notes = "* feat(docs): add guide in https://github.com/gptme/gptme/pull/123"
    assert ra.extract_features(notes) == ["add guide"]


def test_extract_features_strips_author_with_trailing_period():
    # Trailing punctuation after author handle must not block stripping.
    notes = "* feat(cache): improve caching by @alice."
    assert ra.extract_features(notes) == ["improve caching"]


def test_extract_features_strips_author_with_trailing_comma():
    notes = "* feat(cache): improve caching by @alice,"
    assert ra.extract_features(notes) == ["improve caching"]


def test_extract_features_strips_git_cliff_markdown_links():
    # git-cliff renders PR and commit refs as markdown links, which X would post
    # literally. Seen on the real v0.36.0 release body.
    notes = (
        "* feat(models): add OpenCode Go DeepSeek support "
        "([#4516](https://github.com/gptme/gptme/issues/4516)) "
        "([`46a43eb40`](https://github.com/gptme/gptme/commit/46a43eb40c8b515fa6db9259ae11f974e5e3b416))"
    )
    assert ra.extract_features(notes) == ["add OpenCode Go DeepSeek support"]


def test_extract_features_keeps_unrelated_parenthetical_links():
    # Only PR-number and commit-sha links are stripped; other link text is left alone.
    notes = "* feat(docs): add guide ([see docs](https://example.com/guide))"
    assert ra.extract_features(notes) == [
        "add guide ([see docs](https://example.com/guide))"
    ]


def test_extract_features_strips_github_pr_url_in_parens():
    # URL wrapped in parentheses must still be stripped.
    notes = "* feat(docs): add guide (https://github.com/gptme/gptme/pull/123)"
    assert ra.extract_features(notes) == ["add guide"]


def test_extract_features_strips_github_pr_url_with_trailing_period():
    # A trailing period after the URL must not prevent stripping.
    notes = "* feat(docs): add guide in https://github.com/gptme/gptme/pull/123."
    assert ra.extract_features(notes) == ["add guide"]


def test_post_places_double_dash_before_tweet_text(monkeypatch):
    # Tweet text starting with '-' must not be parsed as a CLI option.
    # _post must insert '--' before the text so Click treats it as positional.
    captured: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "Tweet ID: 42", "")

    monkeypatch.setattr(ra, "_run", fake_run)
    ok, tid, _ = ra._post(["post", "-f, --force option-like text"])
    assert ok
    assert tid == "42"
    cmd = captured[0]
    assert "--" in cmd
    dash_idx = cmd.index("--")
    text_idx = cmd.index("-f, --force option-like text")
    assert dash_idx < text_idx, "'--' must precede the tweet text"


def test_compose_fits_and_headlines():
    text = ra.compose_announcement("v0.33.0", NOTES, "gptme/gptme")
    assert text.startswith("gptme v0.33.0 is out")
    assert len(text) <= ra.MAX_TWEET
    assert "Release notes in the reply." in text
    assert "—" not in text, "em dash bullets render wide and read as an AI tell"


def test_bullet_emoji_matches_vibe_and_has_default():
    assert ra.bullet_emoji("add OAuth token refresh") == "🔒"
    assert ra.bullet_emoji("faster startup via cache") == "⚡"
    assert ra.bullet_emoji("add Android sync") == "📱"
    assert ra.bullet_emoji("something entirely unrelated") == "✨"


def test_compose_items_use_emoji_not_dashes():
    body = "* feat: add MCP plugin support\n* feat: speed up cache\n"
    text = ra.compose_announcement("v1.0.0", body, "gptme/gptme")
    assert "Release notes in the reply." in text
    assert "MCP plugin support" not in text
    assert "—" not in text and "–" not in text


@pytest.mark.parametrize("topic", ["ui", "cli"])
def test_emoji_bullets_preserve_features_at_character_limit(topic):
    features = [f"improve {topic} {i}" for i in range(5)]
    header = "gptme v1.0.0 is out 🎉"
    old_text = header + "\n\n" + "\n".join(f"— {f}" for f in features)
    features[-1] += "x" * (ra.MAX_TWEET - len(old_text))
    body = "\n".join(f"* feat: {f}" for f in features)

    text = ra.compose_announcement("v1.0.0", body, "gptme/gptme")

    assert len(text) <= ra.MAX_TWEET
    assert not any(feature in text for feature in features)
    assert "—" not in text


def test_compose_without_feats_falls_back():
    text = ra.compose_announcement("v0.33.0", "* fix: only fixes\n", "gptme/gptme")
    assert "Release notes in the reply" in text


def test_quote_text_uses_repository_name():
    assert ra.compose_quote("v1.2.3", "owner/widget").startswith("widget v1.2.3 is out")


def test_stable_tag_gate():
    assert ra.STABLE_TAG_RE.match("v0.33.0")
    assert not ra.STABLE_TAG_RE.match("v0.32.2.dev20260817")


def test_state_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "state" / "ra.json")
    assert ra.load_state() == {}
    ra.save_state({"gptme/gptme#v0.33.0": {"org_tweet_id": "1"}})
    assert ra.load_state()["gptme/gptme#v0.33.0"]["org_tweet_id"] == "1"
    # corrupt file -> empty dict, not crash
    ra.STATE_FILE.write_text("{broken")
    assert ra.load_state() == {}


def test_latest_release_handles_invalid_json(monkeypatch, capsys):
    monkeypatch.setattr(
        ra,
        "_run",
        lambda cmd: subprocess.CompletedProcess(cmd, 0, "not json", ""),
    )

    assert ra.latest_release("gptme/gptme", None) is None
    assert "returned invalid JSON" in capsys.readouterr().err


def test_post_ignores_tweet_id_substring_in_body(monkeypatch):
    """Tweet text containing 'Tweet ID: N' must not steal the created id."""

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="Posted tweet: see Tweet ID: 999 in the notes\nTweet ID: 42\n",
            stderr="",
        )

    monkeypatch.setattr(ra, "_run", fake_run)
    assert ra._post(["post", "hello"])[:2] == (True, "42")


def test_post_distinguishes_failure_from_success_without_id(monkeypatch):
    monkeypatch.setattr(
        ra,
        "_run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, "", "failed"),
    )
    assert ra._post(["post", "hello"])[:2] == (False, None)

    monkeypatch.setattr(
        ra,
        "_run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "posted", ""),
    )
    assert ra._post(["post", "hello"])[:2] == (True, None)


def test_main_skips_prerelease(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.1.dev20260820",
            "isPrerelease": True,
            "body": "",
            "url": "u",
            "publishedAt": _fresh_published_at(),
        },
    )
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    assert ra.main() == 0
    assert "prerelease" in capsys.readouterr().out


def test_main_posts_org_reply_and_quote(monkeypatch, tmp_path):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    calls: list[tuple] = []

    def fake_post(args, account=None):
        calls.append((account, args))
        return True, str(100 + len(calls)), ""

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    assert ra.main() == 0

    assert calls[0][0] == "gptmeorg" and calls[0][1][0] == "post"
    assert calls[1][0] == "gptmeorg" and calls[1][1][1].endswith("v0.33.0")
    assert calls[1][1][2] == "--reply-to" and calls[1][1][3] == "101"
    # Bob's quote from the default account
    assert calls[2][0] is None and calls[2][1][2] == "--quote"
    assert calls[2][1][3] == "101"

    state = json.loads((tmp_path / "ra.json").read_text())
    rec = state["gptme/gptme#v0.33.0"]
    assert rec["org_tweet_id"] == "101" and rec["bob_quote_id"] == "103"

    # Second run: dedupe, no more posts
    n = len(calls)
    assert ra.main() == 0
    assert len(calls) == n


def test_main_resumes_after_link_reply_failure(monkeypatch, tmp_path):
    """A failed link_reply leaves the pending marker; the next run refuses retry."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    calls: list[tuple] = []
    results = iter([(True, "101", ""), (False, None, "boom")])

    def fake_post(args, account=None):
        calls.append((account, args))
        return next(results)

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    # First run: org tweet succeeds, link reply fails.
    assert ra.main() == 1
    partial = json.loads(ra.STATE_FILE.read_text())["gptme/gptme#v0.33.0"]
    assert partial["org_tweet_id"] == "101"
    # Pending marker must survive so the next run refuses blind retry.
    assert "link_reply_pending_at" in partial
    assert len(calls) == 2

    # Second run: link_reply_pending_at blocks retry to avoid duplicate tweet.
    assert ra.main() == 1
    assert len(calls) == 2  # no new _post calls


def test_main_resumes_after_quote_failure(monkeypatch, tmp_path):
    """A failed quote-tweet leaves the pending marker; the next run refuses retry."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    calls: list[tuple] = []
    results = iter([(True, "101", ""), (True, "102", ""), (False, None, "boom")])

    def fake_post(args, account=None):
        calls.append((account, args))
        return next(results)

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    # First run: org tweet and link reply succeed, quote fails.
    assert ra.main() == 1
    partial = json.loads(ra.STATE_FILE.read_text())["gptme/gptme#v0.33.0"]
    assert partial["org_tweet_id"] == "101"
    assert partial["link_reply_id"] == "102"
    assert "bob_quote_pending_at" in partial
    assert len(calls) == 3

    # Second run: bob_quote_pending_at blocks retry.
    assert ra.main() == 1
    assert len(calls) == 3  # no new _post calls


def test_main_adds_quote_after_skip_quote_run(monkeypatch, tmp_path):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    calls: list[tuple] = []

    def fake_post(args, account=None):
        calls.append((account, args))
        return True, str(100 + len(calls)), ""

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py", "--skip-quote"])

    assert ra.main() == 0
    assert len(calls) == 2
    assert "announced_at" in ra.load_state()["gptme/gptme#v0.33.0"]

    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    assert ra.main() == 0
    assert len(calls) == 3
    assert calls[-1][0] is None
    assert calls[-1][1][2:] == ["--quote", "101"]
    assert ra.load_state()["gptme/gptme#v0.33.0"]["bob_quote_id"] == "103"


def test_skip_quote_clears_stale_pending_marker(monkeypatch, tmp_path):
    """--skip-quote must clear a stale bob_quote_pending_at so a later normal
    run can post the missing quote without needing --force."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    calls: list[tuple] = []
    # Run 1: org + reply succeed, quote fails → leaves bob_quote_pending_at
    results1 = iter([(True, "101", ""), (True, "102", ""), (False, None, "boom")])

    def fake_post1(args, account=None):
        calls.append((account, args))
        return next(results1)

    monkeypatch.setattr(ra, "_post", fake_post1)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    assert ra.main() == 1
    assert "bob_quote_pending_at" in ra.load_state()["gptme/gptme#v0.33.0"]

    # Run 2: --skip-quote → must clear bob_quote_pending_at and set announced_at
    monkeypatch.setattr(ra, "_post", lambda *a, **kw: (True, "999", ""))
    monkeypatch.setattr(sys, "argv", ["release_announce.py", "--skip-quote"])
    assert ra.main() == 0
    state = ra.load_state()["gptme/gptme#v0.33.0"]
    assert "announced_at" in state
    assert "bob_quote_pending_at" not in state

    # Run 3: normal run → must be able to post the quote (not stuck at 1)
    def fake_post3(args, account=None):
        calls.append((account, args))
        return True, "103", ""

    monkeypatch.setattr(ra, "_post", fake_post3)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    assert ra.main() == 0
    assert ra.load_state()["gptme/gptme#v0.33.0"]["bob_quote_id"] == "103"


def test_skip_quote_early_exit_clears_stale_pending_marker(monkeypatch, tmp_path):
    """--skip-quote early-exit path must also clear stale bob_quote_pending_at.

    Scenario: first run with --skip-quote succeeds (sets announced_at), then a
    normal run fails the quote and leaves bob_quote_pending_at, then another
    --skip-quote run hits the early-exit branch.  Without the fix, the marker
    persists and every subsequent normal run is stuck (refuses blind retry).
    """
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )

    # Run 1: --skip-quote succeeds → sets announced_at
    monkeypatch.setattr(ra, "_post", lambda *a, **kw: (True, "101", ""))
    monkeypatch.setattr(sys, "argv", ["release_announce.py", "--skip-quote"])
    assert ra.main() == 0
    state = ra.load_state()["gptme/gptme#v0.33.0"]
    assert "announced_at" in state
    assert "bob_quote_id" not in state

    # Run 2: normal run, quote fails → leaves bob_quote_pending_at
    results2 = iter([(True, "102", "")])  # org reply recorded; only quote attempted

    def fake_post2(args, account=None):
        return next(results2) if "--quote" not in args else (False, None, "boom")

    monkeypatch.setattr(ra, "_post", fake_post2)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    assert ra.main() == 1
    assert "bob_quote_pending_at" in ra.load_state()["gptme/gptme#v0.33.0"]

    # Run 3: --skip-quote → early-exit must clear bob_quote_pending_at
    monkeypatch.setattr(
        ra,
        "_post",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no post expected")),
    )
    monkeypatch.setattr(sys, "argv", ["release_announce.py", "--skip-quote"])
    assert ra.main() == 0
    state = ra.load_state()["gptme/gptme#v0.33.0"]
    assert "bob_quote_pending_at" not in state

    # Run 4: normal run → must succeed (not stuck refusing retry)
    monkeypatch.setattr(ra, "_post", lambda *a, **kw: (True, "103", ""))
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    assert ra.main() == 0
    assert ra.load_state()["gptme/gptme#v0.33.0"]["bob_quote_id"] == "103"


def test_post_default_account_clears_environment_profile(monkeypatch):
    monkeypatch.setenv("TWITTER_ACCOUNT", "gptmeorg")
    for var in (*ra._USER_CONTEXT_VARS, *ra._AUTOMATION_UNSAFE_OAUTH_VARS):
        monkeypatch.setenv(var, f"org-{var.lower()}")
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="Tweet ID: 123\n", stderr="")

    monkeypatch.setattr(ra, "_run", fake_run)

    assert ra._post(["post", "hello"])[:2] == (True, "123")
    assert "--headless" in seen["cmd"]
    assert seen["env"]["TWITTER_ACCOUNT"] == ""
    stripped = {*ra._USER_CONTEXT_VARS, *ra._AUTOMATION_UNSAFE_OAUTH_VARS}
    assert not stripped & seen["env"].keys()


def test_post_named_account_keeps_inherited_environment(monkeypatch):
    monkeypatch.setenv("TWITTER_ACCOUNT", "default")
    for var in ra._AUTOMATION_UNSAFE_OAUTH_VARS:
        monkeypatch.setenv(var, f"unsafe-{var.lower()}")
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen.update(kwargs)
        return subprocess.CompletedProcess(cmd, 0, stdout="Tweet ID: 123\n", stderr="")

    monkeypatch.setattr(ra, "_run", fake_run)

    assert ra._post(["post", "hello"], account="gptmeorg")[:2] == (True, "123")
    assert seen["cmd"][2:4] == ["--account", "gptmeorg"]
    assert "--headless" in seen["cmd"]
    assert seen["env"]["TWITTER_ACCOUNT"] == "default"
    assert not set(ra._AUTOMATION_UNSAFE_OAUTH_VARS) & seen["env"].keys()


def test_main_does_not_retry_success_without_tweet_id(monkeypatch, tmp_path):
    """When the org tweet posts but its ID is not captured, mark as announced
    (degraded: no reply or quote) and do not retry on subsequent runs."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    calls = 0

    def fake_post(args, account=None):
        nonlocal calls
        calls += 1
        return True, None, ""

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    # First run: org tweet posted (no ID) → degraded completion, exit 0.
    assert ra.main() == 0
    state = ra.load_state()["gptme/gptme#v0.33.0"]
    assert state["org_tweet_id"] is None
    assert "announced_at" in state
    # Second run: already announced (degraded) → early exit, no extra posts.
    assert ra.main() == 0
    assert calls == 1


def test_main_does_not_retry_reply_success_without_tweet_id(monkeypatch, tmp_path):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    calls: list[tuple] = []
    results = iter([(True, "101", ""), (True, None, ""), (True, "103", "")])

    def fake_post(args, account=None):
        calls.append((account, args))
        return next(results)

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    assert ra.main() == 0
    assert ra.main() == 0
    assert len(calls) == 3
    assert ra.load_state()["gptme/gptme#v0.33.0"]["link_reply_id"] is None


def test_main_holds_state_lock_while_posting(monkeypatch, tmp_path):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    events: list[str] = []

    class FakeLock:
        def __enter__(self):
            events.append("lock")

        def __exit__(self, *exc):
            events.append("unlock")

    monkeypatch.setattr(ra, "state_lock", FakeLock)

    def fake_post(args, account=None):
        events.append("post")
        return True, str(len(events)), ""

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    assert ra.main() == 0
    assert events == ["lock", "post", "post", "post", "unlock"]


def test_main_writes_intent_before_each_post(monkeypatch, tmp_path):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    expected_markers = iter(
        [
            "org_tweet_pending_at",
            "link_reply_pending_at",
            "bob_quote_pending_at",
        ]
    )

    def fake_post(args, account=None):
        marker = next(expected_markers)
        record = ra.load_state()["gptme/gptme#v0.33.0"]
        assert marker in record
        return True, str(100 + len(record)), ""

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    assert ra.main() == 0
    record = ra.load_state()["gptme/gptme#v0.33.0"]
    assert not any(key.endswith("_pending_at") for key in record)


def test_main_refuses_to_retry_ambiguous_post(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    ra.save_state(
        {"gptme/gptme#v0.33.0": {"org_tweet_pending_at": "2026-08-20T21:00:00+00:00"}}
    )

    def unexpected_post(args, account=None):
        raise AssertionError("an ambiguous post must not be retried")

    monkeypatch.setattr(ra, "_post", unexpected_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    assert ra.main() == 1
    assert "refusing to retry" in capsys.readouterr().err


def test_main_keeps_intent_after_post_failure_prevents_retry(
    monkeypatch, tmp_path, capsys
):
    """A failed org-tweet post keeps the pending marker so blind retry is refused."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    calls = 0

    def fake_post(args, account=None):
        nonlocal calls
        calls += 1
        return False, None, ""  # every attempt fails

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    # First run: org-tweet fails → pending marker stays.
    assert ra.main() == 1
    record = ra.load_state()["gptme/gptme#v0.33.0"]
    assert "org_tweet_pending_at" in record
    assert calls == 1

    # Second run: pending marker blocks retry without --force.
    assert ra.main() == 1
    assert "refusing to retry" in capsys.readouterr().err
    assert calls == 1  # _post was NOT called again


def test_main_force_clears_pending_markers(monkeypatch, tmp_path):
    """--force resets state including stale pending markers from a crashed run."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    # Seed a stale pending marker from a hypothetical crashed run.
    ra.save_state(
        {
            "gptme/gptme#v0.33.0": {
                "org_tweet_pending_at": "2026-08-20T10:00:00+00:00",
            }
        }
    )
    calls: list[tuple] = []

    def fake_post(args, account=None):
        calls.append((account, args))
        return True, str(100 + len(calls)), ""

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py", "--force"])

    # --force ignores all pending markers and re-announces from scratch.
    assert ra.main() == 0
    assert len(calls) == 3
    record = ra.load_state()["gptme/gptme#v0.33.0"]
    assert record["org_tweet_id"] == "101"
    assert "announced_at" in record


UNQUOTABLE_ERR = (
    "twitter.py failed (1):\n"
    "Traceback (most recent call last):\n"
    "    raise Forbidden(response)\n"
    "tweepy.errors.Forbidden: 403 Forbidden\n"
    "You can only reply to or quote posts where you are mentioned or are the author.\n"
)


def test_is_unquotable_matches_the_api_rejection_only():
    assert ra._is_unquotable(UNQUOTABLE_ERR)
    assert ra._is_unquotable(UNQUOTABLE_ERR.upper())
    assert not ra._is_unquotable("429 Too Many Requests")
    assert not ra._is_unquotable("tweepy.errors.Forbidden: 403 Forbidden\nDuplicate.")


def _release_stub(monkeypatch):
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.13.2",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/ActivityWatch/activitywatch/releases/tag/v0.13.2",
            "publishedAt": _fresh_published_at(),
        },
    )


def test_main_skips_cross_account_quote_and_exits_zero(monkeypatch, tmp_path, capsys):
    """Bob cannot quote an org tweet he is not mentioned in: skip, don't loop."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    _release_stub(monkeypatch)
    calls: list[tuple] = []

    def fake_post(args, account=None):
        calls.append((account, args))
        if "--quote" in args:
            return False, None, UNQUOTABLE_ERR
        return True, str(100 + len(calls)), ""

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(
        sys, "argv", ["release_announce.py", "--repo", "ActivityWatch/activitywatch"]
    )

    # First run: org tweet + link reply post, quote is rejected but the run succeeds.
    assert ra.main() == 0
    record = json.loads(ra.STATE_FILE.read_text())[
        "ActivityWatch/activitywatch#v0.13.2"
    ]
    assert record["org_tweet_id"] == "101"
    assert record["link_reply_id"] == "102"
    assert record["bob_quote_id"] is None
    assert "gptmeorg" in record["bob_quote_skip_reason"]
    assert "bob_quote_pending_at" not in record
    assert record["announced_at"]
    assert len(calls) == 3
    assert "quote=skipped" in capsys.readouterr().out

    # Second run: already announced, no pending-marker loop, no new posts.
    assert ra.main() == 0
    assert len(calls) == 3


@pytest.mark.parametrize(
    "error",
    [
        "429 Too Many Requests",
        "ReadTimeout: HTTPSConnectionPool",
        "tweepy.errors.TwitterServerError: 503 Service Unavailable",
    ],
)
def test_main_still_refuses_retry_on_transient_quote_failure(
    monkeypatch, tmp_path, error
):
    """A non-API-rule quote failure keeps the pending marker (no blind retry)."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    _release_stub(monkeypatch)
    calls: list[tuple] = []

    def fake_post(args, account=None):
        calls.append((account, args))
        if "--quote" in args:
            return False, None, f"twitter.py failed (1):\n{error}\n"
        return True, str(100 + len(calls)), ""

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(
        sys, "argv", ["release_announce.py", "--repo", "ActivityWatch/activitywatch"]
    )

    assert ra.main() == 1
    record = json.loads(ra.STATE_FILE.read_text())[
        "ActivityWatch/activitywatch#v0.13.2"
    ]
    assert "bob_quote_pending_at" in record
    assert "bob_quote_id" not in record
    assert "bob_quote_skip_reason" not in record
    assert ra.main() == 1
    assert len(calls) == 3  # no blind retry


def test_main_quote_still_succeeds_when_bob_is_mentioned(monkeypatch, tmp_path):
    """No regression on the gptme lane, where the org tweet mentions Bob."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    monkeypatch.setattr(ra, "_post", lambda *a, **kw: (True, "777", ""))
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    assert ra.main() == 0
    record = json.loads(ra.STATE_FILE.read_text())["gptme/gptme#v0.33.0"]
    assert record["bob_quote_id"] == "777"
    assert "bob_quote_skip_reason" not in record


def test_stale_latest_release_skipped(monkeypatch, capsys, tmp_path):
    """gh 'latest' can be a years-old stable when recent releases are betas
    (2026-08-24 incident: announced AW v0.13.2 from 2024 as new)."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.13.2",
            "isPrerelease": False,
            "body": "* feat: old thing",
            "url": "u",
            "publishedAt": "2024-06-16T12:00:00Z",
        },
    )
    posted = []

    def _stub_post(a, account=None):
        posted.append(a)
        return True, "1", ""

    monkeypatch.setattr(ra, "_post", _stub_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    assert ra.main() == 0
    assert posted == []
    assert "exceeds --max-age-days" in capsys.readouterr().out


def test_explicit_tag_bypasses_freshness(monkeypatch, tmp_path):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.13.2",
            "isPrerelease": False,
            "body": "",
            "url": "u",
            "publishedAt": "2024-06-16T12:00:00Z",
        },
    )
    calls = []

    def _stub_post(a, account=None):
        calls.append(a)
        return True, "9", ""

    monkeypatch.setattr(ra, "_post", _stub_post)
    monkeypatch.setattr(
        sys, "argv", ["release_announce.py", "--tag", "v0.13.2", "--skip-quote"]
    )
    assert ra.main() == 0
    assert calls  # posted despite age


def test_force_bypasses_freshness_gate(monkeypatch, capsys, tmp_path):
    """--force without --tag must reach _main even when the latest release is stale.
    This is the documented recovery path for clearing pending markers from crashed runs."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.13.2",
            "isPrerelease": False,
            "body": "* feat: old thing",
            "url": "u",
            "publishedAt": "2024-06-16T12:00:00Z",  # stale: > 14 days old
        },
    )
    calls: list = []

    def _stub_post(a, account=None):
        calls.append(a)
        return True, "1", ""

    monkeypatch.setattr(ra, "_post", _stub_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py", "--force", "--skip-quote"])
    result = ra.main()
    # --force must bypass the freshness gate and attempt to post
    assert "exceeds --max-age-days" not in capsys.readouterr().out
    assert calls, "--force should have reached _main and attempted to post"
    assert result == 0


def test_naive_published_at_skips_safely(monkeypatch, capsys, tmp_path):
    """A timezone-less publishedAt must fail closed instead of crashing."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v1.0.0",
            "isPrerelease": False,
            "body": "",
            "url": "u",
            "publishedAt": "2024-06-16T12:00:00",  # no Z / no offset → naive datetime
        },
    )
    posted: list = []

    def _stub_post(a, account=None):
        posted.append(a)
        return True, "1", ""

    monkeypatch.setattr(ra, "_post", _stub_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    assert ra.main() == 0
    assert posted == [], "naive publishedAt should skip, not crash or announce"


def test_product_names_for_org_repos():
    assert ra.product_name("ActivityWatch/aw-android") == "ActivityWatch for Android"
    assert ra.product_name("ActivityWatch/activitywatch") == "ActivityWatch"
    assert ra.product_name("owner/widget") == "widget"
    text = ra.compose_announcement("v0.14.2", "", "ActivityWatch/aw-android")
    assert text.startswith("ActivityWatch for Android v0.14.2 is out")


def _ns(**kw):
    import argparse

    base = dict(
        repo="gptme/gptme",
        discord_channel=["111", "222"],
        skip_x=True,
        dry_run=False,
        force=False,
        skip_quote=False,
        org_account="gptmeorg",
    )
    base.update(kw)
    return argparse.Namespace(**base)


def test_discord_posts_each_channel_once_and_ledgers(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    sent = []

    def fake_post(channel, text):
        sent.append(channel)
        return True, f"msg-{channel}", None

    monkeypatch.setattr(ra, "_post_discord", fake_post)
    rel = {"tagName": "v1.2.3", "body": NOTES, "url": "https://example/rel"}
    assert ra._main(_ns(), rel) == 0
    assert ra._main(_ns(), rel) == 0  # second run: ledger blocks re-post
    assert sent == ["111", "222"]
    rec = ra.load_state()["gptme/gptme#v1.2.3"]
    assert rec["discord_111_id"] == "msg-111"
    assert "announced_at" not in rec  # skip_x: X ledger untouched


def test_discord_failure_leaves_pending_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setattr(ra, "_post_discord", lambda c, t: (False, None, None))
    rel = {"tagName": "v1.2.3", "body": NOTES, "url": "https://example/rel"}
    assert ra._main(_ns(), rel) == 1
    assert "discord_111_pending_at" in ra.load_state()["gptme/gptme#v1.2.3"]
    assert ra._main(_ns(), rel) == 1  # refuses blind retry


def test_discord_permanent_4xx_skips_channel_and_continues(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    codes = {"111": 403, "222": 500}

    def fake_post(channel, text):
        code = codes[channel]
        if code == 403:
            return False, None, code
        return False, None, code  # both fail; only 403 is permanent

    monkeypatch.setattr(ra, "_post_discord", fake_post)
    rel = {"tagName": "v1.2.3", "body": NOTES, "url": "https://example/rel"}
    assert ra._main(_ns(), rel) == 1  # 222 is transient: overall failure
    rec = ra.load_state()["gptme/gptme#v1.2.3"]
    assert rec["discord_111_id"] is None  # 403: marker cleared, step skipped
    assert "discord_111_pending_at" not in rec
    assert rec["discord_111_skip_reason"] == "HTTP 403"
    assert "discord_222_pending_at" in rec  # 500: pending marker kept

    # A later run skips 111 (ledgered) and still fails on 222, not on 111.
    assert ra._main(_ns(), rel) == 1
    rec2 = ra.load_state()["gptme/gptme#v1.2.3"]
    assert "discord_111_pending_at" not in rec2


def test_discord_429_clears_marker_so_a_later_run_retries(tmp_path, monkeypatch):
    # A 429 means Discord created no message, so the run must not leave a
    # pending marker that wedges the channel until --force (#1779).
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    responses = iter([(False, None, 429), (True, "msg-111", None)])
    sent = []

    def fake_post(channel, text):
        sent.append(channel)
        return next(responses)

    monkeypatch.setattr(ra, "_post_discord", fake_post)
    rel = {"tagName": "v1.2.3", "body": NOTES, "url": "https://example/rel"}
    args = _ns(discord_channel=["111"])
    assert ra._main(args, rel) == 1  # rate limited: this run reports failure
    rec = ra.load_state()["gptme/gptme#v1.2.3"]
    assert "discord_111_pending_at" not in rec
    assert "discord_111_id" not in rec  # not ledgered: still to be posted
    assert ra._main(args, rel) == 0  # the next run retries and succeeds
    assert sent == ["111", "111"]
    assert ra.load_state()["gptme/gptme#v1.2.3"]["discord_111_id"] == "msg-111"


def test_discord_all_channels_permanently_rejected_reports_failure(
    tmp_path, monkeypatch
):
    """Every channel permanently rejected must still surface a non-zero exit."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setattr(ra, "_post_discord", lambda c, t: (False, None, 403))
    rel = {"tagName": "v1.2.3", "body": NOTES, "url": "https://example/rel"}
    # First run: both channels rejected -> exit 1, both ledgered as skipped.
    assert ra._main(_ns(), rel) == 1
    rec = ra.load_state()["gptme/gptme#v1.2.3"]
    assert rec["discord_111_skip_reason"] == "HTTP 403"
    assert rec["discord_222_skip_reason"] == "HTTP 403"
    assert "discord_111_pending_at" not in rec
    assert "discord_222_pending_at" not in rec
    # Second run: the ledgered steps are skipped, so it no longer fails.
    assert ra._main(_ns(), rel) == 0


def test_discord_failure_does_not_block_x_steps(tmp_path, monkeypatch):
    """A Discord failure must not suppress the X announcement (P1 #1779)."""
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setattr(ra, "_post_discord", lambda c, t: (False, None, None))
    monkeypatch.setattr(ra, "_post", lambda *a, **kw: (True, "tweet-1", ""))
    rel = {"tagName": "v1.2.3", "body": NOTES, "url": "https://example/rel"}
    rc = ra._main(_ns(skip_x=False, skip_quote=True), rel)
    assert rc == 1  # Discord failed: exit code still reports the failure
    rec = ra.load_state()["gptme/gptme#v1.2.3"]
    assert rec.get("org_tweet_id") == "tweet-1"  # X still posted
    # Both channels were attempted despite the first failing (no starvation).
    assert "discord_111_pending_at" in rec
    assert "discord_222_pending_at" in rec


def test_post_discord_requires_token(monkeypatch):
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    assert ra._post_discord("1", "hi") == (False, None, None)


def test_post_discord_protocol_error_is_transient(monkeypatch):
    """Low-level http.client errors must be a clean transient failure, not a crash."""
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")

    def boom(req, timeout=None):
        raise ra.http.client.BadStatusLine("")

    monkeypatch.setattr(ra.urllib.request, "urlopen", boom)
    assert ra._post_discord("1", "hi") == (False, None, None)


def test_discord_missing_token_alerts_without_wedging_channel(tmp_path, monkeypatch):
    """A missing DISCORD_TOKEN must leave no pending marker (P1 #1779).

    No HTTP request is made, so there is no ambiguous side effect to guard.
    The run fails (alerting the operator) but a later run after the token is
    configured must be able to post the same channel normally.
    """
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    rel = {"tagName": "v1.2.3", "body": NOTES, "url": "https://example/rel"}
    assert ra._main(_ns(), rel) == 1
    rec = ra.load_state().get("gptme/gptme#v1.2.3", {})
    assert "discord_111_pending_at" not in rec
    assert "discord_222_pending_at" not in rec
    assert "discord_111_id" not in rec

    # Configure the token; the same channels now post normally (no stale marker).
    monkeypatch.setenv("DISCORD_TOKEN", "test-token")
    monkeypatch.setattr(ra, "_post_discord", lambda c, t: (True, f"msg-{c}", None))
    assert ra._main(_ns(), rel) == 0
    rec = ra.load_state()["gptme/gptme#v1.2.3"]
    assert rec["discord_111_id"] == "msg-111"
    assert rec["discord_222_id"] == "msg-222"


SPEND_CAP_403 = (
    "Traceback (most recent call last):\n"
    '  File "twitter.py", line 1029, in _post_now\n'
    "    response = client.create_tweet(\n"
    "tweepy.errors.Forbidden: 403 Forbidden\n"
    "Your monthly spend cap has been reached.\n"
)


MISSING_USER_AUTH = (
    "No saved OAuth 2.0 token in headless mode — skipping interactive OAuth 2.0,\n"
    "falling back to OAuth 1.0a\n"
    "Debug: Using OAuth 1.0a authentication\n"
    "This operation requires user authentication.\n"
    "Missing credentials: TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_SECRET\n"
)


SECRET_GATE_REFUSAL = "Outbound secret gate blocked publication\n"
SECRET_SCAN_UNAVAILABLE = "Outbound secret scan unavailable; refusing to post\n"
DEAD_URL_REFUSAL = (
    "✗ URL returns 404: https://example.invalid/gone\n"
    "Aborting post — fix dead URLs before tweeting.\n"
)


def test_is_post_never_created_predicate():
    """A 4xx means the tweet was never created; a timeout stays ambiguous."""
    assert ra._is_post_never_created(SPEND_CAP_403)
    assert ra._is_post_never_created(
        "tweepy.errors.TooManyRequests: 429 Too Many Requests"
    )
    # twitter.py exits before building a client when credentials are missing.
    assert ra._is_post_never_created(
        "Account profile: @gptmeorg (/x/gptmeorg.env)\nMissing TWITTER_BEARER_TOKEN in .env"
    )
    # ...or when the headless OAuth 2.0 attempt found no saved token and the
    # OAuth 1.0a fallback has no user token (gptme v0.36.0 quote, 2026-11-14).
    assert ra._is_post_never_created(MISSING_USER_AUTH)
    # ...or when its outbound secret gate / dead-URL check refuses the text
    # before any client is built (gptme/gptme-contrib#2346 item 6).
    assert ra._is_post_never_created(SECRET_GATE_REFUSAL)
    assert ra._is_post_never_created(SECRET_SCAN_UNAVAILABLE)
    assert ra._is_post_never_created(DEAD_URL_REFUSAL)
    assert not ra._is_post_never_created("tweepy.errors.TwitterServerError: 503 x")
    assert not ra._is_post_never_created("ReadTimeout: HTTPSConnectionPool")


def test_main_retries_after_definite_org_tweet_rejection(monkeypatch, tmp_path):
    """A refused announcement must not wedge the tag behind a pending marker.

    Regression for gptme/gptme v0.36.0 on 2026-11-02: ``create_tweet`` raised
    ``403 Forbidden — Your monthly spend cap has been reached``, so no tweet
    existed, but the pending marker survived and every later timer run refused
    to retry — failing forever over a side effect that never happened.
    """
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    monkeypatch.setattr(
        ra,
        "latest_release",
        lambda repo, tag: {
            "tagName": "v0.33.0",
            "isPrerelease": False,
            "body": NOTES,
            "url": "https://github.com/gptme/gptme/releases/tag/v0.33.0",
            "publishedAt": _fresh_published_at(),
        },
    )
    calls: list[tuple] = []

    def fake_post(args, account=None):
        calls.append((account, args))
        return False, None, SPEND_CAP_403

    monkeypatch.setattr(ra, "_post", fake_post)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])

    # The rejection is real, so this run still fails.
    assert ra.main() == 1
    rec = json.loads(ra.STATE_FILE.read_text())["gptme/gptme#v0.33.0"]
    assert "org_tweet_pending_at" not in rec

    # Next run attempts again instead of refusing blind retry.
    assert ra.main() == 1
    assert len(calls) == 2


@pytest.mark.parametrize(
    "failed_step", ["org_tweet_id", "link_reply_id", "bob_quote_id"]
)
@pytest.mark.parametrize(
    "error",
    [
        "Missing TWITTER_BEARER_TOKEN in .env",
        MISSING_USER_AUTH,
        SPEND_CAP_403,
        SECRET_GATE_REFUSAL,
        SECRET_SCAN_UNAVAILABLE,
        DEAD_URL_REFUSAL,
    ],
    ids=[
        "missing-credentials",
        "missing-user-auth",
        "api-rejection",
        "secret-gate",
        "secret-scan-unavailable",
        "dead-url",
    ],
)
def test_main_retries_known_unsent_step_without_reposting_completed_steps(
    monkeypatch, tmp_path, failed_step, error
):
    monkeypatch.setattr(ra, "STATE_FILE", tmp_path / "ra.json")
    _release_stub(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["release_announce.py"])
    steps = ["org_tweet_id", "link_reply_id", "bob_quote_id"]
    completed = {
        step: str(101 + i) for i, step in enumerate(steps[: steps.index(failed_step)])
    }
    key = "gptme/gptme#v0.13.2"
    ra.save_state({key: completed})
    calls = []

    def failed_post(args, account=None):
        calls.append((account, args))
        assert ra._pending_key(failed_step) in ra.load_state()[key]
        return False, None, error

    monkeypatch.setattr(ra, "_post", failed_post)
    assert ra.main() == 1
    record = ra.load_state()[key]
    assert ra._pending_key(failed_step) not in record
    assert failed_step not in record
    assert "announced_at" not in record
    assert len(calls) == 1
    assert all(record[step] == value for step, value in completed.items())

    retry_calls = []

    def successful_post(args, account=None):
        retry_calls.append((account, args))
        return True, str(201 + len(retry_calls)), ""

    monkeypatch.setattr(ra, "_post", successful_post)
    assert ra.main() == 0
    assert retry_calls[0] == calls[0]
    assert len(retry_calls) == len(steps) - len(completed)
    record = ra.load_state()[key]
    assert all(record[step] == value for step, value in completed.items())
    assert all(record[step] for step in steps)
    assert "announced_at" in record
    assert not any(field.endswith("_pending_at") for field in record)
    assert ra.main() == 0
    assert len(retry_calls) == len(steps) - len(completed)


def test_release_editorial_benefit_beats_changelog_order():
    body = (
        NOTES
        + "\n## User benefit\nAsk a second model for an opinion without leaving your coding agent.\n\n## Details\nOther notes.\n"
    )
    text = ra.compose_announcement("v0.39.0", body, "gptme/gptme")
    assert "Ask a second model" in text
    assert "add `gptme explain`" not in text
    assert len(text) <= ra.MAX_TWEET


def test_release_without_verified_benefit_uses_factual_fallback():
    text = ra.compose_announcement("v0.39.0", NOTES, "gptme/gptme")
    assert text == "gptme v0.39.0 is out 🎉\n\nRelease notes in the reply."


def test_oversized_editorial_benefit_is_not_truncated_mid_claim():
    text = ra.compose_announcement(
        "v0.39.0", "## User benefit\n" + "Long benefit. " * 60, "gptme/gptme"
    )
    assert text.endswith("Release notes in the reply.")


def test_wide_character_benefit_is_measured_by_x_weight():
    # 140 CJK characters pass len() but exceed 280 once X weighs them as two.
    text = ra.compose_announcement(
        "v0.39.0", "## User benefit\n" + "界" * 140, "gptme/gptme"
    )
    assert text.endswith("Release notes in the reply.")
    assert ra.weighted_length("界🎉") == 4
    assert ra.weighted_length("a\u2014b") == 3
    assert ra.weighted_length("see https://example.com/" + "x" * 80) == 27


def test_weighted_length_charges_trailing_url_punctuation():
    assert ra.weighted_length("see https://example.com.") == 4 + 23 + 1
    text = ra.compose_announcement(
        "v1.0.0",
        "## User benefit\n" + "a" * 222 + " https://example.com" + "." * 20,
        "gptme/gptme",
    )
    assert ra.weighted_length(text) <= 280
    assert text.endswith("Release notes in the reply.")


def test_empty_release_benefit_uses_factual_fallback():
    text = ra.compose_announcement(
        "v0.39.0", "## User benefit\n\n## Details\nOnly fixes.", "gptme/gptme"
    )
    assert text.endswith("Release notes in the reply.")


def test_discord_fallback_does_not_promise_nonexistent_reply(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(ra, "load_state", lambda: {})
    sent = []

    def discord(args, state, key, record, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ra, "_discord_step", discord)
    args = SimpleNamespace(
        repo="gptme/gptme",
        force=False,
        discord_channel=["123"],
        dry_run=False,
        skip_x=True,
    )
    rel = {
        "tagName": "v0.39.0",
        "body": NOTES,
        "url": "https://github.com/gptme/gptme/releases/tag/v0.39.0",
    }
    assert ra._main(args, rel) == 0
    assert "in the reply" not in sent[0]
    assert rel["url"] in sent[0]


def test_summary_refused_prints_retry_hint_and_is_documented(
    tmp_path, monkeypatch, capsys
):
    from types import SimpleNamespace

    state_file = tmp_path / "state.json"
    monkeypatch.setattr(ra, "STATE_FILE", state_file)
    ra.save_state({"gptme/gptme#v0.40.0": {"summary_refused": "403 Forbidden"}})
    args = SimpleNamespace(repo="gptme/gptme", dry_run=False)
    rel = {"tagName": "v0.40.0", "body": NOTES}
    copy = SimpleNamespace(summary="New release summary.")

    assert ra._add_summary(args, rel, copy) is True
    out = capsys.readouterr().out
    assert "summary not tried again, refused: 403 Forbidden" in out
    assert "delete summary_refused from the state file to retry" in out
    assert ra.__doc__ is not None
    assert "``summary_refused``" in ra.__doc__
    assert "``copy_trouble``" in ra.__doc__
