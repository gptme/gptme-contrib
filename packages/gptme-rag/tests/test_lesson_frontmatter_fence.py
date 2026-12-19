"""Frontmatter fence regressions for gptme-contrib#3416 review findings."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from gptme_rag.lesson_matcher import clear_scan_cache, extract_frontmatter, scan_lessons


@pytest.fixture(autouse=True)
def _isolate_lesson_scan_cache(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("GPTME_LESSON_SCAN_CACHE", str(tmp_path_factory.mktemp("lesson-scan-cache")))
    clear_scan_cache()
    yield
    clear_scan_cache()


def test_frontmatter_fence_accepts_crlf():
    fm, body = extract_frontmatter(
        "---\r\ndescription: x\r\nmatch:\r\n  keywords: [alpha]\r\n---\r\n# Body\r\n"
    )
    assert fm.get("match", {}).get("keywords") == ["alpha"], fm
    assert body.startswith("# Body")


def test_frontmatter_fence_accepts_crlf_without_pyyaml(monkeypatch):
    """The regex fallback must also see CRLF frontmatter (``$`` stops at ``\\n``)."""
    monkeypatch.setitem(sys.modules, "yaml", None)  # `import yaml` -> ImportError
    fm, _ = extract_frontmatter(
        "---\r\ndescription: x\r\nmatch:\r\n  keywords: [alpha]\r\n---\r\n# Body\r\n"
    )
    assert fm.get("match", {}).get("keywords") == ["alpha"], fm


def test_scan_cache_from_old_parser_is_not_trusted(tmp_path):
    """A ``None`` cached by the truncating parser (#3416) must not outlive the fix."""
    path = tmp_path / "foo.md"
    path.write_text(
        '---\ndescription: "---"\nmatch:\n  keywords: [alpha]\nstatus: active\n---\n# Body\n',
        encoding="utf-8",
    )
    stat = path.stat()
    cache_file = Path(os.environ["GPTME_LESSON_SCAN_CACHE"]) / "scan-v1.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        json.dumps(
            {
                # v5 is what master (the truncating parser) wrote before this fix
                "version": 5,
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
    lessons = scan_lessons([tmp_path])
    assert [lesson["keywords"] for lesson in lessons] == [["alpha"]]
