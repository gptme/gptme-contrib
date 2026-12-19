"""Regression tests: a UTF-8 BOM must not hide lesson frontmatter.

Split from ``test_lesson_matcher.py`` because that module is over the 2000-line
file-size ratchet budget.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from gptme_rag import lesson_matcher as lesson_matcher_mod
from gptme_rag.lesson_matcher import (
    clear_scan_cache,
    extract_frontmatter,
    scan_lessons,
)


@pytest.fixture(autouse=True)
def _isolate_lesson_scan_cache(tmp_path_factory, monkeypatch):
    cache_dir = tmp_path_factory.mktemp("lesson-scan-cache")
    monkeypatch.setenv("GPTME_LESSON_SCAN_CACHE", str(cache_dir))
    clear_scan_cache()
    yield
    clear_scan_cache()


def _count_parses(monkeypatch):
    calls = {"n": 0}
    real = lesson_matcher_mod._parse_lesson_file

    def wrapped(path: Path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(lesson_matcher_mod, "_parse_lesson_file", wrapped)
    return calls


def test_extract_frontmatter_strips_utf8_bom():
    content = "\ufeff---\nmatch:\n  keywords:\n    - alpha\n---\n# T\n"
    fm, body = extract_frontmatter(content)
    assert fm.get("match", {}).get("keywords") == ["alpha"]
    assert "# T" in body


def test_parse_lesson_file_reads_bom_encoded_file(tmp_path):
    path = tmp_path / "lesson.md"
    path.write_text(
        "\ufeff---\nstatus: active\nmatch:\n  keywords:\n    - alpha\n---\n# T\n",
        encoding="utf-8",
    )
    lesson = lesson_matcher_mod._parse_lesson_file(path)
    assert lesson is not None
    assert lesson["keywords"] == ["alpha"]
    assert not lesson["body"].startswith("\ufeff")


def test_bom_lesson_cached_as_none_is_reparsed_after_version_bump(tmp_path, monkeypatch):
    """A v4 cache entry holding ``lesson: None`` for a BOM file must not survive.

    Before the BOM fix, a BOM-prefixed lesson parsed as body-only and cached
    ``None``; without the schema bump the stale skip would persist for users.
    """
    path = tmp_path / "bom.md"
    path.write_text(
        "\ufeff---\nstatus: active\nmatch:\n  keywords:\n    - bomfix\n---\n# B\n",
        encoding="utf-8",
    )
    stat = path.stat()
    cache_file = Path(os.environ["GPTME_LESSON_SCAN_CACHE"]) / "scan-v1.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        json.dumps(
            {
                "version": 4,
                "files": {
                    str(path.resolve()): {
                        "mtime_ns": stat.st_mtime_ns,
                        "size": stat.st_size,
                        "lesson": None,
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
    assert lessons[0]["keywords"] == ["bomfix"]
