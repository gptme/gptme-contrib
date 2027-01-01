"""conftest.py for gptme-codegraph tests.

Skips the entire test suite when tree-sitter is not installed (it is an
optional extra: ``pip install gptme-codegraph[treesitter]``).
"""

import pytest


@pytest.fixture(autouse=True)
def isolated_cache_dir(tmp_path, monkeypatch):
    """Redirect both caches so tests never write to the real home folder."""
    from gptme_codegraph import commit_map, core

    # Outside tmp_path: several tests index tmp_path itself.
    cache = tmp_path.parent / f"{tmp_path.name}-codegraph"
    monkeypatch.setattr(commit_map, "_CACHE_DIR", cache / "cache")
    monkeypatch.setattr(core, "_CODEGRAPH_STATE_DIR", cache / "state")


@pytest.fixture(autouse=True)
def no_racy_window(monkeypatch):
    """Existing tests write files and expect an immediate cache hit.

    The racily-clean check treats files written within the last 2 s as
    possibly rewritten, so disable it here; the tests of the check itself
    (test_racy_cache_window.py) set their own window.
    """
    from gptme_codegraph import commit_map, core

    monkeypatch.setattr(commit_map, "_RACY_WINDOW_S", 0.0)
    monkeypatch.setattr(core, "_RACY_WINDOW_S", 0.0)


_TREESITTER_FREE = {"test_search_cache"}


def pytest_collection_modifyitems(config, items):
    try:
        import tree_sitter  # type: ignore[import-untyped]  # noqa: F401
        import tree_sitter_python  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        skip_mark = pytest.mark.skip(
            reason="tree-sitter not installed — run: uv sync --all-extras"
        )
        for item in items:
            if "codegraph" in str(item.path) and item.path.stem not in _TREESITTER_FREE:
                item.add_marker(skip_mark)
