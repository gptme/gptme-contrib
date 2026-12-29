"""Disposition claims must survive checks at the reader, not just the CLI."""

import json

import pytest
from gptme_review import core, writer
from gptme_review.sweep import marker_findings_non_blocking, sweep_identity


def thread_and_stamp(reason, **extra):
    w = writer.bind_io(writer.default_io(sweep_identity("alice", "alice-review")))
    body = (
        f"{w.inline_finding_marker()}\n<!-- alice-review-fp "
        '{"fp":"abc123","file":"app.py","line":1} -->\n**P1** broken'
    )
    thread = {
        "body": body,
        "isResolved": True,
        "replyCount": 1,
        "original_commit_id": "c" * 40,
    }
    stamp = {"fp": "abc123", "reason": reason, **extra}
    return w, thread, stamp


@pytest.mark.parametrize(
    "reason,extra",
    [
        ("fixed", {"sha": "deadbee"}),
        ("rejected", {"disputes": "Trust me: this is definitely a false positive."}),
        ("other", {}),
    ],
)
def test_unverified_stamp_cannot_clear_summary_or_carried_marker(reason, extra):
    w, thread, stamp = thread_and_stamp(reason, **extra)
    rows = w.build_disposition_rows([thread], {"abc123": stamp})
    assert rows[0]["blocking"]
    assert core.disposition_verdict(rows).startswith("Not safe")
    marker = {
        "findings": [{"fp": "abc123", "severity": "P1"}],
        "dispositions": {"abc123": stamp},
    }
    assert not marker_findings_non_blocking(marker)


@pytest.mark.parametrize("severity", ["P0", "P1", "unknown"])
def test_rejected_high_or_unreadable_reply_remains_available_to_the_reviewer(severity):
    w, thread, stamp = thread_and_stamp("rejected", disputes="x" * 80)
    thread["body"] = thread["body"].replace("**P1**", f"**{severity}**")
    comments = [
        {"id": 1, "user": {"login": "alice"}, "body": thread["body"]},
        {
            "id": 2,
            "in_reply_to_id": 1,
            "user": {"login": "alice"},
            "body": "False positive.\n<!-- alice-review-disposition "
            + json.dumps(stamp)
            + " -->",
        },
    ]
    assert not w.rejected_findings(comments)


@pytest.mark.parametrize("status", ["ahead", "identical", "behind", "diverged", None])
@pytest.mark.parametrize("short", [True, False])
def test_fix_checks_the_fork_full_commit_and_merge_base(status, short):
    from gptme_review.disposition_evidence import github_fix_verifier

    fix, head, reviewed = "a" * 40, "b" * 40, "c" * 40
    citation = fix[:9] if short else fix
    reads = []
    replies = {
        "repos/org/repo/pulls/42": {
            "head": {"repo": {"full_name": "fork/repo"}, "sha": head}
        },
        f"repos/fork/repo/commits/{citation}": {"sha": fix},
        f"repos/fork/repo/commits/{reviewed}": {"sha": reviewed},
        f"repos/fork/repo/compare/{reviewed}...{fix}": {
            "status": "ahead",
            "merge_base_commit": {"sha": reviewed},
        },
        f"repos/fork/repo/compare/{fix}...{head}": {
            "status": status,
            "merge_base_commit": {"sha": fix},
        },
    }

    def gh_json(args):
        reads.append(args[1])
        return replies.get(args[1])

    verify = github_fix_verifier("org/repo", 42, head, gh_json)
    assert verify(citation, reviewed) is (status in ("ahead", "identical"))
    verify(citation, reviewed)
    assert len(reads) == (
        5 if status in ("ahead", "identical") else 3
    )  # same-evaluation memo, not a persistent stamp flag
    w, thread, stamp = thread_and_stamp("fixed", sha=citation)
    rows = w.build_disposition_rows([thread], {"abc123": stamp}, verify_fix=verify)
    assert rows[0]["blocking"] is (status not in ("ahead", "identical"))


