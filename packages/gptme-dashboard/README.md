# gptme-dashboard

Turn a gptme agent workspace into a browsable website: a static HTML dashboard (GitHub
Pages-ready) plus a `data.json` export, and an optional live server with a JSON API for
monitoring sessions, tasks, journals and services.

**Status:** experimental, actively used. Works on any workspace following the
[gptme-agent-template](https://github.com/gptme/gptme-agent-template) layout; the live
services/schedule panels are Linux (`systemd --user`) first.

## Why / when to use it

An agent workspace accumulates lessons, skills, tasks, journals and summaries as plain files.
`gptme-dashboard` renders all of that into one page that humans can browse and link to, without
running anything on the server side. The design principle is **each agent owns its dashboard**:
the tool produces a self-contained static site you can host anywhere, and the gptme web UI can
link to it via `[agent.urls]` in `gptme.toml`.

It plugs into sibling packages when they are installed:

- [gptodo](../gptodo/README.md) — used to load `tasks/` with proper type coercion (falls back to
  plain frontmatter parsing when absent). Any task files with YAML frontmatter work.
- [gptme-sessions](../gptme-sessions/README.md) — powers the sessions snapshot (`--sessions`) and
  the live `/api/sessions*` endpoints.

Design notes and roadmap: [DESIGN.md](./DESIGN.md) and
[gptme-contrib#382](https://github.com/gptme/gptme-contrib/issues/382).

## Install

Not published on PyPI. Install from the repository:

```bash
# CLI only (static generation)
uv tool install "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-dashboard"

# From a clone of gptme-contrib (needed for the live server, since gptme-sessions
# is also a workspace package)
git clone https://github.com/gptme/gptme-contrib && cd gptme-contrib
uv pip install -e packages/gptme-sessions -e "packages/gptme-dashboard[serve]"
```

Extras: `serve` (Flask + gptme-sessions), `sessions` (gptme-sessions), `tasks` (gptodo).
Requires Python 3.10+.

## Quickstart

```bash
# Writes <workspace>/_site/index.html, data.json and detail pages (plus sitemap.xml and
# feed.xml when a base URL is known, e.g. auto-derived from a GitHub remote)
gptme-dashboard generate --workspace .

# Preview it
python3 -m http.server -d _site 8000
```

`gptme-dashboard --workspace .` (no subcommand) is equivalent to `generate`.

## `generate` options

| Option | Description |
|--------|-------------|
| `--workspace PATH` | Workspace root (default `.`) |
| `--output DIR` | Output directory (default `<workspace>/_site`) |
| `--cache-dir DIR` | Keep rendered Markdown in this folder, so that the next build only renders what changed (off by default). The pages are the same with and without it. Use one folder per site: entries a build does not use are deleted. Its content goes onto the pages as it is, so nobody else should be able to write to it |
| `--templates DIR` | Custom Jinja2 template directory (must provide every page template the generator loads: `index`, `guidance`, `task`, `tasks_index`, `journal`, `plugin`, `package` and `summary` `.html`; copy the bundled `templates/` dir as a starting point) |
| `--json` | Print the JSON data dump to stdout. Without `--output`, HTML generation is skipped |
| `--sessions / --no-sessions` | Include a snapshot of recent agent sessions (needs gptme-sessions; default off) |
| `--sessions-days N` | How many days back to scan for sessions (default 30) |
| `--base-url URL` | Base URL for `sitemap.xml` and Atom `feed.xml`. Auto-derived from the GitHub remote (`https://<owner>.github.io/<repo>/`); pass `-` to suppress both |
| `--include-terminal-tasks` | Include done/cancelled tasks in the index listing (their detail pages are always generated) |
| `--task-stores-from-env` | Opt into named stores from `GPTODO_TASKS_PATH` instead of workspace tasks (default off) |
| `--stylesheet FILE` | Host stylesheet, copied to `assets/host-N.css` and linked after the built-in one on every page (repeatable). See [Embedding](#embedding-in-another-dashboard) |
| `--header-file FILE` | Trusted HTML partial placed at the top of every page, e.g. the host's nav |
| `--page GLOB` | Hand-made pages to publish and list, in addition to `[dashboard] pages` (repeatable) |
| `--theme-key KEY` | `localStorage` key for the light/dark choice (default `gptme-dashboard-theme`) |

```bash
gptme-dashboard generate --workspace . --json | jq '.stats'
```

### Multiple task stores

By default, generation reads only `<workspace>/tasks`, regardless of the shell's
`GPTODO_TASKS_PATH`. To render an overlay, explicitly opt in:

```bash
GPTODO_TASKS_PATH='work=~/work/tasks:personal=~/notes/tasks' gptme-dashboard generate --workspace . --task-stores-from-env
```

This includes **all configured stores**, potentially private tasks outside the workspace.
Check the selected stores before publishing the output. `GPTODO_TASKS_DIR` suppresses the
named overlay; the dashboard then keeps its usual workspace-local single-store layout.

The tasks index offers a store filter (`?store=work`), and detail pages use
`tasks/<store>/<id>.html`. Store names must use ASCII letters, digits, `_`, `-` or
`.` (not `.`, `..`, a trailing `.`, the reserved listing name `index.html`,
or a Win32 device stem such as `CON`/`NUL`/`COM0`–`COM9`/`LPT0`–`LPT9`,
case-insensitive, including with an extension like `nul.x`), so they are
safe as both URL and filesystem components.
Names that differ only by case are also rejected: `tasks/<store>/` would
collide on APFS and NTFS. Names that end in `.` are rejected because Win32
strips trailing dots, so `work.` and `work` are the same directory on NTFS.
All configured names are validated before scanning, even for empty or missing
directories; invalid configuration produces a CLI usage error rather than a
traceback.
Task ids in the same store that differ only by case (`Deploy` and `deploy`)
or by Unicode normalization (NFC vs NFD `café`) are rejected at generation
time: they would write pages that are the same file on APFS and NTFS.
Rename one id to proceed. A `Deploy` in `work` and a `deploy` in `personal`
still generate as separate pages.
Plain dependencies resolve only in their owning store;
use `store:id` for cross-store dependencies. Named-store dependencies link only to
emitted task pages; archive source-link fallback remains single-store-only, including
when a named store points at the workspace tasks directory. This avoids applying the
workspace's archive map to the wrong store.
In the named overlay, external stores have no workspace-repository
source URL: their GitHub source link is omitted and body links are left as authored,
not rewritten into fabricated workspace URLs. Stores inside nested repositories or
submodules also omit parent-repository source links. Other workspace-local stores retain
source links. Default single-store generation preserves its legacy logical
`tasks/<file>.md` source paths, including when `tasks/` is a symlink or submodule.
Python callers opt in with `task_stores_from_env=True` on `generate`, `generate_json`,
`collect_workspace_data` or `scan_tasks`.

## What it shows

Scanned from the workspace (and from nested git submodules that have gptme-like structure —
`lessons/`, `skills/`, `packages/` or `plugins/` — tagged with a **Source** label):

- **Guidance** — lessons (`lessons/`) and skills (`skills/*/SKILL.md`) in one filterable table,
  each with a rendered detail page
- **Plugins** (`plugins/`, enabled status from `gptme.toml`) and **Packages**
  (`packages/*/pyproject.toml`)
- **Tasks** (`tasks/*.md`) with state, priority, tags, age and detail pages
- **Journals** (`journal/`) and **Summaries** (`knowledge/summaries/{daily,weekly,monthly}/`)
- **README** of the workspace, rendered as an About section
- **KPIs** when present: reads `state/sessions/session-records.jsonl`,
  `state/lesson-thompson/loo-results.json` and `state/weekly-goals.yaml`
- **Community plugins** from `docs/community_plugins.json`, if present
- **Sessions** (only with `--sessions`)

## Live server

```bash
gptme-dashboard serve --workspace .                     # http://127.0.0.1:8042
gptme-dashboard serve --workspace . --host 0.0.0.0 --port 9000
```

`serve` regenerates the static site on start, then serves it alongside a JSON API. The page
detects the API and shows live panels; static deployments are unaffected.

| Endpoint | Description |
|----------|-------------|
| `GET /api/status` | Agent name, workspace name, `[agent.urls]` |
| `GET /api/sessions/stats[?days=N]` | Aggregated session statistics |
| `GET /api/sessions` | Recent sessions; `limit` (≤200), `offset`, `days`, `model`, `harness`, `outcome` |
| `GET /api/activity[?days=N]` | Daily session counts (7–730 days, default 365) |
| `GET /api/journals[?limit=N]` | Recent journal entries (default 30) |
| `GET /api/tasks[?state=X&limit=N]` | Tasks (default limit 100) |
| `GET /api/summaries[?type=daily\|weekly\|monthly&limit=N]` | Summaries |
| `GET /api/search?q=...[&type=...&limit=N]` | Full-text search over lessons, skills, tasks, journals, summaries, packages, plugins |
| `GET /api/services` | `systemd --user` / launchd services whose name contains `gptme` or the agent name |
| `GET /api/services/health` | Uptime, memory, restart count, recent errors per service (Linux) |
| `GET /api/services/logs?service=NAME` | Recent journal lines; `since` (`1h`/`6h`/`24h`/`7d`), `lines` (≤500), `priority` |
| `GET /api/schedule` | `systemd --user` timers for the same services (Linux) |
| `POST /api/services/<name>/restart` | Restart a matching service — loopback only, requires the `X-Restart-Token` header |

The restart token comes from `GPTME_DASHBOARD_RESTART_TOKEN`, else `[dashboard] restart_token` in
`gptme.toml` (both must be ≥32 chars), else a random token logged at startup.

### Org view (multiple agents)

Pass `--org org.toml` to aggregate several agents' live APIs at `/org` and `/api/org`:

```toml
[[agents]]
name = "alice"
api  = "https://alice.example.com:8042"

[[agents]]
name = "bob"
api  = "https://bob.example.com:8042"
```

## Configuration

Named links in `gptme.toml` appear in the dashboard header (any `http`/`https` URL):

```toml
[agent.urls]
dashboard = "https://example.github.io/my-agent/"
repo      = "https://github.com/example/my-agent"
```

The auto-detected GitHub remote is always shown alongside these.

The **Core Files** section lists the `[prompt] files` of `gptme.toml` and leads with the
README's first paragraph. Short excerpts of the other core files are opt-in, because core
files are often private notes that a published site should not quote:

```toml
[dashboard]
core_file_excerpts = true   # one-line excerpt per core file (files outside the workspace are skipped)
```

## Look and theming

Every page links one stylesheet, `assets/dashboard.css` (copied from
`src/gptme_dashboard/static/`). It is dense by design (13px type, compact rows, monospace
for dates, ids and counts) and follows the system light/dark preference. The theme button in
the top bar stores an explicit choice in `localStorage` and sets `data-theme="light|dark"` on
`<html>` before first paint, so there is no flash.

The colours are CSS custom properties, which form the theming surface: a stylesheet that
loads after `dashboard.css` and overrides `--bg`, `--surface`, `--border`, `--text`,
`--text-dim`, `--accent`, `--accent-dim`, `--code-bg`, `--green`, `--red`, `--orange`,
`--purple` or `--cyan` restyles every page. Type and spacing are tokens too (`--font`,
`--mono`, `--fs`, `--fs-sm`, `--sp-1` … `--sp-5`, `--page-width`).

## Embedding in another dashboard

A host dashboard that serves the generated site under one of its own paths (for example
`/workspace/`) can make it look native without post-processing the HTML. Every link in the
output is relative, so any mount point works.

```bash
gptme-dashboard generate --workspace ~/notes --output /srv/site/notes \
  --stylesheet host-theme.css \
  --header-file host-nav.html \
  --theme-key host-theme
```

- **`--stylesheet`** loads after `dashboard.css`. Overriding the colour tokens (see
  [Look and theming](#look-and-theming)) restyles every page; a host can repeat its own light
  and dark palettes there.
- **`--header-file`** is emitted verbatim in a `.host-header` bar above the dashboard's own
  top bar on every page: the host's nav, or a marker comment its server replaces per request.
- **`--theme-key`**: the dashboard stores the light/dark choice in `localStorage` under this
  key and applies it before first paint. A host on the same origin that uses the same key and
  the same `data-theme="light|dark"` attribute shares one choice with the site.
- **Extra pages**: hand-made HTML pages in the workspace can be published with the site and
  listed in a **Pages** section at the top of the overview:

  ```toml
  [dashboard]
  pages = ["site/*.html", "site/img/*"]   # globs, relative to the workspace
  ```

  A host can pass the same globs as `--page GLOB` (repeatable) instead, without a
  `gptme.toml` in the workspace. Matches are copied to the same relative path in the output, so their own relative links
  keep working. Only `.html` matches are listed (title from `<title>` or the first `<h1>`,
  description from `<meta name="description">`). Matches outside the workspace and paths that
  the generator writes itself (`index.html`, `tasks/`, `lessons/`, `assets/`, …) are skipped
  with a warning.
- **`data.json`** is the stable contract for a host that renders its own view. It carries a
  `schema_version` (currently `1`) that is bumped only when a key is removed or changes meaning.

The live `serve` panels call `/api/*` on the site's origin; under a host that does not proxy
those, the page stays in its static mode.

## Custom templates

`--templates DIR` replaces the bundled templates (`src/gptme_dashboard/templates/`). `index.html`
receives every top-level key of the JSON dump — `workspace_name`, `gh_repo_url`, `agent_urls`,
`readme`, `guidance`, `lessons`, `skills`, `plugins`, `packages`, `tasks` (non-terminal unless
`--include-terminal-tasks`), `journals`, `summaries`, `sessions`, `stats`, `lesson_categories`,
`kpi`, `community_plugins`, `core_files`, `submodules`, `sources` — plus `readme_html` and
`feed_url`. Run `generate --json` to see the exact shape for your workspace.

## Deploying to GitHub Pages

```yaml
- name: Build dashboard
  run: gptme-dashboard generate --workspace . --output _site
- name: Upload Pages artifact
  uses: actions/upload-pages-artifact@v3
  with:
    path: _site
```

gptme-contrib deploys its own dashboard this way; see
[`.github/workflows/dashboard.yml`](../../.github/workflows/dashboard.yml) for a complete workflow.

## Development

```bash
uv run pytest packages/gptme-dashboard/tests/ -v
```

## `codesize` — where code is hard to review

A repo-agnostic size report, meant to be the shared tool behind gptme's
[arewetiny](https://gptme.org/docs/arewetiny.html) page, the gptme-contrib
dashboard, and an agent workspace's own code-shape review.

```bash
# markdown (default) — leads with the largest source files
gptme-dashboard codesize --repo .

# machine-readable, for a dashboard section or CI artifact
gptme-dashboard codesize --repo . --code-only --json

# monolith with internal areas: map path prefixes to groups
gptme-dashboard codesize --repo ../gptme --groups ../gptme/codesize-groups.json
```

What it reports, in priority order:

1. **largest source files** — a 3,000-line module is a review problem regardless of
   repo size;
2. **files over thresholds** (default 1,500 and 3,000 lines);
3. **hotspots** — size × change frequency over a 90-day window: big *and* churning;
4. **lines per group**, split into source and tests with a test ratio;
5. **weekly trend** sampled from git history, so growth is visible without stored state.

The profile is detected from the layout, first match wins: `brain`
(`tasks/` + `lessons/` + `journal/`, grouped by top-level surface), `metarepo`
(two or more submodules, grouped by submodule), `monorepo` (by `packages/*`) and
`monolith` (by top-level directory). Override the grouping with
`--groups file.json` or a `codesize-groups.json` in the repo root.

In a git repository only tracked files are counted (`pnpm-lock.yaml` excluded). Submodule contents are
counted for a `metarepo` only (including churn and trend). The current numbers
read what is checked out, while the trend reads the pinned commits; a submodule
that is missing or off its pin is reported as a warning.

It only reads: nothing is deleted or rewritten. Use it to decide what to split,
upstream or drop.

## `deadcode` — unused-function candidates

```bash
pip install 'gptme-dashboard[deadcode]'
gptme-dashboard deadcode --repo .
gptme-dashboard deadcode --repo . --json scripts packages tests ':(exclude)packages/archive'
```

Scans the tracked Python selected by the git pathspecs together with Vulture, so
test and cross-module callers suppress candidates; test files are never reported.
Vulture gives an unreferenced function 60% confidence: a candidate is a static
non-reference, not proof of dead code. Framework callbacks are counted under
`skipped` instead of listed: dunders, decorated functions (routes, MCP tools,
registries) and methods of classes that inherit a base not defined in the scanned
tree (`do_GET`, `visit_*`, plugin hooks). Submodules, symlinked packages,
external/plugin callers and dynamically built names are outside coverage.
Verify callers before deleting anything.

### Code size on the dashboard

```bash
make --no-print-directory ci-list-packages-json > /tmp/ci-packages.json
gptme-dashboard generate --workspace . --codesize --ci-packages /tmp/ci-packages.json
```

The Code size section leads with large files, then shows package size and growth,
declared dependents, last commit, and package test matrix membership. Counts
use physical lines in tracked code files. The published dashboard has no agent
checkouts. For a private review, pass `--dependent-repo PATH` for each agent
checkout you want to count. Checkout counts use declared Python dependencies
and extras. Review command-line consumers and dynamic imports before acting on
a removal flag. See [the shared report tracking issue](https://github.com/gptme/gptme/issues/5291).
