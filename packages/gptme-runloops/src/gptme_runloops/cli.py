"""Command-line interface for run loops."""

import os
import re
import subprocess
import sys
from pathlib import Path

import click

from gptme_runloops.autonomous import AutonomousRun
from gptme_runloops.email import EmailRun
from gptme_runloops.pr_review.core_compat import artifact_json
from gptme_runloops.pr_review.schema import MergeSafety
from gptme_runloops.project_monitoring import ProjectMonitoringRun
from gptme_runloops.team import TeamRun
from gptme_runloops.utils.executor import get_executor, list_backends


@click.group()
def main():
    """Run loop framework for autonomous AI agent operation."""
    pass


def _backend_option(f=None, *, default: str = "gptme", note: str | None = None):
    """Shared --backend option for all commands."""
    backends = list_backends()
    help_text = f"Execution backend (available: {', '.join(backends)})"
    if note:
        help_text = f"{help_text}. {note}"

    option = click.option(
        "--backend",
        default=default,
        type=click.Choice(backends),
        help=help_text,
    )
    return option(f) if f is not None else option


@main.command()
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path.cwd(),
    help="Workspace directory (default: current directory)",
)
@click.option(
    "--model",
    default=None,
    help="Model override (e.g. 'openai-subscription/gpt-5.3-codex')",
)
@click.option(
    "--tool-format",
    default=None,
    type=click.Choice(["markdown", "xml", "tool"]),
    help="Tool format override",
)
@_backend_option
def autonomous(
    workspace: Path, model: str | None, tool_format: str | None, backend: str
):
    """Run autonomous operation loop."""
    executor = get_executor(backend)
    run = AutonomousRun(
        workspace, model=model, tool_format=tool_format, executor=executor
    )
    exit_code = run.run()
    sys.exit(exit_code)


@main.command()
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path.cwd(),
    help="Workspace directory (default: current directory)",
)
@click.option(
    "--model",
    default=None,
    help="Model override (e.g. 'openai-subscription/gpt-5.3-codex')",
)
@click.option(
    "--tool-format",
    default=None,
    type=click.Choice(["markdown", "xml", "tool"]),
    help="Tool format override",
)
@_backend_option
def email(workspace: Path, model: str | None, tool_format: str | None, backend: str):
    """Run email processing loop."""
    executor = get_executor(backend)
    run = EmailRun(workspace, model=model, tool_format=tool_format, executor=executor)
    exit_code = run.run()
    sys.exit(exit_code)


@main.command()
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path.cwd(),
    help="Workspace directory (default: current directory)",
)
@click.option(
    "--tools",
    default=None,
    help="Override coordinator tools (default: gptodo,save,append,...)",
)
@click.option(
    "--model",
    default=None,
    help="Model override (e.g. 'openai-subscription/gpt-5.3-codex')",
)
@click.option(
    "--tool-format",
    default=None,
    type=click.Choice(["markdown", "xml", "tool"]),
    help="Tool format override",
)
@_backend_option
def team(
    workspace: Path,
    tools: str | None,
    model: str | None,
    tool_format: str | None,
    backend: str,
):
    """Run autonomous team coordination loop.

    The coordinator agent runs with restricted tools and delegates
    all work to subagents via gptodo. Inspired by Claude Code Agent Teams.
    """
    executor = get_executor(backend)
    run = TeamRun(
        workspace,
        tools=tools,
        model=model,
        tool_format=tool_format,
        executor=executor,
    )
    exit_code = run.run()
    sys.exit(exit_code)


