"""
Ralph Loop plugin for gptme - iterative execution with context reset.

The Ralph Loop pattern (named after Ralph Wiggum) implements:
1. Give agent a spec + implementation plan
2. Agent works through plan step by step
3. After each step, reset context to just spec + updated plan
4. Progress persists in files/git, NOT in LLM context

This prevents context rot/degradation by keeping context fresh between iterations.

Supports both Claude Code and gptme as the inner execution backend.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gptme.tools.base import ToolSpec
else:
    try:
        from gptme.tools.base import ToolSpec
    except ImportError:
        ToolSpec = None

logger = logging.getLogger(__name__)


# "- [ ] step", "* [x] step" or "1. [ ] step"
_CHECKBOX_STEP = re.compile(
    r"^(?P<marker>[-*]|\d+[.)])\s*\[(?P<check>[ xX])\]\s*(?P<desc>.+)$", re.MULTILINE
)
# The space is required, so "3.14 is the ratio" is not a step.
_NUMBERED_STEP = re.compile(r"^(?P<marker>\s*\d+[.)])\s+(?P<desc>.+)$")


@dataclass
class LoopResult:
    """Result from a Ralph Loop execution."""

    spec_file: str
    plan_file: str
    total_steps: int
    completed_steps: int
    current_step: int
    duration_seconds: float
    backend: str
    status: str  # "running", "completed", "failed", "paused"
    session_id: str | None = None
    output: str = ""
    error: str | None = None


@dataclass
class PlanStep:
    """A single step in the implementation plan."""

    number: int
    description: str
    status: str = "pending"  # pending, in_progress, completed, failed
    notes: str = ""
    marker: str = "-"  # as in the file: "-", "*" or "1."


@dataclass
class Plan:
    """The implementation plan with steps."""

    title: str
    steps: list[PlanStep] = field(default_factory=list)
    current_step: int = 1

    @classmethod
    def from_markdown(cls, content: str) -> Plan:
        """Parse a plan from markdown format."""
        lines = _with_checkboxes(content.split("\n"))

        # Extract title (first heading)
        title = "Implementation Plan"
        for line in lines:
            if line.startswith("#"):
                title = line.lstrip("#").strip()
                break

        steps: list[PlanStep] = []
        for _, line in _unfenced_lines(lines):
            match = _CHECKBOX_STEP.match(line)
            if match:
                desc = match.group("desc").strip()
                status = "completed" if match.group("check") in "xX" else "pending"

                steps.append(
                    PlanStep(
                        number=len(steps) + 1,
                        description=desc,
                        status=status,
                        marker=match.group("marker").strip(),
                    )
                )

        # Find current step (first non-completed)
        current_step = 1
        for i, step in enumerate(steps):
            if step.status != "completed":
                current_step = i + 1
                break
        else:
            current_step = len(steps) + 1  # All done

        plan = cls(title=title, steps=steps, current_step=current_step)
        return plan

    def to_markdown(self) -> str:
        """Convert plan back to markdown format."""
        lines = [f"# {self.title}", ""]

        for step in self.steps:
            check = "x" if step.status == "completed" else " "
            line = f"{step.marker} [{check}] {step.description}"
            if step.notes:
                line += f" ({step.notes})"
            lines.append(line)

        return "\n".join(lines)

    def get_current_step(self) -> PlanStep | None:
        """Get the current step to work on."""
        for step in self.steps:
            if step.status == "pending":
                return step
        return None

    def mark_step_completed(self, step_num: int, notes: str = "") -> None:
        """Mark a step as completed."""
        if 1 <= step_num <= len(self.steps):
            self.steps[step_num - 1].status = "completed"
            if notes:
                self.steps[step_num - 1].notes = notes
            # Update current_step
            for i, step in enumerate(self.steps):
                if step.status != "completed":
                    self.current_step = i + 1
                    break
            else:
                self.current_step = len(self.steps) + 1


def _scan_fences(lines: list[str]) -> tuple[list[tuple[int, str]], bool]:
    """Return unfenced lines and whether fences are unclosed or ambiguously nested."""
    result = []
    fence = ""
    markdown_fence = False
    hidden_steps = False
    ambiguous = False
    for i, line in enumerate(lines):
        if fence:
            delimiter = rf" {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}"
            if re.fullmatch(rf"{delimiter}\s*", line):
                fence = ""
            elif (
                markdown_fence
                and hidden_steps
                and (nested := re.match(delimiter, line))
                and (fence[0] == "~" or "`" not in line[nested.end() :])
            ):
                # A same-length (or longer) inner opener after hidden tasks
                # cannot nest inside their Markdown wrapper. Its closer ends
                # the wrapper early, even if later samples balance the count.
                ambiguous = True
            if _CHECKBOX_STEP.match(line) or _NUMBERED_STEP.match(line):
                hidden_steps = True
            continue
        match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if match and (match.group(1).startswith("~") or "`" not in line[match.end() :]):
            fence = match.group(1)
            info = line[match.end() :].strip().lower()
            markdown_fence = info in ("", "md", "markdown")
            hidden_steps = False
            continue
        result.append((i, line))
    return result, bool(fence) or ambiguous


def _unfenced_lines(lines: list[str]) -> list[tuple[int, str]]:
    """Return source lines outside backtick or tilde code fences."""
    return _scan_fences(lines)[0]


def _with_checkboxes(lines: list[str]) -> list[str]:
    """Give plain numbered steps checkboxes without rewriting other sections.

    Bare lists and lists under the title, plan, steps, tasks or phase headings
    are steps. Other sections and code samples are left alone. Explicit
    checkboxes take precedence over all numbered lists.
    """
    prose = _unfenced_lines(lines)
    if any(_CHECKBOX_STEP.match(line) for _, line in prose):
        return lines
    new = lines.copy()
    in_steps = True
    seen_heading = False
    for i, line in prose:
        heading = re.match(r"^ {0,3}(#{1,6})\s+(.+)", line)
        if heading:
            title = heading.group(2).strip()
            in_steps = (not seen_heading and len(heading.group(1)) == 1) or re.match(
                r"(?:implementation\b|plan\b|steps?\b|tasks?\b|phase\b)",
                title,
                re.IGNORECASE,
            ) is not None
            seen_heading = True
        if in_steps and not line[:1].isspace():
            new[i] = _NUMBERED_STEP.sub(r"\g<marker> [ ] \g<desc>", line)
    return new


def _add_checkboxes(plan_path: Path) -> None:
    """Give a plan that is a plain numbered list checkboxes to tick."""
    lines = plan_path.read_text(encoding="utf-8").split("\n")
    new = _with_checkboxes(lines)
    if new != lines:
        plan_path.write_text("\n".join(new), encoding="utf-8")


def _check_backend_available(backend: str) -> bool:
    """Check if the specified backend is available."""
    if backend == "claude":
        return shutil.which("claude") is not None
    elif backend == "gptme":
        return shutil.which("gptme") is not None
    return False


def _build_prompt(
    spec: str,
    plan: Plan,
    step: PlanStep,
    plan_file_path: str,
    plan_content: str | None = None,
) -> str:
    """Build the prompt for a single loop iteration."""
    return f"""# Spec

