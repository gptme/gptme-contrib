#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "click>=8.0.0",
#   "markdown>=3.4.0",
# ]
# ///
"""CLI interface for the email system."""

import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timezone
from email.policy import default as default_policy
from email.utils import getaddresses, parseaddr
from pathlib import Path

import importlib.metadata

import click

from gptmail.communication_utils.state.tracking import MessageState
from gptmail.dedup import _strip_send_audit
from gptmail.lib import (
    AgentEmail,
    MailboxSetupError,
    MsmtpUnavailableError,
    ReplyStateError,
    UnrepliedEmail,
)
from gptmail.message_ids import bare_message_id


def _version_string() -> str:
    try:
        return importlib.metadata.version("gptmail")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0+dev"


def get_workspace_dir(*, quiet: bool = False) -> Path:
    """Get the agent workspace directory using `git rev-parse --show-toplevel`.

    ``quiet`` discards git's stderr, for best-effort probes whose failure is
    expected and handled by the caller.
    """
    return Path(
        subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            text=True,
            stderr=subprocess.DEVNULL if quiet else None,
        ).strip()
    )


class _SetupError(click.ClickException):
    """gptmail can't start here. Exit 2, because 1 means "mail found" to some callers."""

    exit_code = 2


def _require_workspace_dir() -> Path:
    try:
        return get_workspace_dir(quiet=True)
    except subprocess.CalledProcessError as e:
        raise _SetupError(
            "gptmail works on the email/ folder of a git repository. Run it inside your workspace."
        ) from e
    except FileNotFoundError as e:
        raise _SetupError("git was not found in PATH; gptmail needs it.") from e


def _open_mailbox() -> AgentEmail:
    """The current workspace's mailbox, or a readable error when it isn't set up."""
    workspace_dir = _require_workspace_dir()
    try:
        return AgentEmail(workspace_dir)
    except MailboxSetupError as e:
        raise _SetupError(str(e)) from e


@contextmanager
def _exit_2_on_unreadable_reply_state() -> Iterator[None]:
    """Exit 2 when the reply tracker is unreadable.

    ``check-unreplied`` callers read 0 as "no mail" and 1 as "mail found", so
    neither a clean return nor an uncaught traceback (1) may report this.
    """
    try:
        yield
    except ReplyStateError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(2)


def load_env_file(workspace_dir: Path) -> None:
    """Load environment variables from .env file.

    Simple .env loader that doesn't require python-dotenv.
    """
    env_path = workspace_dir / ".env"
    if not env_path.exists():
        return

    for line in env_path.read_text(encoding="utf-8").splitlines():
        parsed = _parse_env_line(line)
        if parsed is not None:
            key, value = parsed
            # Only set if not already in environment (don't override)
            os.environ.setdefault(key, value)


def _display_sender_address(sender: str) -> str:
    """Return the real addr-spec of a ``From`` header for display.

    Taking the text after the first ``<`` shows a forged display name such as
    ``"boss <boss@corp>" <attacker@evil>`` as ``boss@corp``; ``parseaddr`` returns
    the actual address.
    """
    _, addr = parseaddr(sender)
    return addr or sender


def _parse_env_line(line: str) -> tuple[str, str] | None:
    """Parse one single-line ``.env`` assignment (no variable interpolation).

    Strips an ``export`` prefix, matching surrounding quotes and unquoted inline
    ``# comments``. Keeping them would put ``"secret"`` in ``os.environ``, so the
    outbound secret scan (which matches environment literals) would search for
    the quoted string and let the bare secret through.
    """
    line = line.strip()
    # Skip empty lines and comments
    if not line or line.startswith("#") or "=" not in line:
        return None
    key, value = line.split("=", 1)
    key = key.strip()
    if key.startswith("export ") or key.startswith("export\t"):
        key = key[len("export") :].strip()
    if not key:
        return None
    value = value.strip()
    if value[:1] in ("'", '"'):
        quote = value[0]
        escapes = {"\\": "\\", "'": "'"}
        if quote == '"':
            escapes.update(
                {
                    '"': '"',
                    "a": "\a",
                    "b": "\b",
                    "f": "\f",
                    "n": "\n",
                    "r": "\r",
                    "t": "\t",
                    "v": "\v",
                }
            )
        parsed: list[str] = []
        i = 1
        while i < len(value):
            char = value[i]
            if char == quote:
                return key, "".join(parsed)
            if char == "\\" and i + 1 < len(value) and value[i + 1] in escapes:
                parsed.append(escapes[value[i + 1]])
                i += 2
            else:
                parsed.append(char)
                i += 1
        # Unterminated quote: keep the raw value rather than guess.
        return key, value
    # Unquoted: an inline comment starts at whitespace followed by '#'.
    for i, ch in enumerate(value):
        if ch == "#" and i > 0 and value[i - 1] in " \t":
            value = value[:i].rstrip()
            break
    return key, value


