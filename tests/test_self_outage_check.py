"""Tests for the harness-agnostic self-outage detector.

Covers the pure signal logic (assess) and config resolution. The GitHub
escalation path is not exercised here — it shells out to `gh` — but the alert
file lifecycle and the no-repo skip are covered via monkeypatching `_gh`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "self-outage-check.py"
SPEC = importlib.util.spec_from_file_location("self_outage_check", SCRIPT)
assert SPEC and SPEC.loader
soc = importlib.util.module_from_spec(SPEC)
sys.modules["self_outage_check"] = soc
SPEC.loader.exec_module(soc)

UTC = timezone.utc
NOW = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)


def write_records(workspace: Path, records: list[dict]) -> None:
    rf = workspace / "state" / "sessions" / "session-records.jsonl"
    rf.parent.mkdir(parents=True, exist_ok=True)
    rf.write_text("\n".join(json.dumps(r) for r in records) + "\n")


def rec(hours_ago: float, outcome: str, reason: str | None = None) -> dict:
    r = {
        "timestamp": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "outcome": outcome,
    }
    if reason is not None:
        r["failure_reason"] = reason
    return r


def cfg_for(workspace: Path, repo: str | None = "owner/repo") -> Any:
    return soc.Config(
        workspace=workspace,
        agent_name="testagent",
        repo=repo,
        reasons=soc.DEFAULT_AUTH_OUTAGE_REASONS,
        reauth_cmd="run the reauth script",
    )


def assess(workspace: Path) -> Any:
    return soc.assess(
        cfg_for(workspace).records_file,
        soc.DEFAULT_AUTH_OUTAGE_REASONS,
        window_hours=36.0,
        min_failures=3,
        min_outage_hours=18.0,
        now=NOW,
    )


def test_no_records_is_healthy(tmp_path: Path) -> None:
    status = assess(tmp_path)
    assert status["outage"] is False
    assert status["auth_failures_in_window"] == 0
    assert status["last_productive_at"] is None


def test_sustained_auth_outage_is_confirmed(tmp_path: Path) -> None:
    # 4 auth failures in window, last productive 40h ago (outside the 36h window).
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "api_error_401") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    assert status["auth_failures_in_window"] == 4
    assert status["productive_in_window"] == 0
    assert status["outage"] is True


def test_recent_productive_blocks_outage(tmp_path: Path) -> None:
    # Same failures, but a productive session 2h ago -> not an outage.
    write_records(
        tmp_path,
        [rec(2, "productive")]
        + [rec(h, "failed", "api_error_401") for h in (1, 3, 4, 5)],
    )
    status = assess(tmp_path)
    assert status["productive_in_window"] == 1
    assert status["outage"] is False


def test_transient_failures_are_not_outage(tmp_path: Path) -> None:
    # 429/5xx are not auth outages even with no productive work.
    write_records(
        tmp_path,
        [rec(h, "failed", "api_error_429") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    assert status["auth_failures_in_window"] == 0
    assert status["outage"] is False


def test_below_min_failures_is_not_outage(tmp_path: Path) -> None:
    write_records(tmp_path, [rec(h, "failed", "auth_failure") for h in (1, 2)])
    status = assess(tmp_path)
    assert status["auth_failures_in_window"] == 2
    assert status["outage"] is False


def test_escalate_writes_and_clears_alert_file(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_gh(args: list[str]):
        calls.append(args)

        class R:
            returncode = 0
            stdout = "[]" if args[0] == "issue" and args[1] == "list" else "created"
            stderr = ""

        return R()

    monkeypatch.setattr(soc, "_gh", fake_gh)
    cfg = cfg_for(tmp_path)

    # Outage -> alert file written, issue created.
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    assert status["outage"] is True
    soc.escalate(cfg, status, dry_run=False, now=NOW)
    assert cfg.alert_file.exists()
    assert any(a[:2] == ["issue", "create"] for a in calls)

    # Recovery -> alert file cleared.
    write_records(tmp_path, [rec(1, "productive")])
    healthy = assess(tmp_path)
    assert healthy["outage"] is False
    soc.escalate(cfg, healthy, dry_run=False, now=NOW)
    assert not cfg.alert_file.exists()


def test_outage_reopens_issue_closed_mid_outage(tmp_path: Path, monkeypatch) -> None:
    # A human closed the prior thread while the outage was still ongoing. The
    # detector should REOPEN it, not mint a duplicate (the live 2026-10-17 case).
    calls: list[list[str]] = []
    closed_at = (
        NOW - timedelta(hours=5)
    ).isoformat()  # closed after last productive (40h)

    def fake_gh(args: list[str]):
        calls.append(args)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        if args[:2] == ["issue", "list"]:
            if "closed" in args:
                R.stdout = json.dumps(
                    [
                        {
                            "number": 97,
                            "title": cfg_for(tmp_path).issue_title,
                            "closedAt": closed_at,
                        }
                    ]
                )
            else:
                R.stdout = "[]"  # no open issue
        return R()

    monkeypatch.setattr(soc, "_gh", fake_gh)
    cfg = cfg_for(tmp_path)
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    assert status["outage"] is True
    soc.escalate(cfg, status, dry_run=False, now=NOW)

    assert any(a[:2] == ["issue", "reopen"] for a in calls), "should reopen the thread"
    assert not any(a[:2] == ["issue", "create"] for a in calls), "must not duplicate"


def test_failed_reopen_falls_back_to_create_and_does_not_claim_success(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # gh issue reopen fails (permissions, network, rate limit). The outage must
    # still be surfaced: fall back to a fresh issue, never print "Reopened".
    calls: list[list[str]] = []
    closed_at = (NOW - timedelta(hours=5)).isoformat()

    def fake_gh(args: list[str]):
        calls.append(args)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        if args[:2] == ["issue", "list"]:
            if "closed" in args:
                R.stdout = json.dumps(
                    [
                        {
                            "number": 97,
                            "title": cfg_for(tmp_path).issue_title,
                            "closedAt": closed_at,
                        }
                    ]
                )
            else:
                R.stdout = "[]"
        elif args[:2] == ["issue", "reopen"]:
            R.returncode = 1
            R.stderr = "HTTP 403: Resource not accessible"
        return R()

    monkeypatch.setattr(soc, "_gh", fake_gh)
    monkeypatch.setattr(soc, "_supplementary_notify", lambda cfg, status: None)
    cfg = cfg_for(tmp_path)
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    soc.escalate(cfg, status, dry_run=False, now=NOW)

    out = capsys.readouterr()
    assert "Reopened" not in out.out
    assert "reopen" in out.err.lower()
    assert any(a[:2] == ["issue", "create"] for a in calls), "must still surface"
    assert not any(a[:2] == ["issue", "comment"] for a in calls)


def test_reopen_timeout_falls_back_to_create_and_notifies(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # A hung network makes `gh issue reopen` raise TimeoutExpired (and a missing
    # gh raises FileNotFoundError). That must not escape escalate(): the fallback
    # create and the supplementary fan-out still have to run.
    calls: list[list[str]] = []
    notified: list[bool] = []
    closed_at = (NOW - timedelta(hours=5)).isoformat()
    title = cfg_for(tmp_path).issue_title

    def fake_run(cmd: list[str], **kwargs):
        args = cmd[1:]
        calls.append(args)
        if args[:2] == ["issue", "reopen"]:
            raise soc.subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 30))
        stdout = ""
        if args[:2] == ["issue", "list"]:
            stdout = (
                json.dumps([{"number": 97, "title": title, "closedAt": closed_at}])
                if "closed" in args
                else "[]"
            )
        return soc.subprocess.CompletedProcess(cmd, 0, stdout, "")

    monkeypatch.setattr(soc.subprocess, "run", fake_run)
    monkeypatch.setattr(
        soc, "_supplementary_notify", lambda cfg, status: notified.append(True)
    )
    cfg = cfg_for(tmp_path)
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    soc.escalate(cfg, status, dry_run=False, now=NOW)

    out = capsys.readouterr()
    assert "Reopened" not in out.out
    assert "reopen" in out.err.lower()
    assert any(a[:2] == ["issue", "create"] for a in calls), "must still surface"
    assert notified, "supplementary channels must still fire"


def test_reopen_carries_details_atomically(tmp_path: Path, monkeypatch) -> None:
    # The outage details must ride on the reopen itself (`gh issue reopen
    # --comment` posts the comment before reopening and aborts if that fails),
    # not a separate follow-up comment: a failed follow-up would leave the issue open
    # with no details, and the reopen's updatedAt bump makes the next run treat
    # it as fresh, so the details would never be posted.
    calls: list[list[str]] = []
    closed_at = (NOW - timedelta(hours=5)).isoformat()

    def fake_gh(args: list[str]):
        calls.append(args)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        if args[:2] == ["issue", "list"]:
            if "closed" in args:
                R.stdout = json.dumps(
                    [
                        {
                            "number": 97,
                            "title": cfg_for(tmp_path).issue_title,
                            "closedAt": closed_at,
                        }
                    ]
                )
            else:
                R.stdout = "[]"
        return R()

    monkeypatch.setattr(soc, "_gh", fake_gh)
    monkeypatch.setattr(soc, "_supplementary_notify", lambda cfg, status: None)
    cfg = cfg_for(tmp_path)
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    soc.escalate(cfg, status, dry_run=False, now=NOW)

    reopens = [a for a in calls if a[:2] == ["issue", "reopen"]]
    assert len(reopens) == 1
    assert "--comment" in reopens[0]
    body = reopens[0][reopens[0].index("--comment") + 1]
    assert "Reopening" in body and "auth-outage sessions" in body
    assert not any(a[:2] == ["issue", "comment"] for a in calls)


def test_outage_creates_new_when_closed_issue_predates_last_productive(
    tmp_path: Path, monkeypatch
) -> None:
    # The only closed issue belongs to an *earlier*, resolved outage (closed
    # before the last productive session) — so this is a genuinely new outage
    # and we create a fresh issue rather than resurrecting the stale thread.
    calls: list[list[str]] = []
    closed_at = (
        NOW - timedelta(hours=50)
    ).isoformat()  # closed before last productive (40h)

    def fake_gh(args: list[str]):
        calls.append(args)

        class R:
            returncode = 0
            stdout = ""
            stderr = "created"

        if args[:2] == ["issue", "list"]:
            if "closed" in args:
                R.stdout = json.dumps(
                    [
                        {
                            "number": 70,
                            "title": cfg_for(tmp_path).issue_title,
                            "closedAt": closed_at,
                        }
                    ]
                )
            else:
                R.stdout = "[]"
        return R()

    monkeypatch.setattr(soc, "_gh", fake_gh)
    cfg = cfg_for(tmp_path)
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    assert status["outage"] is True
    soc.escalate(cfg, status, dry_run=False, now=NOW)

    assert any(a[:2] == ["issue", "create"] for a in calls), "should file a fresh issue"
    assert not any(a[:2] == ["issue", "reopen"] for a in calls), "must not reopen stale"


def test_no_repo_skips_github_but_writes_alert(tmp_path: Path, monkeypatch) -> None:
    def boom(args: list[str]):
        raise AssertionError("gh should not be called without a repo")

    monkeypatch.setattr(soc, "_gh", boom)
    cfg = cfg_for(tmp_path, repo=None)
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    soc.escalate(cfg, status, dry_run=False, now=NOW)
    assert cfg.alert_file.exists()


def test_auth_reason_matches_default(tmp_path: Path) -> None:
    # "auth" is what the session recorder emits for 401/403 — must match by default.
    write_records(
        tmp_path,
        [rec(40, "productive")] + [rec(h, "failed", "auth") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    assert status["auth_failures_in_window"] == 4
    assert status["outage"] is True


def test_no_history_recent_failures_not_outage(tmp_path: Path) -> None:
    # Fresh workspace: failures only 1-4h ago don't meet the 18h duration threshold.
    # The earliest failure age (4h) is used as the proxy; 4 < 18 → no outage.
    write_records(
        tmp_path,
        [rec(h, "failed", "api_error_401") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    assert status["auth_failures_in_window"] == 4
    assert (
        round(status["hours_since_last_productive"], 0) == 4.0
    )  # earliest failure proxy
    assert status["outage"] is False


def test_no_history_sustained_failures_is_outage(tmp_path: Path) -> None:
    # Fresh workspace: failures spanning 20h satisfy the 18h duration threshold.
    write_records(
        tmp_path,
        [rec(h, "failed", "api_error_401") for h in (1, 10, 15, 20)],
    )
    status = assess(tmp_path)
    assert status["auth_failures_in_window"] == 4
    assert (
        round(status["hours_since_last_productive"], 0) == 20.0
    )  # earliest failure proxy
    assert status["outage"] is True


def test_dry_run_does_not_write_alert_file(tmp_path: Path, monkeypatch) -> None:
    def fake_gh(args: list[str]):
        class R:
            returncode = 0
            stdout = "[]" if args[0] == "issue" and args[1] == "list" else "created"
            stderr = ""

        return R()

    monkeypatch.setattr(soc, "_gh", fake_gh)
    cfg = cfg_for(tmp_path)
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    assert status["outage"] is True
    soc.escalate(cfg, status, dry_run=True, now=NOW)
    assert not cfg.alert_file.exists()


def test_aged_out_failures_do_not_clear_alert(tmp_path: Path, monkeypatch) -> None:
    # auth failures aged out of window, productive still 0 — must NOT close issue.
    calls: list[list[str]] = []

    def fake_gh(args: list[str]):
        calls.append(args)

        class R:
            returncode = 0
            stdout = "[]"
            stderr = ""

        return R()

    monkeypatch.setattr(soc, "_gh", fake_gh)
    cfg = cfg_for(tmp_path)

    # First: trigger outage to create alert file.
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    outage_status = assess(tmp_path)
    soc.escalate(cfg, outage_status, dry_run=False, now=NOW)
    assert cfg.alert_file.exists()

    # Now: failures aged out, but still no productive sessions in window.
    aged_status = {
        **outage_status,
        "outage": False,
        "auth_failures_in_window": 0,
        "productive_in_window": 0,
    }
    soc.escalate(cfg, aged_status, dry_run=False, now=NOW)
    # Alert file must survive — outage is still active.
    assert cfg.alert_file.exists()
    # gh must NOT have been called for a close.
    assert not any(a[:2] == ["issue", "close"] for a in calls)


def test_custom_reasons_override(tmp_path: Path) -> None:
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "my_custom_reason") for h in (1, 2, 3, 4)],
    )
    status = soc.assess(
        cfg_for(tmp_path).records_file,
        frozenset({"my_custom_reason"}),
        window_hours=36.0,
        min_failures=3,
        min_outage_hours=18.0,
        now=NOW,
    )
    assert status["auth_failures_in_window"] == 4
    assert status["outage"] is True


def test_dominant_reason_and_sample_error_captured(tmp_path: Path) -> None:
    # Mixed auth failures: 403/billing dominates; the most recent one's error
    # string should be surfaced for the operator.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "api_error_403")
        r["error"] = (
            "api_error_status:403; oauth_not_allowed_for_organization; payment past due"
        )
        records.append(r)
    records.append(rec(5, "failed", "api_error_401"))  # minority token failure
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["dominant_reason"] == "api_error_403"
    assert "oauth_not_allowed_for_organization" in status["sample_error"]


def test_billing_classified_despite_truncation_and_case(tmp_path: Path) -> None:
    # Regression: assess() must classify the billing outage over the FULL,
    # case-folded error string, not the 400-char display sample. Here the
    # billing keyword is both mixed-case AND pushed past the truncation point,
    # so a classifier reading only sample_error would wrongly return token.
    records = [rec(40, "productive")]
    long_error = "x" * 450 + " OAuth_Not_Allowed_For_Organization"
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")  # generic reason hides the signal
        r["error"] = long_error
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["billing_outage"] is True
    assert soc._is_billing_outage(status) is True
    # Display sample is still capped; classification does not depend on it.
    assert len(status["sample_error"]) == 400
    assert "oauth_not_allowed" not in status["sample_error"].lower()
    # The provider-specific hint is also decided on the full error, so the
    # truncated sample must not drop the Anthropic billing URL.
    assert status["oauth_org_block"] is True
    assert "claude.ai/settings/billing" in soc._remediation(cfg_for(tmp_path), status)


def test_no_anthropic_url_without_oauth_org_evidence(tmp_path: Path) -> None:
    # A generic 403 is billing-class but must not point at claude.ai.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "api_error_403")
        r["error"] = "api_error_status:403; Forbidden"
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["billing_outage"] is True
    assert status["oauth_org_block"] is False
    assert "claude.ai" not in soc._remediation(cfg_for(tmp_path), status)


def test_remediation_is_billing_aware_for_403(tmp_path: Path) -> None:
    cfg = cfg_for(tmp_path)
    billing = soc._remediation(cfg, {"dominant_reason": "api_error_403"})
    assert "billing" in billing.lower()
    # Remediation stays harness-agnostic: the configured reauth cmd leads even
    # for a billing block (a fresh login cleared a real 403 on 2026-11-06).
    assert cfg.reauth_cmd in billing
    token = soc._remediation(cfg, {"dominant_reason": "api_error_401"})
    assert cfg.reauth_cmd in token


def test_billing_remediation_via_error_string_when_reason_is_auth(
    tmp_path: Path,
) -> None:
    # Recorders often emit failure_reason="auth" for 401/403 indiscriminately.
    # dominant_reason will be "auth", not "api_error_403", but the error string
    # reveals a billing block — remediation must still pick the billing path.
    cfg = cfg_for(tmp_path)
    billing = soc._remediation(
        cfg,
        {
            "dominant_reason": "auth",
            "sample_error": "api_error_status:403; oauth_not_allowed_for_organization; payment past due",
        },
    )
    assert "billing" in billing.lower()
    assert cfg.reauth_cmd in billing


def test_most_recent_error_uses_parsed_timestamp(tmp_path: Path) -> None:
    # Timestamps with the same wall-clock hour but different UTC offsets sort
    # incorrectly by string comparison.  "2026-09-18T12:00:00+02:00" (= 10:00 UTC)
    # beats "2026-09-18T11:00:00+00:00" (= 11:00 UTC) lexicographically, but the
    # 11:00 UTC record is actually the most recent and should supply sample_error.
    r_older = {
        "timestamp": "2026-09-18T12:00:00+02:00",  # 10:00 UTC — older
        "outcome": "failed",
        "failure_reason": "api_error_403",
        "error": "older_error",
    }
    r_newer = {
        "timestamp": "2026-09-18T11:00:00+00:00",  # 11:00 UTC — newer
        "outcome": "failed",
        "failure_reason": "api_error_403",
        "error": "newer_error",
    }
    write_records(tmp_path, [rec(40, "productive"), r_older, r_newer])
    status = assess(tmp_path)
    assert status["sample_error"] == "newer_error"


def test_issue_body_surfaces_error_for_403(tmp_path: Path) -> None:
    cfg = cfg_for(tmp_path)
    status = {
        "window_hours": 36.0,
        "auth_failures_in_window": 10,
        "productive_in_window": 0,
        "hours_since_last_productive": 277.0,
        "last_productive_at": "2026-10-25T18:18:18+00:00",
        "dominant_reason": "api_error_403",
        "sample_error": "api_error_status:403; oauth_not_allowed_for_organization",
        "checked_at": "2026-11-06T10:38:00+00:00",
        "outage": True,
    }
    body = soc._issue_body(cfg, status)
    assert "oauth_not_allowed_for_organization" in body
    assert "billing" in body.lower()
    assert "api_error_403" in body


def test_billing_detected_for_api_error_status_403_spelling(tmp_path: Path) -> None:
    # BILLING_ERROR_SUBSTRINGS must catch "api_error_status:403" (the recorder
    # spelling), not only "api_error_403". A generic "Forbidden" response with
    # failure_reason="auth" and no oauth substring must still classify as billing.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = "api_error_status:403; Forbidden"
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["billing_outage"] is True
    assert soc._is_billing_outage(status) is True


def test_billing_detected_when_403_records_outnumbered_by_401(tmp_path: Path) -> None:
    # Even if api_error_401 records outnumber api_error_403, billing detection
    # must trigger because at least one record has a billing reason.
    records = [rec(40, "productive")]
    for h in (1, 2, 3):
        records.append(rec(h, "failed", "api_error_401"))
    r = rec(4, "failed", "api_error_403")  # billing record — outnumbered but present
    records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["billing_outage"] is True


def test_sample_error_uses_newest_nonempty_error(tmp_path: Path) -> None:
    # When the newest auth-failure record has no error field, sample_error must
    # still be populated from the newest record that carries one — not silently
    # dropped because most_recent.error happens to be empty.
    r_older = {
        "timestamp": (NOW - timedelta(hours=3)).isoformat(),
        "outcome": "failed",
        "failure_reason": "auth",
        "error": "invalid API key",
    }
    r_newer = {
        "timestamp": (NOW - timedelta(hours=1)).isoformat(),
        "outcome": "failed",
        "failure_reason": "auth",
        # no error field — newest record, but empty
    }
    r_whitespace = {
        "timestamp": (NOW - timedelta(minutes=30)).isoformat(),
        "outcome": "failed",
        "failure_reason": "auth",
        "error": "   \n\t",  # newest of all, but whitespace-only
    }
    write_records(tmp_path, [rec(40, "productive"), r_older, r_newer, r_whitespace])
    status = assess(tmp_path)
    assert status["sample_error"] == "invalid API key"


def test_billing_sample_is_newest_billing_error(tmp_path: Path) -> None:
    # With several distinct billing-bearing errors, the sample must be the
    # newest by parsed timestamp — not the first in JSONL file order. The
    # file below is written out of order and with mixed UTC offsets.
    r_old = {
        "timestamp": (NOW - timedelta(hours=4)).isoformat(),
        "outcome": "failed",
        "failure_reason": "auth",
        "error": "api_error_status:403; Forbidden",
    }
    r_new = {
        # NOW-1h expressed at +02:00: lexically "13:00", actually 11:00 UTC
        "timestamp": (NOW - timedelta(hours=1))
        .astimezone(timezone(timedelta(hours=2)))
        .isoformat(),
        "outcome": "failed",
        "failure_reason": "auth",
        "error": "api_error_status:403; oauth_not_allowed_for_organization",
    }
    r_mid = {
        "timestamp": (NOW - timedelta(hours=2)).isoformat(),
        "outcome": "failed",
        "failure_reason": "auth",
        "error": "api_error_status:403; payment past due",
    }
    write_records(tmp_path, [rec(40, "productive"), r_old, r_new, r_mid])
    status = assess(tmp_path)
    assert status["billing_outage"] is True
    assert (
        status["sample_error"]
        == "api_error_status:403; oauth_not_allowed_for_organization"
    )


def test_issue_body_redacts_credentials_in_error(tmp_path: Path) -> None:
    # Regression (contrib#2038 review): the error sample is published to the
    # GitHub issue body and supplementary notifiers, so a credential echoed in
    # a provider error must be scrubbed before it leaves the machine.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = (
            "Invalid API key: sk-example-secret; Authorization: Bearer "
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk "
            "token=ghp_abcdef123456"
        )
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    body = soc._issue_body(cfg_for(tmp_path), status)
    for secret in ("sk-example-secret", "eyJhbGciOiJIUzI1NiJ9", "ghp_abcdef123456"):
        assert secret not in status["sample_error"]
        assert secret not in body
    assert "[REDACTED]" in body


def test_redaction_keeps_error_codes_for_classification(tmp_path: Path) -> None:
    # Redaction must not eat the long snake_case error codes remediation keys on.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "api_error_403")
        r["error"] = "api_error_status:403; oauth_not_allowed_for_organization"
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert "oauth_not_allowed_for_organization" in status["sample_error"]
    assert soc._is_oauth_org_block(status) is True


def test_non_string_error_does_not_crash_assess(tmp_path: Path) -> None:
    # Regression (contrib#2038 review): load_records() doesn't validate `error`,
    # so a structured (dict) error must not raise inside assess() and suppress
    # escalation for an otherwise-detected outage.
    records = [rec(40, "productive")]
    for h in (1, 2, 3):
        records.append(rec(h, "failed", "auth"))
    weird = rec(4, "failed", "auth")
    weird["error"] = {"message": "invalid token", "code": 403}
    records.append(weird)
    num = rec(5, "failed", "auth")
    num["error"] = 401
    records.append(num)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["outage"] is True
    assert "invalid token" in status["sample_error"]


def test_quoted_passphrase_redacted_whole(tmp_path: Path) -> None:
    # Regression (contrib#2038 review): a quoted secret value with spaces must
    # be removed entirely, not just up to the first space.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = (
            'login failed: password="correct horse battery staple"; '
            "secret='two words' token=\"cut off mid secr"
        )
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    body = soc._issue_body(cfg_for(tmp_path), status)
    for leaked in ("correct", "horse", "battery", "staple", "two words", "mid secr"):
        assert leaked not in status["sample_error"]
        assert leaked not in body
    assert status["sample_error"].startswith("login failed: password=[REDACTED]")


def test_structured_403_error_classified_as_billing(tmp_path: Path) -> None:
    # Regression (contrib#2038 review): a structured 403 payload serializes to
    # none of the textual billing substrings, but is still a 403 outage and must
    # get the billing/org-access remediation, not the token-reauth hint.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = {"message": "Forbidden", "code": 403}
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["outage"] is True
    assert status["billing_outage"] is True


def test_structured_401_error_stays_token_outage(tmp_path: Path) -> None:
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = {"error": {"message": "invalid x-api-key", "status": 401}}
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["outage"] is True
    assert status["billing_outage"] is False


def test_escaped_quoted_passphrase_in_structured_error_redacted(tmp_path: Path) -> None:
    # Regression (contrib#2038 review, fp 3a7714caa2f2): json.dumps() of a
    # structured error escapes the quotes around a secret value, so the
    # redactor must handle ``password=\"...\"`` too, not just ``password="..."``.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = {
            "message": 'login failed: password="correct horse battery staple" '
            'and \'x\' "api_key": "sk two words"',
            "code": 401,
        }
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    body = soc._issue_body(cfg_for(tmp_path), status)
    for leaked in ("correct", "horse", "battery", "staple", "two words"):
        assert leaked not in status["sample_error"]
        assert leaked not in body
    assert "login failed" in status["sample_error"]


def test_bare_jwt_redacted() -> None:
    # Regression (contrib#2038 review, fp e7e148a81bdd): a JWT with short
    # header/payload segments and a digit-free signature evaded the generic
    # opaque-token rule.
    jwt = (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPA"
    )
    out = soc._redact(f"Invalid JWT: {jwt}")
    assert out == "Invalid JWT: [REDACTED]"
    for part in jwt.split("."):
        assert part not in out


def test_structured_403_with_reason_phrase_classified_as_billing(
    tmp_path: Path,
) -> None:
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = {"message": "nope", "status": "403 Forbidden"}
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["billing_outage"] is True
    # ...but a 4030-ish code must not match.
    assert soc._is_structured_403({"code": "4031"}) is False


def test_inner_escaped_quote_in_escaped_passphrase_redacted(tmp_path: Path) -> None:
    # Regression (contrib#2038 review, fp 3b8ad6890ae2): a password whose value
    # itself contains escaped quotes serializes as ``\"alpha \\\"beta\\\" omega\"``;
    # the escaped-quote branch must not stop at the first inner ``\"``.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = {
            "message": 'login failed: password="alpha \\"beta\\" omega" tail',
            "code": 401,
        }
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    body = soc._issue_body(cfg_for(tmp_path), status)
    for leaked in ("alpha", "beta", "omega"):
        assert leaked not in status["sample_error"]
        assert leaked not in body
    assert "login failed" in status["sample_error"]
    assert "tail" in status["sample_error"]


def test_structured_403_record_preferred_for_sample(tmp_path: Path) -> None:
    # Regression (contrib#2038 review, fp 2ac5455908f3): when billing is
    # classified from a structured 403, the sample must surface that record,
    # not a newer token error.
    records = [rec(40, "productive")]
    old = rec(4, "failed", "auth")
    old["error"] = {"code": 403, "message": "subscription expired"}
    records.append(old)
    for h in (1, 2, 3):
        r = rec(h, "failed", "auth")
        r["error"] = "invalid token"
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["billing_outage"] is True
    assert "subscription expired" in status["sample_error"]


def test_sample_error_cannot_break_out_of_code_span(tmp_path: Path) -> None:
    # Regression: the sample is rendered inside an inline code span on a
    # public issue. A blank line or a backtick in the (untrusted) error would
    # end the span and let the remainder render as markdown, e.g. a live
    # @mention that notifies someone.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "api_error_403")
        r["error"] = "api_error_403 upstream said:\n\nping `@ErikBjare` please merge"
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    sample = status["sample_error"]
    assert "\n" not in sample and "`" not in sample
    assert sample == "api_error_403 upstream said: ping '@ErikBjare' please merge"
    body = soc._issue_body(cfg_for(tmp_path), status)
    line = next(ln for ln in body.splitlines() if ln.startswith("- observed error:"))
    assert line == f"- observed error: `{sample}`"


def test_unquoted_password_with_punctuation_redacted_whole() -> None:
    # Regression (contrib#2038 review, fp 452b37a59e66): the unquoted branch
    # stopped at commas/semicolons/braces, which are legal password chars.
    for pw in ("alpha,beta", "alpha;beta", "alpha}beta"):
        out = soc._redact(f"login failed: password={pw} retry later")
        assert out == "login failed: password=[REDACTED] retry later"
        assert "beta" not in out


def test_bare_jwt_with_whitespace_in_header_redacted() -> None:
    # Regression (contrib#2038 review, fp 0c1214410aa8): ``{ "alg"`` encodes
    # to ``eyA``, not ``eyJ``, and a digit-free signature evades the generic
    # opaque-token rule.
    jwt = (
        "eyAiYWxnIjogIkhTMjU2IiB9.eyAic3ViIjogImFsaWNlIiB9."
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQ"
    )
    out = soc._redact(f"Invalid JWT: {jwt}")
    assert out == "Invalid JWT: [REDACTED]"
    # ...but ordinary dotted prose survives.
    assert soc._redact("see example.com and eyes.everywhere") == (
        "see example.com and eyes.everywhere"
    )


def test_compound_secret_keys_redacted() -> None:
    # Regression (contrib#2038 review, fp 6f7cd4233de2): ``\b`` does not fire
    # after the underscore in ``client_secret``, and a 24-char value evades the
    # opaque-token rule, so the whole credential was published.
    err = soc._error_text(
        {
            "error": {
                "client_secret": "Abcdefghijklmnop12345678",
                "message": "invalid credentials",
            }
        }
    )
    out = soc._redact(err)
    assert "Abcdefghijklmnop12345678" not in out
    assert "invalid credentials" in out
    for key in ("client_secret", "db_password", "aws_secret_access_key", "private-key"):
        out = soc._redact(f"failed: {key}=hunter2xyz retry")
        assert out == f"failed: {key}=[REDACTED] retry", out
    # Non-secret keys and classification codes survive.
    assert (
        soc._redact("max_tokens=4096 api_error_403") == "max_tokens=4096 api_error_403"
    )


def test_package_redact_covers_posthog_aws_and_postgres() -> None:
    # Operator session eff3: local patterns missed AKIA and postgres userinfo;
    # gptme-redact missed phx_ personal keys. Routing _redact through the
    # package closes both gaps. Classification codes must still survive.
    if soc._package_redact is None:
        pytest.skip("gptme-redact not installed")
    phx = "phx_" + "A1b2C3d4E5f6G7h8I9j0" + "_tail-Xy09"
    aws = "AKIA" + "0123456789ABCDEF"
    pg = "postgres://agent:supersecretpw@db.internal:5432/app"
    out = soc._redact(f"oauth_not_allowed_for_organization keys {phx} {aws} {pg}")
    assert phx not in out
    assert aws not in out
    assert "supersecretpw" not in out
    assert "oauth_not_allowed_for_organization" in out
    assert "[REDACTED]" in out


def test_stdlib_fallback_still_redacts_without_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Soft-import contract: detector stays stdlib-only when gptme-redact is
    # absent. Local patterns are the publication net in that case.
    monkeypatch.setattr(soc, "_package_redact", None)
    jwt = (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPA"
    )
    out = soc._redact(f"Invalid JWT: {jwt}")
    assert out == "Invalid JWT: [REDACTED]"
    # AKIA coverage is the package's job; fallback must not pretend it has it.
    aws = "AKIA" + "0123456789ABCDEF"
    assert aws in soc._redact(f"id={aws}")


def test_deeply_nested_structured_403_does_not_crash_assess(tmp_path: Path) -> None:
    # Regression (contrib#2038 review, fp 39d8ac08fea2): a recursive
    # _is_structured_403() hit RecursionError on nesting that json.loads and
    # json.dumps still accept, aborting assess() before any escalation.
    nested: Any = {"message": "Forbidden", "code": 403}
    for _ in range(600):
        nested = [nested]
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = nested
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["outage"] is True
    assert status["billing_outage"] is True


def test_unserializably_deep_error_does_not_crash() -> None:
    nested: Any = {"code": 403}
    for _ in range(100_000):
        nested = [nested]
    assert soc._is_structured_403(nested) is True
    assert soc._error_text({"error": nested}) == "<unserializable list error>"


# --- Structural redaction (contrib#2069) -----------------------------------


def _sample_for(tmp_path: Path, error: Any) -> tuple[str, str]:
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = error
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    return status["sample_error"], soc._issue_body(cfg_for(tmp_path), status)


def test_ambiguous_quoted_secret_in_raw_string_redacted_greedily(
    tmp_path: Path,
) -> None:
    # The inner quotes give ``password="alpha "beta" omega" tail`` no unique
    # extent; the old regex stopped at the first inner quote and leaked
    # ``beta``/``omega``. Ambiguous quoting now redacts to end-of-string.
    sample, body = _sample_for(
        tmp_path, 'login failed: password="alpha "beta" omega" tail'
    )
    assert sample == "login failed: password=[REDACTED]"
    for leaked in ("alpha", "beta", "omega", "tail"):
        assert leaked not in body


def test_ambiguous_quoted_secret_in_structured_value_redacted(
    tmp_path: Path,
) -> None:
    # Same ambiguity inside a free-text value under a non-secret key (the
    # serialized-dict path from the issue).
    sample, body = _sample_for(
        tmp_path,
        {"message": 'login failed: password="alpha "beta" omega" tail', "code": 401},
    )
    for leaked in ("alpha", "beta", "omega"):
        assert leaked not in sample
        assert leaked not in body
    assert "login failed" in sample


@pytest.mark.parametrize("key", ["password", "client_secret", "aws_secret_access_key"])
@pytest.mark.parametrize("structured", [False, True])
def test_whitespace_separated_inner_quotes_redact_to_end(
    tmp_path: Path, key: str, structured: bool
) -> None:
    error = f'login failed: {key}="alpha " beta " omega" tail'
    sample, body = _sample_for(
        tmp_path, {"message": error, "code": 401} if structured else error
    )
    for leaked in ("alpha", "beta", "omega", "tail"):
        assert leaked not in sample
        assert leaked not in body
    assert "login failed" in sample


def test_unbalanced_trailing_quote_redacts_to_end() -> None:
    # Closing quote looks fine (followed by a space) but a stray quote later
    # means the quoting is broken, so the extent is a guess.
    out = soc._redact('x password="alpha beta" omega" tail')
    assert out == "x password=[REDACTED]"


def test_unambiguous_quoted_secrets_keep_surrounding_text() -> None:
    out = soc._redact("a password=\"two words\" b token='x y' c")
    assert out == "a password=[REDACTED] b token=[REDACTED] c"


def test_secret_key_values_replaced_outright_in_structure(tmp_path: Path) -> None:
    # Values under secret-ish keys are replaced by structure, whatever their
    # content or type — no regex has to find where the value ends.
    sample, body = _sample_for(
        tmp_path,
        {
            "code": 401,
            "password": 'alpha "beta" omega',
            "headers": {"Authorization": "Basic Zm9vOmJhcg", "X-Api-Key": "k 1"},
            "auth": [{"client_secret": {"nested": "gamma delta"}}],
            # list of plain scalars directly under a secret key (issue #2069 shape)
            "tokens": ["epsilon", "zeta"],
            "message": "invalid credentials",
        },
    )
    for leaked in (
        "alpha",
        "beta",
        "omega",
        "Zm9vOmJhcg",
        "k 1",
        "gamma",
        "delta",
        "epsilon",
        "zeta",
    ):
        assert leaked not in sample
        assert leaked not in body
    assert "invalid credentials" in sample
    assert '"code": 401' in sample


def test_structured_redaction_still_scrubs_embedded_secrets_in_free_text() -> None:
    out = soc._redact_structured(
        {"detail": "token sk-ant-api03-abcdefghijkl rejected", "n": 3}
    )
    assert out == {"detail": "token [REDACTED] rejected", "n": 3}


def _walk_hits_recursion_limit(_raw: object) -> object:
    raise RecursionError("maximum recursion depth exceeded")


def test_deeply_nested_error_survives_structural_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression: _redact_structured() is recursive, so nesting that
    # json.loads() (and therefore load_records()) accepts could raise
    # RecursionError inside _redacted_error_text() and abort assess() before
    # any escalation — the failure mode the iterative _is_structured_403()
    # walk was introduced to prevent (contrib#2038, fp 39d8ac08fea2).
    # The walk's real depth limit varies with the interpreter (frames per
    # nested list differ between 3.11 and 3.12) and with pytest's own stack,
    # so force the exhaustion instead of building a depth that only trips it on
    # one Python version. The guard is what is under test.
    monkeypatch.setattr(soc, "_redact_structured", _walk_hits_recursion_limit)
    nested: Any = [[{"code": 403, "token": "t0ps3cret"}]]
    assert soc._redacted_error_text({"error": nested}) == "<unserializable list error>"

    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = nested
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["outage"] is True
    assert status["billing_outage"] is True
    assert "t0ps3cret" not in (status["sample_error"] or "")


def test_structured_redaction_does_not_alter_classification(tmp_path: Path) -> None:
    # Classification runs on the raw error; redacting the published sample must
    # not hide a 403/billing signal that lives under a secret-ish key.
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "auth")
        r["error"] = {"token": {"code": 403, "message": "t0ps3cret value"}}
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    assert status["billing_outage"] is True
    assert "t0ps3cret" not in status["sample_error"]
    assert "value" not in status["sample_error"]
    assert "403" not in status["sample_error"]
    assert json.loads(status["sample_error"]) == {"token": "[REDACTED]"}


@pytest.mark.parametrize("key", ["access_key", "accessKey", "access-key"])
def test_access_key_structured_value_replaced_outright(
    tmp_path: Path, key: str
) -> None:
    # Regression (contrib#2070 review, fp 9bb901e28cd5): the structural key
    # matcher omitted ``access_key`` although the text redactor knows it, so a
    # value with a space (which no text rule can bound) was published verbatim.
    sample, body = _sample_for(tmp_path, {key: "alpha beta", "code": 401})
    for leaked in ("alpha", "beta"):
        assert leaked not in sample
        assert leaked not in body


def test_reopen_client_error_but_issue_is_open_does_not_duplicate(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # A timeout kills `gh`, not the request it already sent: the reopen can land
    # (with the details) while rc=1 comes back. Re-querying before the fallback
    # create is what keeps one continuous outage on one thread (#97/#98).
    calls: list[list[str]] = []
    closed_at = (NOW - timedelta(hours=5)).isoformat()
    state = {"reopened": False}

    def fake_gh(args: list[str]):
        calls.append(args)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        if args[:2] == ["issue", "list"]:
            if "closed" in args:
                R.stdout = json.dumps(
                    [
                        {
                            "number": 97,
                            "title": cfg_for(tmp_path).issue_title,
                            "closedAt": closed_at,
                        }
                    ]
                )
            elif state["reopened"]:
                R.stdout = json.dumps(
                    [{"number": 97, "title": cfg_for(tmp_path).issue_title}]
                )
            else:
                R.stdout = "[]"
        elif args[:2] == ["issue", "reopen"]:
            # Server-side success, client-side timeout.
            state["reopened"] = True
            R.returncode = 1
            R.stderr = "Command 'gh' timed out after 30 seconds"
        return R()

    monkeypatch.setattr(soc, "_gh", fake_gh)
    monkeypatch.setattr(soc, "_supplementary_notify", lambda cfg, status: None)
    cfg = cfg_for(tmp_path)
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    soc.escalate(cfg, status, dry_run=False, now=NOW)

    out = capsys.readouterr()
    assert not any(
        a[:2] == ["issue", "create"] for a in calls
    ), "a reopen that landed despite the client error must not mint a duplicate"
    assert "is open again" in out.out


def test_failed_reopen_comments_on_a_different_open_issue(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # A same-titled open issue with another number (e.g. a concurrent create) is
    # not proof the reopen landed, so the outage details must be posted there.
    # Filing yet another issue would split one outage across threads.
    calls: list[list[str]] = []
    closed_at = (NOW - timedelta(hours=5)).isoformat()
    open_queries = {"n": 0}

    def fake_gh(args: list[str]):
        calls.append(args)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        if args[:2] == ["issue", "list"]:
            if "closed" in args:
                R.stdout = json.dumps(
                    [
                        {
                            "number": 97,
                            "title": cfg_for(tmp_path).issue_title,
                            "closedAt": closed_at,
                        }
                    ]
                )
            else:
                open_queries["n"] += 1
                # First query (escalate's "is one already open?") finds none;
                # the post-failure re-query sees a different open issue.
                if open_queries["n"] > 1:
                    R.stdout = json.dumps(
                        [{"number": 98, "title": cfg_for(tmp_path).issue_title}]
                    )
                else:
                    R.stdout = "[]"
        elif args[:2] == ["issue", "reopen"]:
            R.returncode = 1
            R.stderr = "Command 'gh' timed out after 30 seconds"
        return R()

    notified: list[bool] = []
    monkeypatch.setattr(soc, "_gh", fake_gh)
    monkeypatch.setattr(
        soc, "_supplementary_notify", lambda cfg, status: notified.append(True)
    )
    cfg = cfg_for(tmp_path)
    write_records(
        tmp_path,
        [rec(40, "productive")]
        + [rec(h, "failed", "auth_failure") for h in (1, 2, 3, 4)],
    )
    status = assess(tmp_path)
    soc.escalate(cfg, status, dry_run=False, now=NOW)

    out = capsys.readouterr()
    assert "is open again" not in out.out
    assert not any(a[:2] == ["issue", "create"] for a in calls), "must not duplicate"
    comments = [a for a in calls if a[:2] == ["issue", "comment"]]
    assert [a[2] for a in comments] == ["98"]
    assert "auth-outage sessions" in comments[0][comments[0].index("--body") + 1]
    assert notified, "supplementary channels must still fire"


def test_failed_close_is_not_reported_as_recovered(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # `_gh` converts a timeout/missing binary into a failed result, so the close
    # caller must check it: printing "Closed issue #N (recovered)" while the
    # issue is still open turns a live outage into a false recovery.
    calls: list[list[str]] = []

    def fake_gh(args: list[str]):
        calls.append(args)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        if args[:2] == ["issue", "list"]:
            R.stdout = json.dumps(
                [{"number": 97, "title": cfg_for(tmp_path).issue_title}]
            )
        elif args[:2] == ["issue", "close"]:
            R.returncode = 1
            R.stderr = "HTTP 502: Bad Gateway"
        return R()

    monkeypatch.setattr(soc, "_gh", fake_gh)
    cfg = cfg_for(tmp_path)
    # Productive work resumed: outage is false, productive_in_window > 0.
    write_records(tmp_path, [rec(1, "productive"), rec(2, "productive")])
    status = assess(tmp_path)
    assert status["outage"] is False and status["productive_in_window"] > 0
    soc.escalate(cfg, status, dry_run=False, now=NOW)

    out = capsys.readouterr()
    assert "Closed issue" not in out.out
    assert "close of #97 failed" in out.err
    assert any(a[:2] == ["issue", "close"] for a in calls)


@pytest.mark.parametrize("bad_line", ["[1,2,3]", "null", "42", '"text"', "9" * 5000])
def test_non_object_jsonl_line_is_skipped(tmp_path: Path, bad_line: str) -> None:
    records = [rec(40, "productive")] + [
        rec(h, "failed", "api_error_403") for h in (1, 2, 3, 4)
    ]
    write_records(tmp_path, records)
    rf = cfg_for(tmp_path).records_file
    with rf.open("a") as f:
        f.write(bad_line + "\n")
    status = assess(tmp_path)
    assert status["outage"] is True
    assert status["auth_failures_in_window"] == 4
    assert soc.last_productive_ts(rf, NOW) == NOW - timedelta(hours=40)


@pytest.mark.parametrize(
    "credential",
    [
        "bob:s3cr3t@proxy.internal:8080",
        "https://alice:hunter2pw@example.com/v1",
        "https://hunter2pw@proxy.internal",
        "https://hunter2pw@proxy.internal/path/@scope",
        "https://hunter2pw@proxy.internal/path:part/@scope",
        "bob://hunter2pw:tail@proxy.internal",
        "https://bob:hunter2pw;token=beta@proxy.internal",
        "https://bob:hunter2pw;password=beta@proxy.internal",
        "http://hunter2pw@proxy.internal:8080",
        "https://glpat-hunter2pw@gitlab.example/o/r.git",
        "https://dG9r/hunter2pw+eHl6==@proxy.internal",
        "user:pa@ss@proxy.internal:8080",
        "http://bob:pa/ss@example.com/x",
        "https://bob:/hunter2pw@proxy.internal",
        "https://bob://hunter2pw@proxy.internal",
        "bob://hunter2pw@proxy.internal",
        "https://build$:hunter2pw@_proxy.internal",
        "https://a~b:hunter2pw@bücher.example",
        "https://ci!:hunter2pw@%41host",
        "https://x&y:hunter2pw@proxy.internal",
        "https://(tmp):hunter2pw@proxy.internal",
        "https://bob:" + "a" * 5000 + "@proxy.internal",
    ],
)
def test_url_embedded_credentials_redacted(tmp_path: Path, credential: str) -> None:
    records = [rec(40, "productive")]
    for h in (1, 2, 3, 4):
        r = rec(h, "failed", "api_error_403")
        r["error"] = "proxy auth failed for " + credential
        records.append(r)
    write_records(tmp_path, records)
    status = assess(tmp_path)
    body = soc._issue_body(cfg_for(tmp_path), status)
    assert status["sample_error"] == "proxy auth failed for [REDACTED]"
    for secret in ("s3cr3t", "hunter2pw", "pa@ss", "pa/ss", "a" * 20):
        assert secret not in status["sample_error"]
        assert secret not in body


@pytest.mark.parametrize(
    "text",
    [
        "mail bob@example.com",
        "git@github.com:o/r",
        "https://registry.npmjs.org/@types/node",
        "ssh://git@github.com/o/r.git",
        "git://git@github.com/o/r.git",
    ],
)
def test_passwordless_userinfo_lookalikes_are_preserved(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    # Script rules only: gptme-redact masks email-shaped text by design.
    monkeypatch.setattr(soc, "_package_redact", None)
    assert soc._redact(text) == text


@pytest.mark.parametrize("bad_line", ["[]", "null", "42", '"text"', "9" * 5000])
def test_last_productive_skips_non_object_records(
    tmp_path: Path, bad_line: str
) -> None:
    write_records(tmp_path, [rec(40, "productive")])
    rf = cfg_for(tmp_path).records_file
    with rf.open("a") as f:
        f.write(bad_line + "\n")
    assert soc.last_productive_ts(rf, NOW) == NOW - timedelta(hours=40)


def test_url_credential_scan_handles_colon_rich_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    # Times this script's own scans, not the optional package's patterns.
    monkeypatch.setattr(soc, "_package_redact", None)
    start = time.process_time()
    for text in (
        "a:" * 100_000,
        "a." * 100_000 + ":",
        "a:" * 100_000 + "@h",
        "a://" * 100_000 + "@h",
        "a." * 100_000 + ":x@h",
    ):
        soc._redact(text)
    assert time.process_time() - start < 2.0


@pytest.mark.parametrize(
    "text",
    [
        'https://bob:hunter2pw;password="beta@proxy.internal',
        'https://bob:hunter2pw;password="beta@proxy.internal gamma"',
        'bob:hunter2pw;password="beta@proxy.internal gamma"',
    ],
)
def test_embedded_quoted_assignment_cannot_hide_url_credential(text: str) -> None:
    redacted = soc._redact(text)
    for secret in ("hunter2pw", "beta", "gamma"):
        assert secret not in redacted


@pytest.mark.parametrize("quote", ['"', "'"])
def test_url_redaction_preserves_quoted_secret_boundaries(quote: str) -> None:
    text = f"password:{quote}alpha@host beta{quote}"
    redacted = soc._redact(text)
    assert "alpha" not in redacted
    assert "beta" not in redacted


@pytest.mark.parametrize("with_package", [True, False])
@pytest.mark.parametrize(
    "text",
    [
        # A later "@" inside the password must not be taken for the host marker.
        "error:password=P@sshunter2pw",
        # A key only gptme-redact knows, opened before the URL-shaped token.
        'MY_KEY:"abc@host hunter2pw"',
        # Later quotes made this value ambiguous; dropping them must not trust it.
        'password="alpha " hunter2pw x:y@host"',
        # The space pushes "@host" out of the token holding the password.
        'https://bob:hunter2pw;password="alpha "beta@proxy.internal',
    ],
)
def test_nothing_after_a_url_credential_is_published(
    monkeypatch: pytest.MonkeyPatch, text: str, with_package: bool
) -> None:
    if not with_package:
        monkeypatch.setattr(soc, "_package_redact", None)
    elif soc._package_redact is None:
        pytest.skip("gptme-redact not installed")
    redacted = soc._redact(f"proxy said {text} then failed")
    assert redacted.startswith("proxy said ")
    for secret in ("hunter2pw", "alpha", "beta", "then failed"):
        assert secret not in redacted


@pytest.mark.parametrize("reason", [["auth"], {"code": "auth"}])
def test_unhashable_failure_reason_does_not_silence_outage(
    tmp_path: Path, reason: object
) -> None:
    records = [rec(40, "productive")] + [
        rec(h, "failed", "api_error_403") for h in (1, 2, 3, 4)
    ]
    malformed = rec(1, "failed", "auth")
    malformed["failure_reason"] = reason
    write_records(tmp_path, records + [malformed])
    status = assess(tmp_path)
    assert status["outage"] is True
    assert status["auth_failures_in_window"] == 4


def test_backup_cannot_resolve_or_create_primary_incident(tmp_path: Path) -> None:
    primary = [rec(40, "productive")] + [
        rec(h, "failed", "auth_failure") for h in (1, 2, 3)
    ]
    backup = dict(rec(0.5, "productive"), trigger="auth_failover")
    write_records(tmp_path, [*primary, backup])
    status = assess(tmp_path)
    assert status["outage"] and status["productive_in_window"] == 0
    assert status["hours_since_last_productive"] == 40
    write_records(tmp_path, [*primary, backup, rec(0.1, "productive")])
    assert not assess(tmp_path)["outage"]
    write_records(tmp_path, [dict(r, trigger="auth_failover") for r in primary])
    assert assess(tmp_path)["auth_failures_in_window"] == 0


def test_stdlib_fallback_redacts_slack_refresh_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # gptme/gptme-contrib#3567: xoxe- refresh tokens were not in the local
    # Slack prefix class. Long ones still hit the generic opaque-token rule,
    # but a short body was published verbatim by the stdlib fallback.
    monkeypatch.setattr(soc, "_package_redact", None)
    token = "xoxe-1234567890-abcdefgh"
    assert soc._redact(f"refresh failed for {token}") == "refresh failed for [REDACTED]"