@main.command()
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path.cwd(),
    help="Workspace directory (default: current directory)",
)
@click.option(
    "--org",
    "orgs",
    multiple=True,
    help="GitHub organization(s) to monitor (can be specified multiple times)",
)
@click.option(
    "--repo",
    "repos",
    multiple=True,
    help="Specific repository to monitor in owner/repo format (can be specified multiple times)",
)
@click.option(
    "--author",
    default=os.environ.get("GITHUB_AUTHOR", ""),
    help="GitHub username for filtering (default: $GITHUB_AUTHOR env var)",
)
@click.option(
    "--agent-name",
    default=os.environ.get("AGENT_NAME", "Agent"),
    help="Agent name for prompts (default: $AGENT_NAME env var or 'Agent')",
)
@click.option(
    "--model",
    default=None,
    help="Model override (e.g. 'openai-subscription/gpt-5.3-codex')",
)
@click.option(
    "--tool-format",
    default=None,
    type=click.Choice(["markdown", "xml", "tool"]),
    help="Tool format override",
)
@_backend_option(
    default="claude-code",
    note=(
        "Monitoring defaults to claude-code because gptme+slow-models is "
        "100% NOOP on monitoring (82/82 sessions over 3 days — produces "
        "analysis but zero concrete actions)"
    ),
)
def monitoring(
    workspace: Path,
    orgs: tuple[str, ...],
    repos: tuple[str, ...],
    author: str,
    agent_name: str,
    model: str | None,
    tool_format: str | None,
    backend: str,
):
    """Run project monitoring loop.

    Monitoring defaults to claude-code (not gptme) because the gptme
    harness with slower/larger models historically produced 100% NOOP
    sessions — verbose analysis output with zero commits or tool actions.
    gptme remains available as an explicit --backend gptme override for
    testing or quota-diversion scenarios.
    """
    executor = get_executor(backend)
    run = ProjectMonitoringRun(
        workspace,
        target_orgs=list(orgs) if orgs else None,
        target_repos=list(repos) if repos else None,
        author=author,
        agent_name=agent_name,
        model=model,
        tool_format=tool_format,
        executor=executor,
    )
    exit_code = run.run()
    sys.exit(exit_code)