# Load .env file at module initialization. Best-effort: a non-git cwd (pip
# wheel, bare container, missing git binary) must not make `import gptmail.cli`
# — and therefore every subcommand — die at import time. Quiet, so a forced-command
# receiver whose login home is not a checkout does not print git's "fatal: not a git
# repository" to the sender.
try:
    load_env_file(get_workspace_dir(quiet=True))
except (subprocess.CalledProcessError, OSError):
    pass


def get_editor() -> str:
    """Get the user's preferred editor."""
    return os.environ.get("EDITOR", "vim")


def edit_content() -> str:
    """Open editor for content editing."""
    editor = get_editor()
    with tempfile.NamedTemporaryFile(suffix=".md") as tf:
        os.system(f"{editor} {tf.name}")
        return Path(tf.name).read_text(encoding="utf-8")


def _value_errors_as_cli_errors(func, *args, **kwargs):
    """Report a library operation's validation errors without a traceback."""
    try:
        return func(*args, **kwargs)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


@click.group()
@click.version_option(version=_version_string(), prog_name="gptmail")
def cli() -> None:
    """Email system for agent communication."""
    pass


# Inter-agent SSH messaging lives in its own email-free module so it stays
# importable/testable in isolated LXC sessions with no email infra. Registered
# here only as a subgroup for muscle-memory ergonomics (`gptmail agent …`).
from gptmail.agent_cli import agent as _agent_group  # noqa: E402

cli.add_command(_agent_group)

# The chatgpt-bridge subcommand pulls in mcp/starlette/uvicorn (the `bridge`
# extra), so it is imported lazily: a module-top import made every other
# subcommand die with ModuleNotFoundError on installs without the extra.
_chatgpt_bridge_main = None


def _load_chatgpt_bridge_main():
    global _chatgpt_bridge_main
    if _chatgpt_bridge_main is None:
        try:
            from gptmail.chatgpt_bridge import main as main_
        except ImportError as e:
            # ImportError, not ModuleNotFoundError: the bridge module imports
            # starlette/mcp at module top level, so a partially-installed extra
            # (or a transitive import that moved) raises the base class. Catch
            # it all so the user gets the install hint, not a traceback.
            raise click.ClickException(
                "chatgpt-bridge requires the bridge extra: pip install 'gptmail[bridge]'"
            ) from e
        _chatgpt_bridge_main = main_
    return _chatgpt_bridge_main


@cli.command("chatgpt-bridge")
@click.option("--host", default=None, help="Host to bind (default: 127.0.0.1)")
@click.option("--port", type=int, default=None, help="Port to bind (default: 8080)")
@click.option("--messages-dir", default=None, help="Path to gptmail messages directory")
@click.option("--agent-name", default=None, help="Agent identity used for MCP tool names")
@click.option(
    "--send-instructions",
    default=None,
    help="Instructions returned to the client describing the send path",
)
@click.option("--token", default=None, help="Bearer token for auth")
@click.option("--verbose", is_flag=True, help="Enable debug logging")
def chatgpt_bridge(
    host: str | None,
    port: int | None,
    messages_dir: str | None,
    agent_name: str | None,
    send_instructions: str | None,
    token: str | None,
    verbose: bool,
) -> None:
    """Run the ChatGPT ↔ agent MCP bridge server."""
    argv: list[str] = []
    # `is not None`, not truthiness: port 0 (bind an ephemeral port) and an
    # explicit empty --host/--token are meaningful values, and swallowing them
    # silently falls back to the env var or the 8080 default.
    if host is not None:
        argv.extend(["--host", host])
    if port is not None:
        argv.extend(["--port", str(port)])
    if messages_dir is not None:
        argv.extend(["--messages-dir", messages_dir])
    if agent_name is not None:
        argv.extend(["--agent-name", agent_name])
    if send_instructions is not None:
        argv.extend(["--send-instructions", send_instructions])
    if token is not None:
        argv.extend(["--token", token])
    if verbose:
        argv.append("--verbose")
    _load_chatgpt_bridge_main()(argv)


@cli.command()
@click.argument("to")
@click.argument("subject")
@click.argument("content", required=False)
@click.option(
    "--from",
    "from_address",
    help="Custom sender address (uses AGENT_EMAIL env var if not specified)",
)
def compose(
    to: str, subject: str, content: str | None = None, from_address: str | None = None
) -> None:
    """Create new email.

    If CONTENT is not provided, opens an editor to compose the message.
    Pass "-" as CONTENT to read the body from stdin — use this for large
    bodies (e.g. HTML digests) that would overflow the shell's argv limit
    (ARG_MAX) if passed as an argument.
    Use --from to specify a custom sender address.
    """
    email = _open_mailbox()

    # Read content from stdin when passed "-" (avoids ARG_MAX for large bodies)
    if content == "-":
        content = sys.stdin.read()
    # Get content from editor if not provided
    elif content is None:
        content = edit_content()

    message_id = _value_errors_as_cli_errors(
        email.compose, to, subject, content, from_address=from_address
    )
    click.echo(f"Created draft: {message_id}")
    if from_address:
        click.echo(f"Using sender address: {from_address}")