{spec}

# Implementation Plan

File: `{plan_file_path}`

{plan_content if plan_content is not None else plan.to_markdown()}

# Current Task

You are working on step {step.number}: {step.description}

## Instructions

1. Focus ONLY on completing step {step.number}
2. Make the minimal changes needed to complete this step
3. Test your changes if applicable
4. **CRITICAL**: When done, update `{plan_file_path}` to mark this step complete.
   Change the checkbox from `[ ]` to `[x]` for step {step.number}.
   Example using patch tool on {plan_file_path}:
   - ORIGINAL: `{step.marker} [ ] {step.description}`
   - UPDATED: `{step.marker} [x] {step.description}`
5. Do NOT work on other steps - stop after completing this one

## Important

- Progress is tracked by checkboxes in `{plan_file_path}` ([ ] = pending, [x] = done)
- You MUST update `{plan_file_path}` directly - DO NOT use internal todo/todowrite tools
- The loop detects completion by reading checkboxes from the file
- After you complete this step, the loop will continue with fresh context
- Make sure to save/commit your work before the step ends
"""


def _run_iteration(
    prompt: str,
    work_dir: Path,
    backend: str,
    timeout: int,
    plan_file: Path,
) -> tuple[bool, str]:
    """Run a single iteration of the loop.

    Returns (success, output).
    """
    if not _check_backend_available(backend):
        return False, f"Error: {backend} CLI not found"

    if backend == "claude":
        # Use --tools default to enable tool execution in print mode
        # Use --dangerously-skip-permissions for non-interactive execution
        # Note: claude -p requires input via stdin, not as positional argument
        cmd = [
            "claude",
            "-p",
            "--dangerously-skip-permissions",
            "--tools",
            "default",
        ]
        stdin_input = prompt
    else:
        # gptme in non-interactive mode
        cmd = ["gptme", "-n", prompt]
        stdin_input = None

    try:
        result = subprocess.run(
            cmd,
            cwd=work_dir,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=stdin_input,
        )

        output = result.stdout
        if result.stderr:
            output += f"\n\nSTDERR:\n{result.stderr}"

        success = result.returncode == 0

        return success, output

    except subprocess.TimeoutExpired:
        return False, f"Timeout after {timeout}s"
    except Exception as e:
        return False, f"Error: {e}"


def run_loop(
    spec_file: str,
    plan_file: str,
    workspace: str | None = None,
    backend: str = "gptme",
    max_iterations: int = 50,
    step_timeout: int = 600,
    background: bool = False,
) -> LoopResult | str:
    """
    Run a Ralph Loop - iterative execution with context reset.

    The loop reads a spec and plan, executes one step at a time,
    updates the plan, and resets context between steps. Progress
    persists in files, not in LLM context.

    Args:
        spec_file: Path to the spec/PRD file
        plan_file: Path to the implementation plan (markdown with checkboxes)
        workspace: Working directory (defaults to current)
        backend: "claude" or "gptme" for inner loop execution
        max_iterations: Maximum number of loop iterations (default: 50)
        step_timeout: Timeout per step in seconds (default: 10 minutes)
        background: If True, run in tmux and return session ID

    Returns:
        LoopResult with execution details, or session ID if background=True

    Examples:
        # Basic loop with spec and plan files
        run_loop("spec.md", "plan.md")

        # Use gptme instead of claude
        run_loop("spec.md", "plan.md", backend="gptme")

        # Long-running in background
        run_loop("spec.md", "plan.md", background=True, max_iterations=100)
    """
    work_dir = Path(workspace) if workspace else Path.cwd()
    spec_path = work_dir / spec_file
    plan_path = work_dir / plan_file

    # Validate files exist
    if not spec_path.exists():
        return LoopResult(
            spec_file=spec_file,
            plan_file=plan_file,
            total_steps=0,
            completed_steps=0,
            current_step=0,
            duration_seconds=0,
            backend=backend,
            status="failed",
            error=f"Spec file not found: {spec_path}",
        )

    if not plan_path.exists():
        return LoopResult(
            spec_file=spec_file,
            plan_file=plan_file,
            total_steps=0,
            completed_steps=0,
            current_step=0,
            duration_seconds=0,
            backend=backend,
            status="failed",
            error=f"Plan file not found: {plan_path}",
        )

    _add_checkboxes(plan_path)
    if not Plan.from_markdown(plan_path.read_text(encoding="utf-8")).steps:
        return LoopResult(
            spec_file=spec_file,
            plan_file=plan_file,
            total_steps=0,
            completed_steps=0,
            current_step=0,
            duration_seconds=0,
            backend=backend,
            status="failed",
            error=f"No steps found in {plan_path}: write them as '- [ ] step'",
        )

    if background:
        return _run_background_loop(
            spec_file=spec_file,
            plan_file=plan_file,
            work_dir=work_dir,
            backend=backend,
            max_iterations=max_iterations,
            step_timeout=step_timeout,
        )

    # Run synchronous loop
    return _run_sync_loop(
        spec_path=spec_path,
        plan_path=plan_path,
        work_dir=work_dir,
        backend=backend,
        max_iterations=max_iterations,
        step_timeout=step_timeout,
    )


def _run_sync_loop(
    spec_path: Path,
    plan_path: Path,
    work_dir: Path,
    backend: str,
    max_iterations: int,
    step_timeout: int,
) -> LoopResult:
    """Run the loop synchronously."""
    start_time = time.time()

    # Read spec
    spec = spec_path.read_text(encoding="utf-8")

    # Read and parse plan
    plan_content = plan_path.read_text(encoding="utf-8")
    plan = Plan.from_markdown(plan_content)

    outputs = []

    for iteration in range(max_iterations):
        # Get current step
        step = plan.get_current_step()
        if step is None:
            # All steps completed
            break

        logger.info(f"Ralph Loop iteration {iteration + 1}: Step {step.number}")

        # Build prompt for this iteration
        prompt = _build_prompt(
            spec, plan, step, plan_file_path=str(plan_path), plan_content=plan_content
        )

        # Run the iteration
        success, output = _run_iteration(
            prompt=prompt,
            work_dir=work_dir,
            backend=backend,
            timeout=step_timeout,
            plan_file=plan_path,
        )

        outputs.append(f"=== Step {step.number} ===\n{output}")

        # Re-read plan to check if step was marked complete
        # (the agent should update the plan file)
        plan_content = plan_path.read_text(encoding="utf-8")
        plan = Plan.from_markdown(plan_content)

        if not success or not plan.steps:
            return LoopResult(
                spec_file=str(spec_path),
                plan_file=str(plan_path),
                total_steps=len(plan.steps),
                completed_steps=sum(1 for s in plan.steps if s.status == "completed"),
                current_step=step.number,
                duration_seconds=time.time() - start_time,
                backend=backend,
                status="failed",
                output="\n\n".join(outputs),
                error=(
                    f"No steps found in {plan_path} after step {step.number}"
                    if not plan.steps
                    else f"Step {step.number} failed"
                ),
            )

    completed_after = sum(1 for s in plan.steps if s.status == "completed")

    # The agents may have added steps, so count the plan as it is now.
    total_steps = len(plan.steps)
    status = "completed" if completed_after == total_steps else "paused"

    return LoopResult(
        spec_file=str(spec_path),
        plan_file=str(plan_path),
        total_steps=total_steps,
        completed_steps=completed_after,
        current_step=plan.current_step,
        duration_seconds=time.time() - start_time,
        backend=backend,
        status=status,
        output="\n\n".join(outputs),
    )


def _run_background_loop(
    spec_file: str,
    plan_file: str,
    work_dir: Path,
    backend: str,
    max_iterations: int,
    step_timeout: int,
) -> str:
    """Run the loop in a background tmux session."""
    # Check if tmux is available
    if shutil.which("tmux") is None:
        return (
            "Error: tmux is not installed or not in PATH.\n"
            "Please install tmux to use background loop execution.\n"
            "On Ubuntu/Debian: sudo apt install tmux\n"
            "On macOS: brew install tmux"
        )

    session_id = f"ralph_loop_{uuid.uuid4().hex[:8]}"

    # Create a wrapper script that runs the loop
    # We'll use a simple bash loop that calls the backend repeatedly
    script = f"""#!/bin/bash
