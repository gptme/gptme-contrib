# gptme-voice

Real-time voice interface for gptme agents: talk to your agent by microphone,
browser or phone (Twilio) through the OpenAI Realtime or xAI Grok voice APIs.
The agent keeps its own personality and can hand work to a gptme subagent that
reads files, checks tasks and runs commands in its workspace.

**Status:** experimental but in daily use. It is a server with many optional
integrations (Twilio phone calls, callbacks, cross-agent handoff, physical
"body" control). The core path is a local mic or phone conversation.

## Quickstart: talk to your agent in the browser

You need [uv](https://docs.astral.sh/uv/)
(`curl -LsSf https://astral.sh/uv/install.sh | sh`), an OpenAI API key, and an
agent workspace. No agent yet? Take the template:
`git clone --recurse-submodules https://github.com/gptme/gptme-agent-template`.

```bash
git clone https://github.com/gptme/gptme-contrib && cd gptme-contrib
uv sync --python 3.12 --package gptme-voice
OPENAI_API_KEY=sk-... uv run --no-sync gptme-voice-server --host 127.0.0.1 --enable-browser-transport --workspace /path/to/agent
```

Open <http://localhost:8080/browser>, click **Connect**, allow the microphone,
wait for "Connected — speak freely", and ask "What is on my task list?". You can
talk over the agent to interrupt it; use headphones if it interrupts itself
because the microphone hears it. Say goodbye or click **Disconnect** to hang up.

- **It can act.** The agent answers questions about the workspace and does small
  jobs by running gptme there, without asking for confirmation. Anyone who can
  reach the port can use it, so keep `--host 127.0.0.1` unless you mean to share
  it (the default is all interfaces).
- **What it costs.** The call is billed by OpenAI's Realtime API; each lookup or
  job is also a gptme session with gptme's default model (or Claude Haiku when
  `OPENROUTER_API_KEY` is set). To pick a cheaper one, see
  `GPTME_VOICE_SUBAGENT_MODEL` below.
- **If something is missing**, the server or the page says so: no key, a refused
  key, no such workspace, port in use, no microphone. Browsers give a page the
  microphone only on `localhost` or over https.
- **Your `gptme.toml` settings.** Prompt files load as they are. If the agent's
  `gptme.toml` sets `[env]`, MCP servers or plugins, run `gptme` once in the
  workspace and approve them; until then its jobs run without them.
- **After you hang up**, the call's transcript is in
  `/tmp/gptme-voice-call-state/archive/` (`GPTME_VOICE_STATE_DIR` moves it),
  and each job is a normal gptme conversation.

## How it fits

