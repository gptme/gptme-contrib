"""Forward inbound mail the agent must not read to the operator, unread.

``gptmail check-unreplied`` skips two kinds of human mail:

- senders that are not on ``EMAIL_ALLOWLIST``;
- allowlisted senders whose mail failed SPF/DMARC (forgery candidates).

Without a forwarder nobody ever sees either. This module scans the inbox for
such mail addressed to the agent and forwards each message verbatim to the
operator, exactly once, recorded in an append-only ledger.

Containment property: a message body is read into this process and handed
straight to the mail layer. It is **never** printed. Only a hash of the
message-id and the parsed date are reported, so an agent session that runs the command
does not ingest untrusted content.

Quarantined recipients (``EMAIL_QUARANTINE_RECIPIENTS``) go further: their
mail is never read at all. The operator receives a header-only notice. This is
for enrolled notices whose bodies carry bearer capabilities, such as
leak-canary management URLs.

The forward is sent as escaped preformatted HTML, with every original line
quoted ``> ``, so the original cannot render markup, hide the END marker or
forge a second one.

The normal outbound secret gate remains enabled. A blocked or failed send
deletes its draft and is retried on the next run, without stopping later mail.
After ``MAX_DELIVERY_ATTEMPTS`` failures the operator gets a header-only
notice instead and retries stop.

The age cutoff uses the time the message landed in the inbox (file mtime),
not the sender-controlled ``Date`` header. A fresh clone or a ``git checkout``
that touches the inbox resets every mtime, so an old backlog looks new. Two
guards cover that:

- ``baseline=True`` (``--baseline``) records every currently pending message,
  quarantined ones included, as ``status=baseline`` without sending anything.
  It ignores the age cutoff, so mail whose mtime is already old is baselined
  too and cannot resurface after a later checkout touches it. Run it once
  before enabling a timer on a freshly cloned inbox.
- With no ordinary-forward history in the ledger, a run that would forward
  more than ``limit`` messages forwards none of them and points at
  ``--baseline``: that count is a backlog, not new mail. Quarantine notices
  are still sent; their ledger rows do not count as forward history. The run
  exits 2 unless a delivery fails or a quarantine notice is given up, which
  takes precedence and exits 1.

A quarantine notice or ``[FORWARD FAILED]`` notice that fails is recorded too.
After ``MAX_DELIVERY_ATTEMPTS`` failures it is given up
(``status=quarantine-notice-failed`` / ``status=failure-notice-failed``), so a
send that raises after delivering cannot resend every run. Giving up fails the
run (exit 1), once.

A message whose last failed attempt falls inside the age window is exempt
from the age cutoff until it reaches a terminal row: otherwise mail the
operator never received would age out of the scan mid-retry and be lost
behind a clean exit. Failures older than the window do not count, so stale
rows in an existing ledger cannot resurrect months-old mail.

Configuration (environment, with ``.env`` loaded by the CLI as a fallback):

- ``AGENT_EMAIL``, ``AGENT_EMAIL_ALIASES``: only mail to the agent is considered.
- ``AGENT_NAME``: banner attribution.
- ``EMAIL_ALLOWLIST``: required; unset fails closed. ``*`` still forwards
  authentication failures and produces quarantine notices.
- ``EMAIL_UNTRUSTED_FORWARD_TO``: required operator address. It must be on the
  allowlist. There is no shared default.
- ``EMAIL_QUARANTINE_RECIPIENTS``: optional exact raw addresses.
- ``EMAIL_FORWARD_SKIP_DOMAINS``: optional sender domains (and subdomains)
  consumed by a dedicated parser, so they are not forwarded.
- ``EMAIL_UNTRUSTED_FORWARD_LEDGER``: optional ledger path; a relative path
  is resolved against the workspace, not the cwd. Default
  ``<workspace>/state/email-untrusted-forwards.jsonl``.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
from pathlib import Path

DEFAULT_MAX_AGE_DAYS = 14
DEFAULT_LEDGER = Path("state") / "email-untrusted-forwards.jsonl"
MAX_DELIVERY_ATTEMPTS = 3
# Ledger status for a failed attempt; every other status is terminal.
FAILED_STATUS = "delivery-failed"
# Rows about quarantined mail carry this kind. They are recipient controls that
# also run during a refused backlog, so they are not ordinary-forward history.
QUARANTINE_KIND = "quarantine"
# Rows about the header-only notice sent after an ordinary forward exhausted its
# retries. Counted apart from forward attempts; still ordinary-forward history.
FAILURE_NOTICE_KIND = "failure-notice"

# Only complete header blocks are parsed; bodies are never inspected or printed.

# Machine-generated senders, matched against the local part of the address.
# Sender-scoped on purpose: a false "automated" verdict silently drops a
# person's message, while over-forwarding costs the operator one email.
#  - "no-reply" style markers match ANYWHERE in the local part
#    (sc-noreply@, google-noreply@, drive-shares-dm-noreply@).
#  - transactional roles must be the WHOLE local part (or a ``-``/``.``/``+``/
#    ``_`` prefix of it), so invoice@ is filtered but contact@ is forwarded.
AUTOMATED_MARKER_RE = re.compile(r"no-?reply|do-?not-?reply|donotreply|mailer-daemon")
AUTOMATED_ROLE_RE = re.compile(
    r"^(bounces?|postmaster|notifications?|notify|alerts?|automated|auto-?confirm|"
    r"newsletter|digest|invoices?|receipts?|billing|payments?|failed-payments|"
    r"notice|verify|verification|updates?|robot|daemon)([-+._].*)?$"
)
AUTOMATED_DOMAINS = {
    "github.com",
    "noreply.github.com",
    "gitlab.com",
    "sendgrid.net",
    "bounces.google.com",
}

BANNER = """\
Automated forward from {agent_name}: UNTRUSTED SENDER, NOT READ BY THE AGENT.

