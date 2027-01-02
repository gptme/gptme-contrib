"""Console-script entry point.

The base install is the lesson-matcher library only; the CLI needs the
``full`` extra. Explain that instead of crashing with a traceback.
"""

import sys
from typing import Any

from . import _install
from ._install import install_hint

# Top-level modules provided by the ``full`` extra and imported by the CLI.
_FULL_EXTRA_MODULES = frozenset(
    {
        "chromadb",
        "click",
        "pathspec",
        "psutil",
        "rich",
        "tiktoken",
        "tqdm",
        "watchdog",
    }
)

INSTALL_HINT = (
    "gptme-rag: the command-line interface needs the 'full' extra"
    f" (missing module {{name!r}}).\n"
    f"Install it with: {install_hint('full')}\n"
    "See https://github.com/gptme/gptme-contrib/tree/master/packages/gptme-rag#install"
)


def main() -> Any:
    _install.running_as_program = True
    try:
        from .cli import main as cli_main
    except ModuleNotFoundError as e:
        # Match the exact top-level name: a missing *submodule* of an installed package
        # (e.g. pathspec.patterns.gitignore on pathspec<1.0) is a version problem,
        # not a missing extra, and keeps its real traceback.
        if e.name not in _FULL_EXTRA_MODULES:
            raise
        sys.exit(INSTALL_HINT.format(name=e.name))
    return cli_main()