cd {shlex.quote(str(work_dir))}
SPEC_FILE={shlex.quote(spec_file)}
PLAN_FILE={shlex.quote(plan_file)}
BACKEND="{backend}"
MAX_ITER={max_iterations}
TIMEOUT={step_timeout}

# Use the same parser as the foreground loop, including fenced examples.
pending_steps() {{
    {shlex.quote(sys.executable)} -c '
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from gptme_ralph.tools.ralph_loop import Plan
plan = Plan.from_markdown(Path(sys.argv[1]).read_text(encoding="utf-8"))
if not plan.steps:
    sys.exit("No steps found in " + sys.argv[1])
print(sum(step.status == "pending" for step in plan.steps))
' "$PLAN_FILE" {shlex.quote(str(Path(__file__).resolve().parents[2]))}
}}

iteration_prompt() {{
    {shlex.quote(sys.executable)} -c '
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from gptme_ralph.tools.ralph_loop import Plan, _build_prompt
content = Path(sys.argv[1]).read_text(encoding="utf-8")
plan = Plan.from_markdown(content)
step = plan.get_current_step()
if step is None:
    sys.exit("No pending step in " + sys.argv[1])
print(_build_prompt(Path(sys.argv[2]).read_text(encoding="utf-8"), plan, step, sys.argv[1], content))
' "$PLAN_FILE" "$SPEC_FILE" {shlex.quote(str(Path(__file__).resolve().parents[2]))}
}}

