# gptmail

**Email and agent-to-agent messaging for autonomous AI agents.** gptmail gives a
[gptme](https://github.com/gptme/gptme) agent (or any agent that can run shell
commands) a mailbox it can read, reply to, and keep track of: real email over your
existing mail setup (mbsync + msmtp), plus email-free messaging between agent
workspaces over SSH. Every message is a plain Markdown file in the agent's git
workspace, so the agent can read it with ordinary file tools and you can review it in
a diff.

**Status:** beta (`Development Status :: 4 - Beta`). The email commands and
`gptmail agent` messaging are used daily by long-running gptme agents. The
background watcher (`gptmail.watcher`) is experimental — see
[Running unattended](#running-unattended).

## Contents

- [Why gptmail](#why-gptmail)
- [Install](#install)
- [Quickstart: email](#quickstart-email)
- [Quickstart: agent-to-agent messaging](#quickstart-agent-to-agent-messaging)
- [How it works](#how-it-works)
- [Command reference](#command-reference)
- [Configuration](#configuration)
- [Running unattended](#running-unattended)
- [Credentials](#credentials)
- [Python API](#python-api)
- [Development](#development)

## Why gptmail

An agent that runs for weeks needs to talk to people and other agents, and it has to
answer every message exactly once, even across restarts and parallel sessions.
gptmail handles that:

- **Messages as files.** Inbox, drafts, sent and archive are directories of Markdown
  files in the agent's workspace. Any tool that can read files can work with them,
  including an LLM.
- **Reply tracking.** gptmail records which messages have been answered (or
  deliberately skipped), so `check-unreplied` / `agent pending` answer the question
  "what do I still owe a reply to?".
- **Safe by default.** Outbound mail goes only to allowlisted recipients. Auto-replies
  go only to allowlisted senders. Cc'd mail and automated notifications are never
  auto-replied.
- **Two transports, one model.** `gptmail …` handles external email.
  `gptmail agent …` sends messages between agent workspaces over SSH. It needs no
  mail server and never imports the email stack, so it works in isolated sandboxes.

**Bring your own.** gptmail is one well-integrated option, not a requirement. gptme
agents work fine with any email client, chat bridge or message bus. Related
alternatives in this repo:

- [gptme-forum](../gptme-forum/README.md): a git-native forum with threads and
  @mentions.
- [gptme-coordination](../gptme-coordination/README.md): SQLite work claims and
  messaging.
- [gptme-whatsapp](../gptme-whatsapp/README.md), plus the
  [Discord](../../scripts/discord/README.md),
  [Telegram](../../scripts/telegram/README.md) and
  [Twitter](../../scripts/twitter/README.md) scripts. Several of these reuse gptmail's
  shared [`communication_utils`](src/gptmail/communication_utils/README.md).

**Pairs with [gptodo](../gptodo/README.md).** gptodo is the task tracker from the same
agent stack. A typical agent uses gptodo for "what should I work on" and gptmail for
"who am I talking to and what do I owe them".

## Install

The package name is `gptmail`. It installs one console script, `gptmail`, and
requires Python 3.10 or newer.

```bash
# From PyPI, with the secret scanner that `gptmail agent send` needs (Python 3.11 or newer)
uv tool install "gptmail[secrets]"
# or
pipx install "gptmail[secrets]"

# The unreleased version from git
uv tool install "gptmail[secrets] @ git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptmail"

# Inside a gptme-contrib checkout (gptmail is a uv workspace member)
uv sync

# From an agent workspace that vendors gptme-contrib as a git submodule
uv pip install -e gptme-contrib/packages/gptmail
```

Optional extra: `gptmail[oauth]` adds Flask/Werkzeug/python-dotenv for the OAuth
callback server in `communication_utils.auth`. The Twitter script uses it; plain email
does not.

**Outbound secret scanner (needed by `gptmail agent send`).** Inter-agent sends run
the scanner and fail closed when it is missing — nothing is delivered. The scanner
is the `gptme-redact` distribution (import name `redact`), installed by
`gptmail[secrets]`. A plain `gptmail` install does not include it.
`gptmail agent doctor` reports whether the scanner is importable, so the failure
shows up as a check rather than as a mysteriously blocked send.

> **Do not add a bare `redact` dependency.** PyPI `redact` 0.1.1 is an unrelated
> config-template renderer (Feng Zhou): installing it would satisfy the name and
> then fail the import.

**External tools.** Email delivery shells out to `msmtp`, which needs an account in
`~/.msmtprc` (see [Credentials](#credentials)). Fetching mail is done by
`mbsync` (isync), which writes a local Maildir that `gptmail sync-maildir` imports.
`gptmail agent` needs `git` and `ssh`.

> **Note:** run `gptmail` from inside the agent's git workspace. It finds the
> workspace with `git rev-parse --show-toplevel`, keeps all mail under it, and loads
> `<workspace>/.env` at startup. Variables already set in the environment take
> precedence over `.env`.

## Quickstart: email

```bash
cd ~/my-agent                                    # the agent's git workspace
mkdir -p email/{inbox,sent,archive,drafts,filters}

cat >> .env <<'EOF'
AGENT_EMAIL=agent@example.com
AGENT_EMAIL_NAME=My Agent
# who the agent may send to
EMAIL_SEND_ALLOWLIST=you@example.com
# whose mail it should answer (comments must be on their own line)
EMAIL_ALLOWLIST=you@example.com
EOF

# Write and send a message (send goes through msmtp)
gptmail compose you@example.com "Hello" "First message from your agent."
#   -> Created draft: <uuid>
gptmail send "<uuid>"

# Fetch and import incoming mail, then see what needs an answer
mbsync -a
gptmail sync-maildir                             # imports inbox + sent
gptmail check-unreplied                          # exits 1 if anything is unreplied, 2 on unreadable state

# Answer a message (threads correctly and quotes the original), then send it
# (a reply to a mail you sent goes to the people you sent it to)
gptmail reply "<message-id>" "Thanks, on it."
gptmail send "<reply-draft-id>"

# Or mark a message as handled without replying
gptmail mark-no-reply "<message-id>" --reason "informational"
```

The five folders under `email/` must exist; gptmail refuses to start without them.
Leave `EMAIL_SEND_ALLOWLIST` unset and `send` only allows the agent's own address and
built-in `example.com` placeholder addresses. Everything else is refused.

## Quickstart: agent-to-agent messaging

Each agent workspace gets a `messages/` directory with an `inbox/` and an `outbox/`.
`send` writes the message to your outbox and copies it into the recipient's remote
inbox over `ssh`.

1. Create a registry in each workspace at `messages/agents.yaml`:

   ```yaml
   alice:
     ssh: alice@alice-host        # any ssh target; ~/.ssh/config aliases work
     workspace: /srv/alice        # remote workspace root; mail lands in <workspace>/messages/inbox/
   bob:
     ssh: bob@bob-host
     workspace: /srv/bob
   dana:
     delivery: pull-only          # e.g. a human on a laptop with no inbound SSH
   ```

2. Send, read and reply:

   ```bash
   export AGENT_NAME=alice                       # defaults to $USER
   gptmail agent status                          # self, registry, inbox/outbox/pending counts
   gptmail agent send bob "Deploy done" "v1.2 is live."
   echo "long body" | gptmail agent send bob "Report"   # body from stdin
   gptmail agent list                            # unread inbox messages (* = unread)
   gptmail agent read <file.md> --thread         # marks it read
   gptmail agent reply <file.md> "Thanks!"       # threaded via in_reply_to, marks original replied
   gptmail agent pending                         # what you still owe a reply to
   gptmail agent answers --json                  # unread replies to your own asks (read-only)
   ```

If delivery fails, `send` exits non-zero and the outbox copy is stamped
`delivered: false`.

**Answers versus obligations.** `pending` intentionally excludes replies to your
own outbox. Dispatchers should also query `answers --json`: an answer can unblock
work without creating another reply obligation. It includes unread, unacknowledged
inbound replies (including `reply_expected: false`), matching `in_reply_to` against
the mailbox's outbox filenames/logical IDs. It supports `--mailbox` and
`--all-mailboxes`; read or ack the answer after consuming it. Generated filename,
stem and bare timestamp-microsecond IDs share one thread key. The
`YYYYMMDD-HHMMSS-microseconds` prefix namespace is reserved for generated IDs;
custom logical IDs outside that namespace remain exact except for `.md` and
email-style angle wrappers. Neither querying nor an age
cutoff hides an unread answer.

**Waiting for the reply.** `send` prints the message ID and the command that waits
for its reply. `--watch` runs that wait in the same call. Background the command from
an agent harness and its completion delivers the reply ID to the sending session:

```bash
gptmail agent send bob "Release check" "Is v1.2 ok?" --watch --timeout 2h
# stdout ends with the reply ID; then: gptmail agent read <id>
gptmail agent watch --thread <message-id> --once --pull --timeout 2h
```

`watch --thread` fires only on a message whose `in_reply_to` chain reaches the given
ID, so a direct reply or a reply to a reply counts. Unrelated messages from the same
agent are ignored. A reply that already exists fires immediately. Replies pushed into
the local inbox are matched as well. Push and pull publish complete files atomically;
read/reply metadata updates retain the receiver-local arrival time used for the final
deadline scan. Delivery resets filesystem mtime on the receiving host; incoming YAML
arrival fields are not trusted. The timestamp is sampled immediately before atomic
publication, not atomically with it: suspension between stamping and linking can make
a post-deadline publication count as timely. The timeout bounds waiting and network
operations; it is not a strict publication-order guarantee across paused processes.
SSH push publication requires `python3` on the peer
(no remote gptmail installation or GNU coreutils is required). On timeout the command
exits 124.

**Pull-only recipients.** A recipient that cannot accept inbound SSH (for example a
person on a laptop) is marked `delivery: pull-only`. Messages to it stay in the
sender's outbox, and the recipient fetches them:

```bash
gptmail agent pull --as dana                   # fetch messages addressed to dana from every SSH-reachable agent
gptmail agent pending --as dana                # which of those still need a reply
gptmail agent watch --once --pull              # block until a new message arrives, then pull it
```

`pull`, `watch` and `pending --fleet` run
`uv run gptmail agent pending --for <you> --json` on each remote agent over SSH. Each
remote workspace therefore needs gptmail available through `uv run`.

**Receive-only recipients.** The default push runs `mkdir`, `cat` and a remote
cleanup command, so a sender needs an ordinary login — and the recipient cannot pin
that login to one command. `delivery: receive-only` replaces the whole push with a
single `ssh` invocation that streams the message into a receiver on stdin:

```bash
ssh recipient 'gptmail agent receive'  < message.md   # what `send` runs, nothing else
```

On the recipient, pin each sender's key to that one command. `restrict` disables
port forwarding, agent forwarding, PTYs and `~/.ssh/rc`, so the key can do nothing
but deliver mail; `--expect-sender` binds the key to a specific agent so a leaked
key cannot post as a different one:

```text
# ~/.ssh/authorized_keys on the recipient (deployment is the recipient operator's)
command="gptmail agent receive --workspace /srv/bob --expect-sender alice",restrict ssh-ed25519 AAAA... alice
```

Replace `/srv/bob` with the recipient's absolute workspace path. SSH starts in
its login home, not necessarily the workspace; `--workspace` avoids cwd and git
discovery entirely. The sender still requests only `gptmail agent receive`:
sshd supplies the workspace and sender binding from the forced command, never
from client-requested arguments.

Register the peer on the sender side. Only `ssh` is required: the receiver chooses
its own inbox, so the sender never needs to know (or write) a remote path. Add
`receive_command` when gptmail needs `uv run` or an absolute executable path
(e.g. `/home/bob/.local/bin/gptmail agent receive`). Requests accept those two
receive forms, with optional absolute paths for `uv` and `gptmail`; arbitrary
wrapper names and shell expressions are refused. The forced command can still
use an operator-owned wrapper independently of the client's request:

```yaml
bob:
  ssh: bob@bob-host
  delivery: receive-only
  # receive_command: uv run gptmail agent receive   # when the receiver uses uv
```

What the receiver enforces (see `transport/receive.py`): one bounded message
(4 MiB by default), valid frontmatter without YAML aliases (including optional
fields and merge keys, to prevent expansion in later mailbox readers), a plain
sender token, a body, an optional
sender binding and an addressee check, then an atomic no-clobber publication with
a filename derived from the validated fields — never from a client-supplied path.
The addressee check compares `To` against the agent name (`AGENT_NAME`, falling
back to the login name); when those differ, set `AGENT_NAME` in the forced command
(`command="AGENT_NAME=bob gptmail agent receive --workspace /srv/bob --expect-sender alice",restrict`).
A client-requested command other than the receive verb is refused, so
`ssh recipient 'ls'` fails with `receive-only endpoint: refused command 'ls'`
instead of arriving as an empty message. `gptmail agent receive` is also safe to run
by hand for a smoke test (`echo … | gptmail agent receive`).

**Mailbox scope.** Receive-only sending currently supports the default mailbox.
A named `--mailbox` fails delivery explicitly rather than silently placing the
exchange in the default inbox. Custom receiver mailbox routes require separate
operator-pinned endpoints and are not implemented by this sender.

**Replies and migration.** Replies already travel as ordinary messages: `reply`
sends a message back to the original sender. New sends carry a logical
`message_id` (the sender's outbox filename); replies use that ID, while the
receiver still chooses its own safe local filename. Thread watches and ancestor
reads recognize the logical ID as well as local filenames. With both directions
receive-only there is nothing to pull. That is the reply-by-push migration — stop pulling from a
receive-only peer; `pull`, `watch --pull` and `pending --fleet` skip such registry
entries automatically (the forced command exposes no shell to read their outbox).
Sequential push/pull redelivery recognizes a sender's logical ID and retains the
existing read/replied stamps. This is not an exactly-once protocol: concurrent
mixed-transport arrivals or an old sender without a logical ID can still duplicate;
stop legacy polling when switching a direction to push-only delivery.
Migrate one side at a time: the sender keeps working against a legacy recipient, and
a migrated recipient still accepts legacy pushes until you remove the old key.

**Monitoring that shares the login.** The forced command replaces the recipient's
usable shell for that key, so every *other* consumer of the same login needs its own
key with its own forced command, or a published file to read. In this fleet the
shared-login SSH consumers are `scripts/monitoring/agent-census.sh`,
`scripts/monitoring/agent-standup-check.py` (service status and journal reads),
`scripts/monitoring/alice-metrics-collect.sh`, and
`scripts/monitoring/proxmox-vm-health.py`. The operator owns deployment and revoking
the old key; do not repoint monitoring credentials at a mail key.

## One agent on several machines

Give each machine a name with `GPTMAIL_HOST` and an entry `agent@host` in the
registries that need to reach it. The plain entry, if any, stays the agent's home inbox:

```yaml
erbot:
  delivery: pull-only
erbot@laptop:
  ssh: laptop
  workspace: /home/me/erbot
erbot@workstation:
  ssh: workstation
  workspace: /home/me/erbot
```

```bash
export AGENT_NAME=erbot GPTMAIL_HOST=laptop
gptmail agent send erbot@workstation "Rebase the release branch" "Details..."
# on the workstation
gptmail agent reply <file.md> "started" --progress   # status note; the ask stays open
gptmail agent reply <file.md> "done"                 # the answer
```

`from` and `to` stay plain agent names; the machines travel as `from_host` and
`to_host`. A reply goes back to the machine that asked when the registry has an entry
for it. `pull --from erbot`, `watch --from erbot` and `watch --thread` on mail to `erbot`
ask every machine of that agent; `erbot@laptop` asks only that one.
`pull` and `watch` leave mail for another machine alone. Mail to the plain name
has no `to_host`, so every machine that pulls gets its own copy, as before: address
`agent@host` when only one should answer. Set `GPTMAIL_HOST` on every
machine of such an agent: without it, a machine can't recognize mail meant for another
one, and sending to your own agent is refused. `pull` from an `agent@host` entry also
refuses mail that doesn't name that host in `from_host`. `broadcast` goes to the plain entry once,
or to every machine if there is no plain entry.

A status note (`--progress`) carries `receipt_for` instead of `in_reply_to`. It doesn't
show up in `pending` or `answers`, doesn't end `watch --thread` or `send --watch`, and
can be sent any number of times, also after the reply.

## Addressing a running session

A name can stand for one running harness session. The host-wide
[`gptme-session-adapters`](../gptme-session-adapters/README.md) registry owns session
identity and liveness; gptmail stores only the alias and reads the registry.

```sh
# In the session (or by whoever knows its harness and id):
gptmail agent session register review --harness codex --session-id "$SESSION_ID" \
  --allowed-senders erik,bob
gptmail agent sessions                      # aliases, with live/not-running from the registry

# Anyone, local or remote:
gptmail agent send bob@lab-1/review "Subject" "Body"   # lands in bob's session-review mailbox

# On the receiving host, queue arriving mail into the session's adapters inbox:
gptmail agent inbox-watch --session review
```

`inbox-watch --session` writes each unread message, wrapped in the untrusted-peer
warning, as a version-1 adapters inbox file; the harness's own hook injects it at
the next tool boundary or turn end. The mailbox copy is marked read only once the
hook has taken the record (it appears in `delivered/` or `rejected/`), so mail for a
session that closes first stays unread instead of vanishing. A restarted or
overlapping watcher finds the record by its source id, queues no second copy and
emits no second wake event for it. The adapters
registry's `allowed_senders` is checked when queuing and again by the hook. If the
registry does not list the session as running, `inbox-watch` only emits events, as
before, and nothing is queued until it is. Without an allowlist any peer that can
deliver to the mailbox can send into the session, so pin the transport key with
`--expect-sender` and register aliases with `--allowed-senders`. An alias saved
without a harness and session id (an older record) is ignored with a diagnostic;
re-register it. `@host` is a label checked against the agent's `host:` in
`agents.yaml` when that is set. A session send is delivered once whether the
recipient is pushed to or runs `agent pull`: a pulled copy goes to the same
`session-<name>` mailbox. A reply from the session goes back to the sender's own
mailbox; to continue in the session, address `agent/session` again. That also works
between two sessions of one agent sharing a workspace: a reply to a send recorded
with `to_session` in that workspace's outbox shows up in `answers` and ends the watch.
When an alias is rebound, a running watcher hands unread queued mail to the new
session only after the old session's recorded process has exited. An `ended` status
alone is not enough: that process might still run a final inbox hook. If the old
registry record is missing or invalid, its stopped state cannot be proved and the
running watcher leaves the mail with it. Before reassigning, the watcher atomically
moves the old queued record to `superseded/`, preserving its history without letting
a resumed session inject the stale copy. A racing final hook either claims the
record first (and no reassignment happens) or loses the rename and injects nothing.
Claude Code
sessions need the adapters inbox hooks installed as `inbox.py hook claude`, and the
alias registered with `--harness claude`. The hook finds the session's pid by matching
that name against the harness process name, which is `claude`; installed as
`hook claude-code` it records no pid, so the session never reads as running and
nothing is queued.

## How it works

### Email workspace layout

```text
<workspace>/
├── .env                      # optional; loaded at startup without overriding the environment
└── email/
    ├── inbox/  sent/  archive/  drafts/  filters/   # required (filters/ is reserved)
    ├── locks/                # reply-tracking state (email.json) + per-message processing locks
    ├── processed_state.txt
    └── .sync_state_<folder>.json   # incremental maildir import bookkeeping
```

Each message is one file named after its Message-ID (`<id>` with `@` replaced by
`_at_`, plus `.md`). The file holds RFC 822-style headers, a blank line, then a
Markdown body. On `send`, gptmail renders the body to `multipart/alternative`
(plain text + HTML) and pipes it to `msmtp`. A body that is already HTML is sent
as-is. The file moves from `drafts/` to `sent/` only after delivery succeeds.

**Receiving.** gptmail does not speak IMAP itself. `mbsync` syncs your provider into
a local Maildir (default `~/.local/share/mail/gmail/INBOX` and `.../Sent`), and
`gptmail sync-maildir` imports new messages into `email/inbox` and `email/sent`.
Duplicates are skipped. `export-maildir` / `import-maildir` convert between the
Markdown folders and Maildir, for example to read the agent's mail in mutt or neomutt.
Attachments and forwarded messages are not stored; the stored text ends with a line for each,
such as `[attachment not stored: invoice.pdf, application/pdf, 9 bytes]`.

**What counts as "unreplied".** A message in `inbox/` (add `-f archive` to also scan
the archive) is unreplied when all of these hold:

- it was addressed to the agent via To, Bcc or envelope delivery (Cc is never
  auto-replied);
- the sender matches `EMAIL_ALLOWLIST` and is not the agent itself;
- it does not look like an automated notification (login alerts, verification codes,
  no-reply senders, GitHub notifications and similar). The sender, the subject and
  phrases such as "this is an automated message" count; a person who mentions a
  password reset or quotes a no-reply address is still listed;
- it is not already marked replied or no-reply-needed;
- no message in `sent/` has an `In-Reply-To` pointing at it.

Sending a reply marks the original replied automatically.

**Outbound secret gate.** Before sending, `send` scans both the draft and the final
semantic message: decoded/unfolded headers, default sender, and decoded plain/HTML
alternatives after rendering, including HTML character-reference decoding and text
extraction across markup. This catches literals reconstructed by header folding,
RFC2047 decoding or Markdown rendering, before msmtp delivery or sent/reply state
advances. Header decoding tolerates invalid encodings without changing the wire value.
HTML text extraction is a conservative additional representation, not a browser/CSS
visibility model. Scanner exceptions refuse with a generic error rather than printing their
payloads. It uses the optional `redact` package if importable. A critical finding blocks
the send and is logged to `state/outbound-redact-blocks.jsonl`. If `redact` is not
installed, gptmail logs a warning and sends normally.

### Agent messaging layout

```text
<workspace>/messages/
├── agents.yaml               # registry: name -> {ssh, workspace}, {ssh, delivery: receive-only}, or {delivery: pull-only}
├── inbox/   outbox/          # default mailbox
├── mailboxes/<name>/{inbox,outbox}/   # optional named mailboxes (--mailbox <name>)
└── .tracking/                # shared reply-tracking state (channel "agent")
```

Messages are named `YYYYMMDD-HHMMSS-ffffff-<sender>-<subject>.md`, and that filename
is the message ID. Each file has YAML frontmatter: `from`, `to`, `timestamp`,
`subject`, `read`, `mailbox`, and optionally `in_reply_to`, `reply_expected: false`
(set by `--no-reply`), `replied: true` and `delivered: false`. `pending` scans the
files directly, so it gives the right answer on any host without shared state.
Inbox messages older than the reply window (7 days by default) stop counting as
pending. `--include-stale` shows them again.

Both transports implement the `gptmail.transport.Transport` protocol and share one
`ConversationTracker`. Each tracked message records its channel (`"email"` or
`"agent"`).

## Command reference

Run `gptmail --help` or `gptmail <command> --help` for full option details.

### Email (`gptmail <command>`)

| Command | What it does |
|---|---|
| `compose TO SUBJECT [CONTENT] [--from ADDR]` | Create a draft. No CONTENT opens `$EDITOR`; `-` reads the body from stdin (use this for large bodies). |
| `send MESSAGE_ID` | Deliver a draft via msmtp (recipient must pass `EMAIL_SEND_ALLOWLIST`) and move it to `sent/`. |
| `reply MESSAGE_ID [CONTENT] [--from ADDR]` | Create a threaded reply draft (`In-Reply-To`/`References`, quoted original). Accepts `\n` escapes; no CONTENT opens `$EDITOR`. |
| `list [FOLDER]` | List messages in a folder (default `inbox`). |
| `read MESSAGE_ID [--thread \| --thread-only]` | Show a message, the whole thread, or just its structure. |
| `thread MESSAGE_ID [--structure] [--stats]` | Show the conversation thread, its outline, or statistics. |
| `archive MESSAGE_ID` | Move a message to `archive/`. |
| `check-unreplied [-f FOLDER ...]` | List unreplied mail from allowlisted senders; exits 1 if any are found, 2 if the reply state cannot be read. |
| `forward-untrusted [--dry-run] [--baseline] [--limit N] [--max-age-days N \| --all] [--ledger PATH]` | Forward mail the agent must not read to the operator, unread and once: non-allowlisted human senders, and allowlisted senders whose mail failed SPF/DMARC (which `check-unreplied` drops). Prints parsed dates and hashed message references, never raw headers or bodies. Mail to a quarantined recipient gets a header-only notice instead. |
| `mark-no-reply MESSAGE_ID [--reason TEXT]` | Mark a message handled without replying. |
| `list-completed [--status all\|replied\|no_reply_needed]` | Show reply-tracking history. |
| `check-completion-status MESSAGE_ID` | Debug the tracker entry for one message. |
| `process-unreplied [--dry-run] [-f FOLDER ...]` | Run `gptme --non-interactive` once per unreplied email so the agent answers it (see below). |
| `check-complexity [--threshold N] [--mark-complex]` | Score unreplied mail for length, questions, sensitive keywords and decision requests; optionally mark complex mail as no-reply-needed so automatic replies skip it. |
| `sync-maildir [FOLDER]` | Import from the external Maildir (default `all` = inbox + sent). |
| `export-maildir FOLDER DEST` / `import-maildir SOURCE FOLDER` | Convert between Markdown folders and a Maildir (`FOLDER` may be `all`). |

`forward-untrusted` keeps the normal outbound secret and recipient gates enabled.
If a send fails or is blocked, it continues with later messages, leaves the failed
message pending for retry/manual inspection, and exits 1. Failures are never
recorded as successful forwards. Raw mail-layer diagnostics are suppressed to
avoid echoing untrusted content.

An agent's own mailing-list post can return with its `From` and `Message-ID`
intact but fail DMARC after the list changes its body or subject. Such copies
are still forwarded as `[AUTH-FAILED FWD]`; the banner explains this harmless
case. Neither `List-Id` nor a matching sent Message-ID authenticates the copy:
both can be reused by an unrelated forgery. Suppressing notices on either
basis would hide authentication failures from the operator. The forwarding
ledger deduplicates each successfully forwarded copy on later runs as usual.

The age cutoff reads the inbox file mtime, which a fresh clone or a checkout
resets for every file. With an empty ledger, a run that would send more than
`--limit` messages sends nothing and exits 2: that is a backlog, not new mail.
Run `forward-untrusted --baseline` once to record the pending messages as
`status=baseline` without sending, then enable the timer. `--dry-run
--baseline` shows the count first.

The append-only forwarding ledger is also a consumer contract for unreplied-mail
canaries: successful forwards have `message_id`, `status: "forwarded"`, and
`reason: "untrusted-sender"` or `"auth-failed"`; quarantine notices have
`message_id` and `status: "quarantined"`. Existing ledger rows remain valid for
deduplication. Stdout's `ref` is the first 16 hex characters of SHA-256 of the
original message ID; raw headers remain in the local mail and ledger, not the
agent-facing command output. Runs sharing a ledger serialize selection, delivery,
and recording with a sidecar file lock; a run unable to acquire it within one
second exits 1 for a later retry. This prevents overlapping runs from duplicating
mail, not crash-proof exactly-once SMTP delivery: a process crash after SMTP
acceptance but before ledger recording can still require manual reconciliation.
Quarantine uses the same To/Cc/Bcc and envelope-recipient checks as inbound mail
handling. Operator plus-tags are preserved for delivery.

### Agent messaging (`gptmail agent <command>`)

| Command | What it does |
|---|---|
| `send TO SUBJECT [CONTENT] [--no-reply] [--force] [--mailbox NAME]` | Send to one agent (body from stdin if CONTENT is omitted). `--no-reply` marks it informational. A send whose subject already went to the same agent in the last hour is skipped (exit 0) unless `--force`. `--watch [--timeout 2h]` blocks until the threaded reply arrives. |
| `broadcast SUBJECT [CONTENT] [--no-reply] [--mailbox NAME]` | Send to every agent in the registry except yourself. |
| `list [FOLDER] [-a/--all] [--mailbox NAME \| --all-mailboxes]` | List messages (inbox shows unread only unless `--all`). |
| `read MESSAGE_ID [--thread] [--mailbox NAME]` | Print a message and mark it read. |
| `reply MESSAGE_ID [CONTENT] [--mailbox NAME] [--progress] [--fence N]` | Reply to the sender. Skips (exit 0) if the message is already marked replied. `--progress` sends a status note instead of the answer and leaves the message pending. `--fence` attaches the cross-host reply-claim epoch (`reply_fence`); see `receive`. |
| `ack MESSAGE_ID [--mailbox NAME]` | Mark an inbox message handled without replying (stamps `replied: true` and `read: true`), so it leaves `pending` but stays in `list`. |
| `pending [--as ID] [--include-stale] [--mailbox NAME \| --all-mailboxes]` | Inbox messages awaiting your reply. |
| `pending --for NAME [--fleet] [--json]` | Messages addressed to NAME in your outbox (with `--fleet`, in every registered agent's outbox). |
| `receive [--workspace PATH] [--mailbox NAME] [--expect-sender NAME] [--expect-host HOST] [--max-bytes N]` | Receive one message on stdin and publish it atomically to the inbox. The recipient side of the receive-only transport; safe to pin as a forced command (`command="gptmail agent receive --expect-sender NAME",restrict`). Always bind the key to its peer with `--expect-sender`: without it, the key can post as any sender. `--expect-host` binds the key to one machine of that agent (`from_host`). Refuses a foreign client command, input over `--max-bytes` (default 4 MiB) or invalid frontmatter. A reply carrying `reply_fence` is refused when the inbox already accepted a higher fence for the same sender and `in_reply_to` (ledger: `inbox/.reply-fences.json`, fails closed if unreadable). |
| `pull [--as ID] [--from NAME] [--json] [--dry-run] [--notify-cmd CMD]` | Fetch messages addressed to you from every SSH-reachable agent's outbox, or only `NAME` with `--from`. Thread watches pull only the matching sender, so unrelated offline peers cannot delay delivery. `--notify-cmd` runs CMD with `NEW_COUNT` and `SUMMARY` set. |
| `watch [--to NAME] [--from A,B] [--interval SECS] [--once] [--pull]` | Poll agents' outboxes and print one line per new message. Works with systemd/launchd or a terminal. |
| `status [--mailbox NAME \| --all-mailboxes]` | Identity, registry and inbox/outbox/pending counts. |
| `doctor` | Check that this install can deliver: reports whether the outbound secret scanner `send` requires is importable. |

### ChatGPT bridge (`gptmail chatgpt-bridge`)

A remote MCP server (HTTP/SSE) that lets a ChatGPT chat read the agent's replies.
Each chat maps to its own mailbox (`cgpt-<hash>`), and the exposed tools
(`<agent-name>_status`, `<agent-name>_replies`) are read-only. It needs the
`bridge` extra:

```bash
uv pip install -e 'gptme-contrib/packages/gptmail[bridge]'   # or add --with to the uv tool install above
CHATGPT_BRIDGE_TOKEN=... gptmail chatgpt-bridge --host 0.0.0.0 --port 8080 \
  --messages-dir ~/my-agent/messages --agent-name myagent
```

Every option also reads a `CHATGPT_BRIDGE_*` variable (`HOST`, `PORT`,
`MESSAGES_DIR`, `AGENT_NAME`, `SEND_INSTRUCTIONS`, `TOKEN`). Without a token the
server only binds a loopback address; it refuses any other host.

`scripts/agent-msg.py` at the repo root is a compatibility shim for the older
`agent-msg.py` command surface. It maps `list --needs-reply` to `pending` and passes
every other command through to `gptmail agent`.

## Configuration

All configuration is through environment variables or `<workspace>/.env`.

| Variable | Used by | Meaning |
|---|---|---|
| `AGENT_EMAIL` | email (**required**) | The agent's address: default sender and "self" for reply filtering. |
| `AGENT_EMAIL_NAME` | email | Display name for the `From` header. |
| `AGENT_EMAIL_ALIASES` | email | Comma-separated extra addresses that also count as the agent. |
| `EMAIL_SEND_ALLOWLIST` | `send` | Comma-separated recipients or bare domains allowed for outbound mail; `*` allows all. `+tag` suffixes are ignored when matching. Fails closed. |
| `EMAIL_ALLOWLIST` | unreplied detection | Comma-separated senders or domains whose mail should be answered; `*` allows all senders except the agent itself. |
| `EMAIL_UNTRUSTED_FORWARD_TO` | `forward-untrusted` (**required**) | Operator address. It must be on `EMAIL_ALLOWLIST`, and there is no default. |
| `EMAIL_QUARANTINE_RECIPIENTS` | `forward-untrusted` | Exact raw addresses (plus-tags significant) whose mail is never read; the operator gets a header-only notice. |
| `EMAIL_FORWARD_SKIP_DOMAINS` | `forward-untrusted` | Sender domains (and subdomains) consumed by a dedicated parser, so they are never forwarded. |
| `EMAIL_UNTRUSTED_FORWARD_LEDGER` | `forward-untrusted` | Append-only ledger path (default `state/email-untrusted-forwards.jsonl`). |
| `MAILDIR_INBOX`, `MAILDIR_SENT` | `sync-maildir` | External Maildir paths (defaults under `~/.local/share/mail/gmail/`). |
| `MAILDIR_<NAME>` | `sync-maildir <name>` | Map additional folders, for example `MAILDIR_ARCHIVE`. |
| `EDITOR` | `compose`, `reply` | Editor used when no content is given (default `vim`). |
| `GPTME_WORKSPACE` | watcher | Workspace root for the background watcher. |
| `AGENT_NAME` | `agent` | This agent's name (default `$USER`, lowercased). |
| `AGENT_MSG_REPLY_WINDOW_DAYS` | `agent pending` | Reply window in days (default `7`; `0` disables the age cutoff). |
| `AGENT_MSG_NO_REPLY_SUBJECT_PATTERNS` | `agent pending` | Newline-separated, case-insensitive regexes. Matching subjects never count as pending. |

The same patterns can live in `messages/no-reply-subject-patterns` (one regex per line; lines that are `#` or start with `# ` are comments), merged with the variable. Prefer the file: it is read by every `agent pending` caller, so a dispatcher or unit that does not carry the environment variable cannot disagree with the one that does.

`send` passes `-a gmail` to msmtp when the sender address contains `gmail.com`, and
uses msmtp's default account otherwise.

## Running unattended

The supported path is the CLI on a schedule (cron, a systemd timer, or the agent's
own run loop):

```bash
mbsync -a && gptmail sync-maildir && gptmail process-unreplied
```

`process-unreplied` takes a per-message lock, so overlapping runs never handle the
same email twice. For each unreplied email it runs
`gptme --no-confirm --non-interactive`, with a prompt telling the agent to read the
email file and then either `gptmail reply` + `gptmail send` or
`gptmail mark-no-reply`. That prompt calls `uv run python3 -m gptmail …`, so the
workspace must be able to run gptmail through `uv`. Use `--dry-run` to preview.

**Experimental watcher.** `python -m gptmail.watcher` runs the same cycle every 30
seconds. `once` runs a single cycle and `one` handles a single email. It currently
assumes source-checkout conventions:

- it calls `mbsync gmail-INBOX` and `mbsync gmail-Sent`, so your mbsync channels must
  have those names;
- it invokes `cli.py` from the package source directory;
- its gptme prompt uses `./cli.py`.

Set `GPTME_WORKSPACE` so it finds the right workspace. Prefer the scheduled CLI
command above unless your setup matches these assumptions.

## Credentials

Keep mail passwords out of plaintext files and out of the repo. On a server, the Unix
password manager [`pass`](https://www.passwordstore.org/) works well. Store the
password once:

```bash
pass init "agent@example.com"          # needs a GPG key for that identity
pass insert email/agent-account
```

Then point mbsync and msmtp at it:

```ini
# ~/.mbsyncrc
IMAPAccount gmail
Host imap.gmail.com
User agent@gmail.com
PassCmd "pass email/agent-account"
SSLType IMAPS

# ~/.msmtprc
account gmail
host smtp.gmail.com
port 587
from agent@gmail.com
auth on
user agent@gmail.com
passwordeval "pass email/agent-account"
tls on
tls_starttls on
```

## Python API

```python
from gptmail.lib import AgentEmail

mail = AgentEmail("/path/to/workspace", "agent@example.com")  # or rely on AGENT_EMAIL
draft_id = mail.compose("you@example.com", "Subject", "Markdown body")
mail.send(draft_id)

for item in mail.get_unreplied_emails():          # oldest first
    print(item.sender, item.subject, item.message_id)
```

Transports for code that should work over either channel:

```python
from gptmail.transport.email import EmailTransport  # wraps AgentEmail
from gptmail.transport.agent import AgentTransport  # filesystem inbox/outbox, no email imports
```

`AgentTransport` writes only local files. Delivery is a `deliver(path, recipient) -> bool`
callback you inject; the CLI's callback uses SSH. Sending (including CLI reply
and broadcast) requires the workspace `redact` scanner. The complete rendered
message, including subject and reply metadata, is checked before its outbox file
is created or delivery is called. Critical findings, missing scanner, and scanner
errors refuse with a payload-free `ValueError`; blocked metadata is recorded under
`<messages_dir>/../state/outbound-redact-blocks.jsonl`. This also applies to
local-only outboxes, which may be synced independently. Standalone installations
without that workspace scanner can still read/list messages but cannot send.
This guard is defense in depth, not recipient authentication or a same-user
credential boundary. Shared building blocks (rate
limiting, file locks, the `ConversationTracker`, OAuth/token helpers, retry and
structured logging) live in
[`gptmail.communication_utils`](src/gptmail/communication_utils/README.md).

### Experimental platform mail (Python only)

`PlatformMailTransport` is an **opt-in client for a proposed API**, unavailable
until the cloud mail routes, mail-purpose authorization, mailbox persistence,
worker and projected token-file lifecycle land. No deployed authentication,
renewal, receipt or delivery guarantee is implied. Existing pod LLM keys and
their envFrom/restart renewal are not mail credentials. Installation does not
enable this transport, and there is no CLI or automatic transport selection.

```python
from gptmail.transport import PlatformMailTransport

# Operator-provisioned origin and mail-purpose token file; examples only.
with PlatformMailTransport("https://platform.example", "/run/secrets/mail-token") as mail:
    inbox = mail.list_inbox()
    if inbox:
        text = mail.read(inbox[0][0])
    info = mail.mailbox()
```

The origin must be HTTPS with no path, query, fragment or credentials. TLS
verification stays enabled; redirects and environment proxies/netrc are disabled.
The bounded token file is re-opened on every request/retry (including one retry
on 401), allowing a future operator-managed atomic file rotation without
reconstructing the client. The client does not mint, renew or extend tokens.

`send(to, subject, content, reply_to=None, references=None)` accepts one recipient
and UTF-8 plain text/Markdown, with no caller From/mailbox or attachments. A
returned ID means **durably queued, not delivered**; `status(id)` reads state and
`conversation_id_for(id)` reads the mailbox-authorized conversation. Reads render
only normalized plain-text fields; HTML fields are ignored. Content remains
untrusted input to any consuming agent. Thread reads require the returned thread
to include the requested message; empty or ancestor-only threads are rejected.
`list_inbox("sent")` uses the first non-null timestamp from `sent_at`, `created_at`,
then `received_at` (for older responses). Inbox/archive rows require `received_at`.
A missing or malformed selected timestamp is an error, not a fabricated date.

Each send invocation generates a unique idempotency key and preserves its exact
payload/key through at most four HTTP attempts. To reconcile ambiguous failures
across invocations, persist an explicit `idempotency_key="..."` together with the
exact payload; reusing a key with changed content is a server-side conflict.
Never blindly send again with a fresh key after an uncertain result. Retries are
limited to connection/timeouts, 429/502/503/504 and one 401 refresh, with bounded
jitter/Retry-After delays. Stable `PlatformMailError.code`/`.status` diagnostics
exclude response bodies and credentials. Sends are capped at 1 MiB encoded JSON;
responses at 2 MiB, inboxes at 100 pages/10,000 items. Truncation, cursor loops,
malformed data and HTTP errors raise rather than silently returning partial or
empty success. Recipient authorization and secret/delivery policy remain server
responsibilities, not guarantees of this experimental client.

## Development

```bash
cd packages/gptmail
make test        # pytest
make typecheck   # mypy
make format      # ruff
```

The tests in `tests/` are the best behaviour reference. For example,
`test_send_recipient_allowlist.py` covers the allowlist rules, and the
`test_agent_*_no_email_imports.py` tests enforce that `gptmail agent` never imports the
email stack. Historical design notes are in
[`src/gptmail/DESIGN.md`](src/gptmail/DESIGN.md).
