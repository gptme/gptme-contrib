# gptme-hooks-examples — template plugin for writing gptme lifecycle hooks

A minimal, copyable gptme plugin that registers hooks at session start, before
tool execution, and after each turn. Use it as a starting point for your own
hook plugin (guardrails, logging/analytics, context injection, ...).

**Status:** example / template. Not meant to be enabled in day-to-day use — it
posts a system message on every hook it handles.

## What it shows

- Plugin layout with a `hooks/` package and a `register()` function
- Registering hooks with `register_hook(name, hook_type, func, priority)`
- Yielding `Message`s from a hook
- Priorities (higher runs first)

For real-world hook plugins in this repo, see
[gptme-action-receipts](../gptme-action-receipts/README.md) (`TOOL_EXECUTE_PRE`
audit + gate) and
[gptme-headroom-compressor](../gptme-headroom-compressor/README.md)
(`GENERATION_PRE` context rewriting).

## Layout

```text
gptme-hooks-examples/
├── pyproject.toml
├── src/gptme_example_hooks/
│   ├── __init__.py
│   └── hooks/
│       ├── __init__.py          # re-exports register()
│       └── example_hooks.py     # hook functions + register()
└── tests/test_example_hooks.py
```

## Try it

The package has no entry point; load it as a folder plugin. Point
`[plugins] paths` at **this plugin's directory** (gptme then finds
`src/gptme_example_hooks/hooks/` and calls its `register()`):

```toml
# gptme.toml or ~/.config/gptme/config.toml
[plugins]
paths = ["path/to/gptme-contrib/plugins/gptme-hooks-examples"]
enabled = ["gptme_example_hooks"]   # only needed if you use an allowlist
```

Pointing `paths` at the parent `plugins/` directory is not enough for hook
plugins: src-layout plugins found that way only contribute tools.

## Writing a hook

```python
from gptme.hooks import HookType, register_hook
from gptme.message import Message


def session_start_hook(logdir, workspace, initial_msgs):
    yield Message("system", f"Plugin loaded in {workspace}")


def warn_rm_rf(data):  # TOOL_EXECUTE_PRE: data is a ToolExecutePreData
    tool_use = data.tool_use
    # preview_content, not content: tool-format calls (@shell(id): {...}) carry
    # the command in kwargs and have no content.
    if tool_use and tool_use.tool == "shell" and "rm -rf" in (tool_use.preview_content or ""):
        yield Message("system", "Warning: destructive command about to run")


def register():
    register_hook("my_plugin.session_start", HookType.SESSION_START,
                  session_start_hook, priority=100)
    register_hook("my_plugin.warn_rm_rf", HookType.TOOL_EXECUTE_PRE,
                  warn_rm_rf, priority=10)
```

Hooks are generators; a hook that only observes can `return` without yielding.
Yielded `Message`s are added to the conversation. `StopPropagation()` (no
arguments) stops lower-priority hooks of the same type; it does **not** cancel
the tool call itself. Don't yield it from a `TOOL_EXECUTE_PRE` hook: it also
skips lower-priority policy hooks there, such as the action-receipts scope gate
(priority -50), so the call runs with no receipt and no scope check. To deny execution from a `TOOL_EXECUTE_PRE` hook, call
`data.deny(reason)` on current gptme master (this API is not available in the
0.35.1 release). Interactive confirmation goes through `TOOL_CONFIRM` hooks
returning a `ConfirmationResult`.

## Hook signatures

| Hook type(s) | Called with |
|--------------|-------------|
| `SESSION_START` | `(logdir, workspace, initial_msgs)` |
| `SESSION_END`, `STEP_PRE`, `TURN_POST` | `(manager)` — a `LogManager` |
| `TOOL_EXECUTE_PRE` / `TOOL_EXECUTE_POST` | `(data)` — `ToolExecutePreData` / `ToolExecutePostData` with `.log`, `.workspace`, `.tool_use` (and `.result_msgs` for post) |
| `GENERATION_PRE` | `(messages, **kwargs)` — kwargs include `workspace`, `model` |
| `GENERATION_POST` | `(message, **kwargs)` |
| `CACHE_INVALIDATED` | `(manager, reason, tokens_before, tokens_after)` |

All hook types (`gptme.hooks.HookType`): `STEP_PRE`, `STEP_POST`,
`TURN_PRE`, `TURN_POST`, `TOOL_EXECUTE_PRE`, `TOOL_EXECUTE_POST`,
`FILE_SAVE_PRE`, `FILE_SAVE_POST`, `FILE_PATCH_PRE`, `FILE_PATCH_POST`,
`SESSION_START`, `SESSION_END`, `GENERATION_PRE`, `GENERATION_POST`,
`GENERATION_CHUNK`, `LOOP_CONTINUE`, `CWD_CHANGED`, `CACHE_INVALIDATED`,
`TOOL_CONFIRM`, `ELICIT`, `TURN_BLOCKED`. The authoritative signatures are the
Protocol classes in [`gptme/hooks/types.py`](https://github.com/gptme/gptme/blob/master/gptme/hooks/types.py).

`MESSAGE_TRANSFORM`, `TOOL_TRANSFORM` and `GENERATION_INTERRUPT` were removed
on gptme master (gptme/gptme#6361) because nothing ever dispatched them.
Registering one now logs a warning and skips the hook; see the
[migration notes](https://gptme.org/docs/hooks.html#unfired-hook-types).

## Making your own

1. Copy this directory and rename the package (`gptme_example_hooks` →
   `gptme_your_plugin`) and the project name in `pyproject.toml`.
2. Put hook functions in `src/<package>/hooks/*.py` and register them in
   `register()`.
3. Optionally make it pip-installable as a unified plugin by exporting a
   `GptmePlugin(name=..., register_hooks=register)` and adding a
   `[project.entry-points."gptme.plugins"]` entry, as
   [gptme-action-receipts](../gptme-action-receipts/) does.

## Resources

- [gptme hooks docs](https://gptme.org/docs/hooks.html)
- [gptme plugin docs](https://gptme.org/docs/plugins.html)

## License

MIT