@main.command("run-item")
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    required=True,
    help="Agent workspace repo root",
)
@click.option(
    "--work-file",
    type=click.Path(path_type=Path),
    default=None,
    help="Grouped-item JSONL work file (default: $PM_WORK_FILE)",
)
@click.option(
    "--backend",
    default=None,
    help="Session backend, passed to the runner verbatim (default: "
    "$AGENT_BACKEND, legacy $BOB_BACKEND). "
    "Routing stays in the dispatcher — run-item never re-routes.",
)
@click.option(
    "--model",
    default=None,
    help="Model override (default: $AGENT_SELECTED_MODEL, legacy "
    "$BOB_SELECTED_MODEL; empty = backend default)",
)
@click.option(
    "--lane",
    default=None,
    help="Dispatch lane for ledger correlation (default: $PM_LANE, else mixed)",
)
@click.option(
    "--dispatch-id",
    default=None,
    help="Dispatch/unit id for ledger correlation (default: $PM_DISPATCH_ID)",
)
@click.option(
    "--slot-key",
    default=None,
    help="Slot key — selects the per-slot lockfile (default: $PM_SLOT_KEY)",
)
@click.option(
    "--author",
    default=None,
    help="GitHub author login (default: $GITHUB_AUTHOR)",
)
@click.option(
    "--agent-name",
    default=None,
    help="Agent display name for prompts (default: $AGENT_NAME)",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Policy TOML (default: <workspace>/config/pm-run-item.toml if present)",
)
@click.option(
    "--claim-mode",
    type=click.Choice(["acquire", "preheld", "none"]),
    default="acquire",
    help="Coordination-claim handling (preheld is reserved for the "
    "dispatcher-held-claim migration step)",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Resolve decisions + render prompts + print the ExecutionPlan JSON; "
    "execute nothing (read-only gate/status probes still run)",
)
def run_item_cmd(
    workspace: Path,
    work_file: Path | None,
    backend: str | None,
    model: str | None,
    lane: str | None,
    dispatch_id: str | None,
    slot_key: str | None,
    author: str | None,
    agent_name: str | None,
    config_path: Path | None,
    claim_mode: str,
    dry_run: bool,
):
    """Execute ONE PM work-file end-to-end (the uniform executor surface).

    Reads a grouped work item (the slot JSONL shape pm_dispatch emits),
    resolves the action via the merge-lifecycle decisions, renders the
    prompt via the prompt templates, executes the session via the runner
    (run.sh), and records outcomes via worker_records — one uniform call
    replacing the PM_DETACHED bash re-exec path.
    """
    import logging
    import signal

    from gptme_runloops.run_item import (
        RunnerEnvContractError,
        build_execution_plan,
        run_work_file,
    )
    from gptme_runloops.run_item_config import assemble_hooks, load_run_item_config

    # Progress lines (the bash-echo mirror) go to stderr so --dry-run stdout
    # stays pure ExecutionPlan JSON; under a slot unit both streams hit the
    # journal.
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    run_item_logger = logging.getLogger("gptme_runloops.run_item")
    run_item_logger.addHandler(handler)
    run_item_logger.setLevel(logging.INFO)

    # EXIT-trap parity: systemd RuntimeMaxSec sends SIGTERM; convert it to
    # SystemExit so try/finally (claim abandon, lock release, record write
    # cleanup) still runs on timeout-killed slots.
    def _sigterm(_signum, _frame):  # pragma: no cover - signal path
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, _sigterm)

    work_file = work_file or (
        Path(os.environ["PM_WORK_FILE"]) if os.environ.get("PM_WORK_FILE") else None
    )
    if work_file is None:
        raise click.UsageError("--work-file is required (or set $PM_WORK_FILE)")
    # The neutral AGENT_* spelling is canonical; BOB_* stays as the working
    # legacy alias for Bob's launcher. The launcher dual-writes both, so
    # preferring the neutral name cannot resolve an inherited stale value.
    # Presence-based (not truthiness): an explicitly-set AGENT_* value — even
    # empty — must win over a stale BOB_* inherited from the parent env.
    if backend is None:
        neutral = os.environ.get("AGENT_BACKEND")
        backend = neutral if neutral is not None else os.environ.get("BOB_BACKEND", "")
    if not backend:
        raise click.UsageError(
            "--backend is required (or set $AGENT_BACKEND; "
            "$BOB_BACKEND is a legacy alias)"
        )
    if model is None:
        neutral_model = os.environ.get("AGENT_SELECTED_MODEL")
        model = (
            neutral_model
            if neutral_model is not None
            else os.environ.get("BOB_SELECTED_MODEL", "")
        )
    lane = lane or os.environ.get("PM_LANE", "mixed")
    dispatch_id = dispatch_id or os.environ.get("PM_DISPATCH_ID", "")
    slot_key = slot_key or os.environ.get("PM_SLOT_KEY", "")

    overrides: dict[str, str] = {}
    if author or os.environ.get("GITHUB_AUTHOR"):
        overrides["author"] = author or os.environ.get("GITHUB_AUTHOR", "")
    if agent_name or os.environ.get("AGENT_NAME"):
        overrides["agent_name"] = agent_name or os.environ.get("AGENT_NAME", "")

    config, raw = load_run_item_config(workspace, config_path, **overrides)
    hooks = assemble_hooks(config, raw)

    if dry_run:
        try:
            plan = build_execution_plan(
                work_file,
                config,
                hooks,
                backend=backend,
                model=model,
                lane=lane,
                dispatch_id=dispatch_id,
                slot_key=slot_key,
                claim_mode=claim_mode,
            )
        except RunnerEnvContractError as exc:
            # Same fail-closed exit as a real run, without a traceback.
            click.echo(f"ERROR: {exc}", err=True)
            sys.exit(78)
        click.echo(plan.to_json())
        sys.exit(0)

    exit_code = run_work_file(
        work_file,
        config,
        hooks,
        backend=backend,
        model=model,
        lane=lane,
        dispatch_id=dispatch_id,
        slot_key=slot_key,
        claim_mode=claim_mode,
    )
    sys.exit(exit_code)


