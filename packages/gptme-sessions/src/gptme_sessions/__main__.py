"""Allow ``python -m gptme_sessions`` to invoke the CLI."""

from .reader_cli import main

raise SystemExit(main())
