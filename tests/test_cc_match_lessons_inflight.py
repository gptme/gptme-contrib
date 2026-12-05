"""Parallel tool calls of one session must not inject the same lesson twice.

Dedup is committed only after emission, so match-lessons claims kept lessons
under the session lock first (2026-12-05: 5 of 680 sessions got a duplicate).
"""

import importlib.util
import multiprocessing
from pathlib import Path

import pytest

HOOK_PATH = (
    Path(__file__).parent.parent / "scripts" / "claude-code-hooks" / "match-lessons.py"
)

LESSON = {"path": "lessons/l0.md", "title": "l0", "body": "x", "description": "d"}


@pytest.fixture
def hook(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("match_lessons", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path / "state")
    return module


def test_claim_skips_a_lesson_another_hook_is_emitting(hook, monkeypatch):
    clock = iter([100.0, 101.0, 101.0 + 2 * hook.HOOK_BUDGET_SECONDS, 500.0])
    monkeypatch.setattr(hook.time, "time", lambda: next(clock))
    assert hook.claim_inflight_lessons("s", [LESSON]) == [LESSON]
    # A parallel hook of the same session sees the live claim and skips it.
    assert hook.claim_inflight_lessons("s", [LESSON]) == []
    # A hook killed before emitting leaves the lesson retryable after the TTL.
    assert hook.claim_inflight_lessons("s", [LESSON]) == [LESSON]
    # Once committed as injected, an expired claim does not re-open it.
    hook.update_session_state("s", lambda st: st.update(injected=[LESSON["path"]]))
    assert hook.claim_inflight_lessons("s", [LESSON]) == []


def test_release_makes_a_claimed_lesson_eligible_again(hook):
    assert hook.claim_inflight_lessons("s", [LESSON]) == [LESSON]
    hook.claim_inflight_lessons("s", [LESSON], release=True)
    assert hook.claim_inflight_lessons("s", [LESSON]) == [LESSON]


def test_pretool_claim_respects_skill_pointers(hook):
    hook.update_session_state("s", lambda st: st.update(pointed=[LESSON["path"]]))
    assert hook.claim_inflight_lessons("s", [LESSON], "PreToolUse") == []
    assert hook.claim_inflight_lessons("s", [LESSON], "UserPromptSubmit") == [LESSON]


def test_concurrent_hooks_claim_a_lesson_once(hook):
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Barrier(6)
    results = ctx.Queue()

    def run():
        ready.wait(timeout=5)
        results.put(len(hook.claim_inflight_lessons("shared", [LESSON])))

    processes = [ctx.Process(target=run) for _ in range(6)]
    for process in processes:
        process.start()
    try:
        kept_counts = [results.get(timeout=10) for _ in processes]
    finally:
        for process in processes:
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()
    assert sum(kept_counts) == 1