@main.command()
@click.option(
    "--checkout",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path.cwd,
    help="Repository root to review (default: current directory)",
)
@click.option(
    "--working-tree",
    is_flag=True,
    default=False,
    help="Review the current working-tree diff (git diff HEAD). "
    "No PR or forge access needed.",
)
@click.option(
    "--base",
    "base_sha",
    default=None,
    help="Base commit SHA for a local range review (requires --head).",
)
@click.option(
    "--head",
    "head_sha",
    default=None,
    help="Head commit SHA for a local range review (requires --base).",
)
@click.option(
    "--output",
    "output_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write ReviewArtifact JSON to this path (default: print to stdout).",
)
@click.option(
    "--model",
    default=None,
    help="gptme model spec (e.g. 'anthropic/claude-sonnet-4-6'). "
    "Defaults to gptme's configured model.",
)
def review(
    checkout: Path,
    working_tree: bool,
    base_sha: str | None,
    head_sha: str | None,
    output_path: Path | None,
    model: str | None,
) -> None:
    """Review a local diff and emit a ReviewArtifact JSON.

    Phase 1: local-only, no forge API calls, artifact-only output.

    Examples:

      # Review uncommitted working-tree changes (in-session, before a PR):
      gptme-runloops review --working-tree

      # Review a specific commit range:
      gptme-runloops review --base abc123 --head def456

      # Write the artifact to a file:
      gptme-runloops review --working-tree --output /tmp/review.json

      # Use a specific model:
      gptme-runloops review --working-tree --model anthropic/claude-sonnet-4-6
    """

    from gptme_runloops.pr_review.reviewer import resolve_local_target, run_review

    if not working_tree and not (base_sha and head_sha):
        raise click.UsageError(
            "Specify --working-tree or both --base <SHA> and --head <SHA>."
        )
    if working_tree and (base_sha or head_sha):
        raise click.UsageError(
            "--working-tree is mutually exclusive with --base / --head."
        )

    try:
        target, diff = resolve_local_target(
            checkout,
            working_tree=working_tree,
            base_sha=base_sha,
            head_sha=head_sha,
        )
    except subprocess.CalledProcessError as exc:
        raise click.ClickException(f"git command failed: {exc.stderr.strip()}") from exc

    if not diff.strip():
        click.echo("No changes to review.", err=True)
        sys.exit(0)

    click.echo(f"Reviewing {target.description} …", err=True)

    try:
        artifact = run_review(
            checkout,
            target,
            diff,
            model=model,
            output_path=output_path,
        )
    except (RuntimeError, TypeError, ValueError) as exc:
        raise click.ClickException(f"Invalid review response: {exc}") from exc

    if output_path:
        click.echo(f"Artifact written to {output_path}", err=True)
    else:
        click.echo(artifact_json(artifact))

    # Summary to stderr
    n = len(artifact.findings)
    click.echo(
        f"Review complete — {n} finding(s), merge_safety={artifact.merge_safety.value}",
        err=True,
    )
    # Fail closed: automation must only continue after an explicit safe verdict.
    if artifact.merge_safety != MergeSafety.safe:
        sys.exit(1)