@cli.command()
@click.argument("message_id")
@click.option(
    "--force",
    is_flag=True,
    help="Send a reply even if the original is already marked replied/no-reply-needed.",
)
def send(message_id: str, force: bool) -> None:
    """Send draft email."""
    email = _open_mailbox()
    try:
        _value_errors_as_cli_errors(email.send, message_id, force=force)
    except MsmtpUnavailableError as exc:
        raise click.ClickException(str(exc)) from exc
    except subprocess.CalledProcessError as exc:
        # email.send has already printed what msmtp said.
        raise click.ClickException("msmtp did not send the message. The draft is kept.") from exc
    except subprocess.TimeoutExpired as exc:
        raise click.ClickException(
            "msmtp did not finish in time, so the message may or may not have gone out. "
            "The draft is kept."
        ) from exc


@cli.command(name="list")
@click.argument("folder", default="inbox")
@click.option(
    "--limit",
    "-n",
    type=click.IntRange(min=0),
    default=20,
    show_default=True,
    help="Show only the newest N messages; 0 shows all.",
)
def list_cmd(folder: str, limit: int) -> None:
    """List messages in folder (default: inbox), newest LIMIT in date order."""
    email = _open_mailbox()

    messages = email.list_messages(folder)
    if not messages:
        click.echo(f"No messages in {folder}")
        return
    # Newest-N is this command's contract. Sort here so a store that returns
    # newest-first or unsorted still keeps the newest LIMIT in date order.
    messages = sorted(messages, key=lambda m: m[2])
    hidden = len(messages) - limit if limit else 0
    if hidden > 0:
        messages = messages[-limit:]

    # Print table header
    click.echo(f"{'Date':<20} | {'Subject':<40} | Message ID")
    click.echo("-" * 80)

    # Print messages
    for msg_id, subject, date in messages:
        date_str = date.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        subject = subject or "(no subject)"
        click.echo(f"{date_str:<20} | {subject[:40]:<40} | {msg_id}")
    if hidden > 0:
        # stderr: the footer is not a table row and must not read as one.
        click.echo(f"... and {hidden} older (pass --limit 0 for all)", err=True)


@cli.command()
@click.argument("message_id")
@click.option("--thread", is_flag=True, help="Show the entire conversation thread")
@click.option(
    "--thread-only",
    is_flag=True,
    help="Show only thread structure without message bodies",
)
def read(message_id: str, thread: bool = False, thread_only: bool = False) -> None:
    """Read message, optionally with full conversation thread."""
    email = _open_mailbox()

    if thread_only:
        # Show just the thread structure
        thread_messages = email.get_thread_messages(message_id)
        if not thread_messages:
            click.echo(f"No thread found for message: {message_id}")
            return

        click.echo(f"THREAD STRUCTURE ({len(thread_messages)} messages):")
        click.echo("=" * 60)

        for i, msg in enumerate(thread_messages):
            headers = msg["headers"]
            is_current = msg["id"] == message_id
            marker = " <-- CURRENT" if is_current else ""
            date = headers.get("Date", "Unknown")[:16]  # Truncate date
            sender = headers.get("From", "Unknown")
            if "<" in sender and ">" in sender:
                sender = _display_sender_address(sender)
            subject = headers.get("Subject", "No Subject")[:40]  # Truncate subject

            click.echo(f"{i + 1:2d}. {date} | {sender:25s} | {subject}{marker}")

    elif thread:
        # Show full thread with message bodies
        content = email.read_message(message_id, include_thread=True)
        click.echo(content)
    else:
        # Show single message (original behavior)
        content = email.read_message(message_id)
        click.echo(content)


