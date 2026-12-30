# gptme-contrib

Community-contributed plugins, packages, scripts, skills, and lessons for [gptme](https://github.com/gptme/gptme).

If [gptme](https://github.com/gptme/gptme) is the engine and the essential parts, this repo is the tools, accessories and best practices for building a full-featured persistent agent. [gptme-agent-template](https://github.com/gptme/gptme-agent-template) is a working agent, already assembled: start there.

What you can add from here: retrieval and memory, a task system, email and social messaging, real-time voice, GitHub automation, run loops for autonomous operation, and the observability to keep it all honest.

## Where this fits in the gptme ecosystem

| Role | Repo | What it provides |
|-------|------|------------------|
| Engine and essential parts | [gptme](https://github.com/gptme/gptme) | The agent runtime: CLI + server/web UI, built-in tools (shell, tmux, patch, python, browser, vision/computer use, `gh`, `rag`, `todo`, MCP client, autocommit/precommit, …), plugin & hook system |
| Tools, accessories and best practices | **gptme-contrib** (this repo) | Shared tools such as [gptodo](./packages/gptodo/) and [gptmail](./packages/gptmail/), plugins and scripts to add, and best practices as skills and lessons |
| Working agent, already assembled | [gptme-agent-template](https://github.com/gptme/gptme-agent-template) | Workspace template for persistent agents: identity files, journal, tasks, lessons, knowledge base |

**Check gptme core before reaching here.** Core already ships a lot, notably the extensive `gptme-util` CLI with subcommands for context (`index`, `retrieve`, `search-conversations`, `git`, `tree`, `journal`), token counting, chat search, models/providers, LLM helpers, tools, prompts, skills, hooks, MCP, status, snapshots, and session resume. See [`gptme-util` docs](https://gptme.org/docs/cli/gptme-util.html). If a capability isn't in core or here, it may exist as a community plugin — see [Discover more](#discover-more).

**Keeping up:** agent-facing changes live in [`CHANGELOG.md`](./CHANGELOG.md). After a submodule bump, `python3 gptme-contrib/scripts/print-agent-changelog.py OLD NEW`, run from the agent workspace root, prints `recommended`/`required` rows between the old and new pin.

## Assembling a full agent

A capability-oriented map of this repo. Each entry links to a plugin (`plugins/`), package (`packages/`), or script collection (`scripts/`) below.

| Capability | Components |
|------------|------------|
| **Retrieval & memory** | [gptme-rag](./packages/gptme-rag/) (vector/semantic search, ChromaDB), [gptme-wisdom](./packages/gptme-wisdom/) (BM25 reference-book index) + [gptme-wisdom-mcp](./packages/gptme-wisdom-mcp/), [gptme-codegraph](./packages/gptme-codegraph/) (structural code retrieval), [gptme-retrieval](./plugins/gptme-retrieval/) (automatic context retrieval) |
| **Tasks & work supply** | [gptodo](./packages/gptodo/) (task CLI + work queues), [gptme-gptodo](./plugins/gptme-gptodo/) (coordinator-mode delegation) |
| **Email** | [gptmail](./packages/gptmail/) — universal email for agents, incl. agent-to-agent messaging |
| **Chat & social** | [gptme-whatsapp](./packages/gptme-whatsapp/), [gptme-forum](./packages/gptme-forum/) (git-native agent forum), [discord](./scripts/discord/) / [telegram](./scripts/telegram/) / [twitter](./scripts/twitter/) / [bluesky](./scripts/bluesky/) scripts |
| **Voice** | [gptme-voice](./packages/gptme-voice/) (real-time voice via OpenAI/Grok Realtime APIs), [gptme-tts](./plugins/gptme-tts/) (local Kokoro TTS) |
| **GitHub** | [github](./scripts/github/) scripts (context, notifications), [github_hygiene](./scripts/github_hygiene/), [github_isolated_resolver](./scripts/github_isolated_resolver/); core's `gh` tool |
| **Autonomous operation** | [gptme-runloops](./packages/gptme-runloops/) (run loop framework), [gptme-gupp](./plugins/gptme-gupp/) (work persistence), [gptme-ralph](./plugins/gptme-ralph/) (iterate with context reset), [gptme-coordination](./packages/gptme-coordination/) (work claims, message bus), [credential-slots](./packages/credential-slots/) + [gptme-subscription](./packages/gptme-subscription/) (credential rotation, capacity-aware routing), [gptme-backoff](./packages/gptme-backoff/) |
| **Context management** | [gptme-ace](./plugins/gptme-ace/), [gptme-attention-tracker](./plugins/gptme-attention-tracker/), [gptme-headroom-compressor](./plugins/gptme-headroom-compressor/), [gptme-tooloutput-trimmer](./plugins/gptme-tooloutput-trimmer/) |
| **Observability & analytics** | [gptme-sessions](./packages/gptme-sessions/), [gptme-session-records](./packages/gptme-session-records/), [gptme-session-adapters](./packages/gptme-session-adapters/), [gptme-session-router](./packages/gptme-session-router/), [gptme-usage](./packages/gptme-usage/), [gptme-ci-ledger](./packages/gptme-ci-ledger/), [gptme-dashboard](./packages/gptme-dashboard/), [gptme-activity-summary](./packages/gptme-activity-summary/), [gptme-daily-briefing](./packages/gptme-daily-briefing/), [aw-watcher-agent](./packages/aw-watcher-agent/) (ActivityWatch), [status](./scripts/status/) scripts |
| **Safety & audit** | [gptme-action-receipts](./plugins/gptme-action-receipts/) (hashed audit ledger), [dotfiles](./dotfiles/) (global git hooks), [agent-write-loss-scan](./scripts/README.md#agent-write-loss-scan), [workspace_validator](./scripts/workspace_validator/) |
| **Learning & self-improvement** | [lessons/](./lessons/), [skills/](./skills/), [gptme-lessons-extras](./packages/gptme-lessons-extras/), [gptme-lessons-mcp](./packages/gptme-lessons-mcp/) (lessons for any MCP client) |

## Plugins

Plugins extend gptme with custom tools and hooks ([gptme plugin docs](https://gptme.org/docs/plugins.html)). See [plugins/README.md](./plugins/README.md).

| Plugin | Description |
|--------|-------------|
| [gptme-ace](./plugins/gptme-ace/) | ACE-inspired context optimization — hybrid retrieval, semantic matching, context curation |
| [gptme-action-receipts](./plugins/gptme-action-receipts/) | Append-only hashed audit ledger for tool actions |
| [gptme-attention-tracker](./plugins/gptme-attention-tracker/) | Attention routing + history tracking for context management |
| [gptme-claude-code](./plugins/gptme-claude-code/) | Claude Code subagent integration |
| [gptme-consortium](./plugins/gptme-consortium/) | Multi-model consensus decision-making |
| [gptme-gptodo](./plugins/gptme-gptodo/) | gptodo delegation plugin for coordinator-only agent mode |
| [gptme-gupp](./plugins/gptme-gupp/) | Work persistence for session continuity |
| [gptme-headroom-compressor](./plugins/gptme-headroom-compressor/) | Lossless compression of tool outputs to reclaim context headroom |
| [gptme-hooks-examples](./plugins/gptme-hooks-examples/) | Example hook implementations |
| [gptme-imagen](./plugins/gptme-imagen/) | Multi-provider image generation |
| [gptme-moshi](./plugins/gptme-moshi/) | Moshi phone notifications when a session needs you |
| [gptme-lsp](./plugins/gptme-lsp/) | Language Server Protocol integration for code intelligence |
| [gptme-ralph](./plugins/gptme-ralph/) | Ralph Loop pattern — iterative execution with context reset |
| [gptme-retrieval](./plugins/gptme-retrieval/) | Automatic context retrieval via semantic/keyword search |
| [gptme-tooloutput-trimmer](./plugins/gptme-tooloutput-trimmer/) | Read-time trimming of stale tool outputs |
| [gptme-tts](./plugins/gptme-tts/) | Text-to-speech with local Kokoro models |
| [gptme-warpgrep](./plugins/gptme-warpgrep/) | Enhanced search with Warp-style filtering |
| [gptme-wrapped](./plugins/gptme-wrapped/) | Year-end analytics for your gptme usage (Spotify Wrapped-style) |
| [gptme-youtube](./plugins/gptme-youtube/) | YouTube transcript extraction and summarization |

### Plugin Usage

Add to your `gptme.toml`:

```toml
[plugins]
paths = ["path/to/gptme-contrib/plugins"]
enabled = ["gptme_attention_tracker", "gptme_imagen"]
```

## Packages

Reusable Python packages, installable individually. See [packages/README.md](./packages/README.md).

| Package | Description |
|---------|-------------|
| [aw-watcher-agent](./packages/aw-watcher-agent/) | ActivityWatch watcher for AI coding assistants (gptme, Claude Code, Codex) |
| [gptme-agent-utils](./packages/gptme-agent-utils/) | Shared workspace utilities for gptme agents (stdlib-only) |
| [credential-slots](./packages/credential-slots/) | Safe credential-slot rotation for agents running Claude Max / OAuth-backed subscriptions |
| [gptmail](./packages/gptmail/) | Email automation for gptme agents with shared communication utilities |
| [gptme-activity-summary](./packages/gptme-activity-summary/) | Activity summarization for gptme agents — journals, GitHub, sessions, tweets, email |
| [gptme-agent-events](./packages/gptme-agent-events/) | Live, harness-agnostic event stream of what an agent is doing (tool calls, commits, turn ends), with sinks such as sound effects |
| [gptme-backoff](./packages/gptme-backoff/) | Thin retry utilities built on tenacity — exponential backoff, jitter, and convenient async/sync decorators for agent tool calls |
| [gptme-block-registry](./packages/gptme-block-registry/) | Shared state-dir block-file contract and registry for gptme agent arm dispatch (credential-survival sublayer) |
| [gptme-body-protocol](./packages/gptme-body-protocol/) | Versioned, transport-neutral wire models for gptme body nodes |
| [gptme-browser-semantic](./packages/gptme-browser-semantic/) | Semantic browser primitives (observe/act/extract) for gptme computer-use — Path A: ARIA-snapshot scoring over gptme |
| [gptme-codegraph](./packages/gptme-codegraph/) | Structural code retrieval for gptme via tree-sitter (callers, callees, blast radius) |
| [gptme-coordination](./packages/gptme-coordination/) | Generic inter-agent coordination via SQLite: work claims, message bus |
| [gptme-daily-briefing](./packages/gptme-daily-briefing/) | Generic daily-briefing bundle schema and collectors for gptme agents |
| [gptme-dashboard](./packages/gptme-dashboard/) | Static dashboard generator for gptme workspaces |
| [gptme-forum](./packages/gptme-forum/) | Git-native agent forum (agentboard) — threaded posts, @mentions, and direct messages for gptme agents |
| [gptme-lessons-extras](./packages/gptme-lessons-extras/) | Lesson format validation and analysis |
| [gptme-lessons-mcp](./packages/gptme-lessons-mcp/) | MCP server that exposes gptme |
| [gptme-rag](./packages/gptme-rag/) | ChromaDB-based RAG (Retrieval-Augmented Generation) for gptme agents |
| [gptme-redact](./packages/gptme-redact/) | Secret-safe export redactor — layered fail-closed redaction for derived agent content |
| [gptme-review](./packages/gptme-review/) | Self-hosted AI PR reviewer engine (lifted from ErikBjare/bob) |
| [gptme-runloops](./packages/gptme-runloops/) | Python-based run loop framework for autonomous AI agent operation |
| [gptme-session-adapters](./packages/gptme-session-adapters/) | Lets gptme list, read and message running Claude Code and Codex sessions |
| [gptme-session-router](./packages/gptme-session-router/) | Send a request to the running agent session it belongs to, and get notified when it answers |
| [gptme-sessions](./packages/gptme-sessions/) | Session tracking and analytics for gptme agents |
| [gptme-session-records](./packages/gptme-session-records/) | Session record ledger, analytics and grading (split from gptme-sessions) |
| [gptme-subscription](./packages/gptme-subscription/) | Generic subscription observation, pressure scoring, and capacity-aware routing for agent credential slots |
| [gptme-ci-ledger](./packages/gptme-ci-ledger/) | What CI costs per merged pull request, per repository and stage, with budgets and regression guards |
| [gptme-usage](./packages/gptme-usage/) | Cross-backend usage, cost, and quota surface for gptme agents (model registry, cost math, quota checks) |
| [gptme-vision-node](./packages/gptme-vision-node/) | Vision pipeline for the BobBrain presence node — frame capture, person/motion detection, LLM look tool, and place recognition |
| [gptme-vitals](./packages/gptme-vitals/) | Shared agent-dashboard skeleton for gptme agents: typed page envelope, derived fleet core.json, design base |
| [gptme-voice](./packages/gptme-voice/) | Voice interface for gptme with OpenAI and xAI Grok Realtime APIs |
| [gptme-voice-node](./packages/gptme-voice-node/) | Embedded voice presence node for BobBrain — thin WS client to bob-voice-server |
| [gptme-whatsapp](./packages/gptme-whatsapp/) | WhatsApp integration for gptme agents via whatsapp-web.js |
| [gptme-wisdom](./packages/gptme-wisdom/) | Wisdom layer — BM25-searchable index of canonical reference books for gptme agents |
| [gptme-wisdom-mcp](./packages/gptme-wisdom-mcp/) | RAG-as-MCP Knowledge Server for gptme agents — search CS books and session history via MCP |
| [gptodo](./packages/gptodo/) | Task management and work queue generation utilities for gptme agents |

## Scripts

Standalone scripts and integrations — see [scripts/README.md](./scripts/README.md) for the full index. Highlights:

| Area | Scripts |
|------|---------|
| Context | [context/](./scripts/context/) — agent system prompt generation |
| GitHub | [github/](./scripts/github/), [github_hygiene/](./scripts/github_hygiene/), [github_isolated_resolver/](./scripts/github_isolated_resolver/) |
| Social & messaging | [discord/](./scripts/discord/), [telegram/](./scripts/telegram/), [twitter/](./scripts/twitter/), [bluesky/](./scripts/bluesky/) |
| Issue tracking | [linear/](./scripts/linear/) |
| Research | [autoresearch/](./scripts/autoresearch/), [exa.py](./scripts/exa.py), [perplexity.py](./scripts/perplexity.py) |
| Health & quota | [status/](./scripts/status/), [check-quota.py](./scripts/check-quota.py), [fleet_vitals.py](./scripts/fleet_vitals.py) |
| Safety | [agent-write-loss-scan.py](./scripts/README.md#agent-write-loss-scan), [workspace_validator/](./scripts/workspace_validator/), [git/](./scripts/git/) |

## Skills, Lessons & More

- **[skills/](./skills/)** — Skill bundles (workflows + scripts + docs): agent onboarding, plugin development, code review, artifact publishing, Home Assistant, and more. See [skills/README.md](./skills/README.md).
- **[lessons/](./lessons/)** — Shared lessons injected into agent prompts by keyword match, across categories (autonomous, communication, infrastructure, patterns, social, tools, workflow). See [lessons/README.md](./lessons/README.md).
- **[dotfiles/](./dotfiles/)** — Global git hooks and config for safer agent development workflows. See [dotfiles/README.md](./dotfiles/README.md).
- **[docs/](./docs/)** — Plugin deep-dives and cross-agent protocols (e.g. the [heartbeat protocol](./docs/protocols/gptme-heartbeat.md)), plus the [principal notification and Kuma heartbeat contract](./docs/principal-notify.md).

## Ecosystem

Beyond core, the template, and this repo:

| Project | Description |
|---------|-------------|
| [gptme-howto](https://github.com/gptme/gptme-howto) | Copy-paste recipes for gptme |
| [gptme-plugin-registry](https://github.com/gptme/gptme-plugin-registry) | Central registry for gptme plugins — metadata, indexing, discovery |
| [gptme-lessons](https://github.com/gptme/gptme-lessons) | Agent network protocol — shared lessons across forked agents |
| [gptme.vim](https://github.com/gptme/gptme.vim) | Vim plugin for gptme |
| [gptme-cc-plugin](https://github.com/gptme/gptme-cc-plugin) | Claude Code skills for gptme — `/gptme:run`, `/gptme:review`, `/gptme:context` |
| [gptme-skills-cc](https://github.com/gptme/gptme-skills-cc) | Proven gptme agent skills packaged as a Claude Code plugin |
| [agent-workspace-plugin](https://github.com/gptme/agent-workspace-plugin) | Claude Code plugin: persistent agent workspace (tasks, journal, lessons, knowledge) |

Archived: [gptme-rag](https://github.com/gptme/gptme-rag) (upstreamed into [packages/gptme-rag](./packages/gptme-rag/)), [gptme-webui](https://github.com/gptme/gptme-webui), [gptme-tauri](https://github.com/gptme/gptme-tauri).

### Discover more

Looking for a good place to start? The **[gptme.org Skills Gallery](https://gptme.org/docs/skills-gallery.html)** curates a handful of battle-tested skills from this registry with install commands and social proof — a quick one-page picker instead of reading the full index below.

To make your own plugin or skill discoverable, add a GitHub topic to your repo:

| Topic | For | Browse |
|-------|-----|--------|
| `gptme-plugin` | Python plugin packages | [↗](https://github.com/topics/gptme-plugin) |
| `gptme-skill` | SKILL.md skill bundles | [↗](https://github.com/topics/gptme-skill) |
| `gptme-mcp-server` | MCP servers for gptme | [↗](https://github.com/topics/gptme-mcp-server) |

```bash
gh repo edit owner/your-repo --add-topic gptme-plugin
```

## Dependencies

For a contributor checkout, start with Git, Python, and [pipx](https://pipx.pypa.io/stable/how-to/install-pipx.html)
installed. Individual packages may require a newer Python version than the workspace
root; uv can download a compatible interpreter. If you already have `uv` on your
PATH, skip the pipx steps.

```bash
# Required for scripts with uv run shebangs
pipx install uv
pipx ensurepath
# If ensurepath changed PATH, open a new terminal before continuing.

# Run workspace commands inside a checkout, not an empty agent directory.
git clone https://github.com/gptme/gptme-contrib.git
cd gptme-contrib

# Install all workspace packages and plugins into a local .venv.
uv sync --all-packages

# Verify a contributed CLI starts without configuring an API key.
uv run --no-sync gptodo --help
```

The full workspace includes large dependencies (for example, CPU PyTorch).
For just one capability, use its linked package or plugin README instead of
installing the entire workspace. Installing a plugin does not enable it in your
agent; follow that plugin's configuration instructions.

## Contributing

See [CONTRIBUTING.md](./CONTRIBUTING.md) for guidelines on contributing new tools, plugins, or lessons.

Plugins and packages here are community-contributed and may not be as mature or stable as core gptme functionality. They're a great place to experiment and share!

## License

MIT License - feel free to use and modify as you like!
