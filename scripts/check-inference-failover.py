#!/usr/bin/env python3
"""Offline consumer smoke check for an installed or upgraded contrib checkout."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from inference_failover import LOGIN_EXPIRED


def check(root: Path) -> None:
    fake = root / "gptme"
    fake.write_text("#!/bin/sh\n: > model-started\nexit 99\n")
    fake.chmod(0o700)
    config = root / "policy.toml"
    config.write_text(
        "[routing]\nschema_version = 1\n[lanes.auth_backup]\n"
        'arm = "gptme:example/test"\nscope = "lights-on"\n'
    )
    stream, stderr = root / "stream", root / "stderr"
    program = Path(__file__).resolve().with_name("inference_failover.py")
    env = {"HOME": str(root), "PATH": str(root) + os.pathsep + os.defpath}

    def expect(case: str, eligible: bool, model: str = "example/test") -> None:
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
            ],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
        )
        expected = (0, "example/test\n") if eligible else (1, "")
        if (result.returncode, result.stdout) != expected or (
            root / "model-started"
        ).exists():
            raise SystemExit(
                f"{case} failed (exit {result.returncode}). Check gptme-runloops installation."
            )

    stream.write_text("")
    stderr.write_text(LOGIN_EXPIRED)
    expect("expired login", True)
    block = root / "state/backend-quota/gptme-blocked-until.txt"
    block.parent.mkdir(parents=True, exist_ok=True)
    block.write_text("2099-01-01T00:00:00+00:00")
    expect("blocked backend", False)
    block.unlink()
    expect("unapproved model", False, "example/other")
    stream.write_text('{"type":"assistant","message":{"model":"real"}}\n')
    expect("no replay", False)
    stream.write_text("")
    stderr.write_text("rate limited")
    expect("no quota spill", False)
    stderr.write_text(LOGIN_EXPIRED)
    fake.unlink()
    expect("missing backup", False)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check(Path(directory))
    print("Auth backup checks passed offline")