@cli.command()
@click.argument("message_id")
@click.argument("content", required=False)
@click.option(
    "--from",
    "from_address",
    help="Custom sender address (uses AGENT_EMAIL env var if not specified)",
)
def reply(message_id: str, content: str | None = None, from_address: str | None = None) -> None:
    """Reply to message.

    A reply to a mail you sent goes to its To and Cc.

    If CONTENT is not provided, opens an editor to compose the reply.
    Use --from to specify a custom sender address.
    """
    email = _open_mailbox()

    # Get original message details
    original = _value_errors_as_cli_errors(email.read_message, message_id)

    # Parse headers from original message
    headers = {}
    for line in original.split("\n"):
        if not line or line.isspace():
            break
        if ": " in line:
            key, value = line.split(": ", 1)
            headers[key] = value

    # Subject is optional (#3093): mail without one still reaches check-unreplied.
    if "From" not in headers:
        click.echo("Error: Could not parse original message headers", err=True)
        sys.exit(1)

    # Reply goes to Reply-To when the sender set one (web forms, relays, lists),
    # else to From. Reply-To is sender-chosen, so a forged From could redirect
    # the reply to an arbitrary mailbox: only honour it when every address in
    # it is allowed for outbound send.
    to = headers["From"]
    lower_headers = {key.lower(): value for key, value in headers.items()}
    reply_to_header = lower_headers.get("reply-to", "")
    # Not decided by From: a received mail can forge our address, and must not
    # get to choose who the reply goes to.
    is_sent = email.is_sent_mail(message_id)
    if is_sent:
        recipients = [lower_headers.get(name, "").strip() for name in ("to", "cc")]
        to = ", ".join(value for value in recipients if value)
        if not any(addr for _, addr in getaddresses([to])):
            raise click.ClickException(
                "This is a mail you sent, and it names no recipient. Use 'gptmail compose'."
            )
    elif reply_to_header.strip():
        reply_to_addrs = [addr for _, addr in getaddresses([reply_to_header]) if addr]
        if reply_to_addrs and all(email._is_allowlisted_recipient(addr) for addr in reply_to_addrs):
            to = reply_to_header
        else:
            click.echo(
                f"Warning: ignoring Reply-To ({reply_to_header}) outside the send "
                f"allowlist; replying to From ({to})",
                err=True,
            )

    # Keep original subject, add Re: if needed. The prefix is matched
    # case-insensitively and without requiring a space, so "RE: Budget",
    # "re: Budget" and "Re:Budget" are not stacked into "Re: RE: Budget".
    subject = headers.get("Subject", "").strip()
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}".rstrip()

    # Get content from editor if not provided
    if content is None:
        content = edit_content()
    else:
        # Handle common escape sequences without corrupting UTF-8
        # The previous approach using unicode_escape corrupted UTF-8 characters
        # like åäö and emojis - see Erik's email test on 2025-12-30
        content = content.replace("\\n", "\n").replace("\\t", "\t").replace("\\\\", "\\")

    # Build proper References chain for threading
    references_chain = []

    # If original message has References, include them
    if "References" in headers:
        # Parse existing references (remove angle brackets if present)
        existing_refs = headers["References"].strip()
        if existing_refs:
            # Split on whitespace and clean up
            existing_refs = existing_refs.replace("<", "").replace(">", "")
            references_chain.extend(existing_refs.split())

    # Add the original message ID to the chain
    clean_message_id = message_id.replace("<", "").replace(">", "")
    references_chain.append(clean_message_id)

    # Get original message body for quoting
    original_body = ""
    in_body = False
    for line in original.split("\n"):
        if in_body:
            original_body += line + "\n"
        elif not line.strip():
            in_body = True

    if is_sent:
        original_body = _strip_send_audit(original_body)

    # Format quoted reply with original message. The stored From can be encoded
    # ("=?UTF-8?Q?...?="); a decoded line break must not end the line.
    original_date = headers.get("Date", "")
    original_from = " ".join(str(default_policy.header_factory("Subject", headers["From"])).split())

    # Build the full content with quoted original
    quoted_original = ""
    if original_body.strip():
        # Quote each line of the original
        quoted_lines = [f"> {line}" for line in original_body.strip().split("\n")]
        quoted_text = "\n".join(quoted_lines)
        quoted_original = f"\n\n---\n\nOn {original_date}, {original_from} wrote:\n\n{quoted_text}"

    full_content = content + quoted_original

    # Create reply draft with proper threading
    reply_id = _value_errors_as_cli_errors(
        email.compose,
        to=to,
        subject=subject,
        content=full_content,
        from_address=from_address,
        reply_to=message_id,
        references=references_chain,
    )
    click.echo(f"Created reply draft: {reply_id}")
    if from_address:
        click.echo(f"Using sender address: {from_address}")
    click.echo("\n")


@cli.command()
@click.argument("message_id")
def archive(message_id: str) -> None:
    """Archive message."""
    email = _open_mailbox()
    email.archive(message_id)


