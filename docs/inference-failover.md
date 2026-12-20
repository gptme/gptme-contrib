# A backup for an expired login

Keep the normal work, quota and session gates. This separate decision runs only
when a requested Claude session exits before work begins. It never schedules a
session, changes a login or tries to spend surplus quota.

## New workspace or upgrade

Use the pinned contrib checkout. For an existing workspace, update its gitlink
through the usual review process. Check that the checkout includes
`scripts/inference_failover.py` and refresh the runner environment from that
same revision. Run these commands from the contrib checkout.

```sh
uv sync --frozen --package gptme-runloops
.venv/bin/python scripts/check-inference-failover.py
```

The check uses a disposable home, synthetic login errors and an executable stub.
It needs no account. A missing binary, unexpected model, rate limit or prior
assistant turn must produce no selection. Run it before enabling any new route.
The runloops install includes the block registry. If you manage local path
dependencies yourself, include `packages/gptme-block-registry` from the same
revision. Expired and unrelated blocks must leave the route available.

## Wiring

Add a separate lane to the existing version 1 harness-quota.toml. Replace the
example model with the one authorized by the operator.

```toml
[lanes.auth_backup]
arm = "gptme:example/test"
scope = "lights-on"
```

Keep a private stream-json log and separate stderr for the primary process.
Record its failure first. Call the check below once, under the original lock,
only if the operator enabled this backup. The model argument is an independent
allowlist from the service environment. Never evaluate the output as shell code.

```sh
"$contrib/.venv/bin/python" "$contrib/scripts/inference_failover.py" \
    --stream "$stream" --stderr "$err" --exit-code "$rc" \
    --config "$workspace/config/harness-quota.toml" --workspace "$workspace" \
    --model "$approved_model"
```

The workspace root selects the same `state/backend-quota/` block registry as
normal sessions. A live block closes the route even for an approved model.

Require exit zero **and** the expected model on stdout. Without `--config` the
command only classifies the failure and prints nothing. Use a short, restricted
prompt and the caller's own timeout, permissions and cost controls. A scope
label does not enforce permissions. Record a separate session with
`trigger=auth_failover`. Keep the primary alert on
`fleet_vitals.inference_status_from_path(..., primary_only=True)`. The same switch works for lines or parsed records. Shell callers use
`fleet_vitals.py inference --records PATH --primary-only`. The self-outage
checker always ignores backup attempts when opening and closing login incidents.
Idle probes check only the primary. The next eligible session starts with the primary again.

Use provider-qualified gptme models. For `openrouter/...`, pass
`--openrouter-context shared` for the bare shared key or the name of the
single dedicated context actually used by the launcher. Both its limit and
the account credit block apply. Never pass a credential. A launcher that
cannot bind a single key should leave this route disabled.

For a second subscription, set the lane's arm to its actual harness and model,
attach its own usage pool with rank, usage cache and max_width, and supply
`--backend claude-code --pool NAME`. A missing or stale reading, zero width or
mismatched pool closes the route. The caller must bind the named pool to an
already authorized profile and acquire its session slot. No credentials or
profile paths are distributed. Use ordinary lane selection for load sharing.

For example, replace the API lane above with this lane and pool. Use the
backup account's own absolute cache path. Refresh it separately with the
account's normal usage collector. An implicit cache or a usage command in
this pool is rejected during auth recovery.

```toml
[pools.reserve]
rank = 1
max_width = 1
usage_cache = "/path/to/reserve-usage.json"
usage_max_age_s = 1800

[lanes.auth_backup]
arm = "claude-code:claude-opus-5-5"
pool = "reserve"
scope = "lights-on"
```

With this example, use `--backend claude-code --pool reserve --model claude-opus-5-5`.
The caller still owns the profile mapping. Do a dry run with a local sink and
confirm that a backup success leaves the primary warning open before enabling it.
