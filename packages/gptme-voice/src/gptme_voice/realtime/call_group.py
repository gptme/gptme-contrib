"""Call-start identities for recorded subagent logs."""

import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .server import VoiceServer


def start_bridge_call_group(server: "VoiceServer", caller_id: str) -> str:
    """Rotate expired groups before a long active leg can age its deadline."""
    group = server._pending_call_groups.get(caller_id)
    manifest = server._read_call_group_manifest(group) if group else None
    if manifest and server._call_group_is_closed(manifest):
        server._pending_call_groups.pop(caller_id, None)
        server._pending_archive_records.pop(caller_id, None)
        # Do not cancel the old unit when a different logical call ends.
        # Its existing schedule and archived paths remain independently valid.
        server._pending_post_calls.pop(caller_id, None)
        manifest = None
    group = server._pending_call_groups.setdefault(caller_id, f"live-{time.time_ns()}")
    pending_unit = server._pending_post_calls.pop(caller_id, None)
    if pending_unit:
        server._cancel_post_call_schedule(pending_unit)
    if manifest:
        # Cancelling the systemd follow-up does not stop manifest polling.
        # No deadline may elapse while this leg is active; teardown writes a
        # fresh hold window through retain_bridge_call_group/_schedule_post_call.
        manifest["closes_at"] = None
        manifest["updated_at"] = time.time()
        try:
            server._call_group_manifest_path(group).write_text(
                json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
            )
        except OSError:
            logging.getLogger(__name__).exception("Failed to suspend call-group expiry")
    server._active_call_group_legs[group] = (
        server._active_call_group_legs.get(group, 0) + 1
    )
    return group


def retain_bridge_call_group(
    server: "VoiceServer",
    caller_id: str,
    active_group: str | None,
    record_paths: list[Path],
) -> tuple[str | None, list[Path]]:
    """Keep the identity assigned to this leg, not an overlapping connection."""
    pending_group = server._pending_call_groups.get(caller_id)
    if active_group and active_group != pending_group:
        manifest = server._read_call_group_manifest(active_group) or {}
        archived = manifest.get("archive_record_paths")
        record_paths = (
            [Path(item) for item in archived if isinstance(item, str) and item.strip()]
            if isinstance(archived, list)
            else []
        )
        server._pending_archive_records.pop(caller_id, None)
        server._pending_post_calls.pop(caller_id, None)
        server._pending_call_groups[caller_id] = active_group
    group = active_group or pending_group
    if group:
        existing = server._read_call_group_manifest(group)
        if (
            existing
            and server._call_group_is_closed(existing)
            and (existing.get("status") == "closed" or active_group != group)
        ):
            server._pending_call_groups.pop(caller_id, None)
            server._pending_archive_records.pop(caller_id, None)
            return None, []
        if existing and active_group == group:
            try:
                server._write_call_group_manifest(
                    caller_id=caller_id,
                    call_group_id=group,
                    record_paths=record_paths,
                    status="open",
                )
            except OSError:
                # Manifest metadata must not prevent archive/recent persistence.
                logging.getLogger(__name__).exception("Failed to refresh call group")
    return group, record_paths


def recover_interrupted_call_groups(server: "VoiceServer") -> None:
    """Make archived legs eligible after a restart loses active-leg state.

    This runs before accepting calls. A null deadline denotes a suspended leg
    from the previous process; finite hold windows and closed groups stay intact.
    """
    for path in server._call_group_manifest_dir().glob("*.json"):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(manifest, dict)
                or manifest.get("status") != "open"
                or "closes_at" not in manifest
                or manifest["closes_at"] is not None
            ):
                continue
            manifest.update(
                status="closed", closes_at=time.time(), closed_at=time.time()
            )
            manifest["updated_at"] = time.time()
            path.write_text(
                json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
            )
        except (OSError, ValueError):
            logging.getLogger(__name__).exception(
                "Failed to recover call group %s", path
            )
