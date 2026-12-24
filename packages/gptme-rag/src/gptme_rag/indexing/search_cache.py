"""Search-cache invalidation for a live Indexer (gptme/gptme-contrib#3412).

``Indexer.search`` caches hit lists for minutes under a key that does not
include an index version. Writes that skip a cache clear therefore keep serving
the pre-write results to the same Indexer until the TTL expires.

This module owns the generation counter, the lock that serialises a clear
against the matching ``cache.put``, and the two operations Indexer calls:

- ``invalidate`` after every public write (from ``finally``, so a partial write
  still drops the cache)
- ``put_if_current`` at the end of a search, so a query that raced a write
  does not store its stale hits after the clear

The generation lives as ``Indexer._search_cache_generation`` with a class-level
default of 0 so ``object.__new__(Indexer)`` instances stay valid. The lock is
process-wide and is held only around those short sections, never across a
Chroma query.
"""

from __future__ import annotations

from threading import Lock
from typing import Protocol

from ..cache import CacheEntry, CacheKey, SmartRAGCache

_LOCK = Lock()

_GENERATION_ATTR = "_search_cache_generation"


class CacheHost(Protocol):
    """The Indexer surface this module reads and writes."""

    cache: SmartRAGCache
    _search_cache_generation: int


def snapshot(indexer: CacheHost) -> int:
    """Generation at the start of a search, before the collection query."""
    return getattr(indexer, _GENERATION_ATTR, 0)


def invalidate(indexer: CacheHost) -> None:
    """Drop cached hits and bump generation so in-flight searches skip ``put``.

    A write that fails partway is still a write: callers invoke this from
    ``finally``. ``cache`` may be missing on ``object.__new__`` instances.
    """
    cache = getattr(indexer, "cache", None)
    with _LOCK:
        setattr(
            indexer,
            _GENERATION_ATTR,
            getattr(indexer, _GENERATION_ATTR, 0) + 1,
        )
        if isinstance(cache, SmartRAGCache):
            cache.clear()


def put_if_current(
    indexer: CacheHost,
    cache_key: CacheKey,
    cache_entry: CacheEntry,
    generation: int,
) -> bool:
    """Store hits only if no write invalidated the cache since ``snapshot``.

    Returns True when the entry was stored.
    """
    cache = getattr(indexer, "cache", None)
    if not isinstance(cache, SmartRAGCache):
        return False
    with _LOCK:
        if getattr(indexer, _GENERATION_ATTR, 0) != generation:
            return False
        cache.put(cache_key, cache_entry)
        return True
