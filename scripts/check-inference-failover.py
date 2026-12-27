#!/usr/bin/env python3
"""Offline consumer smoke check for an installed or upgraded contrib checkout."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from inference_failover import LOGIN_EXPIRED


def check(root: Path) -> None:
    fake = root / "gptme"
    fake.write_text("#!/bin/sh\n: > model-started\nexit 99\n", encoding="utf-8")
    fake.chmod(0o700)
    config = root / "policy.toml"
    config.write_text(
        "[routing]\nschema_version = 1\n[lanes.auth_backup]\n"
        'arm = "gptme:example/test"\nscope = "lights-on"\n',
        encoding="utf-8",
    )
    stream, stderr = root / "stream", root / "stderr"
    program = Path(__file__).resolve().with_name("inference_failover.py")
    env = {"HOME": str(root), "PATH": str(root)}

    def expect(
        case: str, eligible: bool, model: str = "example/test", *options: str
    ) -> None:
        result = subprocess.run(
            [
                sys.executable,
                str(program),
                "--config",
                str(config),
                "--workspace",
                str(root),
                "--model",
                model,
                "--stream",
                str(stream),
                "--stderr",
                str(stderr),
                "--exit-code",
                "1",
                *options,
            ],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
        )
        expected = (0, model + "\n") if eligible else (1, "")
        if (result.returncode, result.stdout) != expected or (
            root / "model-started"
        ).exists():
            raise SystemExit(
                f"{case} failed (exit {result.returncode}). Check gptme-runloops installation."
            )

    stream.write_text("", encoding="utf-8")
    stderr.write_text(LOGIN_EXPIRED, encoding="utf-8")
    expect("expired login", True)
    block = root / "state/backend-quota/gptme-blocked-until.txt"
    block.parent.mkdir(parents=True, exist_ok=True)
    block.write_text("2099-01-01T00:00:00+00:00", encoding="utf-8")
    expect("blocked backend", False)
    block.write_text("2000-01-01T00:00:00+00:00", encoding="utf-8")
    expect("expired backend block", True)
    unrelated = block.with_name("unrelated-blocked-until.txt")
    unrelated.write_text("2099-01-01T00:00:00+00:00", encoding="utf-8")
    expect("unrelated backend block", True)
    expect("unapproved model", False, "example/other")
    stream.write_text(
        '{"type":"assistant","message":{"model":"real"}}\n', encoding="utf-8"
    )
    expect("no replay", False)
    stream.write_text("", encoding="utf-8")
    stderr.write_text("rate limited", encoding="utf-8")
    expect("no quota spill", False)
    stderr.write_text(LOGIN_EXPIRED, encoding="utf-8")
    fake.rename(root / "claude")
    expect("missing backup", False)

    cache = root / "reserve.json"
    config.write_text(
        "[routing]\nschema_version = 1\n[pools.reserve]\nrank = 1\nmax_width = 1\n"
        f"usage_cache = {json.dumps(str(cache))}\n[lanes.auth_backup]\n"
        'arm = "claude-code:example"\nscope = "lights-on"\npool = "reserve"\n',
        encoding="utf-8",
    )
    reserve = ("example", "--backend", "claude-code", "--pool", "reserve")
    expect("unknown subscription capacity", False, *reserve)
    for used, eligible in [(0.8, False), (0.2, True)]:
        cache.write_text(
            json.dumps(
                {"seven_day": {"utilization": used, "resets_in_seconds": 302400}}
            ),
            encoding="utf-8",
        )
        expect(f"subscription usage {used}", eligible, *reserve)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check(Path(directory))
    print("Auth backup checks passed offline")