@main.command("review-pr")
@click.argument("pr_ref")
@click.option(
    "--shadow/--publish",
    default=True,
    help="Shadow mode (default): run review but do not post GitHub comments. "
    "--publish posts findings as inline PR review comments.",
)
@click.option(
    "--output",
    "output_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write ReviewArtifact JSON to this path (default: print to stdout).",
)
@click.option(
    "--model",
    default=None,
    help="gptme model spec (e.g. 'anthropic/claude-sonnet-4-6'). "
    "Defaults to gptme's configured model.",
)
@click.option(
    "--checkout",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=None,
    help="Local checkout of the repository, used to read AGENTS.md/CLAUDE.md "
    "for reviewer context. Optional.",
)
@click.option(
    "--min-confidence",
    type=float,
    default=0.6,
    show_default=True,
    help="Skip findings below this confidence threshold when publishing.",
)
def review_pr(
    pr_ref: str,
    shadow: bool,
    output_path: Path | None,
    model: str | None,
    checkout: Path | None,
    min_confidence: float,
) -> None:
    """Review a GitHub pull request and optionally post findings as inline comments.

    PR_REF must be in the form OWNER/REPO#NUM, e.g. ``gptme/gptme-contrib#42``.

    Phase 2: GitHub-backed review with idempotent inline comment publication.

    Examples:

      # Shadow run — review without posting (safe to run on any PR):
      gptme-runloops review-pr gptme/gptme-contrib#42

      # Publish findings as inline PR comments:
      gptme-runloops review-pr gptme/gptme-contrib#42 --publish

      # Shadow run, save artifact:
      gptme-runloops review-pr gptme/gptme-contrib#42 --output /tmp/review.json

      # Use a local checkout for AGENTS.md context:
      gptme-runloops review-pr gptme/gptme-contrib#42 --checkout /path/to/checkout

      # Use a specific model:
      gptme-runloops review-pr gptme/gptme-contrib#42 --model anthropic/claude-sonnet-4-6
    """
    # Parse OWNER/REPO#NUM
    m = re.match(r"^([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)#(\d+)$", pr_ref)
    if not m:
        raise click.UsageError(
            f"Invalid PR reference '{pr_ref}'. Expected format: OWNER/REPO#NUM "
            "(e.g. gptme/gptme-contrib#42)."
        )
    repo = m.group(1)
    pr_number = int(m.group(2))

    from gptme_runloops.pr_review.github_adapter import run_github_review

    mode_label = "shadow" if shadow else "publish"
    click.echo(f"Reviewing {repo}#{pr_number} ({mode_label} mode) …", err=True)

    try:
        artifact, posted, skipped = run_github_review(
            repo,
            pr_number,
            model=model,
            checkout=checkout,
            shadow=shadow,
            output_path=output_path,
            min_confidence=min_confidence,
        )
    except subprocess.CalledProcessError as exc:
        raise click.ClickException(
            f"GitHub CLI command failed: {exc.stderr.strip() if exc.stderr else exc}"
        ) from exc
    except (RuntimeError, TypeError, ValueError) as exc:
        raise click.ClickException(f"Review failed: {exc}") from exc

    if output_path:
        click.echo(f"Artifact written to {output_path}", err=True)
    else:
        click.echo(artifact_json(artifact))

    n = len(artifact.findings)
    if shadow:
        click.echo(
            f"Review complete (shadow) — {n} finding(s), merge_safety={artifact.merge_safety.value}",
            err=True,
        )
    else:
        click.echo(
            f"Review complete — {n} finding(s), {posted} posted, {skipped} skipped, "
            f"merge_safety={artifact.merge_safety.value}",
            err=True,
        )

    if artifact.merge_safety != MergeSafety.safe:
        sys.exit(1)