- Runs next to an agent workspace (a repo with `gptme.toml`, for example one
  created from [gptme-agent-template](https://github.com/gptme/gptme-agent-template)).
  It loads the personality files listed there.
- Delegates real work to `gptme` subprocesses, so tools, lessons and context
  work as in a normal gptme session.
- Optional companions:
  - [gptme-voice-node](../gptme-voice-node/README.md) is a headless client for
    embedded devices (Raspberry Pi + mic array).
  - [gptme-vision-node](../gptme-vision-node/README.md) adds a camera with an
    on-demand `look` tool.
  - [gptme-rag](../gptme-rag/README.md) powers the opt-in `workspace_search` tool.
  - [gptme-body-protocol](../gptme-body-protocol/) is the remote body-node
    protocol.

## Features

- **Low-latency voice conversations** via OpenAI Realtime (default) or xAI Grok
- **Agent personality** loaded from the workspace's `gptme.toml` prompt files
  (`ABOUT.md` first)
- **Subagent tools**: `subagent`, `subagent_status`, `subagent_cancel`
  dispatch tasks to gptme in the background while the conversation continues
- **`workspace_search`** (opt-in): fast gptme-rag lookup over recent journals
  for "what have you been doing?" questions, with source-path filters for
  operator-configured briefs, docs and code, without a subagent
- **Phone calls via Twilio**: inbound (`/incoming` webhook + `/twilio` media
  stream) and outbound (`gptme-voice-call`), with a caller allowlist
- **Call continuity**: quick reconnects resume the previous transcript, and
  trusted callbacks after a missed outbound call get that call's prepared
  context
- **Cross-agent handoff** (`handoff_to_agent`): transfer a caller to a peer
  agent through a signed, file-based protocol
- **Camera `look` tool** for `/local` clients that advertise a camera
- **Body tools** (`body_status`, `body_move`, `body_turn`, `body_stop`, …):
  capability-gated goal-level commands to an in-process MAVSDK vehicle or an
  authenticated remote body node, handled directly in the tool bridge and never
  through a subagent
- **Browser transport** (opt-in): `/voice` WebSocket and a `/browser` test page
- **Latency tracing**: per-utterance ASR / first-audio / round-trip JSONL

## Install

`gptme-voice` depends on workspace-only packages (`gptme-body-protocol`), so
install it from a gptme-contrib checkout, with the extras you need:

```bash
uv sync --python 3.12 --package gptme-voice                  # server + phone
uv sync --python 3.12 --package gptme-voice --extra local    # + PyAudio for gptme-voice-client
uv sync --python 3.12 --package gptme-voice --extra body     # + MAVSDK for drone/rover bodies
```

Keep `--python 3.12`: without it uv picks the newest Python it can download
(3.15 at the time of writing), several dependencies have no wheels for it, and
the sync stops with `No such file or directory: 'cc'`.
The commands are installed in `.venv`, so run them with `uv run` from the
checkout, as below. PyAudio needs PortAudio headers (`portaudio19-dev` on
Debian/Ubuntu).

### API keys

Keys and most settings below are read from the environment **or** gptme config
(`~/.config/gptme/config.toml` / `config.local.toml`), so you don't need to
export them if gptme already has them:

- `OPENAI_API_KEY` for the default `openai` provider
- `XAI_API_KEY` for `--provider grok`
- `OPENAI_API_KEY` for `--provider gpt-live` (OpenAI GPT-Live, default model
  `gpt-live-1.2`). Tools run through a delegate Responses model, set with
  `GPTME_VOICE_LIVE_DELEGATE_MODEL` (default `gpt-5.4-mini`, billed on top of
  the per-minute rate). Not supported in gateway mode
  (`GPTME_VOICE_GATEWAY_REDEEM_URL` / `GPTME_VOICE_GATEWAY_USAGE_URL`): GPT-Live
  reports no per-reply usage and cannot cancel a reply that exceeds the cap.
  GPT-Live answers after a short silence, also when the caller has only paused in
  the middle of a sentence. The server holds a reply back while the caller is
  talking, and drops it if the model stops to listen.

## Talk without a browser (local mic client)

```bash
# Terminal 1: start the server (auto-detects the agent workspace, see below)
uv run --no-sync gptme-voice-server --workspace /path/to/agent-repo

# Terminal 2: local mic/speaker client (needs the `local` extra)
uv run --no-sync gptme-voice-client
```

To give the agent a note before the call starts, use `--context`, for example
`gptme-voice-client --context "Calling from my laptop, over SSH"`. The client
decides what to share, and sends nothing without it. The agent is told that the
note is unverified, and that `/local` callers got in by having access to the
server's machine, not by an identity check. The note is stored with the call
record. It is cut at 500 characters.

Use headphones. The local client mutes the mic while audio plays to avoid a
speaker-to-mic feedback loop, so without headphones you can't interrupt the
agent mid-sentence.

Without `--workspace`, the server checks whether it is running from a
`gptme-contrib/` checkout nested inside an agent repo (i.e. the parent of
`gptme-contrib/` contains a `gptme.toml`) and uses that repo. If not, it uses
generic instructions.

### Server options

```text
gptme-voice-server [--host 0.0.0.0] [--port 8080] [--workspace PATH]
                   [--provider openai|grok|gpt-live] [--model MODEL]
                   [--reasoning-effort minimal|low|medium|high|xhigh]
                   [--voice VOICE] [--output-speed 0.25-1.5]
                   [--enable-browser-transport] [--debug]
```

Endpoints: `GET /` (health), `WS /local` (local and embedded clients),
`POST /incoming` + `WS /twilio` (phone), and with `--enable-browser-transport`
also `WS /voice` + `GET /browser`. `/local` accepts loopback clients only, and so
does `/voice` unless `GPTME_VOICE_BROWSER_SECRET` or a gateway is configured. A web
page counts as local only if it is served from this machine (its `Origin`), and a
caller behind a proxy or tunnel only if the proxy names a local address
(`X-Forwarded-For` and the like). Don't put the server behind one that names nobody,
such as a plain TCP tunnel: every caller would look local.

### Preflight probe

`gptme-voice-probe` sends the provider the same `session.update` the server
would (same workspace instructions, provider, model, voice and options) and
waits for `session.updated` or `error`. No audio is sent, so it costs one
websocket handshake. Run it before pointing a deployment at a new
provider or model: it exits 1 on a rejected, timed-out or failed connection.

```bash
uv run --no-sync gptme-voice-probe --provider openai --model gpt-realtime-2 --voice cedar
uv run --no-sync gptme-voice-probe --provider grok --json
```

## Phone calls via Twilio

### Inbound

1. Expose the server publicly (for example `ngrok http 8080`).
2. In the Twilio console, set the number's **Voice webhook** to
   `https://<public-url>/incoming` (HTTP POST).
3. Set `TWILIO_AUTH_TOKEN` (used to verify webhook signatures) and
   `TWILIO_CALLER_ALLOWLIST` (comma-separated numbers). Body tools and
   `workspace_search` are exposed only to allowlisted callers (and loopback
   clients). When the allowlist is set, inbound calls from any other number
   are rejected (HTTP 403); without `TWILIO_AUTH_TOKEN` the caller number is
   unauthenticated and can be spoofed. Callers are recognised from the workspace `people/` directory.
   Internal context such as the activity digest and ops status goes only to
   people marked `- Call role: operator`. Everyone else is treated as an
   external guest.

### Outbound

```bash
export TWILIO_ACCOUNT_SID=... TWILIO_AUTH_TOKEN=... TWILIO_PHONE_NUMBER=...
export GPTME_VOICE_PUBLIC_BASE_URL=https://<public-url>   # or TWILIO_PUBLIC_BASE_URL

gptme-voice-call +12025550123
gptme-voice-call +12025550123 --dry-run      # print the TwiML, don't dial
```

Options: `--from-number`, `--public-base-url`, `--workspace`, `--context-file`,
`--call-type` (default `general`), `--dry-run`.

### Farewell playback

A `hangup` tool call is held back once per caller turn when neither of the
caller's last two turns says goodbye or asks to end the call
(`realtime/hangup_guard.py`). The model is told why. Repeating the tool call with
no new caller words ends it. New caller turns re-arm the check, including short
acknowledgments such as "okay"; the model must reconsider those words before
retrying. Calls with no caller transcript are unaffected. A transcribed voicemail
greeting is checked like any caller turn, so the first hangup may be held back;
the receipt tells the model to retry once it has finished leaving its message.

A successful `hangup` tool call and the transcript fallback share the same
termination path. The server lets the current response finish, then waits for
Twilio to echo a playback `mark` before completing the call through REST and
closing the WebSocket. There is no fixed pause after a successful acknowledgement.
Caller speech cancels a pending farewell hangup before clearing queued audio;
marks returned by `clear` do not prove playback. Until the provider starts its
next response, tool and transcript hangup triggers are ignored, because they
belong to the response the caller spoke over. Caller speech during the guard's
late-transcript wait also holds back that old hangup, even if the next response
has already started; it does not grant a retry exemption for the new caller turn.
A Twilio `stop` cancels pending
teardown, including late provider events during transcript draining. A stream
that drops without `stop` while a hangup is pending still completes the call
through REST.

A missing response-completion event or mark is bounded by a 30-second total
wait. The server then logs playback as **unconfirmed** and terminates anyway,
so a broken acknowledgement cannot leave the call open indefinitely. This is a
failure fallback, not a guarantee of audio delivery. Local/browser transports
retain their short delay because they do not acknowledge playback.

### Missed-call callbacks

If an outbound call goes unanswered and the operator calls back, the callback
session gets the context prepared for the original call, as if the call had
happened with the operator silent.

```bash
gptme-voice-call +12025550123 \
  --workspace /path/to/agent-repo \
  --context-file state/standup-brief.json \
  --call-type standup
```

This appends a note to `state/voice-calls/callback-history.jsonl` and writes
`state/voice-calls/missed-call-context.json` in the workspace. On a callback,
the server reads the referenced `context_file` (workspace-relative, path
traversal rejected) and injects it, including the path. Standup-brief-shaped
JSON (`generated_at` + `text`) gets freshness checks. Other JSON and text files
load as-is. An inlined `context` snapshot in the note is the fallback when the
file is missing, stale or unreadable. Every inbound session also receives a
compact index of the last few calls (pointers, not payloads).

Restore conditions, all required:

- the callback arrives within **4 hours** of the original call and on the same
  UTC calendar day (a call at 23:50 UTC returned at 00:10 UTC does not restore);
- a signed `/incoming` webhook, an exact `TWILIO_CALLER_ALLOWLIST` match, and
  `Call role: operator` in the caller's people file;
- the media WebSocket presents the webhook's grant bound to both number and
  CallSid;
- a bounded Twilio lookup confirms the outbound call went to this caller and
  ended `no-answer`, `busy`, `failed` or `canceled`.

Answered, unresolved, stale or malformed evidence leaves normal inbound
behaviour intact, and API errors fail closed. For older deployments, the server
falls back to `state/voice-calls/last-standup-call-sid.txt` +
`state/standup-brief.json` when no newer note exists.

## Other integrations

### Workspace search (gptme-rag)

Set `GPTME_VOICE_RAG=1` to advertise `workspace_search`. It is disabled
automatically if gptme-rag is not installed. Recap questions search recent
`journal/` files (lexical first) and return in a few seconds. Tunables:
`GPTME_VOICE_RAG_TIMEOUT_SECONDS` (default 8) and
`GPTME_VOICE_RAG_RECENCY_HOURS` (default 24).

Unfiltered searches keep the recent-journal recap corpus. To make briefs,
design docs or implementation sources available for targeted searches, set
`GPTME_VOICE_RAG_SOURCE_PATHS` to an `os.pathsep`-separated list of reviewed,
workspace-relative glob patterns (colon-separated on Linux), for example:

```bash
export GPTME_VOICE_RAG_SOURCE_PATHS='state/standup-brief.json:scripts/runs/voice/*.py:knowledge/voice.md'
```

The tool accepts optional `include_paths` and `exclude_paths` arrays of exact
files or directory prefixes rooted at the workspace. For example:

```json
{"query": "standup brief", "include_paths": ["scripts/runs/voice/", "state/standup-brief.json"], "exclude_paths": ["journal/"]}
```

Prefixes match whole path segments; lists use OR, and exclusions win.
Filters do not accept globs, absolute paths or traversal. A nonempty filter
opts into the configured sources; filters can only narrow that corpus, never
read an arbitrary requested path. In filtered mode symlinks, including
directory symlinks, are excluded; reads pin directory descriptors and refuse
symlink replacements, and platforms without no-follow directory-descriptor
support skip filtered file reads. Unfiltered recaps keep their previous
behavior: they read `journal/` directly, so a workspace whose journal
directory is a symlink to another repo or volume still works. A custom
`search_impl` backend is also intersected with the selected corpus in filtered
mode, so it cannot surface files outside the operator-approved sources.
Existing caller authorization still controls tool exposure. Configure narrow,
reviewed sources rather than a whole-workspace glob.

Filtered topic queries use `gptme-rag[lexical]` (scikit-learn) and return
matching passages; without that optional backend they return an explicit
error. Filtered queries with no topic terms (for example, “what have you been
doing today”) also return an error: name a topic or omit the filters for a
recent-journal recap. Default recaps retain their recency fallback. Searches
read at most 80 selected files of at most 200KB each under the existing timeout, with
configured sources first in filtered searches. Journal sources keep their
recency window; configured sources can be older. The returned `coverage`
describes source patterns, active filters and limits: an empty result is
**not evidence that a brief or file does not exist**. This bounded lookup
does not query the persistent embedding index or scan the whole workspace.

### Cross-agent handoff

Set `GPTME_VOICE_HANDOFF_DIR` (a state directory shared with peer agents),
`GPTME_VOICE_HANDOFF_SECRET` (HMAC key; handoff stays disabled without it), and
`GPTME_VOICE_AGENTS` (comma-separated roster of participating agents). The
server's own identity comes from `GPTME_VOICE_AGENT_NAME`, `AGENT_NAME`, or
`[agent] name` in `gptme.toml`. `GPTME_VOICE_HANDOFF_AGENTS` limits which peers
this server may transfer to (default: the roster minus itself).

### Remote body node

```bash
GPTME_VOICE_BODY_URL=tcp://127.0.0.1:7777
GPTME_VOICE_BODY_TOKEN=<body-node-token>
GPTME_VOICE_BODY_CONTROLLER_ID=gptme-voice-local   # optional
```

`GPTME_VOICE_BODY_URL` also accepts `null` (status only, for a tabletop device)
and `mavsdk://<system_address>` (for example `mavsdk://udpin://0.0.0.0:14540`
for PX4 SITL; needs the `body` extra). Plaintext `tcp://` is loopback-only
(`127.0.0.1` / `::1`; hostnames, including `localhost`, are refused), so the
bearer token and physical commands never cross a network in the clear. The
remote node negotiates its capabilities in the handshake, and only matching
tools are registered. Safety (leases, command TTLs, deadman, collision) stays
the body node's job. Limits: `GPTME_VOICE_BODY_MAX_ALT_M` (30),
`GPTME_VOICE_BODY_MAX_MOVE_M` (50), `GPTME_VOICE_BODY_CALL_TIMEOUT_S` (12).

### Latency tracing

Set `GPTME_VOICE_LATENCY_SINK` to a file path or `-` (stdout). Each utterance
emits one JSONL `utterance_trace` with `asr_ms` (speech stopped → transcript),
`tts_first_audio_ms` (`response.created` → first audio chunk) and
`round_trip_ms` (speech stopped → first audio chunk).

### Answering a phone call

An incoming call keeps ringing while the server connects to the provider and
generates the greeting, and is answered when the greeting is ready to play
(at most 6 seconds later; after that it is answered anyway, and the greeting
follows when it is ready).

For a call placed with `create_outbound_call` or `gptme-voice-call`, the greeting
is prepared while the callee's phone rings. Right after placing the call, the
client sends the call's signed parameters over https to `/outbound/prepare`; Twilio reports
the end of the call to `/outbound/status`, which closes the session of a call
nobody answered (after 75 seconds it is closed in any case). Both routes must be
reachable at the public base URL. If the preparation fails or is too slow, the
session is started after pickup.

Each phone call's record has `metadata.answer_to_first_audio_ms`: the time from
the start of the media stream to the first audio sent to the caller.

## Configuration reference

| Variable | Default | Purpose |
|---|---|---|
| `GPTME_VOICE_SUBAGENT_MODEL_FAST` / `_SMART` | `openrouter/anthropic/claude-haiku-4.5` with an `OPENROUTER_API_KEY`, else gptme default / gptme default | Subagent models (`GPTME_VOICE_SUBAGENT_MODEL` sets both) |
| `GPTME_VOICE_SUBAGENT_TIMEOUT_FAST_SECONDS` / `_SMART_SECONDS` | `60` / `120` | Subagent timeouts |
| `GPTME_VOICE_SUBAGENT_PATH` | `gptme` on `PATH` | gptme binary used for subagents |
| `GPTME_VOICE_SUBAGENT_LOG_NAME_MODE` | automatic for `gptme`, off for custom paths | Set `flags` for a custom binary/wrapper that accepts and forwards `--name`. This enables recorded subagent log links; otherwise custom wrappers keep their existing argv and records omit the uncreated log link |
| `GPTME_VOICE_LOOKUP_MODE` | `conversation` | Webui calls bound to a conversation run lookups as steps of that conversation (visible in the chat, its model, tools and workspace); `subagent` uses the separate gptme subprocess instead; `call_scoped` is an opt-in experiment that reuses the server session, owns a 1-active + 2-waiting FIFO, and writes durable hangup/result receipts. Phone, local, probe, and gateway calls do not use `call_scoped` (gateway lookups stay conversation-bound with no host receipts) |
| `GPTME_VOICE_COMPANION_HANGUP_POLICY` | `complete_active` | With `call_scoped`: `complete_active` finishes the running request and defers the queue; `wrap_up` cancels the running request with a partial receipt. With `?resumable=1`, transient socket drops are not hangup |
| `GPTME_VOICE_GATEWAY_REDEEM_URL` | unset | Gateway mode (gptme-cloud's shared voice gateway): `/voice` requires a single-use `?ticket=`, redeemed here for the call's instance URL, token and conversation. Other query parameters are ignored, lookups always run in the conversation, and the gateway's own workspace prompt, call history, handoffs, body/search tools and call records are off. Calls end when the instance answers 401/403/404 to the 30 s heartbeat. A browser that connects with `&resumable=1` can rejoin after losing its connection: its `ready` message carries a single-use `resume_token`, and opening `/voice?resume=<token>` within `resume_grace_seconds` (30) carries on the same provider session and returns the next token. It must hang up with close code 1000; any other close holds the call for the grace period. A refused token closes with 1008 |
| `GPTME_VOICE_GATEWAY_USAGE_URL` | unset | Gateway mode billing: each finished reply's provider usage (input/output tokens, split into text, audio and cached) is POSTed here with the gateway service token, in order, with `callId`, `conversationId`, `provider`, `model`, `responseId` (stable across retries, for deduplication) and `status`. When set, the redeem response must include `callId`. A `402`, or `{"continue": false}`, ends the call after the current reply and sends the browser `{"type": "ended", "reason": "credits_exhausted"}`; three replies in a row that cannot be reported end it with `billing_unavailable`. Unset: usage is not reported (logged per call) |
| `GPTME_VOICE_GATEWAY_TOKEN` | unset | Service token sent to the redeem endpoint (`Authorization: Bearer`). Gateway mode refuses calls without it |
| `GPTME_VOICE_SUBAGENT_TRANSCRIPT_TAIL_MODE` | `prompt` | How the call transcript tail reaches the subagent: `prompt` sends it on the subprocess's stdin, which gptme appends to the prompt (never in argv); `flags` passes `--transcript-tail-file`/`--transcript-tail-turns` to a wrapper script that accepts them |
| `GPTME_VOICE_RESUME_WINDOW_SECONDS` | `300` | Reconnects within this window resume the previous transcript |
| `GPTME_VOICE_STATE_DIR` | `/tmp/gptme-voice-call-state` | Per-call state and transcript records |
| `GPTME_VOICE_POST_CALL_COMMAND` | unset | Command run after a call, given the call record paths as arguments and `GPTME_VOICE_POST_CALL_JSON(S)` / `GPTME_VOICE_CALLER_ID` in its environment |
| `GPTME_VOICE_POST_CALL_EXTERNAL` | unset | Set to `1` when something outside the server owns post-call follow-up (for example a monitor that reads the call archive). Without a command, the live prompt then still says follow-up is automatic and does not ask the caller to re-file requests |
| `GPTME_VOICE_POST_CALL_DELAY_SECONDS` | resume window | Intended post-call delay. The server runs the command right away and passes this value in the command's environment; the command is responsible for waiting (e.g. by scheduling a timer) |
| `GPTME_VOICE_GPTME_SERVER_URL` / `_KEY` | unset | Also post call transcripts to a gptme server conversation |

Call-scoped receipt storage is best-effort: write failures are logged without
stalling lookup admission or completion. If the adapter cannot initialize its
receipt directory or recover its receipts, the call falls back to ordinary
conversation lookup without retained-session mode. Unsafe receipt directories
are still rejected; the fallback does not write into them. Receipt storage walks
ancestors without following symlinks and requires root/current-user ownership
with no group/other write permission (root-owned sticky `/tmp` is allowed).
Ancestors are never chmodded; newly created directories and the final owned
receipt directory are 0700. Reads and atomic 0600 writes stay anchored to the
opened directory even if its pathname changes. Recovery ignores symlink,
special, multiply linked, foreign-owned, or group/other-writable receipt files.
The post-call inspector snapshots same-call receipts (including rejected and
sibling requests) before releasing its directory fd; after release the view is
frozen, not a live reader of later sibling writes.

Symlinked ancestors are intentionally unsupported, including root-owned aliases.
For this experiment, configure `GPTME_VOICE_STATE_DIR` to a canonical directory
with trusted ancestors: on macOS use `/private/tmp/gptme-voice-call-state`
instead of the default `/tmp/gptme-voice-call-state` (`/tmp` is a symlink there).
Linux installations with symlinked home/data paths likewise need the canonical
path. Otherwise initialization warns and falls back to conversation lookup.
The adapter does not resolve symlinks before validation, because that would hide
replaceable ancestors from its trust check.

Authenticated sidecar browsers using `call_scoped` can opt into the existing
resume-token protocol with `?resumable=1`: retain the token from `ready`, reconnect
with `?resume=<token>` (and the sidecar secret) within 30 seconds, and close with
code 1000 for a real hangup. The same provider session and lookup adapter survive
a transient drop. Without this protocol, disconnect ends the call.

> **Upgrading a wrapper subagent:** before this setting existed, the bridge always passed `--transcript-tail-file`/`--transcript-tail-turns`. A wrapper that reads those flags must now set `GPTME_VOICE_SUBAGENT_TRANSCRIPT_TAIL_MODE=flags`. Otherwise it gets the tail on stdin, and a wrapper that does not pass its stdin on to gptme drops the tail without an error.

## Architecture

| Module | Role |
|---|---|
| `realtime/server.py` | Starlette server: endpoints, Twilio auth, call state, callbacks |
| `realtime/openai_client.py` / `xai_client.py` | Realtime API clients (VAD, audio streaming, tool schemas) |
| `realtime/tool_bridge.py` | Async subagent dispatcher plus body/vision/RAG/handoff routing |
| `realtime/call_scoped_lookup.py` | Opt-in `lookup_runner` adapter: retained session, owned FIFO, hangup/result receipts |
| `realtime/missed_call_context.py` | Callback-history notes and callback context loading |
| `realtime/twilio_integration.py`, `call.py` | Twilio TwiML, signing, outbound calls |
| `realtime/client.py` | Local mic/speaker test client |
| `realtime/pickup.py` | Prepares the greeting while a call rings |
| `realtime/outbound_pickup.py` | Routes that prepare a call we place, and drop it if nobody answers |
| `realtime/audio.py`, `latency.py` | PCM ↔ μ-law conversion, latency tracing |
| `rag.py`, `vision.py`, `handoff.py`, `body/` | Workspace search, camera bridge, handoff protocol, body adapters |

## Limitations

- **No barge-in without headphones**: the local client mutes the mic during
  playback. Acoustic echo cancellation (e.g. speexdsp or WebRTC AEC) would fix
  this.
- **Subagent latency**: each subagent call starts a full gptme process, which
  takes a few seconds. The conversation continues and the result is injected
  when ready.

### Early inbound calls and prepared purposes

A scheduler can register a prepared call before dial time with the stdlib-only
`realtime.planned_calls.register_planned_call(workspace, plan_id, caller,
scheduled_at, purpose, context)` API. Use a distinct ID per scheduled occurrence;
`scheduled_at` and `context.generated_at` must include timezones. Context contains
`text` plus optional provenance and grounded answer notes, up to 16 KB. Registration
stores an immutable snapshot at `state/voice-calls/planned/<plan_id>.json`; retrying
an ID keeps its original context and rejects a different caller, time or purpose.

On a Twilio inbound call, a signed caller grant and an operator people-file role
are required before loading plans. The server offers up to three plans scheduled
in the next 24 hours whose context is at most 24 hours old. It injects the actual
prepared summary, independently of missed-call callback history. Stale, absent,
corrupt and fulfilled plans are omitted. Keep the purpose short and concrete,
for example `Daily standup`.

Loading a brief or ending a call never fulfills a planned purpose. After covering
its whole purpose, the voice agent can ask whether it covers that planned call and
makes the later call unnecessary. The `fulfill_planned_call` tool requires the
exact caller confirmation from the current transcript, after assistant content,
and a summary of what was covered. A natural yes qualifies only after an explicit
question confirming both coverage of the named purpose and skipping the later call.
Otherwise confirmation must explicitly name the purpose, confirm coverage and say
the later call is unnecessary. Assent after a greeting, partial coverage or an
unrelated call leaves the schedule intact. Only IDs offered to this authenticated
caller are accepted. Successful fulfillment writes an immutable receipt under
`state/voice-calls/fulfilled/`; repeated processing preserves the first receipt.
When a yes is followed by other speech, `fulfill_planned_call` rejects the answer and
the question is owed once more before hangup, unless the caller asked to keep the
later call. If the agent never calls the tool, the question is not repeated and the
call stays scheduled.
The voice agent remains responsible for assessing full-purpose coverage; transcript
validation is a conservative confirmation gate, not semantic proof of delivery.
The scheduler must check `is_planned_call_fulfilled(workspace, plan_id)` immediately
before dialing and suppress only that occurrence. The voice package does not
change system timers or infer fulfillment from call duration or a hangup.

### Scheduled requests during a live call

Before dialing, a scheduler can call the stdlib-only
`realtime.live_delivery.deliver_into_live_call(base_url, auth_token, request_id=...,
caller=..., purpose=..., text=..., notes=...)`. It posts to `/calls/deliver`, signed
with a key derived from `TWILIO_AUTH_TOKEN`. If that person is on a Twilio call
registered under that number (see below), the server hands the request to the
voice agent, which covers it at the next pause. The function blocks until the
outcome is known:

- `delivered`: spoken on the live call. Do not dial.
- `no_live_call`: no such call, or it ended before the request was spoken. Dial.
- `unconfirmed`: still on the call after `wait_seconds`, not seen spoken. Dialing
  would ring them mid-call; send the text another way.

`request_id` makes retries and concurrent schedulers safe. A delivered request is
recorded in `state/voice-calls/delivered/<request_id>.json`, and the call record's
`live_requests` metadata names every request the call received. Delivery is not
fulfillment: it claims no caller confirmation. Local and browser calls do not
receive requests, since they carry no authenticated phone identity.

A call registers for delivery only when the media stream was given a verified
number (`granted_from`) at its start; a call without one is invisible to this
endpoint and reads as `no_live_call`. A grant comes from one of two sources:

- **Inbound call**: `TWILIO_AUTH_TOKEN` is set, the `/incoming` webhook signature
  validated, and the caller's number is an exact entry in `TWILIO_CALLER_ALLOWLIST`.
  Only that match mints the call-scoped body grant, and the media stream must
  present it bound to the same number and CallSid. A signature-validated inbound
  call from a number not on the allowlist, or on a server with no allowlist
  configured, gets no grant and does not register.
- **Outbound call the server placed**: `TWILIO_AUTH_TOKEN` is set and the stream
  parameters (direction and dialed party) carry a valid, unexpired signature. The
  signed dialed number is the grant; the allowlist is not consulted for
  registration.

The scheduler's `caller` must equal the registered number exactly. If the call is
not registered, whatever the reason, the outcome is `no_live_call` and the
scheduler dials as it would with no call in progress.

The allowlist therefore decides only who can receive a request on a call they
made. It does not keep notes from someone the server calls: on that call, a
request whose `caller` is the dialed number is spoken. To keep private notes from
a person, don't send a request with their number.

### Tool activity sounds

The voice wheel bundles its own call mixes of the Felt cues. An older
gptme installation may play different sounds on desktop without changing
what callers hear. Local and browser clients receive an 8 kHz mono PCM16
clip in each `sound_cue` message. Twilio gets the same clip encoded as
G.711 μ-law.

| Cue | Sound | Event |
| --- | --- | --- |
| `read` | A page lifts, flexes and lands | Workspace search |
| `camera` | Shutter release, short pause and mirror return | Camera look |
| `action` | Short upward pluck | Handoff, planned-call fulfillment or body action |
| `dispatch` | Rising pair | A subagent started |
| `success` | Warm chord | The subagent returned successfully |
| `error` | Three low knocks | The subagent reported a failure |
| `timeout` | Single low sigh | The subagent timed out |
| `cancel` | Falling pair | An explicit request cancelled one or more subagents |

Direct tools get one cue for the attempt, even if unavailable. Status checks,
unknown tools, hangup and intermediate progress stay silent. A subagent's
return cue signals the outcome of the work, before delivery of the spoken
result. Cancel-all sounds once. Missing or completed tasks, repeat requests
and connection cleanup do not signal cancellation.

Embedders can pass an async `on_cue(name)` callback to `GptmeToolBridge`.
Without it the existing callbacks keep their original signatures and events,
including the `on_activity` fallback to `on_dispatch`.

The read and camera cues use [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/)
recordings from Freesound. The page comes from [Page turns and book close/open](https://freesound.org/people/exterminat/sounds/164806/)
by exterminat and the shutter from [Camera Shutter](https://freesound.org/people/roachpowder/sounds/170229/)
by roachpowder. The phone mix softens the paper rustle and preserves the
pause between the shutter release and return. The other cues use gptme's
MIT-licensed synthesis.

To regenerate these WAVs, use the [gptme revision that rendered them](https://github.com/gptme/gptme/tree/29676287d0e82ec65510fed5d9f6f61ae4328bb4).
Versions before [gptme/gptme#6939](https://github.com/gptme/gptme/pull/6939)
would overwrite the recordings with synthesized cues. The source cuts and
checksums are in `scripts/sound_sources/`. From that gptme checkout, run
`python3 scripts/generate_sounds.py --voice-dir ../gptme-contrib/packages/gptme-voice/src/gptme_voice/realtime/cues`.

Cues are best-effort, bounded and do not block
tool execution, clear speech buffers, close sockets or start replacement lookups.
They are queued through the existing audio transport; local tests establish
payload/order and level limits, while handset audibility needs a natural call.

### Experimental: review a session message in WebUI

On a **dedicated authenticated single-user sidecar**, install the matching
`gptme-session-adapters` package (including its `gptme-sessions` dependency) and use a WebUI with the draft review
panel. Set `GPTME_VOICE_OPERATOR` on that server process only, for example:

```json
{"conversation":"operator","owner":"Personal","targets":{"codex:example-live-session-id":"Amber"}}
```

Use `codex:<id>` or `claude-code:<id>`. These are exact registry IDs on this host, not pane numbers or titles. Choose
distinct short aliases. Each operator must have its **own OS account or isolated
instance**, logs and registry. The label is for display, not authorization.
Never use a shared account, grant access based on a phone number, or expose a
private transcript to a hosted model without approval. Use disposable fixtures
for evaluation. This mode is off by default, not a way to restrict other server
APIs, and not meant for a gateway, probe, resumable call or phone call.

The selected WebUI call replaces general tools with list, latest assistant
answer (800 characters max) and draft. Spoken hangup remains available.
For hook inboxes the sender is `voice-operator`, not the display label. A call freezes the first list. Only
the active browser can accept a draft, within 60 seconds; clicking Queue sends
the original text after a fresh identity and liveness check. Silence or spoken
confirmation does not send. The registered harness decides when to pick it up.
A lost receipt is **unknown**; check the target before trying again. Never
treat a queued message as delivered, executed, or approval of a pending action.
Tool receipts redact inputs and outputs, but spoken replies can still enter the
normal transcript and the provider sees the requested content.