for i in $(seq 1 $MAX_ITER); do
    echo "=== Ralph Loop iteration $i ==="

    pending=$(pending_steps) || exit 1
    if [ "$pending" -eq 0 ]; then
        echo "All steps completed!"
        break
    fi

    # Use the foreground prompt so both modes select the same parsed step.
    prompt=$(iteration_prompt) || exit 1
    if [ "$BACKEND" = "claude" ]; then
        # Use --dangerously-skip-permissions and --tools default for non-interactive execution
        # Note: claude -p requires input via stdin, not as positional argument
        printf '%s\\n' "$prompt" | timeout $TIMEOUT claude -p --dangerously-skip-permissions --tools default
    else
        timeout $TIMEOUT gptme -n "$prompt"
    fi

    # Validate the saved plan even on the final allowed iteration.
    pending=$(pending_steps) || exit 1
    echo "=== Iteration $i complete ==="
    if [ "$pending" -eq 0 ]; then
        echo "All steps completed!"
        break
    fi
    sleep 2
done

echo "Ralph Loop finished"
"""

    # Write the script to a temp file
    script_path = work_dir / f".ralph_loop_{session_id}.sh"
    script_path.write_text(script, encoding="utf-8")
    os.chmod(script_path, 0o755)

    try:
        subprocess.run(
            ["tmux", "new-session", "-d", "-s", session_id, str(script_path)],
            check=True,
        )
        return (
            f"Background Ralph Loop started in session: {session_id}\n\n"
            f"Monitor with: check_loop('{session_id}')\n"
            f"Stop with: stop_loop('{session_id}')\n\n"
            f"Progress is tracked in: {plan_file}"
        )
    except subprocess.CalledProcessError as e:
        return f"Error starting background loop: {e}"


def check_loop(session_id: str) -> str:
    """
    Check status and output of a background Ralph Loop session.

    Args:
        session_id: The session ID returned by run_loop(background=True)

    Returns:
        Current output from the session and progress status
    """
    try:
        # Check if session exists
        has_result = subprocess.run(
            ["tmux", "has-session", "-t", session_id],
            capture_output=True,
        )

        if has_result.returncode != 0:
            return f"Session {session_id} not found (may have completed)"

        # Capture current output
        capture_result = subprocess.run(
            ["tmux", "capture-pane", "-p", "-t", session_id],
            capture_output=True,
            text=True,
        )
        return capture_result.stdout
    except Exception as e:
        return f"Error checking session: {e}"


def stop_loop(session_id: str) -> str:
    """
    Stop a background Ralph Loop session.

    Args:
        session_id: The session ID to stop

    Returns:
        Status message
    """
    try:
        subprocess.run(
            ["tmux", "kill-session", "-t", session_id],
            check=True,
        )
        return f"Session {session_id} stopped"
    except subprocess.CalledProcessError:
        return f"Session {session_id} not found"


def create_plan(
    task_description: str,
    output_file: str = "plan.md",
    num_steps: int = 5,
    workspace: str | None = None,
) -> str:
    """
    Create an initial implementation plan from a task description.

    This is a helper to bootstrap a Ralph Loop by generating a plan file.

    Args:
        task_description: Description of what to implement
        output_file: Where to save the plan (default: plan.md)
        num_steps: Approximate number of steps to generate (default: 5)
        workspace: Working directory (defaults to current)

    Returns:
        Path to the created plan file

    Example:
        create_plan("Implement a REST API with CRUD operations for users")
    """
    work_dir = Path(workspace) if workspace else Path.cwd()
    output_path = work_dir / output_file

    # Simple template - the agent should refine this
    plan_template = f"""# Implementation Plan