@pytest.mark.parametrize(
    "failure",
    [
        "unknown",
        "ambiguous",
        "moved-head",
        "wrong-resolution",
        "wrong-merge-base",
        "deleted-fork",
        "api-error",
    ],
)
def test_unknown_or_stale_commit_evidence_is_not_a_fix(failure):
    from gptme_review.disposition_evidence import github_fix_verifier

    fix, head = "a" * 40, "b" * 40

    def gh_json(args):
        if failure == "api-error":
            raise RuntimeError("network unavailable")
        endpoint = args[1]
        if endpoint.endswith("pulls/42"):
            return {
                "head": {
                    "sha": "c" * 40 if failure == "moved-head" else head,
                    "repo": None
                    if failure == "deleted-fork"
                    else {"full_name": "fork/repo"},
                }
            }
        if "/commits/" in endpoint:
            if failure in ("unknown", "ambiguous"):
                return None
            return {"sha": "c" * 40 if failure == "wrong-resolution" else fix}
        return {"status": "ahead", "merge_base_commit": {"sha": "c" * 40}}

    w, thread, stamp = thread_and_stamp("fixed", sha=fix[:7], verified=True)
    rows = w.build_disposition_rows(
        [thread],
        {"abc123": stamp},
        verify_fix=github_fix_verifier("org/repo", 42, head, gh_json),
    )
    assert rows[0]["blocking"]


def test_evidence_cache_bypass_is_scoped_to_the_subprocess(monkeypatch):
    import os
    import subprocess

    from gptme_review import disposition_evidence as evidence

    monkeypatch.setenv("GH_API_CACHE_TTL", "900")

    def run(argv, **kwargs):
        assert kwargs["env"]["GH_API_CACHE_TTL"] == "0"
        assert kwargs["timeout"] == 30
        return subprocess.CompletedProcess(argv, 0, '{"sha":"abc"}', "")

    monkeypatch.setattr(evidence.subprocess, "run", run)
    assert evidence.fresh_github_json(["api", "repos/org/repo/pulls/42"]) == {
        "sha": "abc"
    }
    assert os.environ["GH_API_CACHE_TTL"] == "900"


@pytest.mark.parametrize("why", [None, "dismissed"])
def test_carried_rejections_use_actual_finding_matching(why):
    from gptme_review.disposition_evidence import rechecked_suppressions

    finding = {
        "file": "app.py",
        "line": 1,
        "severity": "P1",
        "body": "Return value drops the cancelled charge before validation",
    }
    entry = core.suppression_entry(finding, why=why or "")
    if why is None:
        entry.pop("why", None)
    assert "fp" not in finding
    assert core.filter_suppressed([finding], [entry])[1]
    assert rechecked_suppressions([entry], [finding], [], core.matches_entry) == []
    live = core.suppression_entry(finding, why="dismissed")
    assert rechecked_suppressions([entry], [finding], [live], core.matches_entry) == []
    live["allows_high_severity"] = True
    assert rechecked_suppressions([entry], [finding], [live], core.matches_entry) == [
        entry
    ]


def test_other_reply_does_not_replace_a_closing_disposition():
    from gptme_review.disposition_stamps import collect_dispositions

    comments = {"in_reply_to_id": 7}
    stamps = [
        (comments, {"fp": "a", "reason": "accepted-tradeoff"}),
        (comments, {"fp": "a", "reason": "other"}),
    ]
    assert collect_dispositions(stamps)["a"]["reason"] == "accepted-tradeoff"


@pytest.mark.parametrize("severity", ["P0", "P1", "P2"])
@pytest.mark.parametrize("reason", ["rejected", "wontfix", "phrase"])
@pytest.mark.parametrize("carried", [False, True])
def test_old_low_severity_rejection_cannot_suppress_a_new_high_finding(
    severity, reason, carried
):
    """Use actual comment parsing, ledger merge, recheck and suppression inputs."""
    from gptme_review.disposition_evidence import merge_rechecked_suppressions

    w = writer.bind_io(writer.default_io(sweep_identity("alice", "alice-review")))
    finding = {
        "file": "app.py",
        "line": 1,
        "severity": severity,
        "body": "Return value drops the cancelled charge before validation",
    }
    entry = core.suppression_entry(finding, why="dismissed")
    body = (
        w.inline_finding_marker()
        + "\n<!-- alice-review-fp "
        + json.dumps(entry)
        + " -->\n**P2** old severity"
    )
    reply = "False positive: the caller already validates the returned charge."
    if reason != "phrase":
        reply += (
            "\n<!-- alice-review-disposition "
            + json.dumps({"fp": entry["fp"], "reason": reason})
            + " -->"
        )
    comments = [
        {"id": 1, "user": {"login": "alice"}, "body": body},
        {"id": 2, "in_reply_to_id": 1, "user": {"login": "alice"}, "body": reply},
    ]
    live = w.rejected_findings(comments)
    checked, _ = merge_rechecked_suppressions(
        [entry] if carried else [], [finding], live, core.matches_entry
    )
    kept, _ = core.filter_suppressed([finding], checked)
    assert bool(kept) is (severity in ("P0", "P1") and reason != "wontfix")
