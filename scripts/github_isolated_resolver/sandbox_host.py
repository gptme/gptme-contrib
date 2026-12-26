"""Test helper: what this host's bwrap allows, probed with the production argv.

Runners (ubuntu-24.04 after the sysctl relax) support ``--disable-userns``;
Some LXC test hosts do not (read-only ``/proc/sys``). Tests run the sandbox
through ``run_generation`` below, which opts out explicitly only where the host
forbids it. Production callers get the secure default.
"""

from __future__ import annotations

import functools
import shutil
import subprocess
import tempfile
from pathlib import Path

import isolated_generate


def _disable_userns_works() -> bool:
    if not shutil.which("bwrap"):
        return False
    with tempfile.TemporaryDirectory(prefix="isolated-resolver-probe-") as tmp:
        argv = isolated_generate._sandbox_argv(
            Path(tmp), ["/usr/bin/true"], {}, disable_userns=True
        )
        res = subprocess.run(argv, env={}, capture_output=True)
    if res.returncode == 0:
        return True
    # Only the known host limitation downgrades; anything else is a broken
    # sandbox and must fail the run, not silently weaken every test.
    if b"max_user_namespaces" in res.stderr:
        return False
    raise RuntimeError(f"sandbox probe failed unexpectedly: {res.stderr[-300:]!r}")


USERNS_FLAG = _disable_userns_works()
run_generation = functools.partial(
    isolated_generate.run_generation, disable_userns=USERNS_FLAG
)
