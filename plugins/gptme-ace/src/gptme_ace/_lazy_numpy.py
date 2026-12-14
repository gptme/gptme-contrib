"""Lazy ``np`` stand-in.

numpy costs ~40 ms to import, and only the embedding/analytics code paths need
it, but gptme imports this plugin's package on every start. Modules import
``np`` from here at runtime and the real numpy under ``TYPE_CHECKING``.
"""

from __future__ import annotations

import importlib
from typing import Any


class _LazyNumpy:
    def __getattr__(self, name: str) -> Any:
        return getattr(importlib.import_module("numpy"), name)


np = _LazyNumpy()
