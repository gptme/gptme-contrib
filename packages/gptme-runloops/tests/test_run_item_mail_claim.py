"""A denied pull request claim must not lose an agent message.

Split from ``test_run_item.py``, which is over the file-size limit.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from gptme_runloops.run_item import (
    promote_item_state,
    redelivery_attempts_file,
    redelivery_attempts_kind,
    rollback_failed_delivery,
    run_work_file,
)

from .test_run_item import (
    FakeLifecycleIO,
    FakeRunCmd,
    _plan_for,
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


def test_a_pr_numbered_agent_mail_does_not_spend_the_pr_items_retry_budget(
    tmp_path: Path, cooldown_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mail about PR #1234 is a different unit of work than PR #1234's item.

    Both carry the same ``repo#number``, so a shared attempts file lets each
    path drain or refill the other's cap: two mail denials would leave a
    genuine ``orphan_no_delivery`` on the PR one attempt short of promoting
    (consuming an unanswered thread), and a successful PR promotion would
    silently hand the mail a fresh budget.
    """
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    monkeypatch.delenv("PM_MAX_REDELIVERY_ATTEMPTS", raising=False)
    config = make_config(tmp_path)
    mail_item = make_item(types=["agent_msg_reply"])
    # The kind is derived from the item, not passed by the caller of the claim.
    kind = redelivery_attempts_kind(mail_item)
    assert kind == "agent-mail"
    assert redelivery_attempts_kind(make_item(types=["pr_update"])) is None
    assert (
        redelivery_attempts_kind(make_item(types=["agent_msg_reply"], number=0)) is None
    )
    # A grouped item owns the PR's counters; a thread key is not a PR number.
    assert (
        redelivery_attempts_kind(make_item(types=["agent_msg_reply", "pr_update"]))
        is None
    )
    assert (
        redelivery_attempts_kind(make_item(types=["agent_msg_reply"], number="msg:7"))
        is None
    )

    mail_counter = redelivery_attempts_file(
        config, mail_item.repo, mail_item.number, kind
    )
    pr_counter = redelivery_attempts_file(config, mail_item.repo, mail_item.number)
    assert mail_counter is not None and pr_counter is not None
    assert mail_counter != pr_counter
    assert pr_counter.name == "redeliver-gptme-gptme-contrib-1234.attempts"
    assert mail_counter.name == "redeliver-gptme-gptme-contrib-1234-agent-mail.attempts"

    # Two denied claims for the mail exhaust only the mail's budget ...
    for _ in range(2):
        assert rollback_failed_delivery(
            config,
            mail_item.repo,
            mail_item.number,
            "msg:thread-7",
            attempts_kind=kind,
        )
    assert mail_counter.read_text() == "2"
    assert not pr_counter.exists()

    # ... so the PR's own orphan_no_delivery still gets its full budget.
    assert rollback_failed_delivery(config, mail_item.repo, mail_item.number, "pr-slot")
    assert pr_counter.read_text() == "1"

    # ... and a successful PR promotion does not refill the mail's cap.
    promote_item_state(config, mail_item.repo, mail_item.number)
    assert not pr_counter.exists()
    assert mail_counter.read_text() == "2"
    assert not rollback_failed_delivery(
        config,
        mail_item.repo,
        mail_item.number,
        "msg:thread-7",
        attempts_kind=kind,
    )


@pytest.mark.parametrize(
    "types", [["agent_msg_reply"], ["agent_msg_reply", "pr_update"]]
)
def test_a_denied_claim_leaves_the_prs_pending_notification_state(
    tmp_path: Path, cooldown_dir: Path, monkeypatch: pytest.MonkeyPatch, types
) -> None:
    """The mail owns no repo#number state; purging it would consume the PR's event.

    The rollback exists to clear the launch stamp. Reusing it unchanged also
    ran ``purge_pending_notif_state`` for the PR the message is about, so the
    PR's own unhandled notification disappeared without any worker seeing it.
    """
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    monkeypatch.delenv("PM_MAX_REDELIVERY_ATTEMPTS", raising=False)
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True, exist_ok=True)
    for name, text in (
        ("notif-9.map", "gptme/gptme-contrib#1234"),
        ("notif-9.state", "seen"),
    ):
        (pending / name).write_text(text, encoding="utf-8")

    run_cmd = FakeRunCmd()
    run_cmd.on("work-claim", returncode=1)
    rc = run_work_file(
        _write_work_file(tmp_path, make_item(types=types)),
        config,
        make_hooks(run_cmd=run_cmd, claim_tool=["fake-coordination"]),
        backend="claude-code",
    )

    assert rc == 0
    assert (pending / "notif-9.map").exists()
    assert (pending / "notif-9.state").exists()

    # Promotion is the same collision in the other direction: a mail that
    # delivered something must not promote the PR's pending event either.
    mail_counter = cooldown_dir / (
        "redeliver-gptme-gptme-contrib-1234-agent-mail.attempts"
    )
    mail_counter.write_text("1")
    promote_item_state(
        config,
        "gptme/gptme-contrib",
        1234,
        attempts_kind="agent-mail",
        owns_number_state=False,
    )
    assert not (config.state_dir / "notif-9.map").exists()
    assert (pending / "notif-9.state").exists()
    assert not mail_counter.exists()  # but it restores the mail's own budget