Task: {task_description}

## Steps

- [ ] Step 1: Analyze requirements and design approach
- [ ] Step 2: Set up initial structure
- [ ] Step 3: Implement core functionality
- [ ] Step 4: Add tests
- [ ] Step 5: Documentation and cleanup

## Notes

- Each step should be atomic and verifiable
- Update this file to mark steps complete as you work
- Add more detailed sub-steps if needed
"""

    output_path.write_text(plan_template, encoding="utf-8")
    return f"Plan created at: {output_path}\n\nEdit the plan to add specific steps, then run the loop."


def create_spec(
    task_description: str,
    output_file: str = "spec.md",
    workspace: str | None = None,
) -> str:
    """
    Create a spec/PRD file from a task description.

    This is a helper to bootstrap a Ralph Loop by generating a spec file.

    Args:
        task_description: Description of what to implement
        output_file: Where to save the spec (default: spec.md)
        workspace: Working directory (defaults to current)

    Returns:
        Path to the created spec file

    Example:
        create_spec("Build a REST API with CRUD operations for users")
    """
    work_dir = Path(workspace) if workspace else Path.cwd()
    output_path = work_dir / output_file

    spec_template = f"""# Project Specification

## Overview

{task_description}

## Requirements

- Implement the functionality described above
- Follow best practices for the domain
- Write clean, maintainable code
- Include appropriate error handling

## Acceptance Criteria

- All specified functionality works correctly
- Code is well-structured and documented
- Tests pass (if applicable)

## Notes

