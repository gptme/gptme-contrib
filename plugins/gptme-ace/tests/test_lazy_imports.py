"""The plugin entry point must not import the optional embedding backends.

gptme loads every installed entry-point plugin when no allowlist is set, so a
module-level sentence-transformers import (~8 s with torch) taxed every start.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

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


@pytest.mark.parametrize("first_use", ["load", "generate", "save"])
def test_broken_faiss_uses_numpy_fallback(tmp_path, first_use):
    pkg = tmp_path / "faiss"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("raise ImportError('broken native backend')\n")
    code = """
import sys
from pathlib import Path
import numpy as np
from gptme_ace import embedder

assert embedder.FAISS_AVAILABLE
root = Path(sys.argv[1])
instance = embedder.LessonEmbedder(root / 'lessons', root / 'embeddings')
instance._load_model = lambda: True
instance.find_lessons = lambda: []
first_use = sys.argv[2]
if first_use == 'load':
    instance._load_index()
    assert instance.index is None
elif first_use == 'generate':
    instance.generate_all()
    assert isinstance(instance.index, np.ndarray)
else:
    instance.index = np.ones((1, 384), dtype=np.float32)
    instance._save_index()
    np.testing.assert_array_equal(
        np.load(root / 'embeddings' / 'index.npy'), instance.index
    )
assert not embedder.FAISS_AVAILABLE
# Subsequent consumers must choose the NumPy branch, not call FAISS methods.
instance.index = np.ones((1, 384), dtype=np.float32)
instance.metadata = {'lesson': {'index': 0}}
instance.generate_embedding = lambda text: np.ones(384, dtype=np.float32)
assert instance.search('query')[0][0] == 'lesson'
assert instance.find_similar('lesson') == []
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(SRC)])}
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path), first_use],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_broken_sentence_transformers_reports_unavailable(tmp_path):
    pkg = tmp_path / "sentence_transformers"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("raise ImportError('broken model backend')\n")
    code = """
import sys
from pathlib import Path
from gptme_ace import embedder
assert embedder.SENTENCE_TRANSFORMERS_AVAILABLE
root = Path(sys.argv[1])
instance = embedder.LessonEmbedder(root / 'lessons', root / 'embeddings')
assert instance.generate_embedding('query') is None
assert not embedder.SENTENCE_TRANSFORMERS_AVAILABLE
assert instance.search('query') == []
assert instance.check_new_lesson('query') == []
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(SRC)])}
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_import_defers_numpy_until_first_use():
    # numpy is ~40 ms of every gptme start; only embedding/analytics calls need it.
    code = """
import sys
import gptme_ace
from gptme_ace import embedder, hybrid_retriever, retrieval_analytics
assert 'numpy' not in sys.modules, 'numpy imported at plugin load'
score = hybrid_retriever.semantic_score(
    embedder.np.array([1.0, 0.0]), embedder.np.array([1.0, 0.0])
)
assert 'numpy' in sys.modules
assert abs(score - 1.0) < 1e-9
"""
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_embedder_runs_as_script_by_path(tmp_path):
    import click

    # Skip editable-install .pth files and block any regular ACE installation.
    # Expose site-packages only for the script's third-party dependencies.
    code = """
import runpy
import sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
sys.path.insert(0, str(Path(sys.argv[1]).parent))
class NoInstalledAce:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'gptme_ace' or fullname.startswith('gptme_ace.'):
            raise ModuleNotFoundError("No module named 'gptme_ace'")
sys.meta_path.insert(0, NoInstalledAce())
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            code,
            str(Path(click.__file__).resolve().parent.parent),
            str(SRC / "gptme_ace" / "embedder.py"),
            "--help",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "Usage:" in result.stdout
