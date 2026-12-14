"""Importing the lesson matcher must stay cheap: it runs in a fresh process per hook call."""

from __future__ import annotations

import json
import subprocess
import sys


def _loaded_after(import_stmt: str, names: list[str]) -> dict[str, bool]:
    code = (
        f"{import_stmt}\nimport sys\n"
        f"import json\nprint(json.dumps({{n: n in sys.modules for n in {names!r}}}))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout
    return json.loads(out)


def test_lesson_matcher_import_skips_regex_and_observability():
    loaded = _loaded_after(
        "from gptme_rag.lesson_matcher import scan_lessons",
        ["regex", "gptme_rag.observability"],
    )
    assert loaded == {"regex": False, "gptme_rag.observability": False}


def test_observability_names_still_importable_from_package():
    import gptme_rag

    for name in (
        "IndexHealth",
        "InjectionStats",
        "assess_index_health",
        "log_injection",
        "summarize_injections",
    ):
        assert name in gptme_rag.__all__
        assert getattr(gptme_rag, name).__module__ == "gptme_rag.observability"


def test_from_import_resolves_on_cold_package():
    # A fresh process, so the name is not yet cached in the module globals and
    # the from-import has to go through the package __getattr__.
    code = (
        "from gptme_rag import IndexHealth\n"
        "import json\n"
        "print(json.dumps(IndexHealth.__module__))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout
    assert json.loads(out) == "gptme_rag.observability"


def test_pattern_scoring_loads_regex_on_first_use():
    # The match timeout itself is pinned by
    # test_lesson_matcher.py::test_pathological_pattern_times_out (stdlib `re`
    # would hang there); this checks the lazy import is still the `regex` module.
    code = """
import json, sys
from gptme_rag.lesson_matcher import score_lessons
before = "regex" in sys.modules
lesson = {
    "path": "/x/l.md", "title": "T", "id": None, "keywords": [],
    "patterns": [r"git(hub)?\\s+push"], "skill_name": None, "description": "",
    "when_to_use": "", "tags": [], "harness_restrict": [], "session_categories": [],
    "is_skill": False, "repos_restricted": False, "body": "b", "n_keywords": 0,
}
paths = [r["path"] for r in score_lessons([lesson], "please GitHub push the branch")]
print(json.dumps([before, "regex" in sys.modules, paths]))
"""
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout
    assert json.loads(out) == [False, True, ["/x/l.md"]]
