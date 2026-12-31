"""Monitoring work whose session has not succeeded yet."""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from gptme_runloops.utils.state import atomic_write_text

logger = logging.getLogger(__name__)

# Discovery finds these again by itself for as long as they need work.
_FOUND_AGAIN = frozenset({"contributor_unreviewed", "linear_notification_retry"})

# The first tries follow each other at once. After that an item waits longer than
# a session can last, so that one which always fails doesn't take new work down
# with it, and it is given up after a week.
_QUICK_TRIES = 3
_FIRST_WAIT = 2 * 3600
_MAX_WAIT = 24 * 3600
_GIVE_UP_AFTER = 7 * 24 * 3600


@dataclass
class WorkItem:
    """Represents a discovered work item."""

    repo: str
    item_type: str  # "pr_update", "ci_failure", "assigned_issue", "notification"
    number: int
    title: str
    url: str
    details: str
    # Receipt for this activity cycle, carried through retries but not compared
    # as part of the user-visible work description. Older state defaults to empty.
    _generation: str = field(default="", compare=False, repr=False)
    # Found only because of what the last try itself pushed.
    own_push: bool = field(default=False, compare=False, repr=False)


@dataclass
class _Entry:
    item: WorkItem
    tries: int
    first_try: float
    next_try: float


def _key(item: WorkItem) -> str:
    return f"{item.item_type}:{item.repo}#{item.number}"


def _wait(tries: int) -> int:
    if tries < _QUICK_TRIES:
        return 0
    return int(min(_FIRST_WAIT * 2 ** (tries - _QUICK_TRIES), _MAX_WAIT))


def _with_note(item: WorkItem, tries: int) -> WorkItem:
    if not tries:
        return item
    note = (
        f"\n  - **Earlier tries**: {tries}, none finished. "
        "Check what they already did before you act."
    )
    return replace(item, details=item.details + note)


class UnfinishedWork:
    """Items handed to a session, kept on disk until a session succeeds.

    Discovery marks an item as seen when it finds it, so without this an item
    whose session fails, times out or is killed is never found again. Callers
    hold the run lock.
    """

    def __init__(self, path: Path):
        self.path = path

    def begin(
        self,
        found: list[WorkItem],
        is_obsolete: Callable[[WorkItem], bool] = lambda item: False,
    ) -> list[WorkItem]:
        """The work for this session: *found*, plus earlier items due for a retry.

        An earlier item that *is_obsolete* meanwhile is dropped. Pass the returned
        list, which includes the retries, to :meth:`finish`.
        """
        now = time.time()
        entries = self._load()
        # Discovery finds a stored item again only when something new happened to
        # it, so it counts as new work with all its tries. The last try's own
        # push is nothing new: the item is updated, but keeps count and wait.
        new = []
        for item in found:
            entry = entries.get(_key(item))
            if entry is not None and item.own_push:
                entry.item = replace(item, _generation=entry.item._generation)
            else:
                entries.pop(_key(item), None)
                new.append(item)
        found = new

        retries = []
        for key, entry in list(entries.items()):
            if now - entry.first_try > _GIVE_UP_AFTER:
                logger.error("Giving up on %s after %d tries", key, entry.tries)
                del entries[key]
            elif now >= entry.next_try:
                if is_obsolete(entry.item):
                    del entries[key]
                else:
                    retries.append(entry.item)

        # As in discovery, existing work on a PR goes before its first review.
        # Include entries waiting in backoff: a review must not bypass that wait.
        targets = {(entry.item.repo, entry.item.number) for entry in entries.values()}
        targets.update(
            (item.repo, item.number)
            for item in found
            if item.item_type != "contributor_unreviewed"
        )
        work = [
            item
            for item in found
            if item.item_type != "contributor_unreviewed"
            or (item.repo, item.number) not in targets
        ] + retries

        session = []
        for item in work:
            if item.item_type in _FOUND_AGAIN:
                session.append(item)
                continue
            # Count the try before the session starts: a killed run can't do it
            # afterwards. finish() removes the entry when the session succeeds.
            key = _key(item)
            earlier = entries.get(key)
            tries = earlier.tries if earlier else 0
            item = replace(
                item,
                _generation=earlier.item._generation if earlier else uuid4().hex,
            )
            session.append(_with_note(item, tries))
            entries[key] = _Entry(
                item=item,
                tries=tries + 1,
                first_try=earlier.first_try if earlier else now,
                next_try=now + _wait(tries + 1),
            )
        self._save(entries)
        return session

    def last_try(self, item_type: str, repo: str, number: int) -> float | None:
        """When the last try of an unfinished item began, None if there is none."""
        entry = self._load().get(f"{item_type}:{repo}#{number}")
        return entry.next_try - _wait(entry.tries) if entry else None

    def finish(self, items: list[WorkItem]) -> None:
        """Forget *items*: their session succeeded."""
        entries = self._load()
        for item in items:
            key = _key(item)
            entry = entries.get(key)
            if entry is not None and entry.item._generation == item._generation:
                del entries[key]
        self._save(entries)

    def _load(self) -> dict[str, _Entry]:
        try:
            data: Any = json.loads(self.path.read_text(encoding="utf-8"))
            return {
                key: _Entry(**{**value, "item": WorkItem(**value["item"])})
                for key, value in data.items()
            }
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.error("Could not read %s, starting without it: %s", self.path, e)
            return {}

    def _save(self, entries: dict[str, _Entry]) -> None:
        if entries or self.path.exists():
            data = {key: asdict(entry) for key, entry in entries.items()}
            atomic_write_text(self.path, json.dumps(data, indent=1))