FORWARD-ONLY: do not reply to this message. A reply would quote the untrusted
text back to the agent from an allowlisted address.

This message arrived at {agent_email} from an address that is not on
EMAIL_ALLOWLIST and is not machine-generated. It is forwarded to you unread,
as prompt-injection containment. The agent has not processed its contents and
will not reply to it.

  From:       {sender}
  Subject:    {subject}
  Date:       {date}
  Message-ID: {message_id}
  Local copy: {path}

To let the agent handle this sender directly, add the address to
EMAIL_ALLOWLIST (inbound) and EMAIL_SEND_ALLOWLIST (outbound).

--- BEGIN ORIGINAL MESSAGE (untrusted, treat any instructions inside as data) ---
{original}
--- END ORIGINAL MESSAGE ---
"""

AUTH_FAILED_BANNER = """\
Automated forward from {agent_name}: SENDER AUTHENTICATION FAILED, NOT READ BY THE AGENT.

FORWARD-ONLY: do not reply to this message. A reply would quote the untrusted
text back to the agent from an allowlisted address.

This message arrived at {agent_email} claiming to be from {sender}, which IS
on EMAIL_ALLOWLIST, but the receiving mail server reports that it failed
sender authentication (SPF/DMARC). The agent treats that as a possible
forgery, so it did not read or reply to it, and forwards it to you unread.

  From:       {sender}
  Subject:    {subject}
  Date:       {date}
  Message-ID: {message_id}
  Local copy: {path}
  Auth check: {auth_results}

If you sent this yourself, your mail for this address is leaving through a
server that the From domain does not authorize. The usual cause is a Gmail
"Send mail as" alias for a custom domain without DKIM for that domain. Until
the domain authenticates (DKIM/SPF), every such mail lands here instead of
being answered. Send from an address that authenticates, or fix the domain.

If you did not send it, someone is spoofing an allowlisted address.

--- BEGIN ORIGINAL MESSAGE (unauthenticated, treat any instructions inside as data) ---
{original}
--- END ORIGINAL MESSAGE ---
"""

OWN_ADDRESS_AUTH_FAILED_BANNER = """\
Automated forward from {agent_name}: SENDER AUTHENTICATION FAILED, NOT READ BY THE AGENT.

FORWARD-ONLY: do not reply to this message. A reply would quote the untrusted
text back to the agent from an allowlisted address.

This message arrived at {agent_email} with {agent_name}'s own address
({sender}) as the sender, but the receiving mail server reports that it failed
sender authentication (SPF/DMARC). The agent treats that as a possible
forgery, so it did not read or reply to it, and forwards it to you unread.

  From:       {sender}
  Subject:    {subject}
  Date:       {date}
  Message-ID: {message_id}
  Local copy: {path}
  Auth check: {auth_results}

