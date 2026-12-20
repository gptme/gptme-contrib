"""Tests for gptme_rag.lesson_matcher (Phase 2.4 upstream)."""

from __future__ import annotations

import json
import math
import os
import sys
import time
from pathlib import Path

import pytest

from gptme_rag import lesson_matcher as lesson_matcher_mod
from gptme_rag.lesson_matcher import (
    BM25_MIN_Z,
    _extract_list_frontmatter_field,
    BM25_STANDOUT_FRACTION,
    clear_scan_cache,
    effective_status,
    extract_frontmatter,
    filter_by_harness,
    filter_by_repo,
    filter_by_session_category,
    filter_held_out,
    is_held_out,
    keyword_to_regex,
    match_keyword,
    normalize_repo_slug,
    parse_holdout_set,
    scan_lessons,
    score_lessons,
    _bm25_min_z,
    _bm25_score,
    _bm25_zscores,
    _build_bm25_index,
)


@pytest.fixture(autouse=True)
def _isolate_lesson_scan_cache(tmp_path_factory, monkeypatch):
    """Keep scan_lessons cache out of ~/.cache and reset between tests."""
    cache_dir = tmp_path_factory.mktemp("lesson-scan-cache")
    monkeypatch.setenv("GPTME_LESSON_SCAN_CACHE", str(cache_dir))
    clear_scan_cache()
    yield
    clear_scan_cache()


# ---------------------------------------------------------------------------
# keyword_to_regex
# ---------------------------------------------------------------------------


class TestKeywordToRegex:
    def test_plain_keyword(self):
        pat = keyword_to_regex("merge conflict")
        assert pat is not None
        assert pat.search("you have a merge conflict here")

    def test_wildcard_suffix(self):
        pat = keyword_to_regex("git*")
        assert pat is not None
        assert pat.search("running git status")
        assert pat.search("gitignore")

    def test_wildcard_mid(self):
        # * → \w* (word chars only, no hyphen)
        # So pre*commit matches "precommit" but NOT "pre-commit"
        pat = keyword_to_regex("pre*commit")
        assert pat is not None
        assert pat.search("precommit config")
        # Hyphenated form does NOT match (wildcard is \w*, not [\w-]*)
        assert not pat.search("pre-commit hook")

    def test_bare_wildcard_returns_none(self):
        assert keyword_to_regex("*") is None

    def test_wildcard_only_keyword_returns_none(self):
        assert keyword_to_regex("**") is None
        assert keyword_to_regex(" *** ") is None

    def test_empty_returns_none(self):
        assert keyword_to_regex("") is None
        assert keyword_to_regex("   ") is None

    def test_case_insensitive(self):
        pat = keyword_to_regex("MERGE")
        assert pat is not None
        assert pat.search("merge conflict")

    def test_special_chars_escaped(self):
        pat = keyword_to_regex("foo.bar")
        assert pat is not None
        # Literal dot — should NOT match "fooXbar"
        assert not pat.search("fooXbar")
        assert pat.search("foo.bar in config")


# ---------------------------------------------------------------------------
# match_keyword
# ---------------------------------------------------------------------------


class TestMatchKeyword:
    def test_basic(self):
        assert match_keyword("merge conflict", "you have a merge conflict")
        assert not match_keyword("merge conflict", "no problem here")

    def test_wildcard(self):
        assert match_keyword("git*", "running git status")
        assert match_keyword("git*", "gitignore file")

    def test_bare_wildcard_never_matches(self):
        # keyword_to_regex("*") returns None → match_keyword returns False
        assert not match_keyword("*", "anything at all")

    def test_empty_keyword(self):
        assert not match_keyword("", "some text")


# ---------------------------------------------------------------------------
# extract_frontmatter
# ---------------------------------------------------------------------------


