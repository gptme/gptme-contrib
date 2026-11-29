"""``gptme-vitals serve``: serve the private dashboard root on localhost.

Every gptme agent used to keep its own ``python3 -m http.server`` copy plus an
nginx site in front of the private root. This module is the library half of that
pattern: it serves one directory, read-only, and nothing else.

The private root holds mode-0600 pages written by ``gptme-vitals build``, so the
defaults are deliberately conservative:

* loopback bind only (``--allow-non-loopback`` is an explicit override);
* files must resolve inside the private root (no symlink escape);
* no directory listings, GET/HEAD only, ``Cache-Control: no-store``.

Authentication, TLS and any public front door stay the caller's job: the private
root is not meant to be exposed directly.
"""

from __future__ import annotations

import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class ServeError(ValueError):
    """The private root or bind address cannot be served safely."""


class PrivateRootHandler(SimpleHTTPRequestHandler):
    """Serve one directory without listings or escapes."""

    server_version = "gptme-vitals"

    def list_directory(self, path):
        # The stdlib default renders an index of every file in the directory,
        # which would advertise private pages even when they are unreadable.
        self.send_error(404, "Not found")
        return None

    def translate_path(self, path: str) -> str:
        translated = Path(super().translate_path(path))
        root = Path(self.directory).resolve()
        try:
            resolved = translated.resolve()
        except OSError:
            return str(root / "__unresolvable__")
        if resolved != root and not resolved.is_relative_to(root):
            return str(root / "__outside_root__")
        return str(resolved)

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


def make_server(
    private_root: Path | str,
    *,
    host: str = "127.0.0.1",
    port: int = 8810,
    allow_non_loopback: bool = False,
) -> ThreadingHTTPServer:
    """Build (but do not start) a server for ``private_root``.

    Split out from :func:`run_serve` so tests can bind port 0 and drive the
    handler in a thread.
    """
    root = Path(private_root)
    if not root.is_dir():
        raise ServeError(
            f"private root {root} is not a directory; run `gptme-vitals build` first"
        )
    if host not in LOOPBACK_HOSTS and not allow_non_loopback:
        raise ServeError(
            f"refusing to bind {host!r}: the private root holds detail meant for "
            "this host; pass --allow-non-loopback to override"
        )
    if not 0 <= port <= 65535:
        raise ServeError(f"port {port} is outside 0-65535")

    handler = partial(PrivateRootHandler, directory=str(root.resolve()))
    try:
        httpd = ThreadingHTTPServer((host, port), handler)
    except OSError as exc:
        raise ServeError(f"cannot bind {host}:{port}: {exc}") from exc
    httpd.daemon_threads = True
    return httpd


def run_serve(
    private_root: Path | str,
    *,
    host: str = "127.0.0.1",
    port: int = 8810,
    allow_non_loopback: bool = False,
) -> int:
    """Serve ``private_root`` until interrupted."""
    httpd = make_server(
        private_root, host=host, port=port, allow_non_loopback=allow_non_loopback
    )
    bound_host, bound_port = httpd.server_address[:2]
    host_text = bound_host.decode() if isinstance(bound_host, bytes) else bound_host
    print(
        f"serving {Path(private_root).resolve()} at "
        f"http://{host_text}:{int(bound_port)}/ (Ctrl-C to stop)",
        file=sys.stderr,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
