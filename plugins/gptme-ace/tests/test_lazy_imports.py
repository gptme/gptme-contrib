"""The plugin entry point must not import the optional embedding backends.

gptme loads every installed entry-point plugin when no allowlist is set, so a
module-level sentence-transformers import (~8 s with torch) taxed every start.
"""

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


def test_import_does_not_load_embedding_backends(tmp_path):
    # Fake backends that abort the interpreter if anything imports them. They
    # are still discoverable, so the availability flags must read True.
    for name in ("sentence_transformers", "faiss"):
        pkg = tmp_path / name
        pkg.mkdir()
        (pkg / "__init__.py").write_text(
            f"raise SystemExit('{name} imported at plugin load')\n"
        )

    code = (
        "import gptme_ace\n"
        "from gptme_ace import embedder\n"
        "assert embedder.SENTENCE_TRANSFORMERS_AVAILABLE\n"
        "assert embedder.FAISS_AVAILABLE\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(SRC)])}
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
