"""Offline launch traces and independent primary health."""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from fleet_vitals import inference_status_from_path  # noqa: E402
from inference_failover import LOGIN_EXPIRED, main, prework_auth_failure  # noqa: E402

INIT = json.dumps({"type": "system", "subtype": "init"})
ERROR = {"type": "result", "is_error": True, "error": "authentication_failed"}


@pytest.mark.parametrize("prefix", ["", "API Error: "])
def test_expiry_without_structured_error_code(prefix: str) -> None:
    message = prefix + LOGIN_EXPIRED
    result = json.dumps(dict(type="result", is_error=True, result=message))
    assert prework_auth_failure([], message, 1)
    assert prework_auth_failure([INIT, result], "", 1)
    assert not prework_auth_failure([], "quoted: " + message, 1)
    assert not prework_auth_failure([], message + " <html>", 1)
    assert not prework_auth_failure(
        [json.dumps(dict(type="tool_use")), result], message, 1
    )


def test_expired_before_json() -> None:
    assert prework_auth_failure([], LOGIN_EXPIRED, 1)
    assert prework_auth_failure([INIT, json.dumps(ERROR)], "", 1)
    assert prework_auth_failure([json.dumps(dict(ERROR, result=LOGIN_EXPIRED))], "", 1)
    assert not prework_auth_failure([], LOGIN_EXPIRED, 124)
    assert not prework_auth_failure([], LOGIN_EXPIRED, 0)
    assert not prework_auth_failure([], "usage limit", 1)


def test_output_cut_inside_a_character_still_fails_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream, stderr = tmp_path / "stream", tmp_path / "stderr"
    refused = json.dumps(dict(ERROR, result=LOGIN_EXPIRED + " X"))
    stream.write_bytes(refused.encode().replace(b" X", b" \xe2\x80"))
    stderr.write_bytes(b"\xe2\x80")
    args = ["--stream", str(stream), "--stderr", str(stderr), "--exit-code", "1"]
    monkeypatch.setattr(sys, "argv", ["inference_failover.py", *args])
    assert main() == 0


def test_result_repeats_the_refusal_without_a_code() -> None:
    """What Claude Code 2.1.357 writes when the login can't be refreshed."""
    text = "Failed to authenticate: OAuth session expired and could not be refreshed"
    message = {"model": "<synthetic>", "content": [{"type": "text", "text": text}]}
    refused = json.dumps(
        dict(type="assistant", error="authentication_failed", message=message)
    )
    end = dict(type="result", subtype="success", is_error=True, num_turns=1)
    result = json.dumps(dict(end, result=text))
    assert prework_auth_failure([INIT, refused, result], "", 1)
    # The same words count only as the echo of a refusal, never on their own.
    assert not prework_auth_failure([INIT, result], "", 1)
    other = json.dumps(dict(end, result="Something else went wrong"))
    assert not prework_auth_failure([INIT, refused, other], "", 1)
    real = json.dumps(dict(type="assistant", message={"model": "claude-opus-5-6"}))
    assert not prework_auth_failure([INIT, real, refused, result], "", 1)


@pytest.mark.parametrize(
    "trace",
    [
        [INIT, INIT],
        ["{"],
        ['{"type":"assistant","message":{"model":"real"}}'],
        ['{"type":"user","content":"authentication_failed"}'],
        ['{"type":"tool_use"}'],
        [json.dumps(dict(ERROR, is_error=False))],
        [json.dumps(dict(ERROR, usage={"output_tokens": 1}))],
        [json.dumps(dict(ERROR, api_error_status=429))],
        [json.dumps(dict(ERROR, result="<html>cloudflare"))],
        [json.dumps(ERROR), INIT],
    ],
)
def test_no_replay(trace: list[str]) -> None:
    assert not prework_auth_failure(trace, LOGIN_EXPIRED, 1)
    assert not prework_auth_failure([*trace, json.dumps(ERROR)], "", 1)


def test_primary_outage_survives_backup_success(tmp_path: Path) -> None:
    path = tmp_path / "records"
    now = datetime(2026, 1, 1, 3, tzinfo=timezone.utc)

    def add(hour: int, **fields: str) -> None:
        with path.open("a") as f:
            print(
                json.dumps(
                    dict(timestamp=now.replace(hour=hour).isoformat(), **fields)
                ),
                file=f,
            )

    add(0, outcome="failed", error=LOGIN_EXPIRED)
    add(1, outcome="productive", trigger="auth_failover")
    assert inference_status_from_path(path, now)[0] == "healthy"
    status, detail, _ = inference_status_from_path(path, now, primary_only=True)
    assert status == "down" and "login expired" in detail
    add(2, outcome="productive")
    assert inference_status_from_path(path, now, primary_only=True)[0] == "healthy"


def test_ssh_and_cli_primary_health(tmp_path: Path, capsys) -> None:
    from fleet_vitals import _inference_cli, inference_status_from_lines

    path = tmp_path / "records"
    stamp = datetime.now(timezone.utc).isoformat()
    lines = [
        json.dumps(
            dict(timestamp=stamp, outcome="failed", failure_reason="auth_failure")
        ),
        json.dumps(
            dict(timestamp=stamp, outcome="productive", trigger="auth_failover")
        ),
    ]
    path.write_text("\n".join(lines))
    assert inference_status_from_lines(lines, primary_only=True)[0] == "down"
    assert _inference_cli(["--records", str(path), "--primary-only"]) == 1
    assert "down" in capsys.readouterr().out
    assert _inference_cli(["--records", str(path)]) == 0


def test_primary_filter_preserves_cli_exit_contract(tmp_path: Path, capsys) -> None:
    from fleet_vitals import _inference_cli

    path = tmp_path / "records"
    now = datetime.now(timezone.utc)
    path.write_text(
        "\n".join(
            json.dumps(
                dict(timestamp=(now - timedelta(hours=h)).isoformat(), outcome=outcome)
            )
            for h, outcome in [(6, "productive"), (1, "failed")]
        )
    )
    for flags in ([], ["--primary-only"]):
        assert _inference_cli(["--records", str(path), *flags]) == 0
        assert capsys.readouterr().out.startswith("healthy:")


def test_primary_recorder_auth_errors() -> None:
    from fleet_vitals import authbilling_reason, inference_status_from_lines

    primary = dict(
        timestamp=datetime.now(timezone.utc).isoformat(),
        outcome="failed",
        failure_reason="auth",
    )
    assert authbilling_reason(primary) == "authentication failure"
    assert "403 billing" in (
        authbilling_reason(dict(primary, error="HTTP 403 billing")) or ""
    )
    primary["error"] = "API Error: " + LOGIN_EXPIRED
    status, detail, _ = inference_status_from_lines(
        [json.dumps(primary)], primary_only=True
    )
    assert status == "down" and "login expired" in detail
