"""aw-watcher-agent: log AI coding-assistant sessions to a local aw-server."""

from .client import AWClient, AWClientError, AWConnectionError, Event, DEFAULT_SERVER, utc_now_iso

__all__ = [
    "AWClient",
    "AWClientError",
    "AWConnectionError",
    "Event",
    "DEFAULT_SERVER",
    "utc_now_iso",
]
__version__ = "0.2.1"