@main.command("select")
@click.option(
    "--profile",
    default=None,
    help="Profile name (reserved for future multi-profile support; currently unused)",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Path to harness-quota.toml (default: ~/.config/gptme/harness-quota.toml)",
)
@click.option(
    "--state-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Block-registry state directory (default: ~/.local/share/gptme/block-registry)",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.option("--lane", default=None, help="Decide for this lane ([lanes.<lane>])")
@click.option(
    "--class", "cls", default=None, help="Work class ([lanes.<lane>.<class>])"
)
@click.option("--work-item", default=None, help="Work item id, recorded only")
@click.option(
    "--exclude",
    "excludes",
    multiple=True,
    help="backend:model that just failed (repeatable; pairs with --reason)",
)
@click.option(
    "--reason",
    "reasons",
    multiple=True,
    help="Why the excluded arm failed: rate_limited, auth or crash",
)
@click.option(
    "--default-arm", default=None, help="backend:model to run if routing fails"
)
@click.option("--default-effort", default=None, help="Effort to run if routing fails")
@click.option("--shadow", is_flag=True, help="Log the decision; always exit 0")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "shell"]),
    default="json",
    show_default=True,
    help="Lane decision output (shell: KEY=value lines for eval)",
)
@click.option("--explain", is_flag=True, help="Human-readable trace on stderr")
@click.option(
    "--validate", is_flag=True, help="Check the routing tables and exit (1 on errors)"
)
@click.option(
    "--log",
    "log_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Decision log (default: <state-dir>/routing/decisions.jsonl)",
)
def select_cmd(
    profile: str | None,
    config_path: Path | None,
    state_dir: Path | None,
    as_json: bool,
    lane: str | None,
    cls: str | None,
    work_item: str | None,
    excludes: tuple[str, ...],
    reasons: tuple[str, ...],
    default_arm: str | None,
    default_effort: str | None,
    shadow: bool,
    fmt: str,
    explain: bool,
    validate: bool,
    log_path: Path | None,
) -> None:
    """Select the backend + model (and, with --lane, effort) to run now.

    Without --lane: reads the [[candidates]] list of harness-quota.toml, filters
    out binary-unavailable and block-registry-blocked candidates, and prints the
    first viable {backend, model} pair. Exit code 1 when none is viable.

    With --lane: one decision from the lane policy ([routing], [pools.*],
    [lanes.*]). Exit 0 with a decision, 76 for no_capacity, 69 for no_arm, 2 on
    an internal error without --default-arm; --shadow always exits 0. --validate checks the
    routing tables instead.
    """
    import json as _json

    if validate:
        from gptme_runloops.select_lane import validate_policy

        lines, code = validate_policy(config_path)
        click.echo("\n".join(lines))
        sys.exit(code)
    if lane is not None:
        _select_lane_cmd(
            lane, cls, work_item, excludes, reasons, default_arm, default_effort,
            shadow, fmt, explain, config_path, state_dir, log_path,
        )  # fmt: skip
        return
    lane_only = {
        "--class": cls, "--work-item": work_item, "--exclude": excludes,
        "--reason": reasons, "--default-arm": default_arm,
        "--default-effort": default_effort, "--shadow": shadow,
        "--explain": explain, "--log": log_path,
    }  # fmt: skip
    used = [flag for flag, value in lane_only.items() if value]
    if used or fmt != "json":
        raise click.UsageError(f"{', '.join(used) or '--format'} requires --lane")

    from gptme_runloops.select import load_select_config, select_backend

    if config_path is not None and not config_path.exists():
        raise click.BadParameter(
            f"File {str(config_path)!r} does not exist.", param_hint="'--config'"
        )
    try:
        config = load_select_config(config_path)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if not config.candidates:
        raise click.ClickException(
            "No candidates configured. "
            "Create ~/.config/gptme/harness-quota.toml with [[candidates]] entries."
        )

    result = select_backend(config=config, state_dir=state_dir)
    if result is None:
        raise click.ClickException(
            "No viable backend found (all candidates blocked or unavailable)."
        )

    if as_json:
        click.echo(_json.dumps(result.to_dict()))
    else:
        click.echo(f"backend={result.backend} model={result.model}")