@cli.command()
@click.argument("message_id")
@click.option("--structure", is_flag=True, help="Show thread structure only")
@click.option("--stats", is_flag=True, help="Show thread statistics")
def thread(message_id: str, structure: bool = False, stats: bool = False) -> None:
    """Show conversation thread for a message."""
    email = _open_mailbox()

    thread_messages = email.get_thread_messages(message_id)
    if not thread_messages:
        click.echo(f"No thread found for message: {message_id}")
        return

    if stats:
        # Show thread statistics
        total_messages = len(thread_messages)
        folders: dict[str, int] = {}
        senders = set()
        date_range = []

        for msg in thread_messages:
            # Count by folder
            folder = msg["folder"]
            folders[folder] = folders.get(folder, 0) + 1

            # Track senders
            sender = msg["headers"].get("From", "")
            if "<" in sender and ">" in sender:
                sender = _display_sender_address(sender)
            senders.add(sender)

            # Track date range (year 1 = missing or unparseable Date)
            if msg["timestamp"].year > 1:
                date_range.append(msg["timestamp"])

        date_range.sort()

        click.echo("THREAD STATISTICS:")
        click.echo(f"Total messages: {total_messages}")
        click.echo(f"Participants: {len(senders)}")
        click.echo(f"  - {', '.join(sorted(senders))}")
        span = f"{date_range[0]:%Y-%m-%d} to {date_range[-1]:%Y-%m-%d}" if date_range else "unknown"
        click.echo(f"Date range: {span}")
        click.echo(f"Folders: {dict(folders)}")

    elif structure:
        # Show thread structure only
        click.echo(f"THREAD STRUCTURE ({len(thread_messages)} messages):")
        click.echo("=" * 80)

        for i, msg in enumerate(thread_messages):
            headers = msg["headers"]
            is_current = msg["id"] == message_id
            marker = " <-- CURRENT" if is_current else ""

            date = headers.get("Date", "Unknown")
            if date != "Unknown":
                parsed_date = email._parse_email_date(date)
                # year 1 is the unparseable-date sentinel: show the header text
                if parsed_date.year == 1:
                    date = date[:16] or "Unknown"
                else:
                    date = parsed_date.strftime("%Y-%m-%d %H:%M")

            sender = headers.get("From", "Unknown")
            if "<" in sender and ">" in sender:
                sender = _display_sender_address(sender)
            elif " " in sender:
                sender = sender.split()[0]  # Take first part if no email brackets

            subject = headers.get("Subject", "No Subject")
            folder = msg["folder"]

            click.echo(f"{i + 1:2d}. [{folder:7s}] {date} | {sender:25s} | {subject[:35]}{marker}")

    else:
        # Show full thread (same as read --thread)
        content = email._format_thread_display(message_id)
        click.echo(content)


@cli.command()
@click.argument("message_id")
@click.option("--reason", default="no reply needed", help="Reason for not replying")
def mark_no_reply(message_id: str, reason: str) -> None:
    """Mark email as processed but no reply needed."""
    email = _open_mailbox()
    email._mark_no_reply_needed(message_id, reason)
    click.echo(f"Marked {message_id} as no reply needed: {reason}")


@cli.command()
@click.option(
    "--status",
    type=click.Choice(["all", "replied", "no_reply_needed"]),
    default="all",
    help="Filter by completion status",
)
def list_completed(status: str) -> None:
    """List completed emails (replied or marked as no reply needed)."""
    email = _open_mailbox()

    # Completion state lives in the conversation tracker, not a flat file.
    # Map tracker MessageState -> the display schema used below.
    replies_data: dict[str, dict] = {}
    for msg in email.tracker.get_completed_messages("email"):
        completed_at = msg.updated_at or msg.created_at or "unknown"
        if msg.state == MessageState.COMPLETED:
            replies_data[msg.message_id] = {
                "status": "replied",
                "replied_at": completed_at,
                "reply_id": msg.reply_id or "unknown",
            }
        else:  # NO_REPLY_NEEDED
            replies_data[msg.message_id] = {
                "status": "no_reply_needed",
                "completed_at": completed_at,
                "reason": msg.reason or "no reason given",
            }

    if not replies_data:
        click.echo("No completed emails found.")
        return

    filtered_data = {}
    if status == "all":
        filtered_data = replies_data
    else:
        for msg_id, data in replies_data.items():
            if data.get("status") == status:
                filtered_data[msg_id] = data

    if not filtered_data:
        click.echo(f"No emails with status '{status}' found.")
        return

    click.echo(f"Found {len(filtered_data)} completed emails:")
    click.echo(f"{'Status':<15} | {'Completed At':<20} | {'Details':<40} | Message ID")
    click.echo("-" * 100)

    for msg_id, data in filtered_data.items():
        status_val = data.get("status", "unknown")
        completed_at = data.get("completed_at", data.get("replied_at", "unknown"))[
            :19
        ]  # Truncate timestamp

        if status_val == "replied":
            details = f"Reply ID: {data.get('reply_id', 'unknown')}"
        elif status_val == "no_reply_needed":
            details = f"Reason: {data.get('reason', 'no reason given')}"
        else:
            details = "Unknown"

        click.echo(f"{status_val:<15} | {completed_at:<20} | {details[:40]:<40} | {msg_id}")


