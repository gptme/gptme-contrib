"""Which messages an inbox already has, for ``gptmail agent pull``."""

import os
from pathlib import Path

from gptmail.transport.agent import meta_of


class ReceivedIds:
    """``(message_id, from, from_host)`` of the messages in ``inbox``, for ``in``.

    A pushed message is filed under a name of its own and carries the sender's
    filename as ``message_id``, so a pull recognizes it by these. A peer lists every
    message it ever sent, so nothing here may read the whole inbox per message:
    each file is read once, and a miss only lists the folder and reads what is new
    in it, such as a message pushed during this pull.
    """

    def __init__(self, inbox: Path) -> None:
        self._inbox = inbox
        self._read: set[str] = set()
        self._ids: set[tuple[str, str, str]] = set()

    def __contains__(self, key: tuple[str, str, str]) -> bool:
        if key not in self._ids:
            self._read_new()
        return key in self._ids

    def _read_new(self) -> None:
        try:
            names = os.listdir(self._inbox)
        except FileNotFoundError:
            return
        for name in names:
            if name in self._read or not name.endswith(".md"):
                continue
            meta = meta_of(self._inbox / name)
            self._read.add(name)  # also without frontmatter: files land here whole
            if meta:
                self._ids.add(
                    (
                        str(meta.get("message_id") or ""),
                        str(meta.get("from", "")).lower(),
                        str(meta.get("from_host") or "").strip().lower(),
                    )
                )