class TestExtractFrontmatter:
    def test_yaml(self):
        content = "---\nstatus: active\ndescription: test\n---\n# Body\n"
        fm, body = extract_frontmatter(content)
        assert fm.get("status") == "active"
        assert fm.get("description") == "test"
        assert "Body" in body

    def test_no_frontmatter(self):
        content = "# Just a markdown file\nNo frontmatter."
        fm, body = extract_frontmatter(content)
        assert fm == {}
        assert "Just a markdown file" in body

    def test_yaml_sequence_returns_empty_dict(self):
        # If the top-level YAML is a list rather than a mapping, extract_frontmatter
        # must return {} (not the list) so callers can safely call .get() on it.
        content = "---\n- item_a\n- item_b\n---\n# Body\n"
        fm, body = extract_frontmatter(content)
        assert fm == {}, f"Expected empty dict, got {type(fm).__name__}: {fm!r}"
        assert isinstance(fm, dict)
        assert "Body" in body

    def test_empty_frontmatter_block(self):
        # `---` immediately followed by `---` is a valid empty block: the body
        # must be returned without either fence (gptme/gptme-contrib#3472).
        content = "---\n---\n# Body\n"
        fm, body = extract_frontmatter(content)
        assert fm == {}
        assert body == "# Body"

    def test_empty_frontmatter_does_not_run_to_later_rule(self):
        # A later `---` rule in the body must not be mistaken for the closer,
        # which would turn body text into metadata.
        content = "---\n---\nkeywords: foo\n---\nrest\n"
        fm, body = extract_frontmatter(content)
        assert fm == {}
        assert body.startswith("keywords: foo")

    def test_empty_frontmatter_crlf(self):
        content = "---\r\n---\r\n# Body\r\n"
        fm, body = extract_frontmatter(content)
        assert fm == {}
        assert body == "# Body"

    def test_incomplete_delimiter(self):
        content = "---\nstatus: active\n"  # no closing ---
        fm, body = extract_frontmatter(content)
        assert fm == {}

    def test_match_keywords_nested(self):
        content = (
            "---\nmatch:\n  keywords:\n    - merge conflict\n    - rebase\n"
            "status: active\n---\n# Rule\nBody text.\n"
        )
        fm, body = extract_frontmatter(content)
        assert fm.get("match", {}).get("keywords") == ["merge conflict", "rebase"]

    def test_regex_fallback_without_yaml(self, monkeypatch):
        # Simulate yaml unavailable by making extract_frontmatter use the fallback
        content = (
            '---\nmatch:\n  keywords: ["git push", "git commit"]\n'
            "status: active\n---\n# Title\nBody.\n"
        )
        # Directly test: without PyYAML the inline-list regex parses keywords
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, body = extract_frontmatter(content)
        # The regex fallback picks up inline keyword list
        kw = fm.get("match", {}).get("keywords", fm.get("keywords", []))
        assert "git push" in kw or "git commit" in kw

    def test_regex_fallback_strips_inline_comment(self, monkeypatch):
        # The canonical lesson template in gptme-contrib/lessons/README.md writes
        # `status: active  # active | automated | ...`, so a fallback that keeps
        # the comment yields status != "active" and scan_lessons drops the lesson.
        content = (
            "---\n"
            "status: active  # active | automated | deprecated\n"
            "name: my-skill   # the trigger name\n"
            'description: "hash # inside quotes stays"\n'
            "---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("status") == "active"
        assert fm.get("name") == "my-skill"
        # A `#` inside a quoted scalar is data, not a comment.
        assert fm.get("description") == "hash # inside quotes stays"

    def test_regex_fallback_processes_double_quoted_escapes(self, monkeypatch):
        # Per YAML spec, double-quoted scalars process backslash escapes:
        # `"He said \"hello\""` → `He said "hello"` (not the raw `He said \"hello\"`).
        content = '---\nstatus: active\ndescription: "He said \\"hello\\""\n---\n# Title\nBody.\n'
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("description") == 'He said "hello"'

    def test_regex_fallback_hash_without_leading_space_is_not_a_comment(self, monkeypatch):
        # YAML only starts a comment at a `#` that begins the value or follows
        # whitespace, so `issue#42` must survive intact.
        content = "---\nname: issue#42\n---\n# Title\nBody.\n"
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("name") == "issue#42"

    def test_regex_fallback_comment_at_parent_indent(self, monkeypatch):
        content = (
            "---\nmatch:\n"
            "# A same-indent comment remains part of the mapping.\n"
            "  keywords: [merge conflict]\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("match", {}).get("keywords") == ["merge conflict"]

    def test_regex_fallback_combines_top_level_and_nested_match_lists(self, monkeypatch):
        content = (
            "---\nkeywords: [legacy]\npatterns: [legacy-pattern]\n"
            "match:\n  keywords: [nested]\n  patterns: [nested-pattern]\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm["match"]["keywords"] == ["legacy", "nested"]
        assert fm["match"]["patterns"] == ["legacy-pattern", "nested-pattern"]

    def test_regex_fallback_scalar_keywords_and_patterns(self, monkeypatch):
        content = (
            "---\nkeywords: legacy one, legacy two\npatterns: legacy-a, legacy-b\n"
            "match:\n  keywords: nested one, nested two\n"
            "  patterns: nested-a, nested-b\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm["match"]["keywords"] == [
            "legacy one",
            "legacy two",
            "nested one",
            "nested two",
        ]
        # A scalar pattern is one regex, even if it contains commas.
        assert fm["match"]["patterns"] == [
            "legacy-a, legacy-b",
            "nested-a, nested-b",
        ]

    def test_regex_fallback_session_categories_block(self, monkeypatch):
        # Regression: without PyYAML, session_categories was not parsed,
        # causing gated lessons to fire in every session (security defect).
        content = (
            "---\nmatch:\n  keywords:\n    - foo\n"
            "  session_categories:\n    - code\n    - infrastructure\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, body = extract_frontmatter(content)
        match = fm.get("match", {})
        assert match.get("keywords") == ["foo"]
        assert match.get("session_categories") == ["code", "infrastructure"]

    def test_regex_fallback_list_fields_stop_at_sibling_key(self, monkeypatch):
        content = (
            "---\nmatch:\n  session_categories:\n    - code\n"
            "  keywords:\n    - multi word keyword\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, body = extract_frontmatter(content)
        match = fm.get("match", {})
        assert match.get("session_categories") == ["code"]
        assert match.get("keywords") == ["multi word keyword"]

    def test_regex_fallback_session_categories_inline(self, monkeypatch):
        content = (
            "---\nmatch:\n  keywords:\n    - foo\n"
            "  session_categories: [code, infrastructure]\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, body = extract_frontmatter(content)
        cats = fm.get("match", {}).get("session_categories", [])
        assert "code" in cats
        assert "infrastructure" in cats

    def test_regex_fallback_ignores_commented_inline_lists(self, monkeypatch):
        content = (
            "---\nmatch:\n"
            "  # session_categories: [social]\n"
            "  # keywords: [commented keyword]\n"
            "  keywords: [active keyword]\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        match = fm.get("match", {})
        assert match.get("keywords") == ["active keyword"]
        assert "session_categories" not in match

    def test_regex_fallback_metadata_harness(self, monkeypatch):
        content = (
            "---\nmatch:\n  keywords:\n    - foo\n"
            "metadata:\n  harness:\n    - claude-code\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, body = extract_frontmatter(content)
        harness = fm.get("metadata", {}).get("harness", [])
        assert "claude-code" in harness

    def test_regex_fallback_id_and_metadata_tags(self, monkeypatch):
        content = (
            "---\nid: lesson-id # stable holdout identifier\n"
            "name: deploy-skill\n"
            "metadata:\n  tags:\n    - deployment\n    - 'release automation' # comment\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("id") == "lesson-id"
        assert fm.get("metadata", {}).get("tags") == ["deployment", "release automation"]

    def test_regex_fallback_metadata_tags_scalar(self, monkeypatch):
        content = (
            "---\nname: deploy-skill\nmetadata:\n  tags: deployment, release\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("metadata", {}).get("tags") == ["deployment", "release"]

    def test_regex_fallback_ignores_top_level_harness(self, monkeypatch):
        content = (
            "---\nharness: gptme\nmatch:\n  keywords:\n    - foo\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert "harness" not in fm.get("metadata", {})

    def test_regex_fallback_session_category_scalar_strips_comment(self, monkeypatch):
        content = (
            '---\nmatch:\n  session_categories: "code" # comment\n'
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("match", {}).get("session_categories") == ["code"]

    def test_regex_fallback_unquoted_block_keywords(self, monkeypatch):
        # Regression: without PyYAML, block-form keywords without quotes were
        # silently dropped because the regex only matched "quoted" values.
        # Real lesson files use unquoted multi-word keywords like:
        #   - unclosed code block
        #   - merge conflict
        content = (
            "---\nmatch:\n  keywords:\n"
            "    - unclosed code block\n"
            "    - merge conflict\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, body = extract_frontmatter(content)
        kw = fm.get("match", {}).get("keywords", [])
        assert "unclosed code block" in kw
        assert "merge conflict" in kw

    def test_regex_fallback_ignores_top_level_session_categories(self, monkeypatch):
        # Regression: the fallback regex matched session_categories at ANY
        # indentation, so an undocumented top-level key was hoisted into
        # match.session_categories and started gating a lesson that the PyYAML
        # path treats as unrestricted. The two parsers must agree.
        content = (
            "---\nsession_categories: code\n"
            "match:\n  keywords:\n    - foo\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert "session_categories" not in fm.get("match", {})
        assert fm.get("match", {}).get("keywords") == ["foo"]

    def test_regex_fallback_session_categories_scalar(self, monkeypatch):
        # Regression: without PyYAML, scalar session_categories like
        # "session_categories: code, infrastructure" were not parsed by
        # _extract_list_frontmatter_field (only handles list/block forms),
        # causing the lesson to fire in every session (security defect).
        content = (
            "---\nmatch:\n  keywords:\n    - foo\n"
            "  session_categories: code, infrastructure\n"
            "status: active\n---\n# Title\nBody.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, body = extract_frontmatter(content)
        cats = fm.get("match", {}).get("session_categories", [])
        assert "code" in cats
        assert "infrastructure" in cats

    def test_regex_fallback_session_categories_quoted_scalar(self, monkeypatch):
        # Regression: scalar session_categories with surrounding quotes like
        # `session_categories: "code"` were captured *including* the quotes,
        # causing filter_by_session_category to compare '"code"' against 'code'
        # and silently drop the gate (security defect — gated lesson fires in
        # every session instead of only the intended ones).
        content = '---\nmatch:\n  session_categories: "code"\nstatus: active\n---\n# Title\nBody.\n'
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, body = extract_frontmatter(content)
        cats = fm.get("match", {}).get("session_categories", [])
        assert cats == ["code"], f'expected ["code"] but got {cats!r}'

    def test_regex_fallback_single_quoted_doubled_escape(self, monkeypatch):
        # Regression: YAML single-quoted scalars use '' (doubled single quote)
        # to embed a literal single quote. The old code terminated the string at
        # the first '' and returned only the prefix (e.g. 'it''s' → 'it' instead
        # of the correct "it's"), silently corrupting lesson names/descriptions.
        content = "---\nstatus: active\nname: 'it''s a lesson'\n---\n# Title\nBody.\n"
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("name") == "it's a lesson"

    def test_regex_fallback_double_quoted_backslash_escape(self, monkeypatch):
        # Regression: double-quoted YAML scalars use backslash escape sequences.
        content = '---\nstatus: active\nname: "He said \\"hello\\""\n---\n# Body.\n'
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("name") == 'He said "hello"'

    def test_inline_single_quoted_doubled_apostrophe(self, monkeypatch):
        # Regression: inline lists used '[^']+' which splits `'it''s'` into
        # `it` + `s` instead of the YAML single-quoted value `it's`.
        content = "---\nstatus: active\nmatch:\n  keywords: ['it''s', other]\n---\n# Title\nBody.\n"
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        assert fm.get("match", {}).get("keywords") == ["it's", "other"]

    def test_regex_fallback_metadata_keywords_not_hoisted(self, monkeypatch):
        """keywords nested under metadata must not be merged into match.keywords.

        _extract_list_frontmatter_field used ``^[ \t]*keywords:`` which matched
        indented keys.  A ``metadata.keywords`` list was accidentally merged into
        the lesson's top-level keyword set, changing match behaviour vs. PyYAML.
        The fix passes ``allow_indented=False`` for top-level searches.
        """
        content = (
            "---\n"
            "status: active\n"
            "match:\n"
            "  keywords:\n"
            "    - real-keyword\n"
            "metadata:\n"
            "  keywords:\n"
            "    - should-not-appear\n"
            "---\n"
            "# Title\n"
            "Body.\n"
        )
        import builtins

        real_import = builtins.__import__

        def block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("yaml blocked")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_yaml)
        fm, _ = extract_frontmatter(content)
        match_keywords = fm.get("match", {}).get("keywords", [])
        assert "real-keyword" in match_keywords
        assert "should-not-appear" not in match_keywords


# ---------------------------------------------------------------------------
# scan_lessons
# ---------------------------------------------------------------------------


def _write_lesson(path: Path, content: str) -> None:
    """Write a lesson that looks established: mtime outside the racy window.

    The scan cache never stores a file modified within ``_RACY_WINDOW_NS`` of
    being observed, so a just-written file would always be re-parsed. Tests of
    racy handling write files with :func:`_write_fresh` instead.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    old = time.time_ns() - 10 * lesson_matcher_mod._RACY_WINDOW_NS
    os.utime(path, ns=(old, old))


def _basic_lesson(keywords: list[str], status: str = "active") -> str:
    kw_yaml = "\n".join(f'    - "{k}"' for k in keywords)
    return f"---\nmatch:\n  keywords:\n{kw_yaml}\nstatus: {status}\n---\n# Rule\nBody text.\n"


class TestExtractListFrontmatterField:
    """Direct unit tests for the PyYAML-free list parser."""

    def test_inline_unquoted_multiword_values_split_on_commas(self):
        # Tokenizing on word characters would yield ["git", "push", ...].
        assert _extract_list_frontmatter_field(
            "keywords: [git push, git commit]\n", "keywords"
        ) == ["git push", "git commit"]

    def test_inline_mixed_quoting(self):
        assert _extract_list_frontmatter_field("keywords: ['a b', c d, \"e f\"]\n", "keywords") == [
            "a b",
            "c d",
            "e f",
        ]

    def test_block_items_flush_with_their_key(self):
        # Valid YAML: sequence items need not be indented past the key.
        assert _extract_list_frontmatter_field(
            "keywords:\n- foo bar\n- baz\nstatus: active\n", "keywords"
        ) == ["foo bar", "baz"]

    def test_unquoted_block_item_strips_inline_comment(self):
        assert _extract_list_frontmatter_field(
            "keywords:\n  - merge conflict # important\n", "keywords"
        ) == ["merge conflict"]

    def test_quoted_block_item_preserves_hash(self):
        assert _extract_list_frontmatter_field(
            'keywords:\n  - "merge # conflict" # important\n', "keywords"
        ) == ["merge # conflict"]

    def test_block_skips_interspersed_comment(self):
        assert _extract_list_frontmatter_field(
            "session_categories:\n"
            "  - code\n"
            "  # Applies to interactive implementation sessions too.\n"
            "  - interactive\n",
            "session_categories",
        ) == ["code", "interactive"]

    def test_block_stops_at_sibling_key_under_same_parent(self):
        fm = "match:\n  session_categories:\n    - code\n  keywords:\n    - foo\n"
        assert _extract_list_frontmatter_field(fm, "session_categories") == ["code"]
        assert _extract_list_frontmatter_field(fm, "keywords") == ["foo"]

    def test_absent_field_returns_empty(self):
        assert _extract_list_frontmatter_field("status: active\n", "keywords") == []

    def test_inline_quoted_commas_not_split(self):
        # Regression: naive split(",") turned ["git, push", "rebase"] into
        # ['"git', 'push"', 'rebase'] — commas inside double quotes must not
        # be treated as item separators.
        assert _extract_list_frontmatter_field(
            'keywords: ["git, push", "rebase"]\n', "keywords"
        ) == ["git, push", "rebase"]

    def test_inline_quoted_closing_bracket_is_data(self):
        assert _extract_list_frontmatter_field('keywords: ["a]b", "c"]\n', "keywords") == [
            "a]b",
            "c",
        ]


class TestScanLessons:
    def test_empty_dir(self, tmp_path):
        lessons = scan_lessons([tmp_path])
        assert lessons == []

    def test_nonexistent_dir(self, tmp_path):
        lessons = scan_lessons([tmp_path / "missing"])
        assert lessons == []

    def test_basic(self, tmp_path):
        _write_lesson(tmp_path / "foo.md", _basic_lesson(["merge conflict"]))
        lessons = scan_lessons([tmp_path])
        assert len(lessons) == 1
        assert lessons[0]["keywords"] == ["merge conflict"]

    def test_readme_skipped(self, tmp_path):
        _write_lesson(tmp_path / "README.md", _basic_lesson(["foo"]))
        lessons = scan_lessons([tmp_path])
        assert lessons == []

    def test_inactive_skipped(self, tmp_path):
        _write_lesson(tmp_path / "foo.md", _basic_lesson(["foo"], status="deprecated"))
        lessons = scan_lessons([tmp_path])
        assert lessons == []

    def test_quoted_inactive_skipped_without_yaml(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "yaml", None)
        content = _basic_lesson(["foo"], status='"deprecated"')
        _write_lesson(tmp_path / "foo.md", content)
        assert scan_lessons([tmp_path]) == []

    def test_no_keywords_skipped(self, tmp_path):
        content = "---\nstatus: active\n---\n# Title\nBody.\n"
        _write_lesson(tmp_path / "foo.md", content)
        lessons = scan_lessons([tmp_path])
        assert lessons == []

    def test_first_dir_wins(self, tmp_path):
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        _write_lesson(dir_a / "foo.md", _basic_lesson(["from-a"]))
        _write_lesson(dir_b / "foo.md", _basic_lesson(["from-b"]))
        lessons = scan_lessons([dir_a, dir_b])
        assert len(lessons) == 1
        assert "from-a" in lessons[0]["keywords"]

    def test_same_filename_in_different_subdirectories_first_wins(self, tmp_path):
        # Filename dedup applies within a root too (lexicographic order: db < git).
        # Lesson filenames are treated as identities: the live corpus has 30
        # duplicate basenames and every one is the *same* lesson in two places
        # (archived/ vs category/, or local vs contrib), never two distinct lessons.
        _write_lesson(tmp_path / "git" / "merge.md", _basic_lesson(["git-merge"]))
        _write_lesson(tmp_path / "db" / "merge.md", _basic_lesson(["db-merge"]))
        lessons = scan_lessons([tmp_path])
        assert [lesson["keywords"] for lesson in lessons] == [["db-merge"]]

    def test_matching_relative_path_first_dir_wins(self, tmp_path):
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        _write_lesson(dir_a / "git" / "merge.md", _basic_lesson(["from-a"]))
        _write_lesson(dir_b / "git" / "merge.md", _basic_lesson(["from-b"]))
        lessons = scan_lessons([dir_a, dir_b])
        assert len(lessons) == 1
        assert lessons[0]["keywords"] == ["from-a"]

    def test_same_filename_different_category_first_dir_wins(self, tmp_path):
        # Dedup is by filename, not relative path: a local copy that was moved
        # to another category dir (e.g. lessons/archived/foo.md, still active)
        # must still override contrib's lessons/patterns/foo.md. The live corpus
        # has real cases of this and none of distinct same-named lessons.
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        _write_lesson(dir_a / "archived" / "foo.md", _basic_lesson(["from-a"]))
        _write_lesson(dir_b / "patterns" / "foo.md", _basic_lesson(["from-b"]))
        lessons = scan_lessons([dir_a, dir_b])
        assert [lesson["keywords"] for lesson in lessons] == [["from-a"]]

    def test_session_categories(self, tmp_path):
        content = (
            "---\nmatch:\n  keywords:\n    - foo\n"
            "  session_categories:\n    - code\n"
            "status: active\n---\n# Title\n"
        )
        _write_lesson(tmp_path / "foo.md", content)
        lessons = scan_lessons([tmp_path])
        assert lessons[0]["session_categories"] == ["code"]

    def test_session_categories_comma_separated_string(self, tmp_path):
        # Regression: YAML scalar "code, infrastructure" was wrapped in a list as
        # ["code, infrastructure"] instead of being split into ["code", "infrastructure"].
        # Verifies that filter_by_session_category("code") works correctly.
        content = (
            "---\nmatch:\n  keywords:\n    - foo\n"
            "  session_categories: code, infrastructure\n"
            "status: active\n---\n# Title\n"
        )
        _write_lesson(tmp_path / "foo.md", content)
        lessons = scan_lessons([tmp_path])
        assert lessons[0]["session_categories"] == ["code", "infrastructure"]

    def test_title_from_h1(self, tmp_path):
        content = (
            "---\nmatch:\n  keywords:\n    - foo\nstatus: active\n---\n# My Lesson Title\nBody.\n"
        )
        _write_lesson(tmp_path / "my-lesson.md", content)
        lessons = scan_lessons([tmp_path])
        assert lessons[0]["title"] == "My Lesson Title"

    def test_title_fallback_to_stem(self, tmp_path):
        content = "---\nmatch:\n  keywords:\n    - foo\nstatus: active\n---\nNo heading.\n"
        _write_lesson(tmp_path / "my-lesson.md", content)
        lessons = scan_lessons([tmp_path])
        assert lessons[0]["title"] == "my-lesson"

    def test_skill_md_not_deduped_by_name(self, tmp_path):
        dir_a = tmp_path / "skills" / "alpha"
        dir_b = tmp_path / "skills" / "beta"
        skill_content = "---\nname: alpha-skill\nstatus: active\n---\n# Alpha Skill\nWhen to use: alpha tasks.\n"
        _write_lesson(dir_a / "SKILL.md", skill_content)
        _write_lesson(
            dir_b / "SKILL.md",
            "---\nname: beta-skill\nstatus: active\n---\n# Beta Skill\nWhen: beta tasks.\n",
        )
        lessons = scan_lessons([dir_a, dir_b])
        # SKILL.md files should NOT be deduplicated by filename
        names = {lesson["skill_name"] for lesson in lessons if lesson.get("skill_name")}
        assert "alpha-skill" in names
        assert "beta-skill" in names

    def test_archive_excluded(self, tmp_path):
        _write_lesson(tmp_path / "archive" / "old.md", _basic_lesson(["old"]))
        lessons = scan_lessons([tmp_path])
        assert lessons == []

    def test_archive_in_dir1_shadows_same_name_in_dir2(self, tmp_path):
        # Archiving a lesson locally must also silence the shared contrib copy —
        # otherwise the archive is undone by the next layer. Parity with the
        # brain hook: 8 of 10 leaked lessons in the 2026-08-20 run were exactly this.
        dir1 = tmp_path / "a"
        dir2 = tmp_path / "b"
        _write_lesson(dir1 / "archive" / "foo.md", _basic_lesson(["old-archived"]))
        _write_lesson(dir2 / "foo.md", _basic_lesson(["active-in-b"]))
        assert scan_lessons([dir1, dir2]) == []

    def test_archive_does_not_shadow_active_sibling_in_same_dir(self, tmp_path):
        dir1 = tmp_path / "a"
        dir2 = tmp_path / "b"
        _write_lesson(dir1 / "archive" / "foo.md", _basic_lesson(["old-archived"]))
        _write_lesson(dir1 / "foo.md", _basic_lesson(["active-in-a"]))
        _write_lesson(dir2 / "foo.md", _basic_lesson(["active-in-b"]))
        lessons = scan_lessons([dir1, dir2])
        assert [sorted(lesson["keywords"]) for lesson in lessons] == [["active-in-a"]]

    def test_archive_does_not_shadow_active_sibling_with_glob_chars(self, tmp_path):
        # The sibling lookup used rglob(name), which reads "[1]" as a character
        # class, missed the literal file and dropped the active lesson.
        dir1 = tmp_path / "a"
        _write_lesson(dir1 / "archive" / "foo[1].md", _basic_lesson(["old-archived"]))
        _write_lesson(dir1 / "cat" / "foo[1].md", _basic_lesson(["active-in-a"]))
        lessons = scan_lessons([dir1])
        assert [sorted(lesson["keywords"]) for lesson in lessons] == [["active-in-a"]]

    def test_archived_files_do_not_rewalk_the_tree(self, tmp_path, monkeypatch):
        # One walk per lesson dir, however many archived files it holds: a walk
        # per archived file made the scan O(archived x tree).
        for i in range(20):
            _write_lesson(tmp_path / "archive" / f"old{i}.md", _basic_lesson([f"old{i}"]))
        _write_lesson(tmp_path / "cat" / "live.md", _basic_lesson(["live"]))
        calls: list[str] = []
        real_rglob = Path.rglob

        def counting_rglob(self, pattern, *args, **kwargs):
            calls.append(pattern)
            return real_rglob(self, pattern, *args, **kwargs)

        monkeypatch.setattr(Path, "rglob", counting_rglob)
        lessons = scan_lessons([tmp_path])
        assert [lesson["keywords"] for lesson in lessons] == [["live"]]
        assert calls == ["*.md"]

    def test_symlink_to_archived_lesson_stays_excluded(self, tmp_path):
        dir1 = tmp_path / "a"
        dir2 = tmp_path / "b"
        archived = dir1 / "archive" / "foo.md"
        _write_lesson(archived, _basic_lesson(["old-archived"]))
        dir2.mkdir(parents=True)
        (dir2 / "renamed.md").symlink_to(archived)

        assert scan_lessons([dir1, dir2]) == []

    def test_retired_status_in_dir1_shadows_same_name_in_dir2(self, tmp_path):
        # status: archived/deprecated/automated in an earlier dir suppresses a
        # same-named lesson in a later dir, regardless of category path.
        dir1 = tmp_path / "a"
        dir2 = tmp_path / "b"
        for i, status in enumerate(("archived", "deprecated", "automated")):
            name = f"lesson{i}.md"
            _write_lesson(
                dir1 / "cat-a" / name,
                f"---\nmatch:\n  keywords:\n    - old{i}\nstatus: {status}\n---\n# T\n",
            )
            _write_lesson(dir2 / "cat-b" / name, _basic_lesson([f"contrib{i}"]))
        assert scan_lessons([dir1, dir2]) == []

    def test_no_match_data_in_dir1_shadows_same_name_in_dir2(self, tmp_path):
        dir1 = tmp_path / "a"
        dir2 = tmp_path / "b"
        _write_lesson(
            dir1 / "workflow" / "foo.md",
            "---\ndescription: local rewrite without keywords\nstatus: active\n---\n# T\n",
        )
        _write_lesson(dir2 / "workflow" / "foo.md", _basic_lesson(["contrib"]))
        assert scan_lessons([dir1, dir2]) == []

    def test_retired_skill_md_does_not_shadow_other_skills(self, tmp_path):
        dir1 = tmp_path / "a"
        dir2 = tmp_path / "b"
        _write_lesson(
            dir1 / "old-skill" / "SKILL.md",
            "---\nname: old-skill\nstatus: archived\n---\n# Old\n",
        )
        _write_lesson(
            dir2 / "new-skill" / "SKILL.md",
            "---\nname: new-skill\nstatus: active\n---\n# New\n",
        )
        lessons = scan_lessons([dir1, dir2])
        assert [lesson["skill_name"] for lesson in lessons] == ["new-skill"]

    def test_harness_restrict(self, tmp_path):
        content = (
            "---\nmatch:\n  keywords:\n    - foo\n"
            "metadata:\n  harness:\n    - claude-code\n"
            "status: active\n---\n# Title\n"
        )
        _write_lesson(tmp_path / "foo.md", content)
        lessons = scan_lessons([tmp_path])
        assert lessons[0]["harness_restrict"] == ["claude-code"]

    def test_unreadable_file_does_not_block_same_name_in_later_dir(self, tmp_path):
        # An unreadable (permission-denied) file in dir_a must not claim the
        # seen_names slot for dir_b's valid copy with the same filename.
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        bad_file = dir_a / "foo.md"
        _write_lesson(bad_file, _basic_lesson(["should-be-blocked"]))
        bad_file.chmod(0o000)  # make unreadable
        _write_lesson(dir_b / "foo.md", _basic_lesson(["valid-lesson"]))
        try:
            lessons = scan_lessons([dir_a, dir_b])
            keywords = [kw for lesson in lessons for kw in lesson["keywords"]]
            assert "valid-lesson" in keywords
        finally:
            bad_file.chmod(0o644)  # restore so tmp_path cleanup works


# ---------------------------------------------------------------------------
# scan_lessons cache (mtime + size, memory + disk)
# ---------------------------------------------------------------------------


def _count_parses(monkeypatch):
    """Wrap _parse_lesson_file and return a mutable call counter."""
    calls = {"n": 0}
    real = lesson_matcher_mod._parse_lesson_file

    def wrapped(path: Path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(lesson_matcher_mod, "_parse_lesson_file", wrapped)
    return calls


def _bump_mtime(path: Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


class TestScanLessonsCache:
    def test_cold_start_parses_each_file_once(self, tmp_path, monkeypatch):
        _write_lesson(tmp_path / "a.md", _basic_lesson(["alpha"]))
        _write_lesson(tmp_path / "b.md", _basic_lesson(["beta"]))
        calls = _count_parses(monkeypatch)
        lessons = scan_lessons([tmp_path])
        assert {kw for lesson in lessons for kw in lesson["keywords"]} == {"alpha", "beta"}
        assert calls["n"] == 2

    def test_unchanged_corpus_does_not_reparse(self, tmp_path, monkeypatch):
        _write_lesson(tmp_path / "foo.md", _basic_lesson(["merge conflict"]))
        scan_lessons([tmp_path])
        calls = _count_parses(monkeypatch)
        lessons = scan_lessons([tmp_path])
        assert calls["n"] == 0
        assert lessons[0]["keywords"] == ["merge conflict"]
        assert lessons[0]["session_categories"] == []
        assert "Body text." in lessons[0]["body"]

    def test_modified_file_is_reparsed(self, tmp_path, monkeypatch):
        path = tmp_path / "foo.md"
        _write_lesson(path, _basic_lesson(["old-keyword"]))
        scan_lessons([tmp_path])
        _write_lesson(path, _basic_lesson(["new-keyword"]))
        _bump_mtime(path)
        calls = _count_parses(monkeypatch)
        lessons = scan_lessons([tmp_path])
        assert calls["n"] == 1
        assert lessons[0]["keywords"] == ["new-keyword"]

    def test_added_file_is_parsed(self, tmp_path, monkeypatch):
        _write_lesson(tmp_path / "old.md", _basic_lesson(["old"]))
        scan_lessons([tmp_path])
        _write_lesson(tmp_path / "new.md", _basic_lesson(["brand-new"]))
        calls = _count_parses(monkeypatch)
        lessons = scan_lessons([tmp_path])
        assert calls["n"] == 1
        keywords = {kw for lesson in lessons for kw in lesson["keywords"]}
        assert keywords == {"old", "brand-new"}

    def test_deleted_file_disappears(self, tmp_path, monkeypatch):
        gone = tmp_path / "gone.md"
        _write_lesson(gone, _basic_lesson(["gone"]))
        _write_lesson(tmp_path / "kept.md", _basic_lesson(["kept"]))
        scan_lessons([tmp_path])
        gone.unlink()
        calls = _count_parses(monkeypatch)
        lessons = scan_lessons([tmp_path])
        assert calls["n"] == 0
        assert [kw for lesson in lessons for kw in lesson["keywords"]] == ["kept"]

    def test_mid_session_write_is_visible_on_next_scan(self, tmp_path):
        """A lesson written after the first scan must match on the next call."""
        _write_lesson(tmp_path / "existing.md", _basic_lesson(["existing"]))
        first = scan_lessons([tmp_path])
        assert [lesson["keywords"][0] for lesson in first] == ["existing"]
        _write_lesson(
            tmp_path / "fresh.md",
            "---\nmatch:\n  keywords:\n    - freshly-written\n"
            "  session_categories:\n    - code\n"
            "status: active\n---\n# Fresh\nNew body.\n",
        )
        second = scan_lessons([tmp_path])
        by_kw = {lesson["keywords"][0]: lesson for lesson in second}
        assert "freshly-written" in by_kw
        assert by_kw["freshly-written"]["session_categories"] == ["code"]
        assert "New body." in by_kw["freshly-written"]["body"]

    def test_disk_cache_survives_memory_reset(self, tmp_path, monkeypatch):
        _write_lesson(tmp_path / "foo.md", _basic_lesson(["cached"]))
        scan_lessons([tmp_path])  # persist to disk
        clear_scan_cache()  # drop memory; disk stays (simulates a new process)
        calls = _count_parses(monkeypatch)
        lessons = scan_lessons([tmp_path])
        assert calls["n"] == 0
        assert lessons[0]["keywords"] == ["cached"]

    def test_empty_frontmatter_invalidates_version_6_disk_cache(self, tmp_path, monkeypatch):
        import re

        path = tmp_path / "empty.md"
        _write_lesson(path, "---\n---\nkeywords: foo\n---\nrest\n")
        stat = path.stat()
        # Populate a real disk cache using the pre-fix parser and schema.
        with monkeypatch.context() as old:
            old.setattr(lesson_matcher_mod, "_CACHE_VERSION", 6)
            old.setattr(
                lesson_matcher_mod,
                "_FRONTMATTER_RE",
                re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL),
            )
            stale = scan_lessons([tmp_path])
            assert stale[0]["keywords"] == ["foo"]
            assert stale[0]["body"] == "rest"

        clear_scan_cache()  # Upgrade/restart without changing the lesson file.
        assert path.stat().st_mtime_ns == stat.st_mtime_ns
        assert path.stat().st_size == stat.st_size
        calls = _count_parses(monkeypatch)
        assert scan_lessons([tmp_path]) == []
        assert calls["n"] == 1

    def test_malformed_disk_entry_is_reparsed(self, tmp_path, monkeypatch):
        path = tmp_path / "foo.md"
        _write_lesson(path, _basic_lesson(["reparsed"]))
        stat = path.stat()
        cache_file = Path(os.environ["GPTME_LESSON_SCAN_CACHE"]) / "scan-v1.json"
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "files": {
                        str(path.resolve()): {
                            "mtime_ns": stat.st_mtime_ns,
                            "size": stat.st_size,
                            "lesson": {"keywords": ["incomplete"]},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        clear_scan_cache()
        calls = _count_parses(monkeypatch)

        lessons = scan_lessons([tmp_path])

        assert calls["n"] == 1
        assert lessons[0]["keywords"] == ["reparsed"]

    def test_disk_entry_missing_scalar_fields_is_reparsed(self, tmp_path, monkeypatch):
        path = tmp_path / "foo.md"
        _write_lesson(path, _basic_lesson(["reparsed"]))
        stat = path.stat()
        cache_file = Path(os.environ["GPTME_LESSON_SCAN_CACHE"]) / "scan-v1.json"
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "files": {
                        str(path.resolve()): {
                            "mtime_ns": stat.st_mtime_ns,
                            "size": stat.st_size,
                            "lesson": {
                                "keywords": ["stale"],
                                "patterns": [],
                                "tags": [],
                                "harness_restrict": [],
                                "session_categories": [],
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        clear_scan_cache()
        calls = _count_parses(monkeypatch)

        lessons = scan_lessons([tmp_path])

        assert calls["n"] == 1
        assert lessons[0]["keywords"] == ["reparsed"]

    def test_session_categories_round_trip_through_cache(self, tmp_path):
        content = (
            "---\nmatch:\n  keywords:\n    - foo\n"
            "  session_categories:\n    - code\n    - infrastructure\n"
            "status: active\n---\n# Title\n"
        )
        _write_lesson(tmp_path / "foo.md", content)
        first = scan_lessons([tmp_path])
        second = scan_lessons([tmp_path])
        assert first[0]["session_categories"] == ["code", "infrastructure"]
        assert second[0]["session_categories"] == ["code", "infrastructure"]

    def test_inactive_file_is_cached_as_skip_not_reparsed(self, tmp_path, monkeypatch):
        _write_lesson(tmp_path / "foo.md", _basic_lesson(["foo"], status="deprecated"))
        assert scan_lessons([tmp_path]) == []
        calls = _count_parses(monkeypatch)
        assert scan_lessons([tmp_path]) == []
        assert calls["n"] == 0

    def test_caller_mutation_does_not_corrupt_cache(self, tmp_path):
        _write_lesson(tmp_path / "foo.md", _basic_lesson(["original"]))
        first = scan_lessons([tmp_path])
        first[0]["keywords"].append("mutated")
        second = scan_lessons([tmp_path])
        assert second[0]["keywords"] == ["original"]

    def test_permission_change_invalidates_cached_lesson(self, tmp_path, monkeypatch):
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        cached_file = dir_a / "foo.md"
        _write_lesson(cached_file, _basic_lesson(["cached-but-now-unreadable"]))
        _write_lesson(dir_b / "foo.md", _basic_lesson(["readable-fallback"]))
        assert scan_lessons([dir_a, dir_b])[0]["keywords"] == ["cached-but-now-unreadable"]

        real_access = os.access
        monkeypatch.setattr(
            os,
            "access",
            lambda path, mode: False if Path(path) == cached_file else real_access(path, mode),
        )

        assert scan_lessons([dir_a, dir_b])[0]["keywords"] == ["readable-fallback"]

    def test_scan_evicts_entries_from_abandoned_roots(self, tmp_path):
        old_root = tmp_path / "old"
        current_root = tmp_path / "current"
        old_file = old_root / "old.md"
        current_file = current_root / "current.md"
        _write_lesson(old_file, _basic_lesson(["old"]))
        _write_lesson(current_file, _basic_lesson(["current"]))

        scan_lessons([old_root])
        assert str(old_file.resolve()) in lesson_matcher_mod._parse_cache

        scan_lessons([current_root])
        assert str(old_file.resolve()) not in lesson_matcher_mod._parse_cache
        assert str(current_file.resolve()) in lesson_matcher_mod._parse_cache

    def test_scan_evicts_entry_shadowed_by_earlier_directory(self, tmp_path):
        earlier_root = tmp_path / "earlier"
        later_root = tmp_path / "later"
        later_file = later_root / "foo.md"
        _write_lesson(later_file, _basic_lesson(["later"]))

        scan_lessons([later_root])
        assert str(later_file.resolve()) in lesson_matcher_mod._parse_cache

        _write_lesson(earlier_root / "foo.md", _basic_lesson(["earlier"]))
        lessons = scan_lessons([earlier_root, later_root])

        assert lessons[0]["keywords"] == ["earlier"]
        assert str(later_file.resolve()) not in lesson_matcher_mod._parse_cache


# ---------------------------------------------------------------------------
# filter_by_session_category
# ---------------------------------------------------------------------------


class TestFilterBySessionCategory:
    def _make(self, cats: list[str]) -> dict:
        return {"session_categories": cats, "title": "test"}

    def test_unrestricted_always_passes(self):
        lessons = [self._make([])]
        assert filter_by_session_category(lessons, "code") == lessons
        assert filter_by_session_category(lessons, None) == lessons

    def test_matching_category_passes(self):
        lessons = [self._make(["code", "infrastructure"])]
        assert filter_by_session_category(lessons, "code") == lessons
        assert filter_by_session_category(lessons, "infrastructure") == lessons

    def test_non_matching_category_excluded(self):
        lessons = [self._make(["code"])]
        assert filter_by_session_category(lessons, "social") == []

    def test_unknown_category_excludes_restricted(self):
        lessons = [self._make(["code"])]
        assert filter_by_session_category(lessons, None) == []

    def test_empty_category_is_not_unknown(self):
        matching = self._make([""])
        nonmatching = self._make(["code"])
        assert filter_by_session_category([matching, nonmatching], "") == [matching]

    def test_case_insensitive(self):
        lessons = [self._make(["Code"])]
        assert filter_by_session_category(lessons, "code") == lessons


# ---------------------------------------------------------------------------
# filter_by_harness
# ---------------------------------------------------------------------------


class TestFilterByHarness:
    def _make(self, restrict: list[str]) -> dict:
        return {"harness_restrict": restrict, "title": "test"}

    def test_unrestricted(self):
        lessons = [self._make([])]
        assert filter_by_harness(lessons, "gptme") == lessons

    def test_allowed(self):
        lessons = [self._make(["claude-code"])]
        assert filter_by_harness(lessons, "claude-code") == lessons

    def test_blocked(self):
        lessons = [self._make(["gptme"])]
        assert filter_by_harness(lessons, "claude-code") == []

    def test_case_insensitive(self):
        lessons = [self._make(["Claude-Code"])]
        assert filter_by_harness(lessons, "claude-code") == lessons


# ---------------------------------------------------------------------------
# Holdout filtering
# ---------------------------------------------------------------------------


class TestHoldout:
    def _make(self, path: str, lesson_id: str | None = None) -> dict:
        return {"path": path, "id": lesson_id, "title": "t"}

    def test_parse_holdout_set(self):
        s = parse_holdout_set("foo, bar.md,baz/qux.md")
        assert "foo" in s
        assert "bar.md" in s
        assert "baz/qux.md" in s

    def test_is_held_out_by_stem(self):
        lesson = self._make("/lessons/workflow/foo.md")
        assert is_held_out(lesson, {"foo"})
        assert not is_held_out(lesson, {"bar"})

    def test_is_held_out_by_path_suffix(self):
        lesson = self._make("/lessons/workflow/foo.md")
        assert is_held_out(lesson, {"workflow/foo.md"})

    def test_is_held_out_by_path_suffix_without_extension(self):
        # Regression: the docstring advertises "full or partial path", but a
        # path-shaped token without the .md suffix never matched, silently
        # including a lesson the caller meant to hold out of an A/B run.
        lesson = self._make("/lessons/workflow/foo.md")
        assert is_held_out(lesson, {"workflow/foo"})
        assert not is_held_out(lesson, {"workflow/fo"})
        assert not is_held_out(lesson, {"other/foo"})

    def test_is_held_out_by_relative_path(self):
        lesson = self._make("workflow/foo.md")
        assert is_held_out(lesson, {"workflow/foo"})
        assert is_held_out(lesson, {"workflow/foo.md"})

    def test_is_held_out_by_id(self):
        lesson = self._make("/lessons/foo.md", lesson_id="my-lesson-id")
        assert is_held_out(lesson, {"my-lesson-id"})

    def test_filter_held_out_empty(self):
        lessons = [self._make("/lessons/foo.md")]
        assert filter_held_out(lessons, set()) == lessons

    def test_filter_held_out_removes(self):
        lessons = [
            self._make("/lessons/foo.md"),
            self._make("/lessons/bar.md"),
        ]
        result = filter_held_out(lessons, {"foo"})
        assert len(result) == 1
        assert "bar" in result[0]["path"]


# ---------------------------------------------------------------------------
# BM25 internals
# ---------------------------------------------------------------------------


class TestBM25Internals:
    def test_bm25_min_z_small_corpus(self):
        # n < 3 → -inf (always admit)
        assert _bm25_min_z(0) == -math.inf
        assert _bm25_min_z(1) == -math.inf
        assert _bm25_min_z(2) == -math.inf

    def test_bm25_min_z_scales_with_n(self):
        # For large n approaches BM25_MIN_Z
        large = _bm25_min_z(10000)
        assert abs(large - BM25_MIN_Z) < 0.01

    def test_bm25_min_z_standout_fraction(self):
        # For n=5: max_attainable = 4/sqrt(5) ≈ 1.789 → min_z = 0.8 × 1.789 ≈ 1.43
        result = _bm25_min_z(5)
        expected = BM25_STANDOUT_FRACTION * (4 / math.sqrt(5))
        assert abs(result - expected) < 1e-9

    def test_bm25_zscores_empty(self):
        zs = _bm25_zscores([0.0, 0.0, 0.0])
        assert zs == [0.0, 0.0, 0.0]

    def test_bm25_zscores_one_nonzero(self):
        zs = _bm25_zscores([5.0, 0.0, 0.0])
        assert zs == [0.0, 0.0, 0.0]

    def test_bm25_zscores_two_nonzero(self):
        zs = _bm25_zscores([10.0, 5.0, 0.0])
        # mean=7.5, sd=2.5 → z(10)=1.0, z(5)=-1.0, z(0)=0.0
        assert abs(zs[0] - 1.0) < 1e-9
        assert abs(zs[1] - (-1.0)) < 1e-9
        assert zs[2] == 0.0

    def test_bm25_zscores_uniform(self):
        # All equal → sd=0 → nominal z of sqrt(n-1) so the z-gate admits them.
        # For n=3: sqrt(2)≈1.414 always exceeds _bm25_min_z(3)≈0.924.
        import math

        zs = _bm25_zscores([5.0, 5.0, 5.0])
        expected = math.sqrt(2)
        assert zs == [expected, expected, expected]

    def test_bm25_score_zero_for_no_overlap(self):
        index = _build_bm25_index(
            [{"description": "merge conflict", "title": "git", "keywords": [], "when_to_use": ""}]
        )
        score = _bm25_score(["pytest", "testing"], index["corpus"][0], index)
        assert score == 0.0

    def test_bm25_score_positive_for_overlap(self):
        index = _build_bm25_index(
            [
                {
                    "description": "merge conflict",
                    "title": "git",
                    "keywords": ["merge"],
                    "when_to_use": "",
                }
            ]
        )
        score = _bm25_score(["merge", "conflict"], index["corpus"][0], index)
        assert score > 0.0


# ---------------------------------------------------------------------------
# score_lessons (integration)
# ---------------------------------------------------------------------------


class TestScoreLessons:
    def _make_lesson(
        self,
        path: str,
        keywords: list[str],
        description: str = "",
        patterns: list[str] | None = None,
    ) -> dict:
        return {
            "path": path,
            "title": path.split("/")[-1].removesuffix(".md"),
            "id": None,
            "keywords": keywords,
            "patterns": patterns or [],
            "skill_name": None,
            "description": description,
            "when_to_use": "",
            "tags": [],
            "harness_restrict": [],
            "session_categories": [],
            "is_skill": False,
            "body": "",
            "n_keywords": len(keywords),
        }

    def test_keyword_match_scores_higher(self):
        lessons = [
            self._make_lesson("lessons/a.md", ["merge conflict"]),
            self._make_lesson("lessons/b.md", ["testing"]),
        ]
        results = score_lessons(lessons, "I have a merge conflict", use_bm25=False)
        assert len(results) >= 1
        assert results[0]["path"] == "lessons/a.md"

    def test_no_match_returns_empty(self):
        lessons = [self._make_lesson("lessons/a.md", ["merge conflict"])]
        results = score_lessons(lessons, "unrelated query about databases", use_bm25=False)
        assert results == []

    def test_max_results_limit(self):
        lessons = [self._make_lesson(f"lessons/{i}.md", ["merge"]) for i in range(10)]
        results = score_lessons(lessons, "merge conflict", max_results=3, use_bm25=False)
        assert len(results) <= 3

    def test_wildcard_keyword_matches(self):
        lessons = [self._make_lesson("lessons/a.md", ["git*"])]
        results = score_lessons(lessons, "run git status", use_bm25=False)
        assert len(results) == 1

    def test_pattern_match(self):
        lessons = [self._make_lesson("lessons/a.md", [], patterns=[r"already fixed on.*branch"])]
        results = score_lessons(
            lessons, "check if already fixed on the target branch", use_bm25=False
        )
        assert len(results) == 1

    def test_pathological_pattern_times_out(self):
        lessons = [self._make_lesson("lessons/a.md", [], patterns=[r"^(a+)+$"])]
        prompt = "a" * 30_000 + "!"

        assert score_lessons(lessons, prompt, use_bm25=False) == []

    def test_invalid_pattern_is_ignored(self):
        lessons = [self._make_lesson("lessons/a.md", [], patterns=["["])]

        assert score_lessons(lessons, "anything", use_bm25=False) == []

    def test_results_sorted_descending(self):
        lessons = [
            self._make_lesson("lessons/a.md", ["merge"]),
            self._make_lesson("lessons/b.md", ["merge", "conflict"]),
        ]
        results = score_lessons(lessons, "merge conflict", use_bm25=False)
        assert len(results) == 2
        assert results[0]["score"] >= results[1]["score"]

    def test_matched_by_populated(self):
        lessons = [self._make_lesson("lessons/a.md", ["merge conflict"])]
        results = score_lessons(lessons, "merge conflict here", use_bm25=False)
        assert "merge conflict" in results[0]["matched_by"]

    def test_bm25_enabled_finds_semantic_match(self):
        lessons = [
            self._make_lesson(
                "lessons/retrieval.md",
                [],
                description="gptme-rag retrieval upstreaming index semantic search",
            ),
            self._make_lesson("lessons/other.md", [], description="social media posts"),
        ]
        results = score_lessons(lessons, "rag upstreaming semantic retrieval", use_bm25=True)
        # With only one nonzero score, the below-floor corpus bypass admits the
        # sole overlap despite its degenerate z-score.
        assert results, "BM25 should admit the retrieval lesson on a 2-item corpus"
        assert results[0]["path"] == "lessons/retrieval.md"

    def test_bm25_two_nonzero_scores_excludes_weaker_overlap(self, monkeypatch):
        lessons = [
            self._make_lesson("lessons/strong.md", [], description="strong"),
            self._make_lesson("lessons/weak.md", [], description="weak"),
        ]
        monkeypatch.setattr(
            "gptme_rag.lesson_matcher._bm25_score",
            lambda _query, doc, _index: 100.0 if "strong" in doc else 0.1,
        )

        results = score_lessons(lessons, "query", use_bm25=True)

        assert [result["path"] for result in results] == ["lessons/strong.md"]

    def test_bm25_tied_scores_both_contribute(self, monkeypatch):
        """Two lessons with identical BM25 scores should both receive contribution.

        When all nonzero BM25 scores are equal, sd=0 so _bm25_zscores used to
        return [0.0, 0.0].  With _bm25_min_z(-inf) for n<3 the gate was met,
        but for n>=4 _bm25_min_z(n)>1.0 would reject tied lessons with a flat
        nominal-z of 1.0.  The fix assigns nominal_z=sqrt(n-1) which always
        exceeds the gate value.
        """
        lessons = [
            self._make_lesson("lessons/a.md", [], description="foo bar baz"),
            self._make_lesson("lessons/b.md", [], description="foo bar baz"),
        ]
        # Force identical nonzero BM25 scores for both lessons.
        monkeypatch.setattr(
            "gptme_rag.lesson_matcher._bm25_score",
            lambda _q, doc, _i: 100.0 if doc else 0.0,
        )
        results = score_lessons(lessons, "foo bar baz", use_bm25=True)
        assert len(results) == 2, "Both lessons should be admitted when tied on BM25"

    def test_bm25_tied_scores_n4_admitted(self, monkeypatch):
        """Four lessons with identical BM25 scores should all be admitted.

        For n=4, _bm25_min_z(4)≈1.2 > 1.0, so a flat nominal z of 1.0 was
        failing the gate and silently dropping all tied lessons.  The fix uses
        sqrt(n-1)=sqrt(3)≈1.73 which passes the gate for any n.
        """
        lessons = [
            self._make_lesson(f"lessons/{c}.md", [], description="foo bar baz") for c in "abcd"
        ]
        # All four lessons get identical nonzero BM25 scores.
        monkeypatch.setattr(
            "gptme_rag.lesson_matcher._bm25_score",
            lambda _q, doc, _i: 100.0 if doc else 0.0,
        )
        results = score_lessons(lessons, "foo bar baz", use_bm25=True)
        assert len(results) == 4, f"All 4 tied lessons should be admitted, got {len(results)}"

    def test_bm25_disabled(self):
        lessons = [
            self._make_lesson(
                "lessons/bm25.md",
                [],
                description="merge conflict resolution strategy",
            ),
        ]
        # Without BM25 and no keywords, nothing should match
        results = score_lessons(lessons, "merge conflict", use_bm25=False)
        assert results == []

    def test_score_field_present(self):
        lessons = [self._make_lesson("lessons/a.md", ["merge"])]
        results = score_lessons(lessons, "merge conflict", use_bm25=False)
        assert "score" in results[0]
        assert isinstance(results[0]["score"], float)


# ---------------------------------------------------------------------------
# scan_lessons + score_lessons (filesystem integration)
# ---------------------------------------------------------------------------


class TestScanAndScore:
    def test_end_to_end(self, tmp_path):
        """scan_lessons then score_lessons returns matching lessons."""
        _write_lesson(
            tmp_path / "git-workflow.md",
            (
                "---\nmatch:\n  keywords:\n    - merge conflict\n    - rebase\n"
                "status: active\ndescription: Git workflow patterns for resolving conflicts.\n"
                "---\n# Git Workflow\nBody.\n"
            ),
        )
        _write_lesson(
            tmp_path / "testing.md",
            (
                "---\nmatch:\n  keywords:\n    - pytest\n    - unit test\n"
                "status: active\n---\n# Testing Patterns\nBody.\n"
            ),
        )
        lessons = scan_lessons([tmp_path])
        assert len(lessons) == 2

        results = score_lessons(lessons, "I have a merge conflict to resolve")
        assert any("git-workflow" in r["path"] for r in results)

    def test_session_category_gate_end_to_end(self, tmp_path):
        _write_lesson(
            tmp_path / "code.md",
            (
                "---\nmatch:\n  keywords:\n    - pytest\n"
                "  session_categories:\n    - code\n"
                "status: active\n---\n# Code Patterns\n"
            ),
        )
        _write_lesson(
            tmp_path / "social.md",
            (
                "---\nmatch:\n  keywords:\n    - pytest\n"
                "  session_categories:\n    - social\n"
                "status: active\n---\n# Social Patterns\n"
            ),
        )
        lessons = scan_lessons([tmp_path])
        code_lessons = filter_by_session_category(lessons, "code")
        results = score_lessons(code_lessons, "run pytest", use_bm25=False)
        paths = {r["path"] for r in results}
        assert any("code" in p for p in paths)
        assert not any("social" in p for p in paths)


class TestDescriptorStopwords:
    def test_agent_corpus_generic_tokens_are_stopwords(self):
        from gptme_rag.lesson_matcher import _DESCRIPTOR_STOPWORDS, _descriptor_tokens

        # These fire on nearly every skill in an agent corpus; dropping them from the
        # stopword set made descriptor scores degrade toward a constant (parity run
        # 2026-08-20). Guard the set against being "simplified" again.
        for word in (
            "agent",
            "agents",
            "task",
            "tool",
            "tools",
            "code",
            "project",
            "work",
            "run",
            "build",
            "process",
            "debug",
            "use",
            "using",
        ):
            assert word in _DESCRIPTOR_STOPWORDS, word
        assert len(_DESCRIPTOR_STOPWORDS) >= 53
        assert _descriptor_tokens("agent template onboarding for agents") == {
            "template",
            "onboarding",
        }


class TestEffectiveStatus:
    """Agent Skills frontmatter has no top-level ``status``, so a deprecated
    SKILL.md can only record its lifecycle as ``metadata.status``."""

    def test_defaults_to_active(self):
        assert effective_status({}) == "active"
        assert effective_status({"status": "active"}) == "active"

    def test_nested_metadata_status_is_honored(self):
        assert effective_status({"metadata": {"status": "archived"}}) == "archived"

    def test_stale_top_level_active_does_not_mask_nested_deprecation(self):
        fm = {"status": "active", "metadata": {"status": "deprecated"}}
        assert effective_status(fm) == "deprecated"

    def test_non_dict_metadata_does_not_raise(self):
        assert effective_status({"metadata": "not-a-dict"}) == "active"
        assert effective_status({"metadata": ["a"]}) == "active"

    def test_non_string_status_fails_closed(self):
        """A malformed non-string status must NOT be treated as active.

        PyYAML parses `status: false` as a bool and `status: [deprecated]` as a
        list.  Only the exact string "active" may enable injection, otherwise a
        typo silently re-enables a deprecated lesson/skill.
        """
        assert effective_status({"status": False}) != "active"
        assert effective_status({"status": ["deprecated"]}) != "active"
        assert effective_status({"metadata": {"status": False}}) != "active"
        # An empty/whitespace status is "unset", not a deprecation.
        assert effective_status({"status": ""}) == "active"
        assert effective_status({"status": "  "}) == "active"

    def test_scan_lessons_skips_skill_with_only_nested_status(self, tmp_path: Path):
        skill_dir = tmp_path / "lifecycle-phase-index"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: lifecycle-phase-index\n"
            'description: "Route work through the lifecycle phases."\n'
            "metadata:\n  status: deprecated\n---\n# Deprecated\n"
        )

        assert scan_lessons([tmp_path]) == []

    def test_scan_lessons_keeps_skill_with_nested_active_status(self, tmp_path: Path):
        skill_dir = tmp_path / "still-live"
        skill_dir.mkdir()
        skill_path = skill_dir / "SKILL.md"
        skill_path.write_text(
            "---\nname: still-live\n"
            'description: "Do the live thing."\n'
            "metadata:\n  status: active\n---\n# Live\n"
        )

        assert [lesson["path"] for lesson in scan_lessons([tmp_path])] == [str(skill_path)]

    def test_regex_fallback_extracts_nested_metadata_status(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "yaml", None)
        content = (
            "---\nname: skill\nstatus: active\n"
            "metadata:\n  status: deprecated\n---\n# Title\nBody.\n"
        )

        fm, _ = extract_frontmatter(content)

        assert effective_status(fm) == "deprecated"

    def test_regex_fallback_ignores_status_inside_description_block_scalar(self, monkeypatch):
        """status: inside a description block scalar must not override metadata.status."""
        monkeypatch.setitem(sys.modules, "yaml", None)
        content = (
            "---\nname: skill\n"
            "metadata:\n"
            "  description: |\n"
            "    status: deprecated\n"
            "  status: active\n"
            "---\n# Title\nBody.\n"
        )

        fm, _ = extract_frontmatter(content)

        assert effective_status(fm) == "active"


# ---------------------------------------------------------------------------
# normalize_repo_slug
# ---------------------------------------------------------------------------


class TestNormalizeRepoSlug:
    def test_bare_slug_lowercased(self):
        assert normalize_repo_slug("gptme/gptme") == "gptme/gptme"

    def test_mixed_case_lowercased(self):
        assert normalize_repo_slug("ErikBjare/bob") == "erikbjare/bob"

    def test_strips_git_suffix(self):
        assert normalize_repo_slug("gptme/gptme.git") == "gptme/gptme"

    def test_https_url(self):
        assert normalize_repo_slug("https://github.com/gptme/gptme") == "gptme/gptme"

    def test_https_url_with_git_suffix(self):
        assert normalize_repo_slug("https://github.com/gptme/gptme.git") == "gptme/gptme"

    def test_https_url_mixed_case(self):
        assert normalize_repo_slug("https://github.com/ErikBjare/bob") == "erikbjare/bob"

    def test_ssh_remote(self):
        assert normalize_repo_slug("git@github.com:gptme/gptme.git") == "gptme/gptme"

    def test_ssh_remote_no_git_suffix(self):
        assert normalize_repo_slug("git@github.com:gptme/gptme") == "gptme/gptme"

    @pytest.mark.parametrize(
        "remote",
        [
            "ssh://git@github.com/gptme/gptme.git",
            "ssh://git@github.com/gptme/gptme",
            "ssh://git@github.com:22/gptme/gptme.git",
            "git+ssh://git@github.com/gptme/gptme.git",
            "git://github.com/gptme/gptme.git",
        ],
    )
    def test_url_scheme_remotes(self, remote):
        # #2356 L4: ``ssh://`` remotes were rejected, so repo-scoped lessons
        # never matched in clones that use them.
        assert normalize_repo_slug(remote) == "gptme/gptme"

    def test_ssh_url_with_extra_segments_is_none(self):
        assert normalize_repo_slug("ssh://git@host/group/sub/repo.git") is None

    def test_single_segment_is_none(self):
        assert normalize_repo_slug("gptme") is None

    def test_local_path_is_none(self):
        assert normalize_repo_slug("./gptme") is None
        assert normalize_repo_slug("/home/bob/bob") is None

    def test_empty_is_none(self):
        assert normalize_repo_slug("") is None

    def test_none_input_is_none(self):
        assert normalize_repo_slug(None) is None  # type: ignore[arg-type]

    def test_activitywatch_slug(self):
        assert normalize_repo_slug("ActivityWatch/aw-server-rust") == "activitywatch/aw-server-rust"


# ---------------------------------------------------------------------------
# filter_by_repo
# ---------------------------------------------------------------------------


def _make_lesson(repos: list[str] | None) -> dict:
    """Minimal lesson dict for filter_by_repo tests."""
    lesson: dict = {"keywords": ["x"], "path": "lessons/x.md", "session_categories": []}
    if repos is not None:
        slugs = [r for r in (normalize_repo_slug(s) for s in repos) if r]
        lesson["repos"] = slugs
        lesson["repos_restricted"] = bool(repos)
    else:
        lesson["repos"] = []
        lesson["repos_restricted"] = False
    return lesson


class TestFilterByRepo:
    def test_unrestricted_lesson_always_passes(self):
        lesson = _make_lesson(None)
        assert filter_by_repo([lesson], "gptme/gptme") == [lesson]

    def test_unrestricted_lesson_passes_when_repo_unknown(self):
        lesson = _make_lesson(None)
        assert filter_by_repo([lesson], None) == [lesson]

    def test_restricted_lesson_passes_for_matching_repo(self):
        lesson = _make_lesson(["gptme/gptme"])
        assert filter_by_repo([lesson], "gptme/gptme") == [lesson]

    def test_restricted_lesson_excluded_for_wrong_repo(self):
        lesson = _make_lesson(["gptme/gptme"])
        assert filter_by_repo([lesson], "erikbjare/bob") == []

    def test_restricted_lesson_excluded_when_repo_unknown(self):
        lesson = _make_lesson(["gptme/gptme"])
        assert filter_by_repo([lesson], None) == []

    def test_normalizes_current_repo_slug(self):
        lesson = _make_lesson(["gptme/gptme"])
        # Pass mixed-case; filter should normalise
        assert filter_by_repo([lesson], "Gptme/Gptme") == [lesson]

    def test_normalizes_current_repo_url(self):
        lesson = _make_lesson(["gptme/gptme"])
        assert filter_by_repo([lesson], "https://github.com/gptme/gptme") == [lesson]

    def test_empty_repos_field_treated_as_unrestricted(self):
        lesson = _make_lesson([])
        assert filter_by_repo([lesson], None) == [lesson]

    def test_mixed_restricted_and_unrestricted(self):
        free = _make_lesson(None)
        scoped = _make_lesson(["gptme/gptme"])
        result = filter_by_repo([free, scoped], "erikbjare/bob")
        assert result == [free]

    def test_multiple_repos_in_match(self):
        lesson = _make_lesson(["gptme/gptme", "activitywatch/aw-server-rust"])
        assert filter_by_repo([lesson], "gptme/gptme") == [lesson]
        assert filter_by_repo([lesson], "activitywatch/aw-server-rust") == [lesson]
        assert filter_by_repo([lesson], "erikbjare/bob") == []

    def test_all_invalid_repos_fail_closed(self):
        """A configured gate whose every entry is invalid must not become unrestricted."""
        lesson = _make_lesson(["./local", "gptme"])
        assert lesson["repos"] == []
        assert lesson["repos_restricted"] is True
        assert filter_by_repo([lesson], "gptme/gptme") == []
        assert filter_by_repo([lesson], None) == []


# ---------------------------------------------------------------------------
# match.repos frontmatter parsing
# ---------------------------------------------------------------------------


class TestReposFrontmatterParsing:
    def test_yaml_repos_field_parsed(self):
        """With PyYAML, match.repos is parsed into the lesson dict."""
        content = (
            "---\n"
            "match:\n"
            "  keywords: [datastore merge]\n"
            "  repos: [gptme/gptme, activitywatch/aw-server-rust]\n"
            "---\n"
            "# Title\nBody.\n"
        )
        fm, _ = extract_frontmatter(content)
        assert fm.get("match", {}).get("repos") == ["gptme/gptme", "activitywatch/aw-server-rust"]

    def test_regex_fallback_repos_field(self, monkeypatch):
        """Without PyYAML, match.repos must be parsed by the regex fallback."""
        monkeypatch.setitem(sys.modules, "yaml", None)
        content = (
            "---\n"
            "match:\n"
            "  keywords:\n"
            "    - datastore merge\n"
            "  repos:\n"
            "    - gptme/gptme\n"
            "---\n"
            "# Title\nBody.\n"
        )
        fm, _ = extract_frontmatter(content)
        assert fm.get("match", {}).get("repos") == ["gptme/gptme"]

    def test_top_level_repos_ignored(self, monkeypatch):
        """A top-level repos: key must not act as a match gate (same rule as session_categories)."""
        monkeypatch.setitem(sys.modules, "yaml", None)
        content = (
            "---\n"
            "repos: [gptme/gptme]\n"
            "match:\n"
            "  keywords: [datastore merge]\n"
            "---\n"
            "# Title\nBody.\n"
        )
        fm, _ = extract_frontmatter(content)
        assert "repos" not in fm.get("match", {})

    def test_scan_lessons_includes_repos(self, tmp_path):
        """scan_lessons returns the normalised repos list inside lesson dicts."""
        (tmp_path / "lesson.md").write_text(
            "---\n"
            "match:\n"
            "  keywords: [datastore merge]\n"
            "  repos: [gptme/gptme]\n"
            "---\n"
            "# Title\nBody.\n"
        )
        lessons = scan_lessons([tmp_path])
        assert len(lessons) == 1
        assert lessons[0]["repos"] == ["gptme/gptme"]
        assert lessons[0]["repos_restricted"] is True

    def test_scan_lessons_no_repos_field_defaults_empty(self, tmp_path):
        (tmp_path / "lesson.md").write_text(
            "---\nmatch:\n  keywords: [datastore merge]\n---\n# Title\nBody.\n"
        )
        lessons = scan_lessons([tmp_path])
        assert len(lessons) == 1
        assert lessons[0]["repos"] == []
        assert lessons[0]["repos_restricted"] is False

    def test_scan_lessons_invalid_repo_entry_dropped(self, tmp_path):
        """An invalid entry (e.g. single-segment or path) is silently dropped."""
        (tmp_path / "lesson.md").write_text(
            "---\n"
            "match:\n"
            "  keywords: [datastore merge]\n"
            "  repos: [gptme/gptme, ./local, gptme]\n"
            "---\n"
            "# Title\nBody.\n"
        )
        lessons = scan_lessons([tmp_path])
        assert lessons[0]["repos"] == ["gptme/gptme"]
        assert lessons[0]["repos_restricted"] is True

    def test_scan_lessons_all_invalid_repos_fail_closed(self, tmp_path):
        """All-invalid match.repos stays restricted so filter_by_repo excludes it."""
        (tmp_path / "lesson.md").write_text(
            "---\n"
            "match:\n"
            "  keywords: [datastore merge]\n"
            "  repos: [./local, gptme]\n"
            "---\n"
            "# Title\nBody.\n"
        )
        lessons = scan_lessons([tmp_path])
        assert len(lessons) == 1
        assert lessons[0]["repos"] == []
        assert lessons[0]["repos_restricted"] is True
        assert filter_by_repo(lessons, "gptme/gptme") == []
        assert filter_by_repo(lessons, None) == []

    def test_regex_fallback_all_invalid_repos_fail_closed(self, tmp_path, monkeypatch):
        """Regex fallback must not drop an all-invalid gate into unrestricted."""
        monkeypatch.setitem(sys.modules, "yaml", None)
        (tmp_path / "lesson.md").write_text(
            "---\n"
            "match:\n"
            "  keywords:\n"
            "    - datastore merge\n"
            "  repos:\n"
            "    - ./local\n"
            "    - gptme\n"
            "---\n"
            "# Title\nBody.\n"
        )
        lessons = scan_lessons([tmp_path])
        assert len(lessons) == 1
        assert lessons[0]["repos"] == []
        assert lessons[0]["repos_restricted"] is True
        assert filter_by_repo(lessons, "erikbjare/bob") == []


class TestScoreSkillDescriptorMinOverlap:
    """_score_skill_descriptor requires >=3 overlapping tokens (not 2).

    Prevents ambient workspace tokens (bob, gptme, session, autonomous) that
    appear in nearly every agent prompt from triggering unrelated skills.
    """

    def _make_skill(self, skill_name, description="", when_to_use="", tags=None):
        return {
            "is_skill": True,
            "skill_name": skill_name,
            "description": description,
            "when_to_use": when_to_use,
            "tags": tags or [],
        }

    def test_two_token_overlap_does_not_fire(self):
        """A skill sharing only 2 tokens with the prompt must score 0."""
        from gptme_rag.lesson_matcher import _score_skill_descriptor

        skill = self._make_skill(
            "marketing-blog-launch",
            description="Use to publish a gptme blog post",
            tags=["gptme", "blog"],
        )
        # Overlap is exactly {gptme, blog} = 2 tokens: fires at threshold 2,
        # must not fire at threshold 3. This pins the 2-vs-3 boundary.
        prompt = "bob autonomous session gptme blog code review"
        score, matched_by = _score_skill_descriptor(skill, prompt.lower())
        assert score == 0.0, f"Expected 0 but got {score} via {matched_by}"

    def test_three_token_overlap_fires(self):
        """A skill with exactly 3 specific token overlap must score > 0.

        Exactly 3 so this pins the lower boundary of the new threshold: the
        two-token test shows 2 scores 0, this shows 3 scores > 0 (and any
        larger overlap also fires, since the threshold is >= 3).
        """
        from gptme_rag.lesson_matcher import _score_skill_descriptor

        skill = self._make_skill(
            "marketing-blog-launch",
            when_to_use="publishing a blog post",
            tags=[],
        )
        prompt = "publishing blog post"  # overlap = {publishing, blog, post} = 3
        score, matched_by = _score_skill_descriptor(skill, prompt.lower())
        assert score > 0.0, f"Expected >0 but got {score}"

    def test_ambient_only_startup_prompt_scores_zero(self):
        """A skill with only ambient tokens (gptme/bob/session) must not fire on a generic startup prompt."""
        from gptme_rag.lesson_matcher import _score_skill_descriptor

        skill = self._make_skill(
            "deep-peer-research",
            description="Use to compare bob and gptme against peer projects",
            tags=["bob", "gptme"],
        )
        prompt = "you are bob starting an autonomous work session in the gptme workspace"
        score, _ = _score_skill_descriptor(skill, prompt.lower())
        assert score == 0.0


@pytest.mark.parametrize(
    "is_skill,exempt,expected", [(True, False, False), (False, False, True), (True, True, True)]
)
def test_skill_only_bm25_dial(monkeypatch, is_skill, exempt, expected):
    """A raised skill gate leaves ordinary lessons and caller exemptions intact."""
    lessons = [
        {
            "path": "target",
            "title": "",
            "description": "",
            "keywords": [],
            "patterns": [],
            "is_skill": is_skill,
        }
    ]
    lessons += [
        {"path": str(i), "title": "", "description": "", "keywords": [], "patterns": []}
        for i in range(30)
    ]
    monkeypatch.setattr(
        lesson_matcher_mod, "_build_bm25_index", lambda _: {"corpus": list(range(31))}
    )
    monkeypatch.setattr(lesson_matcher_mod, "_bm25_score", lambda query, doc, index: 100.0)
    monkeypatch.setattr(lesson_matcher_mod, "_bm25_zscores", lambda _: [4.1] + [0.0] * 30)
    baseline = score_lessons(lessons, "needle")
    assert [r["path"] for r in baseline] == ["target"]
    treated = score_lessons(
        lessons,
        "needle",
        skill_bm25_min_z=5.0,
        skill_bm25_exempt_paths={"target"} if exempt else (),
    )
    assert bool(treated) is expected
    if expected:
        assert treated == baseline
    lessons[0]["keywords"] = ["needle"]
    assert score_lessons(lessons, "needle", skill_bm25_min_z=5.0)[0]["path"] == "target"


@pytest.mark.parametrize("is_skill", [False, True])
@pytest.mark.parametrize("exempt", [False, True])
def test_bm25_min_z_override_suppresses_weak_matches(monkeypatch, is_skill, exempt):
    """Use real z-scores to verify independent lesson/skill dials and exemptions."""
    # One target lesson (no keywords — BM25-only path) plus 30 noise lessons
    lessons = [{"path": "target", "title": "", "description": "", "keywords": [], "patterns": []}]
    lessons += [
        {"path": str(i), "title": "", "description": "", "keywords": [], "patterns": []}
        for i in range(30)
    ]
    lessons[0]["is_skill"] = is_skill
    exempt_paths = ["target"] if exempt else []
    # Two strong overlaps and 29 weak ones produce a real standout z≈4.24.
    monkeypatch.setattr(
        lesson_matcher_mod, "_build_bm25_index", lambda _: {"corpus": list(range(31))}
    )
    monkeypatch.setattr(
        lesson_matcher_mod,
        "_bm25_score",
        lambda query, doc, index: [100.0, 80.0][doc] if doc < 2 else 1.0,
    )

    baseline = score_lessons(lessons, "needle")
    assert [r["path"] for r in baseline] == ["target"]

    # 4.25 is below the adaptive cap (~4.31), but above the target's z.
    strict = score_lessons(lessons, "needle", bm25_min_z=4.25, skill_bm25_exempt_paths=exempt_paths)
    assert bool(strict) is is_skill

    skill_strict = score_lessons(
        lessons, "needle", skill_bm25_min_z=4.25, skill_bm25_exempt_paths=exempt_paths
    )
    assert bool(skill_strict) is (not is_skill or exempt)

    both_strict = score_lessons(
        lessons,
        "needle",
        bm25_min_z=4.25,
        skill_bm25_min_z=4.25,
        skill_bm25_exempt_paths=exempt_paths,
    )
    assert bool(both_strict) is (is_skill and exempt)

    assert score_lessons(lessons, "needle", bm25_min_z=None) == baseline
    lessons[0]["keywords"] = ["needle"]
    assert (
        score_lessons(lessons, "needle", bm25_min_z=4.25, skill_bm25_min_z=4.25)[0]["path"]
        == "target"
    )


class TestSkillNameWordBoundary:
    """Skill names match on word boundaries, not substrings (gptme/gptme#4869)."""

    @staticmethod
    def _skill(name: str) -> list[dict]:
        return [
            {
                "path": f"skills/{name}/SKILL.md",
                "title": name,
                "id": None,
                "keywords": [],
                "patterns": [],
                "skill_name": name,
                "description": "",
                "when_to_use": "",
                "tags": [],
                "harness_restrict": [],
                "session_categories": [],
                "is_skill": True,
                "body": "",
                "n_keywords": 0,
            }
        ]

    @staticmethod
    def _hits(name: str, prompt: str) -> bool:
        return bool(score_lessons(TestSkillNameWordBoundary._skill(name), prompt, use_bm25=False))

    @pytest.mark.parametrize(
        "prompt",
        [
            "send the report",
            "fix the backend",
            "depend on it",
            "pending review",
            "the end of the file",
            "see path/to/end",
            "GET /endpoint",
        ],
    )
    def test_short_name_end_does_not_fire_in_prose(self, prompt):
        assert not self._hits("end", prompt)

    @pytest.mark.parametrize(
        "prompt", ["/end", "run skill:end now", "use /skill:end", "run the end skill"]
    )
    def test_short_name_end_fires_on_explicit_invocation(self, prompt):
        assert self._hits("end", prompt)

    @pytest.mark.parametrize(
        "name,prompt",
        [
            ("ship", "our relationship"),
            ("spec", "inspect the code"),
            ("auth", "the author said"),
            ("plan", "an explanation"),
        ],
    )
    def test_short_names_do_not_fire_inside_words(self, name, prompt):
        assert not self._hits(name, prompt)

    def test_long_name_not_matched_inside_longer_token(self):
        assert not self._hits("research", "researcher notes")

    def test_long_and_hyphenated_names_match_on_boundary(self):
        assert self._hits("research", "do some research today")
        assert self._hits("python-repl", "use the python-repl")
        assert self._hits("python-repl", "use the python repl")
        assert self._hits("python-repl", "use the pythonrepl")


def test_utf8_bom_lesson_is_scanned(tmp_path: Path):
    """Windows editors may save lessons with a UTF-8 BOM before the frontmatter."""
    _write_lesson(tmp_path / "bom.md", "\ufeff" + _basic_lesson(["alpha"]))

    lessons = lesson_matcher_mod.scan_lessons([tmp_path])

    assert [lesson["keywords"] for lesson in lessons] == [["alpha"]]


def test_frontmatter_fence_ignores_triple_dash_inside_a_scalar():
    """A ``---`` inside a quoted YAML value must not end the frontmatter (#3416)."""
    from gptme_rag.lesson_matcher import extract_frontmatter

    content = '---\ndescription: "---"\nmatch:\n  keywords: [alpha]\n---\n# Body\n'
    fm, body = extract_frontmatter(content)
    assert fm.get("match", {}).get("keywords") == ["alpha"], fm
    assert "Body" in body


def test_frontmatter_fence_requires_a_whole_line():
    from gptme_rag.lesson_matcher import extract_frontmatter

    # An opening fence needs its own line; ``---not-a-fence`` is not frontmatter.
    fm, body = extract_frontmatter("---oops\ndescription: x\n---\n# Body\n")
    assert fm == {}
    assert body.startswith("---oops")

    # A closing fence followed by EOF is accepted.
    fm, body = extract_frontmatter("---\ndescription: x\n---")
    assert fm.get("description") == "x"
    assert body == ""