@cli.command()
@click.argument("folder", default="all")
def sync_maildir(folder: str) -> None:
    """Sync messages between markdown and maildir formats.

    If folder is 'all', syncs inbox and sent folders.
    Currently only supports syncing from maildir to markdown.
    """
    email = _open_mailbox()

    folders = ["inbox", "sent"] if folder == "all" else [folder]
    failed = False

    for f in folders:
        click.echo(f"Syncing {f}...")
        try:
            email.sync_from_maildir(f)
            click.echo(f"Synced {f} from maildir to markdown")
        except ValueError as e:
            click.echo(f"Error syncing {f}: {e}", err=True)
            failed = True

    if failed:
        sys.exit(1)
    click.echo("Sync complete")


@cli.command()
@click.option(
    "--folders",
    "-f",
    multiple=True,
    default=None,
    help="Folders to scan (default: inbox). Use -f inbox -f archive to include archive.",
)
def check_unreplied(folders: tuple[str, ...] | None) -> None:
    """Check for unreplied emails from allowlisted senders.

    Exit codes: 0 = none, 1 = unreplied emails found, 2 = the check could not run.
    """
    agent = _open_mailbox()

    # Convert tuple to list, or None if empty
    folders_list = list(folders) if folders else None
    with _exit_2_on_unreadable_reply_state():
        unreplied = agent.get_unreplied_emails(folders=folders_list)

    if not unreplied:
        click.echo("No unreplied emails found.")
        return

    click.echo(f"Found {len(unreplied)} unreplied emails:")
    click.echo(f"{'Sender':<30} | {'Subject':<40} | Message ID")
    click.echo("-" * 90)

    for entry in unreplied:
        click.echo(f"{entry.sender:<30} | {entry.subject[:40]:<40} | {entry.message_id}")

    # Exit with code 1 to indicate emails were found
    sys.exit(1)


@cli.command()
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be processed without actually doing it",
)
@click.option(
    "--folders",
    "-f",
    multiple=True,
    default=None,
    help="Folders to scan (default: inbox). Use -f inbox -f archive to include archive.",
)
def process_unreplied(dry_run: bool, folders: tuple[str, ...] | None) -> None:
    """Process unreplied emails with gptme (same as watcher but on-demand).

    Exit codes: 0 = all processed, 1 = some failed, 2 = the check could not run.
    """
    email = _open_mailbox()

    # Convert tuple to list, or None if empty (uses library default)
    folders_list = list(folders) if folders else None
    failed: list[str] = []

    def process_email(
        message_id: str, subject: str, sender: str, *, email_item: UnrepliedEmail
    ) -> None:
        if dry_run:
            click.echo(f"Would process: {sender} - {subject}")
            return

        email_file = email_item.path
        if not email_file.is_file():
            click.echo(f"Could not find email file for {message_id}", err=True)
            failed.append(message_id)
            return

        # Use gptme to process the email

        gptme_cmd = [
            "gptme",
            "--no-confirm",
            "--non-interactive",
            "--name",
            f"email-{sender.replace('@', '_at_')}-at-{int(time.time())}",
            f"I received an email that needs a response. Please read `{email_file}`, and if there is anything you need to do or act on, do that. Then generate an appropriate reply using `uv run python3 -m gptmail reply {message_id} <your_reply_content>` and send it using `uv run python3 -m gptmail send <draft_id>`. It's important to use the 'reply' command (not 'compose') to maintain email threading. Format the message as markdown and include links if appropriate (it will be rendered as HTML). If NO reply is needed (e.g., automated notification, no action required), mark it as processed using `uv run python3 -m gptmail mark-no-reply {message_id} --reason 'brief reason'`.",
        ]

        try:
            result = subprocess.run(
                gptme_cmd,
                cwd=email.workspace,
                capture_output=True,
                text=True,
                timeout=300,
            )

            if result.returncode == 0:
                click.echo(f"Successfully processed email from {sender}")
            else:
                click.echo(f"Failed to process email from {sender}: {result.stderr}", err=True)
                failed.append(message_id)

        except subprocess.TimeoutExpired:
            click.echo(f"Timeout processing email from {sender}", err=True)
            failed.append(message_id)
        except Exception as e:
            click.echo(f"Error processing email from {sender}: {e}", err=True)
            failed.append(message_id)

    with _exit_2_on_unreadable_reply_state():
        processed = email.process_unreplied_emails(process_email, folders=folders_list)

    if dry_run:
        click.echo(f"Dry run complete. Would have processed {processed} emails.")
    else:
        click.echo(f"Processed {processed - len(failed)} unreplied emails.")
    if failed:
        click.echo(f"Failed to process {len(failed)} emails.", err=True)
        sys.exit(1)


