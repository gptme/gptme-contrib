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
  the live `/api/sessions*` endpoints. Without `days` these leave out archived sessions, because
  reading every archive is slow on a large store; `?days=365` reads the archives of that period.

Design notes and roadmap: [DESIGN.md](./DESIGN.md) and
[gptme-contrib#382](https://github.com/gptme/gptme-contrib/issues/382).

## Install

Not published on PyPI. Install from the repository:

```bash
uv tool install "gptme-dashboard[serve] @ git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-dashboard"
```

Extras: `serve` (Flask + gptme-sessions and gptme-session-records), `sessions` (the same without Flask), `tasks` (gptodo).
Requires Python 3.10+.

## Quickstart

```bash
# Writes <workspace>/_site/index.html, data.json and detail pages (plus sitemap.xml and
# feed.xml when a base URL is known, e.g. auto-derived from a GitHub remote)
gptme-dashboard generate --workspace .

# Preview it
python3 -m http.server -d _site 8000

# Or the same page with live panels, at http://127.0.0.1:8042
gptme-dashboard serve --workspace .
```

Add `_site/` to the workspace's `.gitignore`, so that an agent that commits everything leaves it out.
A task file without readable YAML frontmatter is left out; the page and the command name it and say why.

`gptme-dashboard --workspace .` (no subcommand) is equivalent to `generate`.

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
- **Community plugins** from `docs/community_plugins.json` (or `community_plugins.json`
  at the workspace root), if present. Only its `entries` list is read; each entry has
  `name` (`owner/repo`), `type` (`plugin`, `skill` or `mcp-server`), `description`, `url`,
  `stars`, `language` and `topics`: `{"fetched_at": "...", "entries": [{...}]}`
- **Sessions** (only with `--sessions`)

## Deploying to GitHub Pages

**The site includes your journals and tasks, and a Pages site is normally public even when the
repository is private.** Look through `_site/` before you publish it.

Save this as `.github/workflows/dashboard.yml`, and in the repository's settings set
Pages → Source to **GitHub Actions**:

```yaml
name: Dashboard
on:
  push:
    branches: [master, main]
  workflow_dispatch:

permissions:
  contents: read

jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          submodules: true  # the shared lessons, skills and packages
      - uses: astral-sh/setup-uv@v4
      - run: >
          uvx --from "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-dashboard"
          gptme-dashboard generate --workspace . --output _site
      - uses: actions/upload-pages-artifact@v3
        with:
          path: _site

  deploy:
    needs: build
    runs-on: ubuntu-latest
    permissions:
      pages: write
      id-token: write
    environment:
      name: github-pages
      url: ${{ steps.deployment.outputs.page_url }}
    steps:
      - id: deployment
        uses: actions/deploy-pages@v5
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

## More

[REFERENCE.md](./REFERENCE.md) has the options of `generate`, several task stores, the live server's API and
the view of several agents, theming, embedding in another site, own templates, and the `codesize` and
`deadcode` reports.

## Development

```bash
uv run pytest packages/gptme-dashboard/tests/ -v
```