def _select_lane_cmd(
    lane: str,
    cls: str | None,
    work_item: str | None,
    excludes: tuple[str, ...],
    reasons: tuple[str, ...],
    default_arm: str | None,
    default_effort: str | None,
    shadow: bool,
    fmt: str,
    explain: bool,
    config_path: Path | None,
    state_dir: Path | None,
    log_path: Path | None,
) -> None:
    """``select --lane``: print the decision and exit with its code."""
    import json as _json

    from gptme_runloops.select_lane import select_lane
    from gptme_runloops.select_rules import (
        format_explain,
        format_shell,
        pair_exclusions,
    )

    outcome = select_lane(
        lane,
        cls=cls,
        work_item=work_item,
        excluded=pair_exclusions(list(excludes), list(reasons)),
        default_arm=default_arm,
        default_effort=default_effort,
        shadow=shadow,
        config_path=config_path,
        state_dir=state_dir,
        log_path=log_path,
    )
    if outcome.error:
        click.echo(f"[select] routing error, failing open: {outcome.error}", err=True)
    if explain:
        click.echo(format_explain(outcome.decision), err=True)
    if fmt == "shell":
        click.echo(format_shell(outcome.decision))
    else:
        click.echo(_json.dumps(outcome.decision, default=str))
    sys.exit(outcome.exit_code)


@main.command("run")
@click.argument("prompt", required=False)
@click.option(
    "--prompt-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Read the prompt from a file instead of the argument",
)
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path.cwd(),
    help="Working directory (default: current directory)",
)
@click.option(
    "--backend",
    envvar="AGENT_BACKEND",
    default="gptme",
    show_default=True,
    type=click.Choice(list_backends()),
    help="Execution backend (env: AGENT_BACKEND)",
)
@click.option(
    "--model",
    default=None,
    help="Model override (backend-specific; default: backend default)",
)
@click.option(
    "--resume",
    default=None,
    help="session_id from an earlier `run` result to continue",
)
@click.option(
    "--allowed-tool",
    "allowed_tools",
    multiple=True,
    help="Backend-native tool allowlist entry (repeatable): claude-code "
    "--allowedTools pattern, gptme --tools name. Rejected on codex.",
)
@click.option(
    "--sandbox",
    default=None,
    help="Sandbox mode where the backend has one (codex: read-only, "
    "workspace-write [default], danger-full-access)",
)
@click.option(
    "--timeout",
    type=int,
    default=1800,
    show_default=True,
    help="Timeout in seconds",
)
@click.option(
    "--report",
    is_flag=True,
    help="Also print every assistant text turn as report_text (claude-code "
    "only). `result` stays the final message, which may just be a closing "
    "line when the findings were written in earlier turns.",
)
@click.option(
    "--on-resume-failure",
    type=click.Choice(["error", "fresh"]),
    default="error",
    show_default=True,
    help="If the resumed session produced no agent output (backend rejected the "
    "id: unknown/expired session): report the "
    "error, or explicitly start a fresh session (result has resumed=false, "
    "resume_failed=true). Backends that cannot resume at all always error.",
)
@click.option(
    "--fallback-prompt-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Prompt for the fresh session when --on-resume-failure=fresh "
    "(default: the same prompt). Use it to carry prior context.",
)
def run_cmd(
    prompt: str | None,
    prompt_file: Path | None,
    workspace: Path,
    backend: str,
    model: str | None,
    resume: str | None,
    allowed_tools: tuple[str, ...],
    sandbox: str | None,
    timeout: int,
    report: bool,
    on_resume_failure: str,
    fallback_prompt_file: Path | None,
):
    """Run ONE prompt on any backend and print the result as a JSON line.

    Output (stdout, one line): backend, model, session_id, result, exit_code,
    is_error, resumed, timed_out, cost_usd, report_text (and resume_failed on
    fallback).
    Pass session_id back via --resume (with the same --backend/--model) to
    continue the session. Exit code 0 on success, 1 on an error result, 2 on
    usage errors (e.g. resume on a backend without resume support).
    """
    import json as _json

    from gptme_runloops.utils.run_once import ResumeNotSupportedError

    if prompt_file:
        prompt = prompt_file.read_text()
    if not prompt:
        raise click.UsageError("PROMPT or --prompt-file is required")
    executor = get_executor(backend)
    tools = list(allowed_tools) or None

    def _once(text: str, resume_id: str | None):
        return executor.run_once(
            text,
            workspace,
            timeout,
            model=model,
            resume=resume_id,
            allowed_tools=tools,
            sandbox=sandbox,
            report=report,
        )

    try:
        result = _once(prompt, resume)
    except (ResumeNotSupportedError, ValueError, NotImplementedError) as e:
        raise click.UsageError(str(e))
    out = result.to_dict()
    if resume and not result.agent_output and not result.timed_out:
        if on_resume_failure == "fresh":
            fresh_prompt = (
                fallback_prompt_file.read_text() if fallback_prompt_file else prompt
            )
            failure = result.result
            result = _once(fresh_prompt, None)
            out = {
                **result.to_dict(),
                "resume_failed": True,
                "resume_error": failure[-500:],
            }
    click.echo(_json.dumps(out))
    sys.exit(1 if out["is_error"] else 0)