@cli.command()
@click.argument("message_id")
def check_completion_status(message_id: str) -> None:
    """Check if a specific message ID is marked as completed."""
    email = _open_mailbox()

    # Show various formats to help debug
    normalized_id = bare_message_id(message_id)
    with_brackets = f"<{normalized_id}>"

    click.echo(f"Checking completion status for: {message_id}")
    click.echo(f"Normalized (no brackets): {normalized_id}")
    click.echo(f"With brackets: {with_brackets}")
    click.echo()

    is_completed = email._is_completed(message_id)
    click.echo(f"Is completed: {is_completed}")

    # Show what's actually tracked for this message (tracker keys are normalized).
    msg_info = email.tracker.get_message_state("email", normalized_id)
    if msg_info is None:
        click.echo("\nNo tracker entry found for this message.")
        return

    click.echo("\nTracker entry:")
    click.echo(f"  Message ID: {msg_info.message_id}")
    click.echo(f"  State: {msg_info.state.value}")
    if msg_info.reason:
        click.echo(f"  Reason: {msg_info.reason}")
    if msg_info.reply_id:
        click.echo(f"  Reply ID: {msg_info.reply_id}")


@cli.command()
@click.argument("folder")
@click.argument("dest_maildir")
def export_maildir(folder: str, dest_maildir: str) -> None:
    """Export messages from markdown to maildir format.

    FOLDER: Folder to export (inbox, sent, drafts, archive, or 'all')
    DEST_MAILDIR: Destination maildir directory path

    Example:
        gptmail export-maildir inbox ~/test-maildir
        gptmail export-maildir all ~/test-maildir
    """
    email = _open_mailbox()

    dest_path = Path(dest_maildir)
    folders = ["inbox", "sent", "drafts", "archive"] if folder == "all" else [folder]
    failed = False

    for f in folders:
        click.echo(f"Exporting {f} to {dest_path}...")
        try:
            result = email.export_to_maildir(f, dest_path)
            if "error" in result:
                click.echo(f"  Error: {result['error']}", err=True)
                failed = True
            else:
                click.echo(
                    f"  Success: {result['success']}, Failed: {result['failed']}, Skipped: {result['skipped']}"
                )
                failed = failed or bool(result["failed"])
        except Exception as e:
            click.echo(f"  Error exporting {f}: {e}", err=True)
            failed = True

    if failed:
        sys.exit(1)


@cli.command()
@click.argument("source_maildir")
@click.argument("folder")
def import_maildir(source_maildir: str, folder: str) -> None:
    """Import messages from maildir to markdown format.

    SOURCE_MAILDIR: Source maildir directory path
    FOLDER: Destination folder (inbox, sent, drafts, archive, or 'all')

    Example:
        gptmail import-maildir ~/test-maildir inbox
        gptmail import-maildir ~/test-maildir all
    """
    email = _open_mailbox()

    source_path = Path(source_maildir)
    if not source_path.exists():
        raise click.ClickException(f"Source directory does not exist: {source_path}")
    if not any((source_path / name).is_dir() for name in ("cur", "new")):
        raise click.ClickException(
            f"{source_path} is not a maildir: it has no cur/ or new/ folder. "
            "Give the folder that holds them."
        )

    folders = ["inbox", "sent", "drafts", "archive"] if folder == "all" else [folder]
    failed = False

    for f in folders:
        click.echo(f"Importing to {f} from {source_path}...")
        try:
            result = email.import_from_maildir(source_path, f)
            if "error" in result:
                click.echo(f"  Error: {result['error']}", err=True)
                failed = True
            else:
                click.echo(
                    f"  Success: {result['success']}, Failed: {result['failed']}, Skipped: {result['skipped']}"
                )
                failed = failed or bool(result["failed"])
        except Exception as e:
            click.echo(f"  Error importing to {f}: {e}", err=True)
            failed = True

    if failed:
        sys.exit(1)


