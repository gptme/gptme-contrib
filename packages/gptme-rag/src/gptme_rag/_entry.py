"""Console-script entry point.

The base install is the lesson-matcher library only; the CLI needs the
``full`` extra. Explain that instead of crashing with a traceback.
"""

import sys

# Top-level modules provided by the ``full`` extra and imported by the CLI.
_FULL_EXTRA_MODULES = frozenset(
    {
        "chromadb",
        "click",
        "pathspec",
        "psutil",
        "rich",
        "sentence_transformers",
        "tiktoken",
        "tqdm",
        "watchdog",
    }
)

INSTALL_HINT = (
    "gptme-rag: the command-line interface needs the 'full' extra"
    " (missing module {name!r}).\n"
    'Install it with: uv tool install "gptme-rag[full]"\n'
    "See https://github.com/gptme/gptme-contrib/tree/master/packages/gptme-rag#install"
)


def main():
    try:
        from .cli import main as cli_main
    except ModuleNotFoundError as e:
        if (e.name or "").split(".")[0] not in _FULL_EXTRA_MODULES:
            raise
        sys.exit(INSTALL_HINT.format(name=e.name))
    return cli_main()