@main.command("pr-owner")
@click.argument("ref", metavar="OWNER/REPO#N")
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path.cwd(),
    help="Workspace holding state/sessions (default: current directory)",
)
@click.option(
    "--trusted-author",
    "trusted_authors",
    multiple=True,
    required=True,
    help="PR author login whose commits may name an owning session (repeatable)",
)
@click.option(
    "--cache-ttl-minutes",
    type=float,
    default=5.0,
    show_default=True,
    help="Idle time within which the owner's prompt cache counts as warm",
)
@click.option(
    "--cold-max-context-tokens",
    type=int,
    default=None,
    help="Resume a cold owner up to this peak context (default: never)",
)
def pr_owner_cmd(
    ref: str,
    workspace: Path,
    trusted_authors: tuple[str, ...],
    cache_ttl_minutes: float,
    cold_max_context_tokens: int | None,
):
    """Say which session owns a PR and how an event should reach it (read-only).

    Prints one JSON object: route (message, resume or fresh), reason, head_sha
    and owner. Nothing is launched, resumed or messaged.
    """
    import json as _json
    from datetime import timedelta

    from gptme_sessions.store import SessionStore

    from gptme_runloops.pr_owner import ResumePolicy, parse_ref, route_pr_event

    try:
        parse_ref(ref)
    except ValueError as e:
        raise click.UsageError(str(e))
    store = SessionStore(workspace / "state" / "sessions")
    try:
        decision = route_pr_event(
            ref,
            trusted_authors=trusted_authors,
            load_records=store.load_all,
            policy=ResumePolicy(
                cache_ttl=timedelta(minutes=cache_ttl_minutes),
                cold_max_context_tokens=cold_max_context_tokens,
            ),
        )
    except subprocess.SubprocessError as e:
        detail = (getattr(e, "stderr", None) or "").strip()
        raise click.ClickException(f"GitHub read failed: {detail or e}")
    except FileNotFoundError as e:
        # gh_json already turns a missing ``gh`` into SubprocessError, so a raw
        # FileNotFoundError here is a local read failure, not a GitHub one.
        raise click.ClickException(f"Local session state unreadable: {e}")
    click.echo(_json.dumps(decision.to_dict()))


@main.command("tick-coverage")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--since-hours",
    type=float,
    default=None,
    help="Only count ticks newer than this many hours (default: all rows)",
)
def tick_coverage(path: Path, since_hours: float | None):
    """Share of behind-pace dispatcher ticks where bindable >= granted.

    PATH is a dispatcher tick log (JSONL); see gptme_runloops.dispatch_ticks
    for the row contract. Prints one JSON object.
    """
    import json as _json
    from datetime import datetime, timedelta, timezone

    from gptme_runloops.dispatch_ticks import bindable_coverage, read_ticks

    since = (
        datetime.now(timezone.utc) - timedelta(hours=since_hours)
        if since_hours is not None
        else None
    )
    click.echo(_json.dumps(bindable_coverage(read_ticks(path, since)).to_dict()))


if __name__ == "__main__":
    main()
