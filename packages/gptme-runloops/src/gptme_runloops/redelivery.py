"""The failed-delivery redelivery budget (bash ``lib.sh``:934-962 parity).

Split out of :mod:`gptme_runloops.run_item`, which is over the file-size
ratchet: the budget needs a per-item namespace for a PR-numbered agent mail,
and that is contract, not new machinery.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from gptme_runloops.pm_dispatch import DISPATCH_COOLDOWN_DIR_ENV

if TYPE_CHECKING:
    from collections.abc import Collection
    from typing import Protocol

    class RunItemConfigLike(Protocol):
        @property
        def pending_state_dir(self) -> Path: ...

    class RunItemLike(Protocol):
        @property
        def types(self) -> Collection[str]: ...

        @property
        def repo(self) -> str: ...

        @property
        def number(self) -> int | str | None: ...

        @property
        def number_str(self) -> str: ...


# Counter for an agent mail whose claim was denied. The holder of the claim owns
# the plain counter of that repo#number, so a denial must not spend it.
CLAIM_DENIED_KIND = "claim-denied"


def resolve_cooldown_dir(config: RunItemConfigLike) -> Path | None:
    """The dispatch cooldown dir, or None when unset.

    bash treats an unset ``PM_DISPATCH_COOLDOWN_DIR`` as "nowhere durable to
    count" and fails *toward* redelivery (lib.sh:961-962, the
    ErikBjare/bob#1127 behavior). None here reproduces that.
    """
    raw = os.environ.get(DISPATCH_COOLDOWN_DIR_ENV)
    return Path(raw) if raw else None


def redelivery_attempts_file(
    config: RunItemConfigLike,
    repo: str,
    number: int | str | None,
    kind: str | None = None,
) -> Path | None:
    """bash ``_redelivery_attempts_file`` (lib.sh:934-939).

    MUST live in the dispatch cooldown dir under the bash filename, or the
    bash and runloops executors keep *separate* counters and an item gets up
    to 2x its redelivery budget while both paths serve traffic.

    ``kind`` namespaces the counter for an item that shares ``repo#number``
    with another item type (a PR-numbered agent mail). bash never writes that
    file, so the shared-counter rule above still holds everywhere else.
    """
    cooldown = resolve_cooldown_dir(config)
    if cooldown is None:
        return None
    tag = f"{number}-{kind}" if kind else str(number)
    return cooldown / f"redeliver-{str(repo).replace('/', '-')}-{tag}.attempts"


def max_redelivery_attempts() -> int:
    """bash ``${PM_MAX_REDELIVERY_ATTEMPTS:-2}`` (lib.sh:959)."""
    try:
        return int(os.environ.get("PM_MAX_REDELIVERY_ATTEMPTS") or 2)
    except ValueError:
        return 2


def redelivery_attempts_kind(item: RunItemLike) -> str | None:
    """Namespace the counter when the item is a PR-numbered agent mail alone.

    A grouped item that also carries a PR-item type owns the PR's counters,
    and an item whose number is a thread key (or ``0``) has no PR to collide
    with.
    """
    if set(item.types) != {"agent_msg_reply"}:
        return None
    s = item.number_str
    if s.isascii() and s.isdigit() and int(s) > 0:
        return "agent-mail"
    return None


def reset_claim_denials(config: RunItemConfigLike, item: RunItemLike) -> None:
    """A granted claim ends the run of denials, so the next one starts at zero."""
    if "agent_msg_reply" not in item.types:
        return
    denials = redelivery_attempts_file(
        config, item.repo, item.number, CLAIM_DENIED_KIND
    )
    if denials is not None:
        try:
            denials.unlink()
        except OSError:
            pass


def purge_pending_notif_state(
    config: RunItemConfigLike, repo: str, number: int | str | None
) -> int:
    """Delete this item's pending ``notif-*.map``/``.state`` (lib.sh:991-1004).

    Notification state is keyed by GitHub API id, not ``repo#number``, so a
    ``.map`` sidecar carries the association. Leaving these pending is NOT
    enough to roll back: ``promote_notification_states()`` promotes *every*
    pending ``notif-*.state`` at end of run, which would consume exactly what
    the rollback just claimed to preserve. They must be removed.

    Returns the number of ``.map`` files purged.
    """
    pending = config.pending_state_dir
    if not pending.is_dir():
        return 0
    target = f"{repo}#{number}"
    purged = 0
    for map_file in pending.glob("notif-*.map"):
        if not map_file.is_file():
            continue
        try:
            content = map_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        # bash matches the anchored regex ^repo#number$ against the file body.
        if content != target:
            continue
        for path in (map_file, map_file.with_suffix(".state")):
            try:
                path.unlink()
            except OSError:
                pass
        purged += 1
    return purged
