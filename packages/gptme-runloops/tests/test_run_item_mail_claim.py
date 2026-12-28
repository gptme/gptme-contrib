"""A denied pull request claim must not lose an agent message.

Split from ``test_run_item.py``, which is over the file-size limit.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from gptme_runloops.run_item import run_work_file

from .test_run_item import (
    FakeRunCmd,
    _write_work_file,
    make_config,
    make_hooks,
    make_item,
)


@pytest.fixture
def cooldown_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "cooldown"
    d.mkdir()
    monkeypatch.setenv("PM_DISPATCH_COOLDOWN_DIR", str(d))
    return d


@pytest.mark.parametrize("mail", [True, False])
@pytest.mark.parametrize("slot_key", ["", "gptme/gptme-contrib#thread-7"])
def test_a_denied_claim_does_not_suppress_an_agent_message(
    tmp_path, cooldown_dir, monkeypatch, slot_key, mail
) -> None:
    """The claim holder never saw the message, so the next cycle must re-send it."""
    types = ["agent_msg_reply", "pr_update"] if mail else ["pr_update"]
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    monkeypatch.delenv("PM_MAX_REDELIVERY_ATTEMPTS", raising=False)
    name = "thread-7" if slot_key else "1234"
    marker = cooldown_dir / f"gptme-gptme-contrib-{name}.event"
    marker.write_text("fingerprint")
    run_cmd = FakeRunCmd()
    run_cmd.on("work-claim", returncode=1)
    rc = run_work_file(
        _write_work_file(tmp_path, make_item(types=types)),
        make_config(tmp_path),
        make_hooks(run_cmd=run_cmd, claim_tool=["fake-coordination"]),
        backend="claude-code",
        slot_key=slot_key,
    )
    assert rc == 0
    assert run_cmd.find("/fake/run.sh") == []
    assert marker.exists() is not mail


def test_a_claim_tool_that_always_fails_cannot_redeliver_forever(
    tmp_path, cooldown_dir, monkeypatch
) -> None:
    """A broken claim tool reads as a denial; the stamp reset is capped."""
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    monkeypatch.delenv("PM_MAX_REDELIVERY_ATTEMPTS", raising=False)
    marker = cooldown_dir / "gptme-gptme-contrib-1234.event"
    run_cmd = FakeRunCmd()
    run_cmd.on("work-claim", returncode=1)
    work_file = _write_work_file(tmp_path, make_item(types=["agent_msg_reply"]))
    survived = []
    for _ in range(4):
        marker.write_text("fingerprint")
        run_work_file(
            work_file,
            make_config(tmp_path),
            make_hooks(run_cmd=run_cmd, claim_tool=["fake-coordination"]),
            backend="claude-code",
        )
        survived.append(marker.exists())
    # Two redeliveries are allowed; the third denial keeps the stamp.
    assert survived[:3] == [False, False, True]