@cli.command()
@click.option(
    "--threshold",
    type=float,
    default=0.5,
    help="Complexity threshold (0.0-1.0, default 0.5)",
)
@click.option(
    "--mark-complex",
    is_flag=True,
    help="Mark complex emails as no-reply-needed",
)
def check_complexity(threshold: float, mark_complex: bool) -> None:
    """Check complexity of unreplied emails and optionally mark complex ones."""
    import re
    from email.parser import Parser
    from email.policy import default as email_policy

    agent = _open_mailbox()

    # Inline complexity detection
    SENSITIVE_KEYWORDS = {
        "financial",
        "money",
        "payment",
        "invoice",
        "contract",
        "legal",
        "lawsuit",
        "attorney",
        "court",
        "confidential",
        "private",
        "sensitive",
        "secret",
        "personal",
        "urgent",
        "critical",
        "emergency",
    }

    DECISION_PHRASES = [
        r"should\s+we",
        r"which\s+option",
        r"need\s+to\s+decide",
        r"what\s+do\s+you\s+think",
        r"your\s+thoughts",
        r"approve",
        r"sign\s+off",
    ]

    def detect_complexity(msg, body: str):
        """Detect email complexity. Returns (score, reasons)."""
        reasons = []
        score = 0.0

        word_count = len(body.split())
        if word_count > 500:
            reasons.append(f"long email ({word_count} words)")
            score += 0.2

        paragraphs = [p.strip() for p in body.split("\n\n") if p.strip()]
        if len(paragraphs) > 5:
            reasons.append(f"many paragraphs ({len(paragraphs)})")
            score += 0.15

        questions = body.count("?")
        if questions > 3:
            reasons.append(f"multiple questions ({questions})")
            score += 0.25

        body_lower = body.lower()
        found_sensitive = [kw for kw in SENSITIVE_KEYWORDS if kw in body_lower]
        if found_sensitive:
            reasons.append(f"sensitive: {', '.join(found_sensitive[:2])}")
            score += 0.3

        if any(re.search(pattern, body_lower) for pattern in DECISION_PHRASES):
            reasons.append("requires decision")
            score += 0.25

        to_addrs = msg.get_all("to", [])
        cc_addrs = msg.get_all("cc", [])
        total = len(to_addrs) + len(cc_addrs)
        if total > 2:
            reasons.append(f"multiple recipients ({total})")
            score += 0.15

        return min(score, 1.0), reasons

    with _exit_2_on_unreadable_reply_state():
        unreplied = agent.get_unreplied_emails()

    if not unreplied:
        click.echo("No unreplied emails found.")
        return

    click.echo(f"\nComplexity Analysis (threshold: {threshold}):\n")
    click.echo(f"{'Sender':<30} | {'Subject':<40} | {'Score':<6} | {'Status':<10}")
    click.echo("-" * 100)

    complex_count = 0
    simple_count = 0

    for email in unreplied:
        message_data = agent.read_message(email.message_id)
        msg = Parser(policy=email_policy).parsestr(message_data)

        body = ""
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == "text/plain":
                    payload = part.get_payload(decode=True)
                    if payload and isinstance(payload, bytes):
                        body = payload.decode("utf-8", errors="replace")
                    break
        else:
            payload = msg.get_payload(decode=True)
            if payload and isinstance(payload, bytes):
                body = payload.decode("utf-8", errors="replace")

        complexity_score, reasons = detect_complexity(msg, body)
        is_complex = complexity_score > threshold

        status = "COMPLEX" if is_complex else "simple"
        if is_complex:
            complex_count += 1
            if mark_complex:
                agent._mark_no_reply_needed(
                    email.message_id, f"complex email - {', '.join(reasons[:2])}"
                )
                status += " (marked)"
        else:
            simple_count += 1

        sender_short = email.sender[:28] + ".." if len(email.sender) > 30 else email.sender
        subject_short = email.subject[:38] + ".." if len(email.subject) > 40 else email.subject

        click.echo(
            f"{sender_short:<30} | {subject_short:<40} | {complexity_score:<6.2f} | {status:<10}"
        )

        if reasons:
            click.echo(f"  Reasons: {', '.join(reasons)}")

    click.echo(f"\nSummary: {simple_count} simple, {complex_count} complex")

    if mark_complex and complex_count > 0:
        click.echo(f"\nMarked {complex_count} complex emails as no-reply-needed.")


@cli.command("forward-untrusted")
@click.option("--forward-to", help="Operator address (default: EMAIL_UNTRUSTED_FORWARD_TO)")
@click.option(
    "--ledger",
    type=click.Path(path_type=Path),
    help="Ledger path (default: EMAIL_UNTRUSTED_FORWARD_LEDGER or state/email-untrusted-forwards.jsonl)",
)
@click.option("--max-age-days", type=int, default=14, show_default=True)
@click.option("--all", "all_ages", is_flag=True, help="Ignore the age cutoff")
@click.option("--limit", type=int, default=20, show_default=True, help="Max sends per run")
@click.option("--dry-run", is_flag=True, help="Report what would be sent without sending")
@click.option(
    "--baseline",
    is_flag=True,
    help="Record every pending message as already handled without sending, "
    "quarantined mail and mail older than --max-age-days included "
    "(run once after a fresh clone, before enabling a timer)",
)
def forward_untrusted_cmd(
    forward_to: str | None,
    ledger: Path | None,
    max_age_days: int,
    all_ages: bool,
    limit: int,
    dry_run: bool,
    baseline: bool,
) -> None:
    """Forward mail the agent must not read to the operator, unread.

    Covers non-allowlisted human senders and allowlisted senders whose mail
    failed SPF/DMARC. Only header metadata is printed; bodies go straight to
    the operator. See gptmail.forward_untrusted for configuration.
    """
    from gptmail.forward_untrusted import forward_untrusted

    code = forward_untrusted(
        _require_workspace_dir(),
        forward_to=forward_to,
        ledger=ledger,
        max_age_days=None if all_ages else max_age_days,
        limit=limit,
        dry_run=dry_run,
        baseline=baseline,
        echo=click.echo,
    )
    if code:
        sys.exit(code)


if __name__ == "__main__":
    cli()
