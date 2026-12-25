# gptme-wrapped

Your year with [gptme](https://gptme.org) on one page: conversations and hours, a calendar of the year, the busiest day, the longest task, the tools you used most, files changed, and what it cost with and without the cache. With a picture to post.

```sh
uvx --from "git+https://github.com/gptme/gptme-contrib#subdirectory=plugins/gptme-wrapped" gptme-wrapped
```

This writes `gptme-wrapped-2026.html` in the current directory and opens it. It needs [uv](https://docs.astral.sh/uv/) and no copy of this repository. In January it shows the year that just ended.

**Private:** the numbers are counted on your computer, and the page loads nothing from the network. It holds no text from conversations, no file names and no names of conversations or projects. The picture has totals only: no models and no money.

## Commands

```sh
gptme-wrapped                      # the page (same as `gptme-wrapped page`)
gptme-wrapped page 2025 -o me.html --no-open
gptme-wrapped report               # the same numbers as text
gptme-wrapped heatmap              # activity heatmap as text
gptme-wrapped stats                # all numbers as JSON
gptme-wrapped export -f csv        # json (default), csv or html
```

Each takes an optional `YEAR`. From a copy of the repository: `uv run --package gptme-wrapped gptme-wrapped`.

## How it counts

- **Which conversations:** all in gptme's logs directory, whatever they are called; test and eval conversations are left out, as in `gptme-util chats stats`. A message belongs to the year of its own timestamp, so a conversation over New Year counts in both years, each with its own messages.
- **Tokens:** input includes cached tokens, as in `gptme-util chats stats`. The cache share is cached input divided by all input.
- **Cost:** what gptme recorded with each request. A model without a recorded cost says "subscription", "local" or "cost unknown", never $0.
- **Without the cache:** from the prices in gptme's model list, only for models where those prices also explain the recorded cost (within a quarter). The page says how much of the cost that covers.
- **Hours:** the time between messages, leaving out pauses over 15 minutes. Conversations that ran at the same time add up.
- **Files changed:** different files that gptme's save, append, patch and morph tools wrote. Files changed by shell commands are not counted.

## Use inside gptme

Point gptme at the parent `plugins/` directory and enable the plugin by its directory name, in `gptme.toml` or `~/.config/gptme/config.toml`:

```toml
[plugins]
paths = ["/path/to/gptme-contrib/plugins"]
enabled = ["gptme-wrapped"]
```

This adds a `wrapped` tool whose functions the agent calls from Python blocks, so you can just ask "show me my gptme wrapped":

```python
print(wrapped_report())          # formatted report, current year
wrapped_stats(2025)              # dict of raw statistics
print(wrapped_heatmap())         # activity heatmap
print(wrapped_export(format="csv"))   # "json", "csv" or "html" (the page)
```

All four functions take an optional `year`.

## Development

```sh
# from the gptme-contrib repo root
uv run pytest plugins/gptme-wrapped/tests
```

## Related

- [gptme-wrapped skill](../../skills/gptme-wrapped/SKILL.md): how an agent makes the page, and the conversation storage format
- [gptme-usage](../../packages/gptme-usage/): cross-backend usage, cost and quota tracking
