"""Read-only unread-answer query, separate from the reply-obligation queue."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

import click

from gptmail.agent_hosts import is_own_message
from gptmail.transport.agent import meta_of, sanitize_single_line


def unread_answers(
    root: Path,
    self_name: str,
    normalize: Callable[[object], str],
    addressed_to: Callable[[dict, str], bool],
) -> list[dict]:
    """Unread inbound replies to our outbox, independent of reply obligations."""
    outbox_keys: set[str] = set()
    for path in (root / "outbox").glob("*.md"):
        sent = meta_of(path) or {}
        outbox_keys.add(normalize(path.name))
        if sent.get("message_id"):
            outbox_keys.add(normalize(sent["message_id"]))
    rows = []
    for path in sorted((root / "inbox").glob("*.md")):
        meta = meta_of(path)
        if not meta or meta.get("read") or meta.get("replied") or meta.get("receipt_for"):
            continue
        sender = str(meta.get("from") or "").strip().lower()
        if not sender or is_own_message(meta, self_name) or not addressed_to(meta, self_name):
            continue
        raw = meta.get("in_reply_to")
        parents = raw if isinstance(raw, list) else [raw]
        if any(normalize(parent) in outbox_keys for parent in parents if parent):
            rows.append({**meta, "file": path.name})
    return rows


def attach_answer_command(agent: click.Group) -> None:
    """Use the CLI's mailbox and identity seams without duplicating discovery."""

    @agent.command()
    @click.option("--mailbox", default="default", show_default=True, help="Mailbox to inspect.")
    @click.option("--all-mailboxes", is_flag=True, help="Scan default plus every named mailbox.")
    @click.option("--json", "json_output", is_flag=True, help="Emit machine-readable JSON.")
    def answers(mailbox: str, all_mailboxes: bool, json_output: bool) -> None:
        """List unread answers to our outbound messages without marking them read.

        Unlike pending (reply obligations), includes replies even when no further
        reply is expected. Read or ack a message after consuming its answer.
        """
        from gptmail import agent_cli as module

        rows = []
        for name in module._selected_mailboxes(mailbox, all_mailboxes):
            rows.extend(
                {**row, "mailbox": name}
                for row in unread_answers(
                    module._mailbox_root(name),
                    module._self_name().lower(),
                    module.normalize_message_id,
                    module._addressed_to,
                )
            )
        if json_output:
            click.echo(json.dumps(rows, default=str))
            return
        click.echo(f"{len(rows)} unread answer(s):")
        for row in rows:
            prefix = module._format_mailbox_prefix(
                row["mailbox"], show=all_mailboxes or mailbox != "default"
            )
            sender = sanitize_single_line(row.get("from"))
            subject = sanitize_single_line(row.get("subject", ""))
            click.echo(f"  {prefix}{row['file']}  from {sender}: {subject}")