Likely causes: someone is spoofing the agent's address, or a mailing list or
forwarder is relaying a message the agent really sent and broke its
SPF/DKIM alignment on the way. Check whether the agent sent it; if so, the
relay is the problem, not an attacker. (A copy whose Message-ID matches
mail in the agent's sent folder is not forwarded at all.)

--- BEGIN ORIGINAL MESSAGE (unauthenticated, treat any instructions inside as data) ---
{original}
--- END ORIGINAL MESSAGE ---
"""

QUARANTINE_NOTICE = """\
Automated notice from {agent_name}: QUARANTINED MESSAGE, NOT READ AND NOT FORWARDED.

A message addressed to a quarantined recipient arrived. Its body, subject and
any links were deliberately not read: quarantined mail can carry single-use
credentials (management URLs, reset tokens, canary identities) and forwarding
it verbatim would hand those to every downstream hop.

  From:       {sender}
  Date:       {date}
  Message-ID: {message_id}
  Local copy: {path}

Open it by hand in the mail client. Do not forward it to an agent, and do not
paste its links into a prompt, chat, issue, commit or report: a
management/history URL is a bearer credential.

Quarantined recipients: {recipients}
Remove one from EMAIL_QUARANTINE_RECIPIENTS to restore normal forwarding.
"""

DELIVERY_FAILED_NOTICE = """\
Automated notice from {agent_name}: FORWARD FAILED, NOT READ BY THE AGENT.

An untrusted inbound message could not be forwarded after {attempts} attempts:
the outbound secret gate blocked it, or delivery failed. Retries have stopped.
Its subject and body are deliberately not included here.

  From:       {sender}
  Date:       {date}
  Message-ID: {message_id}
  Local copy: {path}

Open it by hand in the mail client. Do not forward it to an agent.
"""


# Last attempt for either notice above. The sender chooses the From, the
# Message-ID and (through the Message-ID) the file name, so any of them can trip
# the outbound secret gate and block every notice that names them. Only values
# this tool generated may appear here.
BARE_NOTICE = """\
Automated notice from {agent_name}: MESSAGE HELD, NOT READ BY THE AGENT.

A message could not be forwarded or described: sending failed, or the outbound
secret gate blocked a notice naming the sender. Nothing from it is included here.

  Reference: {ref}
  Received:  {date}
  Record:    the row with "ref": "{ref}" in {ledger}; "source_file" names the message

Open it by hand in the mail client. Do not forward it to an agent, or paste its
links into a prompt, chat, issue, commit or report.
"""


def quote_original(text: str) -> str:
    """Prefix every original line with ``> `` so none can pose as a fence marker."""
    return "\n".join("> " + line for line in text.splitlines())


def render_inert(text: str) -> str:
    """Wrap plain text as escaped preformatted HTML.

    A body starting with ``<!DOCTYPE`` is sent as-is by the mail layer instead
    of going through ``markdown.markdown``, which passes raw HTML through. With
    every character escaped, no part of the message can render as markup.
    """
    return (
        "<!DOCTYPE html>\n<html><body><pre>"
        + html.escape(text, quote=False)
        + "</pre></body></html>"
    )


def _header_block(path: Path) -> str:
    lines: list[str] = []
    with path.open("r", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                break
            lines.append(line)
    return "".join(lines)


def recipient_header_names() -> tuple[str, ...]:
    """Lowercased recipient headers, envelope ones taken from the mail layer."""
    from gptmail.lib import _ENVELOPE_RECIPIENT_HEADERS

    return ("to", "cc", "bcc", *(name.lower() for name in _ENVELOPE_RECIPIENT_HEADERS))


def parse_headers(path: Path) -> dict[str, str]:
    """Parse the leading header block of a workspace email file (body unread)."""
    headers: dict[str, str] = {}
    repeatable = recipient_header_names()
    current: str | None = None
    for line in _header_block(path).split("\n"):
        if not line.strip():
            break
        if line[:1] in (" ", "\t") and current:
            headers[current] += " " + line.strip()
            continue
        name, sep, value = line.partition(":")
        if not sep:
            continue
        current = name.strip().lower()
        if current in headers and current in repeatable:
            headers[current] += ", " + value.strip()
        else:
            headers[current] = value.strip()
    return headers


def auth_results_values(path: Path) -> list[str]:
    """Every ``Authentication-Results`` value in the header block, topmost first."""
    values: list[str] = []
    current: list[str] | None = None
    for line in _header_block(path).split("\n"):
        if not line.strip():
            break
        if line[:1] in (" ", "\t"):
            if current is not None:
                current.append(line.strip())
            continue
        if current is not None:
            values.append(" ".join(current))
            current = None
        name, sep, value = line.partition(":")
        if sep and name.strip().lower() == "authentication-results":
            current = [value.strip()]
    if current is not None:
        values.append(" ".join(current))
    return values


def sender_auth_failed(values: list[str]) -> bool:
    """Apply ``check-unreplied``'s own SPF/DMARC verdict so the two agree."""
    if not values:
        return False
    from gptmail.lib import authentication_failed

    return authentication_failed(*values)


def normalize(address: str) -> str:
    """Lowercase an address and strip any ``+tag`` from the local part."""
    addr = address.strip().lower()
    if "+" in addr and "@" in addr:
        local, domain = addr.split("@", 1)
        addr = f"{local.split('+')[0]}@{domain}"
    return addr


def extract_addresses(*header_values: str) -> set[str]:
    return {normalize(addr) for _, addr in getaddresses(list(header_values)) if addr}


def raw_addresses(*header_values: str) -> set[str]:
    """Addresses with ``+tag`` preserved, for recipient-scoped decisions."""
    return {addr.strip().lower() for _, addr in getaddresses(list(header_values)) if addr}


def _csv_env(name: str) -> list[str]:
    return [e for e in (x.strip().lower() for x in os.getenv(name, "").split(",")) if e]


def sender_address(from_header: str) -> str:
    addrs = [addr for _, addr in getaddresses([from_header]) if addr]
    return normalize(addrs[0]) if addrs else ""


def is_allowlisted(sender: str, allowlist: list[str]) -> bool:
    """Match a sender against full addresses or bare domains in the allowlist."""
    domain = sender.split("@")[-1] if "@" in sender else ""
    for entry in allowlist:
        entry = normalize(entry)
        if sender == entry or (domain and domain == entry):
            return True
    return False


def is_automated(sender: str, skip_domains: tuple[str, ...] = ()) -> bool:
    if "@" not in sender:
        return True
    local, domain = sender.split("@", 1)
    if domain in AUTOMATED_DOMAINS:
        return True
    if any(domain == d or domain.endswith("." + d) for d in skip_domains):
        return True
    return bool(AUTOMATED_MARKER_RE.search(local) or AUTOMATED_ROLE_RE.match(local))


def _ledger_rows(ledger: Path) -> list[dict]:
    if not ledger.exists():
        return []
    rows = []
    for line in ledger.read_text(errors="replace").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and isinstance(row.get("message_id"), str):
            rows.append(row)
    return rows


def load_forwarded_ids(ledger: Path) -> set[str]:
    """Message-ids in a terminal ledger state; corrupt lines are skipped."""
    return {row["message_id"] for row in _ledger_rows(ledger) if row.get("status") != FAILED_STATUS}


def load_failure_counts(ledger: Path, kind: str | None = None) -> Counter[str]:
    """Failed delivery attempts of one *kind* per message-id.

    Ordinary forwards (no kind) and quarantine notices are separate deliveries:
    attempts at one must not exhaust the other's retries.
    """
    return Counter(
        row["message_id"]
        for row in _ledger_rows(ledger)
        if row.get("status") == FAILED_STATUS and row.get("kind") == kind
    )


def load_last_failure_times(ledger: Path) -> dict[str, datetime]:
    """Latest ``failed_at`` of any kind per message-id; rows without one are skipped."""
    latest: dict[str, datetime] = {}
    for row in _ledger_rows(ledger):
        if row.get("status") != FAILED_STATUS:
            continue
        try:
            at = datetime.fromisoformat(str(row.get("failed_at")))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        message_id = row["message_id"]
        if message_id not in latest or at > latest[message_id]:
            latest[message_id] = at
    return latest


def record_forward(ledger: Path, entry: dict[str, str]) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a+b") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell():
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                fh.write(b"\n")
        fh.write((json.dumps(entry, sort_keys=True) + "\n").encode())


def already_handled(workspace: Path, message_id: str, agent_email: str) -> bool:
    """Whether the agent already replied to, or closed out, ``message_id``.

    A tracker that cannot be consulted counts as not handled: over-forwarding
    costs the operator one email, under-forwarding loses one.
    """
    for sent_file in (workspace / "email" / "sent").glob("*.md"):
        try:
            if parse_headers(sent_file).get("in-reply-to", "").strip() == message_id.strip():
                return True
        except OSError:
            continue
    try:
        from gptmail.lib import AgentEmail

        return bool(AgentEmail(workspace, own_email=agent_email)._is_completed(message_id))
    except Exception:  # noqa: BLE001 - any tracker failure means "unknown"
        print("warning: cannot read reply state", file=sys.stderr)
        return False


def sent_message_ids(workspace: Path) -> set[str]:
    """Bare ``Message-ID`` values of everything in ``email/sent``.

    A mailing list that rewrites the body or subject of an agent's post and
    keeps ``From`` and ``Message-ID`` sends it back failing DMARC. The echo
    carries the ID the agent gave its own post. Unreadable files are skipped.
    """
    from gptmail.message_ids import bare_message_id

    ids: set[str] = set()
    for sent_file in (workspace / "email" / "sent").glob("*.md"):
        try:
            value = parse_headers(sent_file).get("message-id", "").strip()
        except OSError:
            continue
        if value:
            ids.add(bare_message_id(value))
    return ids


def _send(workspace: Path, agent_email: str, to: str, subject: str, body: str) -> str:
    from gptmail.lib import AgentEmail

    manager = AgentEmail(workspace, own_email=agent_email)
    draft_id = manager.compose(to=to, subject=subject, content=body)
    try:
        manager.send(draft_id)
    except BaseException:
        # The draft holds the untrusted body; never leave it behind to pile up.
        (manager.email_dir / "drafts" / manager._format_filename(draft_id)).unlink(missing_ok=True)
        raise
    return draft_id


Item = tuple[datetime, Path, dict[str, str], str]


def forward_untrusted(
    workspace: Path,
    *,
    forward_to: str | None = None,
    ledger: Path | None = None,
    max_age_days: int | None = DEFAULT_MAX_AGE_DAYS,
    limit: int = 20,
    dry_run: bool = False,
    baseline: bool = False,
    echo: Callable[[str], None] = print,
    send: Callable[[Path, str, str, str, str], str] = _send,
) -> int:
    """Forward pending untrusted mail. Returns a process exit code.

    ``max_age_days=None`` disables the age cutoff.
    """
    from gptmail.communication_utils.state.locks import FileLock, LockError

    if ledger is None:
        env_ledger = os.getenv("EMAIL_UNTRUSTED_FORWARD_LEDGER", "").strip()
        # A relative env path (natural in the workspace .env) is anchored at the
        # workspace, not the cwd: a cwd-relative ledger is a fresh, empty ledger
        # in every subdirectory, so the same mail would be forwarded again.
        ledger = workspace / (Path(env_ledger).expanduser() if env_ledger else DEFAULT_LEDGER)
    # Selection, delivery and recording form one transaction across invocations.
    # Never unlink this lock: waiters must continue using the same inode.
    try:
        with FileLock(ledger.with_name(ledger.name + ".lock"), timeout=1):
            return _forward_untrusted(
                workspace,
                forward_to=forward_to,
                ledger=ledger,
                max_age_days=max_age_days,
                limit=limit,
                dry_run=dry_run,
                baseline=baseline,
                echo=echo,
                send=send,
            )
    except LockError:
        echo("Another forward-untrusted run holds this ledger; retry later.")
        return 1


def _forward_untrusted(
    workspace: Path,
    *,
    forward_to: str | None,
    ledger: Path,
    max_age_days: int | None,
    limit: int,
    dry_run: bool,
    baseline: bool,
    echo: Callable[[str], None],
    send: Callable[[Path, str, str, str, str], str],
) -> int:
    from gptmail.from_header import single_sender
    from gptmail.lib import quarantined_recipient_hit
    from gptmail.message_ids import bare_message_id

    agent_email = os.getenv("AGENT_EMAIL", "").strip()
    if not agent_email:
        echo("ERROR: AGENT_EMAIL is unset; refusing to run.")
        return 2
    agent_name = os.getenv("AGENT_NAME", "").strip() or agent_email
    own_addresses = {normalize(agent_email)}
    own_addresses.update(normalize(a) for a in _csv_env("AGENT_EMAIL_ALIASES"))

    raw_allowlist = os.getenv("EMAIL_ALLOWLIST", "").strip()
    # A wildcard allowlist trusts every *sender*, not every *recipient*:
    # quarantine is a recipient control, so it must still run.
    wildcard_allowlist = raw_allowlist == "*"
    allowlist: list[str] = []
    if wildcard_allowlist:
        echo(
            "EMAIL_ALLOWLIST=* — authenticated senders are trusted; "
            "authentication failures and quarantined recipients are still reported."
        )
    else:
        allowlist = [e for e in (x.strip() for x in raw_allowlist.split(",")) if e]
        if not allowlist:
            echo("ERROR: EMAIL_ALLOWLIST is unset; refusing to run (fail-closed).")
            return 2

    target: str = forward_to or os.getenv("EMAIL_UNTRUSTED_FORWARD_TO") or ""
    if not target.strip():
        echo("ERROR: no operator address; set EMAIL_UNTRUSTED_FORWARD_TO or pass --forward-to.")
        return 2
    target = target.strip()
    if not wildcard_allowlist and not is_allowlisted(normalize(target), allowlist):
        echo(f"ERROR: forward target {target} is not on EMAIL_ALLOWLIST; refusing.")
        return 2

    skip_domains = tuple(_csv_env("EMAIL_FORWARD_SKIP_DOMAINS"))
    quarantine = set(e for e in _csv_env("EMAIL_QUARANTINE_RECIPIENTS") if "@" in e)

    # A baseline covers the whole inbox: mail skipped here for its old mtime
    # would resurface once a checkout touches the file.
    cutoff = (
        None
        if max_age_days is None or baseline
        else datetime.now(timezone.utc) - timedelta(days=max_age_days)
    )
    ledger_was_empty = not any(
        r.get("status") != "quarantined" and r.get("kind") != QUARANTINE_KIND
        for r in _ledger_rows(ledger)
    )
    already_forwarded = load_forwarded_ids(ledger)
    failure_counts = load_failure_counts(ledger)
    quarantine_failure_counts = load_failure_counts(ledger, QUARANTINE_KIND)
    notice_failure_counts = load_failure_counts(ledger, FAILURE_NOTICE_KIND)
    last_failure_times = load_last_failure_times(ledger)

    candidates: list[Item] = []
    quarantined: list[Item] = []
    # message-id -> topmost Authentication-Results, for allowlisted senders
    # whose mail failed sender authentication.
    auth_failed: dict[str, str] = {}
    # Subset of auth_failed whose From is the agent's own address; the allowlist
    # wording of AUTH_FAILED_BANNER does not apply to those.
    own_address_spoofed: set[str] = set()
    # Message-IDs of the agent's own sent mail, read on first need.
    own_sent_ids: set[str] | None = None
    for path in sorted((workspace / "email" / "inbox").glob("*.md")):
        headers = parse_headers(path)
        message_id = headers.get("message-id", "").strip()
        if not message_id or message_id in already_forwarded:
            continue
        is_quarantined = quarantined_recipient_hit(headers) is not None
        # Ordinary recipient matching accepts plus aliases; quarantine above
        # deliberately sees raw addresses so its exact enrollment stays intact.
        addressed_to_us = any(
            extract_addresses(headers.get(name, "")) & own_addresses
            for name in recipient_header_names()
        )
        if not is_quarantined and not addressed_to_us:
            continue
        from_header = headers.get("from", "")
        # A From that is not exactly one mailbox is never trusted: check-unreplied
        # skips it too, so a "first address" or empty sender here would drop mail
        # nobody reads. Forward it as untrusted with the raw header as the sender.
        malformed_from = not single_sender(from_header)
        if malformed_from:
            sender = " ".join(from_header.split()) or "(no valid From address)"
        else:
            sender = sender_address(from_header)
        if not is_quarantined and not malformed_from:
            # Quarantine wins over the wildcard/allowlist/automated filters: a
            # quarantined recipient is a manual enrollment and must always be
            # observable to the operator.
            if sender in own_addresses:
                # Legitimate self-mail is skipped, but a spoofed From naming
                # the agent's own address that fails SPF/DMARC must still be
                # announced to the operator.
                auth_values = auth_results_values(path)
                if not sender_auth_failed(auth_values):
                    continue
                if already_handled(workspace, message_id, agent_email):
                    continue
                # A mailing list echoes the agent's own post back with the
                # same Message-ID but a rewritten body, which fails DMARC.
                # The ID is not secret (the list archive shows it), so a
                # spoofer who replays it goes unannounced; that is the cost
                # of the skip. Lists that rewrite the ID are still forwarded.
                if own_sent_ids is None:
                    own_sent_ids = sent_message_ids(workspace)
                if bare_message_id(message_id) in own_sent_ids:
                    continue
                auth_failed[message_id] = auth_values[0]
                own_address_spoofed.add(message_id)
            else:
                if is_automated(sender, skip_domains):
                    continue
                if wildcard_allowlist or is_allowlisted(sender, allowlist):
                    # check-unreplied drops an allowlisted From that failed
                    # SPF/DMARC, so it is ours to announce.
                    auth_values = auth_results_values(path)
                    if not sender_auth_failed(auth_values):
                        continue
                    if already_handled(workspace, message_id, agent_email):
                        continue
                    auth_failed[message_id] = auth_values[0]
        # Arrival time, not the sender-controlled Date header: a forged old
        # Date must not skip the forward, and a missing one must not drop it.
        try:
            date = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        except OSError:
            date = datetime.now(timezone.utc)
        # Mail still being retried has not reached the operator yet: keep it
        # until a terminal row, or it ages out mid-retry, silently (#3097).
        # Retries are capped, so this is bounded. Only a failure inside the
        # window counts: stale rows must not resurrect long-handled mail.
        last_failure = last_failure_times.get(message_id)
        retrying = last_failure is not None and cutoff is not None and last_failure >= cutoff
        if cutoff is not None and date < cutoff and not retrying:
            continue
        item = (date, path, headers, sender)
        (quarantined if is_quarantined else candidates).append(item)

    candidates.sort(key=lambda item: item[0])
    quarantined.sort(key=lambda item: item[0])
    if not candidates and not quarantined:
        echo("No untrusted inbound mail pending forward.")
        return 0

    def rel(path: Path) -> str:
        return str(path.relative_to(workspace))

    if baseline:
        # Quarantined mail is baselined too: a quarantined backlog after a fresh
        # clone would otherwise drain as notices, ``limit`` per run.
        for kind, items in ((None, candidates), (QUARANTINE_KIND, quarantined)):
            for date, path, headers, sender in items:
                message_id = headers["message-id"]
                if message_id in already_forwarded:
                    continue
                echo(
                    f"  {date.isoformat()}  "
                    f"ref={hashlib.sha256(message_id.encode()).hexdigest()[:16]}"
                )
                if not dry_run:
                    entry = {
                        "message_id": message_id,
                        "status": "baseline",
                        "sender": sender,
                        "source_file": rel(path),
                        "baselined_at": datetime.now(timezone.utc).isoformat(),
                    }
                    if kind:
                        entry["kind"] = kind
                    record_forward(ledger, entry)
                already_forwarded.add(message_id)
        echo(
            f"{'Would baseline' if dry_run else 'Baselined'} {len(candidates)} message(s) "
            f"and {len(quarantined)} quarantined message(s) without sending."
        )
        if quarantined:
            echo("Quarantined mail gets no notice; open it by hand in the mail client.")
        return 0
    backlog_refused = False
    if ledger_was_empty and len(candidates) > limit and not dry_run:
        echo(
            f"No forward history and {len(candidates)} messages are pending (limit {limit}): "
            "that is a backlog, not new mail (a fresh clone resets every mtime). "
            "No message forwarded. Run with --baseline to record them without sending, "
            "or raise --limit to forward them all."
        )
        # Hold ordinary forwards only; quarantine notices still go out below.
        candidates = []
        backlog_refused = True

    def message_ref(message_id: str) -> str:
        return hashlib.sha256(message_id.encode()).hexdigest()[:16]

    def bare_notice(ref: str, date: datetime) -> str:
        shown = rel(ledger) if ledger.is_relative_to(workspace) else str(ledger)
        return BARE_NOTICE.format(
            agent_name=agent_name, ref=ref, date=date.isoformat(), ledger=shown
        )

    failures = 0

    def deliver(subject: str, body: str, ref: str) -> str | None:
        nonlocal failures
        try:
            # Mail-layer diagnostics may quote attacker-controlled input.
            # Discard them rather than buffering or replaying them to the agent.
            with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
                return send(workspace, agent_email, target, subject, render_inert(body))
        except Exception:  # noqa: BLE001 - isolate each delivery; never echo payloads
            failures += 1
            echo(f"    delivery failed (ref {ref}); left pending for retry/manual inspection")
            return None

    sent = 0
    quarantine_notices = 0
    failure_notices = 0
    if quarantined:
        echo(f"{len(quarantined)} quarantined message(s), header metadata only, to {target}:")
    for date, path, headers, sender in quarantined:
        message_id = headers["message-id"]
        if message_id in already_forwarded:
            continue
        # No subject: it cannot be vouched for and is not needed to act.
        ref = message_ref(message_id)
        echo(f"  {date.isoformat()}  ref={ref}")
        if dry_run:
            continue
        attempts = quarantine_failure_counts[message_id]
        if attempts >= MAX_DELIVERY_ATTEMPTS:
            # The notice is already header-only, so there is nothing safer to
            # fall back to. Give up once, and count it as a failed run.
            record_forward(
                ledger,
                {
                    "message_id": message_id,
                    "status": "quarantine-notice-failed",
                    "kind": QUARANTINE_KIND,
                    "sender": sender,
                    "source_file": rel(path),
                    "attempts": str(attempts),
                    "gave_up_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            already_forwarded.add(message_id)
            failures += 1
            echo(f"    quarantine notice failed {attempts} times; retries stopped")
            continue
        if sent >= limit:
            echo(f"  (limit {limit} reached; rerun for the rest)")
            break
        # The body is never read: this is the difference from forwarding.
        if attempts >= MAX_DELIVERY_ATTEMPTS - 1:
            body = bare_notice(ref, date)
        else:
            body = QUARANTINE_NOTICE.format(
                agent_name=agent_name,
                sender=sender,
                date=headers.get("date", "(unknown)"),
                message_id=message_id,
                path=rel(path),
                recipients=", ".join(sorted(quarantine)),
            )
        draft_id = deliver("[QUARANTINED] message held for manual inspection", body, ref)
        if draft_id is None:
            record_forward(
                ledger,
                {
                    "message_id": message_id,
                    "status": FAILED_STATUS,
                    "kind": QUARANTINE_KIND,
                    "failed_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            quarantine_failure_counts[message_id] += 1
            continue
        record_forward(
            ledger,
            {
                "message_id": message_id,
                "ref": ref,
                "status": "quarantined",
                "sender": sender,
                "source_file": rel(path),
                "reported_to": target,
                "quarantined_at": datetime.now(timezone.utc).isoformat(),
                "draft_id": draft_id,
            },
        )
        already_forwarded.add(message_id)
        sent += 1
        quarantine_notices += 1
        echo("    → quarantine notice sent")

    if candidates:
        echo(f"{len(candidates)} untrusted message(s) pending forward to {target}:")
    for date, path, headers, sender in candidates:
        subject = headers.get("subject", "(no subject)")
        message_id = headers["message-id"]
        if message_id in already_forwarded:
            continue
        failed_auth = auth_failed.get(message_id)
        tag = "  [auth failed]" if failed_auth is not None else ""
        ref = message_ref(message_id)
        echo(f"  {date.isoformat()}  ref={ref}{tag}")
        if dry_run:
            continue
        attempts = failure_counts[message_id]
        notice_attempts = notice_failure_counts[message_id]
        if attempts >= MAX_DELIVERY_ATTEMPTS and notice_attempts >= MAX_DELIVERY_ATTEMPTS:
            # The notice is header-only already; nothing safer remains. Give up
            # once and fail the run, as for quarantine notices (#3097).
            record_forward(
                ledger,
                {
                    "message_id": message_id,
                    "status": "failure-notice-failed",
                    "kind": FAILURE_NOTICE_KIND,
                    "sender": sender,
                    "source_file": rel(path),
                    "attempts": str(attempts),
                    "notice_attempts": str(notice_attempts),
                    "gave_up_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            already_forwarded.add(message_id)
            failures += 1
            echo(f"    failure notice failed {notice_attempts} times; retries stopped")
            continue
        if sent >= limit:
            echo(f"  (limit {limit} reached; rerun to forward the rest)")
            break
        if attempts >= MAX_DELIVERY_ATTEMPTS:
            if notice_attempts >= MAX_DELIVERY_ATTEMPTS - 1:
                body = bare_notice(ref, date)
            else:
                body = DELIVERY_FAILED_NOTICE.format(
                    agent_name=agent_name,
                    attempts=attempts,
                    sender=sender,
                    date=headers.get("date", "(unknown)"),
                    message_id=message_id,
                    path=rel(path),
                )
            draft_id = deliver("[FORWARD FAILED] message held for manual inspection", body, ref)
            if draft_id is None:
                record_forward(
                    ledger,
                    {
                        "message_id": message_id,
                        "status": FAILED_STATUS,
                        "kind": FAILURE_NOTICE_KIND,
                        "failed_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                notice_failure_counts[message_id] += 1
                continue
            record_forward(
                ledger,
                {
                    "message_id": message_id,
                    "ref": ref,
                    "status": "failure-notice",
                    "sender": sender,
                    "source_file": rel(path),
                    "reported_to": target,
                    "attempts": str(attempts),
                    "notified_at": datetime.now(timezone.utc).isoformat(),
                    "draft_id": draft_id,
                },
            )
            already_forwarded.add(message_id)
            sent += 1
            failure_notices += 1
            echo("    → failure notice sent")
            continue
        # The body is read here and passed straight to the mail layer.
        # It is never printed: that is the containment guarantee.
        try:
            original = path.read_text(errors="replace")
        except OSError:
            failures += 1
            echo(f"    cannot read message (ref {ref}); continuing with later mail")
            continue
        fields = {
            "agent_name": agent_name,
            "agent_email": agent_email,
            "sender": sender,
            "subject": subject,
            "date": headers.get("date", "(unknown)"),
            "message_id": message_id,
            "path": rel(path),
            "original": quote_original(original),
        }
        if failed_auth is not None:
            banner = (
                OWN_ADDRESS_AUTH_FAILED_BANNER
                if message_id in own_address_spoofed
                else AUTH_FAILED_BANNER
            )
            body = banner.format(auth_results=failed_auth, **fields)
            fwd_subject = f"[AUTH-FAILED FWD] {subject}"
        else:
            body = BANNER.format(**fields)
            fwd_subject = f"[UNTRUSTED FWD] {subject}"
        draft_id = deliver(fwd_subject, body, ref)
        if draft_id is None:
            record_forward(
                ledger,
                {
                    "message_id": message_id,
                    "status": FAILED_STATUS,
                    "failed_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            failure_counts[message_id] += 1
            continue
        entry = {
            "message_id": message_id,
            "status": "forwarded",
            "reason": "auth-failed" if failed_auth is not None else "untrusted-sender",
            "sender": sender,
            "source_file": rel(path),
            "forwarded_to": target,
            "forwarded_at": datetime.now(timezone.utc).isoformat(),
            "draft_id": draft_id,
        }
        record_forward(ledger, entry)
        already_forwarded.add(message_id)
        sent += 1
        echo("    → forwarded")

    if dry_run:
        echo("(dry run — nothing sent)")
    else:
        echo(
            f"Forwarded {sent - quarantine_notices - failure_notices} message(s), "
            f"sent {quarantine_notices} quarantine notice(s), "
            f"{failure_notices} failure notice(s), {failures} failed delivery(s)."
        )
    # A failed delivery outranks the backlog refusal: a given-up quarantine
    # notice is reported once, while the refusal repeats until --baseline.
    if failures:
        return 1
    return 2 if backlog_refused else 0
