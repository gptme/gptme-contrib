"""The records package imports on its own; its behaviour is tested in gptme-sessions/tests."""

import importlib

from gptme_sessions import _moved


def test_every_moved_module_imports() -> None:
    for name in sorted(_moved.MOVED):
        importlib.import_module(f"gptme_session_records.{name}")
