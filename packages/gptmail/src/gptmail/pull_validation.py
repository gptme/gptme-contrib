"""Validation of filenames from peer-supplied pending listings."""

import os
from pathlib import Path


def safe_pull_filename(filename: str) -> bool:
    """Accept only encodable Markdown basenames safe for local and remote paths."""
    # Pending rows originate on another host. Requiring a basename protects
    # both the local destination and the separately constructed remote source.
    if (
        not filename
        or Path(filename).name != filename
        or Path(filename).suffix != ".md"
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in filename)
    ):
        return False
    try:
        # Control characters, unencodable strings and over-long names must be
        # refused before any filesystem operation, including in dry-run/watch.
        return len(os.fsencode(filename)) <= 255
    except UnicodeEncodeError:
        return False
