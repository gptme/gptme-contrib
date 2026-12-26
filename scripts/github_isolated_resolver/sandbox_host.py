"""Test helper: what this host's bwrap allows, probed with the production argv.

Runners (ubuntu-24.04 after the sysctl relax) support ``--disable-userns``.
Some test hosts do not (LXC with read-only ``/proc/sys``, Ubuntu 24.04 with
AppArmor-restricted user namespaces); the probe then reports False. Tests run
the sandbox through ``run_generation`` below, which opts out explicitly only
where the host forbids it. Production callers get the secure default.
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
        try:
            res = subprocess.run(argv, env={}, capture_output=True)
        except OSError:
            return False
    # Any failure downgrades; it must never raise, because this runs at import
    # and would error test collection for modules that never need bwrap. A host
    # whose bwrap is genuinely broken still fails loudly in every test that
    # actually runs the sandbox (they call run_generation / the preflight).
    return res.returncode == 0


USERNS_FLAG = _disable_userns_works()
run_generation = functools.partial(
    isolated_generate.run_generation, disable_userns=USERNS_FLAG
)