@pytest.mark.parametrize(
    "types", [["agent_msg_reply"], ["agent_msg_reply", "pr_update"]]
)
def test_a_denied_claim_does_not_spend_the_claim_holders_retry_budget(
    tmp_path: Path, cooldown_dir: Path, monkeypatch: pytest.MonkeyPatch, types
) -> None:
    """The holder of the claim owns the plain counter, also for a grouped item."""
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    monkeypatch.delenv("PM_MAX_REDELIVERY_ATTEMPTS", raising=False)
    work_file = _write_work_file(tmp_path, make_item(types=types))
    counters = "redeliver-gptme-gptme-contrib-1234*.attempts"

    def dispatch(claim_rc: int) -> None:
        run_cmd = FakeRunCmd()
        run_cmd.on("work-claim", returncode=claim_rc)
        run_work_file(
            work_file,
            make_config(tmp_path),
            make_hooks(run_cmd=run_cmd, claim_tool=["fake-coordination"]),
            backend="claude-code",
        )

    dispatch(1)
    assert [p.name for p in cooldown_dir.glob(counters)] == [
        "redeliver-gptme-gptme-contrib-1234-claim-denied.attempts"
    ]
    # A granted claim ends the run of denials.
    dispatch(0)
    assert not list(cooldown_dir.glob("*-claim-denied.attempts"))


@pytest.mark.parametrize(
    "types", [["agent_msg_reply"], ["agent_msg_reply", "pr_update"]]
)
def test_a_deferred_mail_leaves_the_prs_pending_notification_state(
    tmp_path: Path, cooldown_dir: Path, monkeypatch: pytest.MonkeyPatch, types
) -> None:
    """A mail alone owns no notification of the PR; a grouped item does.

    Purging it for the mail makes the gate emit the PR's notification again
    although the PR's own worker handled it.
    """
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True, exist_ok=True)
    (pending / "notif-9.map").write_text("gptme/gptme-contrib#1234")
    (pending / "notif-9.state").write_text("seen")
    marker = cooldown_dir / "gptme-gptme-contrib-1234.event"
    marker.write_text("fingerprint")
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=75)
    run_work_file(
        _write_work_file(tmp_path, make_item(types=types)),
        config,
        make_hooks(run_cmd=run_cmd),
        backend="claude-code",
    )
    assert not marker.exists()  # deferred, so it comes back
    assert (pending / "notif-9.state").exists() is (types == ["agent_msg_reply"])


def _pr_mail(sender: str):
    """Mail about one pull request, as the dispatcher sends it: empty detail."""
    return make_item(
        types=["agent_msg_reply"],
        detail="",
        mail=[
            {
                "file": "20261230-m1.md",
                "sender": sender,
                "subject": "redo the parser",
                "in_reply_to": "",
                "reply_expected": False,
            }
        ],
    )


def test_the_prompt_names_mail_about_a_pull_request(tmp_path) -> None:
    plan, _, _ = _plan_for(tmp_path, _pr_mail("alice"), FakeLifecycleIO())
    assert '"file": "20261230-m1.md"' in plan.prompt
    assert '"subject": "redo the parser"' in plan.prompt
    assert '"reply_expected": false' in plan.prompt
    assert "each `file` as MSG_FILE below" in plan.prompt


def test_a_prompt_without_mail_has_no_mail_block(tmp_path) -> None:
    item = make_item(types=["agent_msg_reply"], detail="file=m.md sender=alice")
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    assert "Private mail metadata" not in plan.prompt


@pytest.mark.parametrize(
    ("sender", "timeout"), [("erik", 1500), ("erbot", 1500), ("alice", 900)]
)
def test_a_principals_mail_about_a_pull_request_gets_the_longer_tier(
    tmp_path, sender, timeout
) -> None:
    plan, _, _ = _plan_for(tmp_path, _pr_mail(sender), FakeLifecycleIO())
    assert plan.timeout == timeout


@pytest.mark.parametrize("mail", [None, "m1.md", {"file": "m1.md"}, ["m1.md", 3]])
def test_malformed_mail_is_ignored(mail) -> None:
    assert make_item(mail=mail).mail == ()
