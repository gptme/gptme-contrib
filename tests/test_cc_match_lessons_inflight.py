"""Parallel tool calls of one session must not inject the same lesson twice.

Dedup is committed only after emission, so match-lessons claims kept lessons
under the session lock first (2026-12-05: 5 of 680 sessions got a duplicate).
"""

import importlib.util
import multiprocessing
import signal
import time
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
    monkeypatch.setattr(hook, "HOOK_BUDGET_SECONDS", 8.0)
    clock = iter([100.0, 101.0, 117.0, 500.0])
    monkeypatch.setattr(hook.time, "time", lambda: next(clock))
    assert hook.claim_inflight_lessons("s", [LESSON]) == [LESSON]
    # A parallel hook of the same session sees the live claim and skips it.
    assert hook.claim_inflight_lessons("s", [LESSON]) == []
    # A hook killed before emitting leaves the lesson retryable after the TTL.
    assert hook.claim_inflight_lessons("s", [LESSON]) == [LESSON]
    # Once committed as injected, an expired claim does not re-open it.
    hook.update_session_state("s", lambda st: st.update(injected=[LESSON["path"]]))
    assert hook.claim_inflight_lessons("s", [LESSON]) == []


@pytest.mark.parametrize("budget", [0, 0.001])
def test_disabled_or_small_budget_keeps_live_claims(hook, monkeypatch, budget):
    monkeypatch.setattr(hook, "HOOK_BUDGET_SECONDS", budget)
    clock = iter([100.0, 101.0])
    monkeypatch.setattr(hook.time, "time", lambda: next(clock))
    assert hook.claim_inflight_lessons("s", [LESSON]) == [LESSON]
    assert hook.claim_inflight_lessons("s", [LESSON]) == []


@pytest.mark.parametrize("failure_point", ["claim", "format"])
def test_alarm_timeout_releases_only_owned_claims(
    hook, tmp_path, monkeypatch, failure_point
):
    # Keep real session locking, claim persistence and the repeating SIGALRM.
    other = dict(LESSON, path="lessons/other.md")
    hook.claim_inflight_lessons("s", [other])
    for name in ("load_lesson_dirs", "scan_lessons", "score_memories"):
        monkeypatch.setattr(hook, name, lambda *a, **kw: [])
    for name in ("filter_by_harness", "filter_by_session_category", "filter_by_repo"):
        monkeypatch.setattr(hook, name, lambda lessons, *a: lessons)
    monkeypatch.setattr(
        hook,
        "score_lessons",
        lambda *a, **kw: [dict(LESSON, score=1), dict(other, score=1)],
    )
    monkeypatch.setattr(hook, "get_already_injected", lambda *a, **kw: set())
    monkeypatch.setattr(hook, "select_advisory_lessons", lambda matches, *a: matches)
    monkeypatch.setattr(
        hook, "_apply_lesson_dropout", lambda matches, *a, **kw: matches
    )
    monkeypatch.setattr(hook, "_log_lesson_events", lambda *a: None)
    monkeypatch.setattr(
        hook, "reserve_lesson_budget", lambda sid, matches, event: (matches, {})
    )
    original_update = hook.update_session_state
    updates = []

    def slow_release(sid, mutate):
        updates.append(sid)
        if len(updates) == 1:
            original_update(sid, mutate)
            if failure_point == "claim":
                # Interrupt after the claim save but before acquisition returns.
                time.sleep(0.1)
        else:
            # Cleanup takes longer than the refire interval.
            time.sleep(0.1)
            original_update(sid, mutate)

    monkeypatch.setattr(hook, "update_session_state", slow_release)
    monkeypatch.setattr(hook, "format_lessons", lambda *a, **kw: time.sleep(0.1))
    previous_handler = signal.getsignal(signal.SIGALRM)
    try:
        hook._arm_hook_budget(0.02)
        with pytest.raises(TimeoutError):
            hook._match_and_emit(
                {},
                "UserPromptSubmit",
                "s",
                None,
                "test",
                3,
                tmp_path,
                tmp_path,
                "code",
                "",
                "claude-code",
                set(),
            )
    finally:
        hook._disarm_hook_budget()
        signal.signal(signal.SIGALRM, previous_handler)
    monkeypatch.setattr(hook, "update_session_state", original_update)
    assert hook.claim_inflight_lessons("s", [LESSON, other]) == [LESSON]


@pytest.mark.parametrize("budget", [0, 8])
def test_expired_owner_cannot_release_a_successor_claim(hook, monkeypatch, budget):
    monkeypatch.setattr(hook, "HOOK_BUDGET_SECONDS", budget)
    now = [100.0]
    monkeypatch.setattr(hook.time, "time", lambda: now[0])
    first = hook.claim_inflight_lessons("s", [dict(LESSON)], owner="first")
    now[0] = 117.0
    successor = hook.claim_inflight_lessons("s", [dict(LESSON)], owner="successor")
    assert first and successor
    hook.claim_inflight_lessons("s", first, release=True, owner="first")
    assert hook.claim_inflight_lessons("s", [dict(LESSON)], owner="third") == []
    hook.claim_inflight_lessons("s", successor, release=True, owner="successor")
    assert hook.claim_inflight_lessons("s", [dict(LESSON)], owner="third")


def test_release_without_owner_cannot_clear_a_live_claim(hook):
    hook.claim_inflight_lessons("s", [LESSON], owner="first")
    hook.claim_inflight_lessons("s", [LESSON], release=True)
    assert hook.claim_inflight_lessons("s", [LESSON], owner="second") == []


def test_release_makes_a_claimed_lesson_eligible_again(hook):
    assert hook.claim_inflight_lessons("s", [LESSON], owner="first") == [LESSON]
    hook.claim_inflight_lessons("s", [LESSON], release=True, owner="first")
    assert hook.claim_inflight_lessons("s", [LESSON], owner="second") == [LESSON]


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