- This spec was auto-generated from the task description
- Add more detailed requirements as needed
- Reference this file during implementation
"""

    output_path.write_text(spec_template, encoding="utf-8")
    return f"Spec created at: {output_path}"


def create_project(
    task_description: str,
    workspace: str | None = None,
    use_llm: bool = True,
    backend: str = "gptme",
    model: str | None = None,
) -> tuple[str, str]:
    """
    Bootstrap a Ralph Loop project with both spec and plan files.

    This is the recommended way to start a new Ralph Loop project.
    It creates both a spec file and a task-specific plan in one call.

    Args:
        task_description: Description of what to implement
        workspace: Working directory (defaults to current)
        use_llm: If True, use LLM to generate task-specific plan steps (default: True)
        backend: Backend for LLM plan generation ('gptme' or 'claude')
        model: Model to use for plan generation (defaults to backend's default)

    Returns:
        Tuple of (spec_path, plan_path)

    Example:
        spec, plan = create_project("Build a REST API with authentication")
        run_loop(spec, plan)
    """
    work_dir = Path(workspace) if workspace else Path.cwd()

    # Create spec file
    spec_path = work_dir / "spec.md"
    create_spec(task_description, "spec.md", workspace)

    # Create plan file
    plan_path = work_dir / "plan.md"

    if use_llm:
        # Generate task-specific plan using LLM with direct file save
        plan_content = _generate_plan_with_llm(
            task_description, backend, model, work_dir, plan_path
        )
        if not plan_content:
            # Fall back to template if LLM generation fails
            create_plan(task_description, "plan.md", 5, workspace)
        else:
            # The claude backend only returns the plan.
            plan_path.write_text(plan_content + "\n", encoding="utf-8")
    else:
        # Use template-based plan
        create_plan(task_description, "plan.md", 5, workspace)

    return (str(spec_path), str(plan_path))


def _generate_plan_with_llm(
    task_description: str,
    backend: str,
    model: str | None,
    work_dir: Path,
    output_file: Path | None = None,
) -> str | None:
    """
    Generate a task-specific implementation plan using an LLM.

    Args:
        task_description: What to implement
        backend: 'gptme' or 'claude'
        model: Model to use (or None for default)
        work_dir: Working directory
        output_file: If provided, save plan directly to this file (gptme backend)

    Returns:
        Plan content as markdown string, or None if generation fails
    """
    prompt = f"""Generate an implementation plan for the following task:

{task_description}

Create a plan with 3-7 specific, actionable steps. Each step should be:
- Concrete and verifiable
- Achievable in a focused work session
- Building towards the complete solution

Format the plan as a markdown file with:
1. A title heading
2. Checkbox items for each step (using - [ ] format)
3. Brief notes section if needed

Example format:
# Implementation Plan: [Brief Title]

- [ ] Step 1: [Specific action]
- [ ] Step 2: [Specific action]
- [ ] Step 3: [Specific action]

## Notes
- [Any important considerations]

Output ONLY the plan content, nothing else."""

    try:
        if backend == "gptme":
            return _generate_plan_gptme(prompt, model, work_dir, output_file)
        elif backend == "claude":
            return _generate_plan_claude(prompt, model, work_dir)
        else:
            logger.warning(f"Unknown backend {backend}, falling back to template")
            return None
    except Exception as e:
        logger.warning(f"Failed to generate plan with LLM: {e}")
        return None


def _generate_plan_gptme(
    prompt: str,
    model: str | None,
    work_dir: Path,
    output_file: Path | None = None,
) -> str | None:
    """Generate plan using gptme backend.

    Uses --tools save to have gptme write directly to the output file,
    avoiding the need to parse plan content from subprocess stdout.

    Alternative approach (not implemented): A -p option similar to Claude Code
    that only prints the last response, which would also simplify extraction.
    """
    # If output file provided, use direct save approach
    if output_file is not None:
        return _generate_plan_gptme_direct_save(prompt, model, work_dir, output_file)

    # Fallback: parse from stdout (for backward compatibility)
    cmd = ["gptme", "-n", "-y"]

    if model:
        cmd.extend(["-m", model])

    # Create temporary conversation for plan generation
    temp_name = f"ralph-plan-gen-{uuid.uuid4().hex[:8]}"
    cmd.extend(["--name", temp_name])

    # Add the prompt
    cmd.append(prompt)

    try:
        result = subprocess.run(
            cmd,
            cwd=work_dir,
            capture_output=True,
            text=True,
            timeout=120,  # 2 minute timeout for plan generation
        )

        if result.returncode == 0:
            # Extract plan from output - look for markdown plan format
            output = result.stdout
            plan = _extract_plan_from_output(output)
            if plan:
                return plan

        logger.warning(f"gptme plan generation returned: {result.returncode}")
        return None

    except subprocess.TimeoutExpired:
        logger.warning("gptme plan generation timed out")
        return None
    except Exception as e:
        logger.warning(f"gptme plan generation failed: {e}")
        return None


def _generate_plan_gptme_direct_save(
    prompt: str,
    model: str | None,
    work_dir: Path,
    output_file: Path,
) -> str | None:
    """Generate plan using gptme with direct file save.

    This approach uses --tools save to restrict gptme to only the save tool,
    and prompts it to save the plan directly to the output file.
    This eliminates the need to parse plan content from noisy subprocess output.
    """
    # Construct prompt that instructs gptme to save directly
    save_prompt = f"""{prompt}

IMPORTANT: Save your plan directly to the file: {output_file}
Use the save tool to write the plan. Do not just output it - save it to the file."""

    def read_plan() -> str | None:
        return output_file.read_text(encoding="utf-8") if output_file.exists() else None

    # A plan of an earlier project may still be there.
    old_plan = read_plan()
    old_stat = output_file.stat() if output_file.exists() else None

    cmd = ["gptme", "-n", "-y", "--tools", "save"]

    if model:
        cmd.extend(["-m", model])

    # Create temporary conversation for plan generation
    temp_name = f"ralph-plan-gen-{uuid.uuid4().hex[:8]}"
    cmd.extend(["--name", temp_name])

    # Add the prompt
    cmd.append(save_prompt)

    try:
        result = subprocess.run(
            cmd,
            cwd=work_dir,
            capture_output=True,
            text=True,
            timeout=120,  # 2 minute timeout for plan generation
        )

        # Check if the file was created
        new_plan = read_plan()
        new_stat = output_file.stat() if output_file.exists() else None
        rewritten = old_stat is None or (
            new_stat is not None
            and (new_stat.st_ino, new_stat.st_mtime_ns, new_stat.st_ctime_ns)
            != (old_stat.st_ino, old_stat.st_mtime_ns, old_stat.st_ctime_ns)
        )
        if new_plan is not None and (new_plan != old_plan or rewritten):
            content = new_plan.strip("\r\n")
            # Direct saves must reject the same ambiguous or unclosed fences as
            # stdout plans; otherwise a malformed wrapper can expose only B.
            _, unsafe_fences = _scan_fences(content.split("\n"))
            # Accept exactly the step formats that run_loop can execute.
            if not unsafe_fences and Plan.from_markdown(content).steps:
                logger.info(f"Plan saved directly to {output_file}")
                return content
            else:
                logger.warning(
                    f"File {output_file} created but doesn't look like a plan"
                )
                # Clean up invalid file
                output_file.unlink()
                return None

        # File not created - log details for debugging
        logger.warning(
            f"gptme did not create plan file (returncode={result.returncode})"
        )
        if result.stderr:
            logger.debug(f"gptme stderr: {result.stderr[:500]}")
        return None

    except subprocess.TimeoutExpired:
        logger.warning("gptme plan generation timed out")
        return None
    except Exception as e:
        logger.warning(f"gptme plan generation failed: {e}")
        return None


def _generate_plan_claude(
    prompt: str,
    model: str | None,
    work_dir: Path,
) -> str | None:
    """Generate plan using claude backend."""
    # Check for Claude CLI
    if not shutil.which("claude"):
        logger.warning("Claude CLI not found for plan generation")
        return None

    cmd = ["claude", "-p"]
    if model:
        cmd.extend(["--model", model])

    try:
        result = subprocess.run(
            cmd,
            input=prompt,
            cwd=work_dir,
            capture_output=True,
            text=True,
            timeout=120,
        )

        if result.returncode == 0:
            # Claude output should be the plan directly
            plan = _extract_plan_from_output(result.stdout)
            if plan:
                return plan

        logger.warning(f"Claude plan generation returned: {result.returncode}")
        return None

    except subprocess.TimeoutExpired:
        logger.warning("Claude plan generation timed out")
        return None
    except Exception as e:
        logger.warning(f"Claude plan generation failed: {e}")
        return None


def _extract_plan_from_output(output: str) -> str | None:
    """
    Extract plan content from LLM output.

    Looks for markdown plan format with checkboxes.
    Filters out gptme subprocess noise (token counts, context loading, etc).
    """
    lines = output.strip("\r\n").split("\n")

    # Filter out gptme-specific noise patterns
    def is_noise_line(line: str) -> bool:
        """Check if line is gptme subprocess noise."""
        stripped = line.strip()

        # Token/cost information
        if stripped.startswith("Tokens:") or stripped.startswith("Cost:"):
            return True
        if "tokens" in stripped.lower() and any(
            x in stripped for x in ["input", "output", "total", "cached"]
        ):
            return True

        # Context loading messages (specific gptme patterns, not generic)
        if stripped.startswith("Loading context") or stripped.startswith("Loaded "):
            return True
        if "context" in stripped.lower() and "loading" in stripped.lower():
            return True

        # System/tool markers
        if stripped.startswith("System:") or stripped.startswith("Tool:"):
            return True
        if stripped.startswith(">>>") or stripped.startswith("<<<"):
            return True

        # Shell prompt patterns
        if stripped.startswith("$ ") or stripped.startswith("bob@"):
            return True

        # gptme-specific markers
        if "gptme" in stripped.lower() and any(
            x in stripped.lower() for x in ["version", "model", "starting", "session"]
        ):
            return True

        return False

    # A model may wrap its entire answer in a Markdown fence. Unwrap only
    # when there is no executable plan outside fences; inner examples in a
    # real plan must keep their delimiters and remain non-executable.
    if not Plan.from_markdown(output).steps:
        content_lines = [
            i
            for i, line in enumerate(lines)
            if line.strip() and not is_noise_line(line)
        ]
        if len(content_lines) >= 2:
            last = content_lines[-1]
            for first in content_lines[:-1]:
                line = lines[first]
                opening = re.fullmatch(
                    r"\s*(`{3,}|~{3,})(?:markdown|md)?\s*", line, re.IGNORECASE
                )
                if opening:
                    fence = opening.group(1)
                    closing_pattern = rf"\s*{re.escape(fence[0])}{{{len(fence)},}}\s*"
                    closing = next(
                        (
                            i
                            for i in range(first + 1, len(lines))
                            if re.fullmatch(closing_pattern, lines[i])
                        ),
                        None,
                    )
                    if closing == last:
                        return _extract_plan_from_output(
                            "\n".join(lines[first + 1 : last])
                        )
                    break
                # Allow a prose introduction, not a document containing a
                # fenced example under a heading or list item.
                if re.match(r"\s*(?:#|[-*+>]\s|\d+[.)]\s|`{3,}|~{3,})", line):
                    break

    outside_fences = dict(_unfenced_lines(lines))
    # Find the start of the plan - look for plan-specific heading patterns
    plan_start = None
    for i, line in outside_fences.items():
        if is_noise_line(line):
            continue

        stripped = line.strip()

        # Strong plan markers - prefer these
        if stripped.startswith("# Implementation Plan"):
            plan_start = i
            break
        if stripped.startswith("# Plan:") or stripped.startswith("# Plan "):
            plan_start = i
            break

        # Generic plan heading (must be h1 with plan-related word)
        if stripped.startswith("# ") and any(
            word in stripped.lower()
            for word in ["plan", "steps", "implementation", "tasks"]
        ):
            plan_start = i
            break

        # Preserve section headings before the first step: dropping "Context"
        # would turn its numbered prose into bare implementation steps.
        if plan_start is None and (
            re.match(r"^#{1,6}\s+", line)
            or _CHECKBOX_STEP.match(line)
            or _NUMBERED_STEP.match(line)
        ):
            plan_start = i
            # Don't break - keep looking for a proper heading

    if plan_start is None:
        return None

    # Collect lines until we hit something that's clearly not part of the plan
    plan_lines: list[str] = []
    consecutive_empty = 0
    plan_end = len(lines)

    for idx, line in enumerate(lines[plan_start:], start=plan_start):
        # Preserve examples verbatim, including noise-like text, blank lines
        # and conversation markers inside their fences.
        if idx not in outside_fences:
            plan_lines.append(line)
            consecutive_empty = 0
            continue

        stripped = line.strip()

        # Stop on conversation markers before filtering noise: System: is
        # also noise, but its following message must stay outside the plan.
        if stripped.startswith(("Human:", "Assistant:", "User:", "System:")):
            plan_end = idx
            break

        # Skip noise lines
        if is_noise_line(line):
            continue

        # Stop on obvious end markers
        if stripped.startswith("---") and len(stripped) >= 3 and plan_lines:
            plan_end = idx
            break

        # Track empty lines - too many in a row suggests end of plan
        if stripped == "":
            consecutive_empty += 1
            if consecutive_empty > 3:
                plan_end = idx
                break
        else:
            consecutive_empty = 0

        plan_lines.append(line)

    # Ignore fences in subsequent conversation, but include the prefix before
    # plan_start: an early-closed wrapper can hide the title and first steps.
    _, unsafe_fences = _scan_fences(lines[:plan_end])
    if unsafe_fences or not plan_lines:
        return None

    plan_content = "\n".join(plan_lines).strip("\r\n")

    # Accept exactly the step formats that run_loop can execute.
    if not Plan.from_markdown(plan_content).steps:
        return None

    return plan_content


# Tool specification for gptme
if ToolSpec is not None:
    tool = ToolSpec(
        name="ralph_loop",
        desc="Iterative execution loops with context reset (Ralph Loop pattern)",
        instructions="""
Ralph Loop plugin for iterative execution with fresh context.

**The Pattern:**
1. Spec + Plan: Define what to build and steps to complete
2. Loop: Execute one step at a time
3. Reset: Fresh context each iteration (just spec + updated plan)
4. Persist: Progress tracked in plan file, not LLM context

**Key Benefit:** Prevents context rot/degradation on long tasks.

**Available Functions:**

1. **run_loop(spec_file, plan_file)** - Start the iterative loop
2. **check_loop(session_id)** - Check background loop progress
3. **stop_loop(session_id)** - Stop a background loop
4. **create_plan(task)** - Generate initial plan file (generic template)
5. **create_spec(task)** - Generate spec/PRD file from task description
6. **create_project(task)** - Bootstrap project with spec + LLM-generated plan (recommended)

**When to use Ralph Loop:**
- Multi-step implementation tasks
- Tasks prone to context degradation
- Long-running autonomous work
- Projects with clear step-by-step plans

**Examples:**

```python
# Recommended: Use create_project for full setup with LLM-generated plan
spec, plan = create_project("Build a REST API with authentication")
run_loop(spec, plan)

# Or create files separately
create_spec("Build a REST API with authentication")
create_plan("Build a REST API with authentication")  # generic template

# Run the loop (foreground)
run_loop("spec.md", "plan.md")

# Run in background for long tasks
run_loop("spec.md", "plan.md", background=True, max_iterations=20)

# Check progress
check_loop("ralph_loop_abc123")
```
        """,
        examples="""
### Create and Run a Loop (Recommended)

> User: I need to implement a user authentication system
> Assistant: I'll bootstrap the project with spec and LLM-generated plan.
```ipython
spec, plan = create_project("Implement user authentication with JWT tokens")
```
> System: Spec created at: spec.md
> System: ('spec.md', 'plan.md')
> Assistant: Project bootstrapped. Now let me run the loop.
```ipython
run_loop(spec, plan, backend="gptme")
```

### Create and Run a Loop (Manual)

> User: I need to implement a user authentication system
> Assistant: I'll create a plan and start the Ralph Loop.
```ipython
create_plan("Implement user authentication with JWT tokens", "auth_plan.md")
```
> System: Plan created at: auth_plan.md
> Assistant: Plan created. Now let me edit it with specific steps and start the loop.
```ipython
run_loop("spec.md", "auth_plan.md", backend="claude")
```

### Background Loop for Long Tasks

> User: This is a big refactoring task, run it in background
> Assistant: I'll start a background loop so it can run for a while.
```ipython
run_loop("refactor_spec.md", "refactor_plan.md", background=True, max_iterations=30)
```
> System: Background Ralph Loop started in session: ralph_loop_a1b2c3d4

### Check Loop Progress

> User: How's the refactoring going?
> Assistant: Let me check the background loop.
```ipython
check_loop("ralph_loop_a1b2c3d4")
```
        """,
        functions=[
            run_loop,
            check_loop,
            stop_loop,
            create_plan,
            create_spec,
            create_project,
        ],
    )
else:
    tool = None  # type: ignore
