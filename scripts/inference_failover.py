#!/usr/bin/env python3
"""Check a failed Claude launch before trying a restricted backup.

No credentials, commands or probes here. Call only for a real work request, once,
under the caller's existing lock. Keep recording the original failure separately.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable
from pathlib import Path

from auth_401 import EDGE_BLOCK_MARKERS, OAUTH_DEAD, classify_stream_json

LOGIN_EXPIRED = (
    "Failed to authenticate: this login reached its time limit and cannot be renewed."
)


def _expired_login(text: str) -> bool:
    # Only the CLI's direct diagnostic or its API error wrapper. A quoted
    # diagnostic inside other output is not evidence that launch failed.
    return text.strip().startswith((LOGIN_EXPIRED, "API Error: " + LOGIN_EXPIRED))


def prework_auth_failure(lines: Iterable[str], stderr: str, exit_code: int) -> bool:
    """Require positive evidence of an auth refusal and no evidence of work.

    The general outage classifier deliberately tolerates partial logs and can
    diagnose an organization refusal mid-session. A retry needs stronger proof.
    Accept only startup events, synthetic errors and a failing terminal result.
    """
    if exit_code != 1:
        return False
    refusal = False
    refusal_text = None
    finished = False
    initialized = False
    for raw in lines:
        if not raw.strip():
            continue
        if finished:
            return False
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            return False
        if not isinstance(event, dict):
            return False
        kind = event.get("type")
        if (
            kind == "system"
            and event.get("subtype") == "init"
            and not initialized
            and not refusal
        ):
            initialized = True
            continue
        if kind == "assistant":
            msg = event.get("message")
            if not isinstance(msg, dict) or msg.get("model") != "<synthetic>":
                return False
            blocks = msg.get("content")
            if not isinstance(blocks, list) or any(
                not isinstance(b, dict) or b.get("type") != "text" for b in blocks
            ):
                return False
            text = "".join(str(b.get("text") or "") for b in blocks).strip()
        elif kind == "result" and event.get("is_error") is True:
            finished = True
            text = str(event.get("result") or "").strip()
            usage = event.get("usage", {})
            if (
                not isinstance(usage, dict)
                or usage.get("output_tokens", 0) != 0
                or event.get("num_turns", 0) not in (0, 1)
            ):
                return False
        else:
            return False
        # A mention of OAuth in an arbitrary API error is too broad for retry.
        if not (
            event.get("error") == "authentication_failed"
            or event.get("api_error_status") == 401
            or _expired_login(str(event.get("result") or ""))
            # The closing result can repeat the refusal without its error code
            # (CC 2.1.357: "OAuth session expired and could not be refreshed").
            or (kind == "result" and refusal and text and text == refusal_text)
        ):
            return False
        if any(marker in raw.lower() for marker in EDGE_BLOCK_MARKERS):
            return False
        if event.get("api_error_status") not in (None, 401):
            return False
        if (
            event.get("api_error_status") != 401
            and classify_stream_json([raw]) != OAUTH_DEAD
        ):
            return False
        refusal = True
        refusal_text = text
    # A CLI login-lifetime failure can exit before writing any JSON at all.
    return (finished and refusal) or (
        not refusal
        and _expired_login(stderr)
        and not any(marker in stderr.lower() for marker in EDGE_BLOCK_MARKERS)
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stream", type=Path, required=True)
    parser.add_argument("--stderr", type=Path, required=True)
    parser.add_argument("--exit-code", type=int, required=True)
    parser.add_argument("--config", type=Path, help="Also select an approved backup")
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--lane", default="auth_backup")
    parser.add_argument("--backend", default="gptme")
    parser.add_argument("--pool")
    parser.add_argument("--openrouter-context", help="Single key context or shared")
    parser.add_argument("--model", help="Exact permitted model, required with --config")
    args = parser.parse_args()
    try:
        # Raw child output: a killed run can end inside a character.
        with (
            args.stream.open(encoding="utf-8", errors="replace") as stream,
            args.stderr.open(encoding="utf-8", errors="replace") as err,
        ):
            if not prework_auth_failure(stream, err.read(1024), args.exit_code):
                return 1
    except (OSError, ValueError, RecursionError, TypeError):
        return 1
    if args.config is None:
        return 0
    if not args.workspace or not args.model:
        return 1
    # Prefer the same checkout over an older installed runloops.
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "packages/gptme-runloops/src"))
    from gptme_runloops.auth_backup import select_auth_backup

    decision = select_auth_backup(
        args.lane,
        config_path=args.config,
        state_dir=args.workspace / "state" / "backend-quota",
        backend=args.backend,
        pool=args.pool,
        openrouter_context=args.openrouter_context,
    )
    if decision is None or decision["model"] != args.model:
        return 1
    print(decision["model"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
