"""Journal-path classification shared by every trajectory extractor.

gptme/gptme-contrib#3565: a relative ``journal/...`` path has no leading slash,
so a ``"/journal/" in path`` test counted it as a code write while the absolute
spelling of the same file went to ``journal_paths``. The grade then depended on
how the harness spelled the path.
"""

from __future__ import annotations


def is_journal_path(path: str) -> bool:
    """A journal file, whether the harness spelled it absolute or relative.

    Backslashes are normalized first: a Windows harness records
    ``C:\\work\\journal\\a.md``, and the Pi extractor already normalized before
    calling here.
    """
    normalized = path.replace("\\", "/")
    return "/journal/" in normalized or normalized.startswith("journal/")
