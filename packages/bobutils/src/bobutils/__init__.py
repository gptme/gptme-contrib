"""Temporary import alias for :mod:`gptme_agent_utils` (gptme/gptme-contrib#2552).

Every submodule is registered under both names as one module object, so private
names and ``monkeypatch.setattr("bobutils.…")`` targets keep working. There is
no DeprecationWarning on purpose: it would fire across hundreds of scripts.
"""

import importlib
import pkgutil
import sys
from pathlib import Path

try:
    import gptme_agent_utils
except ModuleNotFoundError as exc:
    if exc.name != "gptme_agent_utils":
        raise
    # A checkout updated before its environment was re-synced, or a script that
    # put this directory on sys.path by hand: use the sibling source tree.
    _source = Path(__file__).resolve().parents[3] / "gptme-agent-utils" / "src"
    if not (_source / "gptme_agent_utils").is_dir():
        raise
    sys.path.append(str(_source))
    import gptme_agent_utils

for _info in pkgutil.iter_modules(gptme_agent_utils.__path__):
    _module = importlib.import_module(f"gptme_agent_utils.{_info.name}")
    sys.modules[f"{__name__}.{_info.name}"] = _module
    globals()[_info.name] = _module

__all__ = ["__version__"]
__version__ = gptme_agent_utils.__version__
