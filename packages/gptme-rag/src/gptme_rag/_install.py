"""How to install an optional extra. Standard library only: the base install imports it."""

# Not "gptme-rag[...]" alone: the release on PyPI is an old one without extras.
_SOURCE = "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-rag"


def install_hint(extra: str) -> str:
    """Return the command that installs the gptme-rag program with *extra*."""
    return f'pipx install --force "gptme-rag[{extra}] @ {_SOURCE}"'


def library_hint(extra: str) -> str:
    """Return the command that adds *extra* where gptme_rag is imported from Python.

    Not pipx: it installs into an environment of its own.
    """
    return f'pip install "gptme-rag[{extra}] @ {_SOURCE}"'
