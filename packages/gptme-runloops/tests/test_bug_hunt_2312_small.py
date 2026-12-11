"""Regressions for gptme-contrib#2312 (items 8 and 11; item 7 left with pr_review)."""

import errno
import os
import re
from pathlib import Path

import pytest
from gptme_runloops.team import TeamRun
from gptme_runloops.utils.lock import RunLoopLock


def test_failed_pid_write_does_not_leak_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # acquire/release append to a shared history file; keep the test out of it
    monkeypatch.setattr(RunLoopLock, "HISTORY_FILE", tmp_path / "history.log")
    lock = RunLoopLock(tmp_path, "test")

    def no_space(fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", no_space)
        with pytest.raises(OSError, match="No space left"):
            lock.acquire()

    assert lock.acquire() is True
    lock.release()


def test_team_prompt_fills_in_the_time(tmp_path: Path) -> None:
    prompt = TeamRun(tmp_path).generate_prompt()
    assert "{timestamp}" not in prompt
    assert re.search(r"\*\*Current Time\*\*: \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC", prompt)
