"""The plugin entry point must not import the anthropic SDK (~0.8 s warm).

Only ReflectorAgent / GeneratorAgent / CuratorAgent (non-dry-run) need it, and they
import it when constructed. gptme loads every installed entry-point plugin at
start, so a module-level import taxed every start.
"""

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def _run(code, tmp_path):
    pkg = tmp_path / "anthropic"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "class Anthropic:\n    def __init__(self, api_key=None):\n        self.api_key = api_key\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(SRC)])}
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True
    )


def test_import_does_not_load_anthropic(tmp_path):
    r = _run(
        "import sys, gptme_ace\n"
        "from gptme_ace import reflector, generator, curator\n"
        "assert 'anthropic' not in sys.modules, 'anthropic imported at plugin load'\n"
        "assert reflector.HAS_ANTHROPIC and generator.HAS_ANTHROPIC and curator.HAS_ANTHROPIC\n",
        tmp_path,
    )
    assert r.returncode == 0, r.stderr


def test_agents_import_anthropic_on_construction(tmp_path):
    r = _run(
        "import sys\n"
        "from gptme_ace.reflector import ReflectorAgent\n"
        "ReflectorAgent(api_key='k')\n"
        "assert 'anthropic' in sys.modules\n",
        tmp_path,
    )
    assert r.returncode == 0, r.stderr
