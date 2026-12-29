"""Keep rendered Markdown between builds (``generate --cache-dir``).

What a text renders to depends only on the text and on the code that renders it, so an
entry is named after a hash of both and never goes stale. An entry holds the checksum of
its HTML on the first line; one that does not match it is rendered again.
"""

import hashlib
import logging
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from importlib.metadata import entry_points, version
from pathlib import Path

logger = logging.getLogger(__name__)

_ENTRY = re.compile(r"[0-9a-f]{64}\.html")
_RENDERERS = ("markdown-it-py", "mdurl", "Pygments", "nh3")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RenderCache:
    """A folder of rendered HTML. Losing it, or any file in it, only costs time.

    Its content ends up on the pages as it is, so the folder must not be writable for
    anybody who may not edit the site.
    """

    def __init__(self, folder: Path, code: bytes) -> None:
        """*code*: the source of the renderer, so that a change in it empties the cache."""
        with suppress(OSError):  # the first write says what is wrong
            folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self._used: set[str] = set()
        self._writable = True
        versions = " ".join(f"{name}={version(name)}" for name in _RENDERERS)
        # Python brings the Unicode tables that heading anchors depend on
        versions += f" python={sys.version}"
        # other packages can add lexers that Pygments then picks for fenced code
        versions += " " + " ".join(
            sorted(
                f"{ep.name}={ep.value}@{ep.dist.version if ep.dist else ''}"
                for ep in entry_points(group="pygments.lexers")
            )
        )
        self._base = hashlib.sha256(f"{versions}\n{_sha256(code)}\n".encode())

    def render(self, text: str, render: Callable[[str], str]) -> str:
        key = self._base.copy()
        key.update(text.encode("utf-8", "surrogatepass"))
        name = f"{key.hexdigest()}.html"
        self._used.add(name)
        path = self.folder / name
        try:
            checksum, _, body = path.read_bytes().partition(b"\n")
            if checksum.decode("ascii", "replace") == _sha256(body):
                return body.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            pass
        html = render(text)
        self._write(path, html)
        return html

    def _write(self, path: Path, html: str) -> None:
        if not self._writable:
            return
        try:
            body = html.encode("utf-8")
        except UnicodeEncodeError:
            return
        tmp = None
        try:
            # renamed into place: another build may be reading the folder
            fd, tmp = tempfile.mkstemp(dir=self.folder, prefix="render-", suffix=".tmp")
            with os.fdopen(fd, "wb") as f:
                f.write(_sha256(body).encode() + b"\n" + body)
            os.replace(tmp, path)
        except OSError as exc:
            self._writable = False
            logger.warning("Rendered pages are not kept in %s: %s", self.folder, exc)
            if tmp is not None:
                Path(tmp).unlink(missing_ok=True)

    def prune(self) -> None:
        """Delete the entries this build did not use and what killed builds left behind."""
        try:
            for path in self.folder.iterdir():
                if _ENTRY.fullmatch(path.name):
                    unused = path.name not in self._used
                else:  # half written; a younger one may belong to a running build
                    try:
                        unused = path.match("render-*.tmp") and (
                            path.stat().st_mtime < time.time() - 24 * 3600
                        )
                    except FileNotFoundError:  # that build just renamed it
                        continue
                if unused:
                    path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Old rendered pages stay in %s: %s", self.folder, exc)
