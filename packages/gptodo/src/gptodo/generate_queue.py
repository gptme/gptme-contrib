#!/usr/bin/env python3
"""Generate queue-generated.md from task files and high-priority GitHub issues.

This script reads task files and generates the queue-generated.md file
used by autonomous runs. It reads tasks from:
1. High-priority regular tasks from tasks/ directory
2. High-priority GitHub issues from current repository

The work queue format:
- Current Run: Brief summary of current session
- Planned Next: Top 5 tasks with details (priority, status, blockers)
- Last Updated: Timestamp

Configuration via environment variables:
- WORKSPACE_PATH: Path to agent workspace (default: current directory)
- GITHUB_USERNAME: GitHub username for assignee filtering (default: current user)
- JOURNAL_DIR: Journal directory name (default: journal)
- TASKS_DIR: Tasks directory name (default: tasks)
- STATE_DIR: State directory name (default: state)
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, cast

import click

try:
    import frontmatter
except ImportError:
    print("Error: python-frontmatter not installed")
    print("Install with: pip install python-frontmatter")
    sys.exit(1)

from gptodo.utils import (
    SELECTABLE_STATES,
    TaskInfo,
    build_dependency_universe,
    is_task_ready,
    load_tasks,
    task_has_waiting_blocker,
    task_matches_pool_filter,
)

# Newest issues read per priority label. The queue shows five.
ISSUES_PER_LABEL = 200


class Task:
    """Represents a task for the work queue."""

    def __init__(
        self,
        id: str,
        title: str,
        priority: str,
        state: str,
        source: str,
        details: str | None = None,
        blockers: List[str] | None = None,
        assigned: bool = False,
        requires: List[str] | None = None,
    ):
        self.id = id
        self.title = title
        self.priority = priority
        self.state = state
        self.source = source  # "tasks" or "github"
        self.details = details or ""
        self.blockers = blockers or []
        self.assigned = assigned  # For GitHub issues: explicitly assigned
        self.requires = requires or []  # Task IDs this task depends on
        self.unblocking_power = 0  # Set by compute_unblocking_power()

    def priority_score(self) -> int:
        """Get numeric priority for sorting (higher = more important).

        Score components:
        - Base: urgent=4, high=3, medium=2, low=1
        - +1 if explicitly assigned (GitHub issues)
        - +unblocking_power (tasks that unblock more work rank higher)
        """
        priority = self.priority.lower()
        if priority == "urgent":
            score = 4
        elif priority == "high":
            score = 3
        elif priority == "medium":
            score = 2
        else:
            score = 1

        # Boost score if explicitly assigned (GitHub issues only)
        if self.assigned:
            score += 1

        # Boost by unblocking power (how many tasks this unblocks transitively)
        score += self.unblocking_power

        return score

    def to_work_queue_entry(self, rank: int) -> str:
        """Format as work queue entry."""
        # Build entry header
        priority_label = self.priority.upper() if self.priority != "medium" else ""
        header = f"{rank}. **{self.title}**"
        if priority_label:
            header += f" ({priority_label} priority)"

        # Build entry details
        lines = [header]

        # Add status
        if self.state == "active":
            lines.append("   - Status: 🏃 Active")
        elif self.state in ("new", "backlog"):
            lines.append("   - Status: 🆕 New")

        # Add details if present
        if self.details:
            for line in self.details.split("\n"):
                if line.strip():
                    lines.append(f"   - {line.strip()}")

        # Add blockers if present
        if self.blockers:
            blocker_text = ", ".join(self.blockers)
            lines.append(f"   - Blocked on: {blocker_text}")

        # Show unblocking power if significant
        if self.unblocking_power > 0:
            lines.append(f"   - Unblocks: {self.unblocking_power} downstream task(s)")

        # Add source reference
        lines.append(f"   - Source: {self.source}/{self.id}")

        return "\n".join(lines)


class QueueGenerator:
    """Generate work queue from task files and GitHub issues."""

    def __init__(
        self,
        workspace_path: Path,
        github_username: str | None = None,
        journal_dir: str = "journal",
        tasks_dir: str = "tasks",
        state_dir: str = "state",
        user: str | None = None,
        pool_filter: str | None = None,
        exclude_pool: str | None = None,
    ):
        self.workspace = workspace_path
        self.github_username = github_username
        self.tasks_dir = self.workspace / tasks_dir
        self.state_dir = self.workspace / state_dir
        self.journal_dir = self.workspace / journal_dir
        self.user = user  # Filter tasks by assigned_to field
        self.pool_filter = pool_filter  # Only include tasks in this pool
        self.exclude_pool = exclude_pool  # Exclude tasks in this pool

        # Output filename includes user if specified
        if user:
            self.work_queue_file = self.state_dir / f"queue-generated-{user}.md"
        else:
            self.work_queue_file = self.state_dir / "queue-generated.md"

    def run_command(self, args: List[str]) -> str:
        """Run command and return output."""
        try:
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                cwd=self.workspace,
                timeout=30,
            )
            if result.returncode != 0:
                print(f"Warning: Command failed: {' '.join(args)}", file=sys.stderr)
                print(f"Error: {result.stderr}", file=sys.stderr)
                return ""
            return result.stdout.strip()
        except Exception as e:
            print(f"Warning: Failed to run command: {e}", file=sys.stderr)
            return ""

    def _load_live_tasks(self) -> List[TaskInfo]:
        return [
            task
            for task in load_tasks(self.tasks_dir, include_subtasks=False)
            if not task.name.startswith("_")
        ]

    def get_file_tasks(self) -> List[Task]:
        """Get the high/urgent tasks that ``gptodo ready`` would offer.

        Source: Local task files in tasks/ directory
        Optional: Filter by assigned_to if --user is specified; this includes
        every priority, to show that user's full queue.
        """
        if not self.tasks_dir.exists():
            print(f"Warning: Tasks directory not found: {self.tasks_dir}")
            return []

        live = self._load_live_tasks()
        universe = build_dependency_universe({task.name: task for task in live}, self.tasks_dir)
        tasks: List[Task] = []
        blocked = 0
        for task in live:
            # A waiting task without a blocker is a recurring one that is due.
            if task.state not in SELECTABLE_STATES and not (
                task.state == "waiting" and not task_has_waiting_blocker(task)
            ):
                continue
            if self.user and (task.assigned_to or "agent") not in (self.user, "both"):
                continue
            if not task_matches_pool_filter(
                task, pool=self.pool_filter, exclude_pool=self.exclude_pool
            ):
                continue
            priority = cast(str, task.metadata.get("priority") or "medium")
            if not self.user and priority not in ("high", "urgent"):
                continue
            if not is_task_ready(task, universe):
                blocked += 1
                continue

            tasks.append(
                Task(
                    id=task.name,
                    title=self._title(task),
                    state=task.state or "backlog",
                    priority=priority,
                    source="tasks",
                    requires=task.requires,
                )
            )
        if blocked:
            print(f"  Filtered {blocked} blocked task(s)")
        return tasks

    @staticmethod
    def _title(task: TaskInfo) -> str:
        """The first heading of the task file, or its name."""
        try:
            content = frontmatter.load(task.path).content
        except Exception:
            # Another agent moved or is rewriting the file since it was listed.
            return task.name
        for line in content.splitlines():
            if line.strip().startswith("# "):
                return cast(str, line.strip()[2:].strip())
        return task.name

    def _issues_with_label(self, repo: str, label: str) -> List[Dict[str, Any]]:
        args = ["gh", "issue", "list", "--repo", repo, "--state", "open", "--label", label]
        args += ["--json", "number,title,assignees", "--limit", str(ISSUES_PER_LABEL)]
        return cast(List[Dict[str, Any]], json.loads(self.run_command(args) or "[]"))

    def get_github_issues(self) -> List[Task]:
        """Get high-priority issues from GitHub repository.

        Source: GitHub issues in current repository
        Filter: label=priority:high/urgent AND state=open
        Boost: +1 score if assigned to configured username

        Note: Skipped when --user filter is active, since GitHub uses
        a different assignment model (GitHub usernames via assignees)
        than local tasks (role-based assigned_to field).
        """
        tasks: List[Task] = []

        # Skip GitHub issues when filtering by user
        # GitHub issues use assignees (GitHub usernames) which don't map
        # to the role-based assigned_to field used in local tasks
        if self.user:
            return tasks

        try:
            # Get current repository name
            result = self.run_command(["gh", "repo", "view", "--json", "nameWithOwner"])
            if not result:
                return tasks

            repo_data = json.loads(result)
            repo = repo_data["nameWithOwner"]

            # Ask per label: filtering afterwards would only see the newest issues.
            # Urgent first, so an issue with both labels is urgent.
            found = [
                (priority, issue)
                for priority in ("urgent", "high")
                for issue in self._issues_with_label(repo, f"priority:{priority}")
            ]
            seen: set[int] = set()
            for priority, issue in found:
                if issue["number"] in seen:
                    continue
                seen.add(issue["number"])

                # Check if explicitly assigned to configured username
                assigned = False
                if self.github_username:
                    assignees = issue.get("assignees", [])
                    for assignee in assignees:
                        if assignee.get("login") == self.github_username:
                            assigned = True
                            break

                tasks.append(
                    Task(
                        id=f"issue-{issue['number']}",
                        title=issue["title"],
                        state="active",  # GitHub open issues treated as active
                        priority=priority,
                        source="github",
                        assigned=assigned,
                    )
                )

        except Exception as e:
            print(f"Warning: Failed to fetch GitHub issues: {e}")

        return tasks

    def get_current_run_summary(self) -> str:
        """Get current run summary from latest journal entry."""
        # Find latest journal entry for today
        today = datetime.now().strftime("%Y-%m-%d")

        if not self.journal_dir.exists():
            return f"Session {datetime.now().strftime('%Y%m%d-%H%M')}: Work in progress"

        # Find today's session files
        session_files = sorted(self.journal_dir.glob(f"{today}-session*.md"))

        if session_files:
            latest = session_files[-1]
            # Extract session number from filename
            # Format: YYYY-MM-DD-sessionXXX-description.md
            parts = latest.stem.split("-")
            if len(parts) >= 3 and parts[2].startswith("session"):
                session_num = parts[2].replace("session", "")
                # Read first line after title for summary
                content = latest.read_text(encoding="utf-8")
                lines = [
                    line
                    for line in content.split("\n")
                    if line.strip() and not line.startswith("#")
                ]
                if lines:
                    summary = lines[0][:80]
                    return f"Session {session_num}: {summary}"

        # Fallback: generic message
        return f"Session {datetime.now().strftime('%Y%m%d-%H%M')}: Work in progress"

    def compute_unblocking_power(self, tasks: List[Task]) -> None:
        """Compute how many tasks each task transitively unblocks.

        For each task, count how many other tasks (across all task files)
        depend on it either directly or transitively. Tasks that unblock
        more work get higher priority scores.
        """
        if not self.tasks_dir.exists():
            return

        # Everything unfinished that depends on another task, queued or not
        all_requires: dict[str, list[str]] = {}
        for info in self._load_live_tasks():
            if info.state in ("done", "cancelled"):
                continue
            task_requires = [
                req
                for req in info.requires
                if isinstance(req, str) and not req.startswith(("http://", "https://"))
            ]
            if task_requires:
                all_requires[info.name] = task_requires

        for task in tasks:
            if task.source != "tasks":
                continue
            task.unblocking_power = self._count_transitive_dependents(task.id, all_requires, set())

    def _count_transitive_dependents(
        self,
        task_id: str,
        all_requires: dict[str, list[str]],
        visited: set[str],
    ) -> int:
        """Count tasks that directly or transitively depend on task_id."""
        if task_id in visited:
            return 0
        visited.add(task_id)

        count = 0
        for other_id, requires in all_requires.items():
            if task_id in requires and other_id not in visited:
                count += 1  # Direct dependent
                count += self._count_transitive_dependents(other_id, all_requires, visited)

        return count

    def generate_work_queue(self, tasks: List[Task], current_run: str) -> str:
        """Generate queue-generated.md content."""
        # Sort tasks by priority
        sorted_tasks = sorted(tasks, key=lambda t: t.priority_score(), reverse=True)

        # Take top 5 tasks
        top_tasks = sorted_tasks[:5]

        # Build work queue markdown
        lines = [
            "# Work Queue",
            "",
            "## Current Run",
            current_run,
            "",
            "## Planned Next",
            "",
        ]

        # Add top tasks
        if top_tasks:
            for rank, task in enumerate(top_tasks, 1):
                lines.append(task.to_work_queue_entry(rank))
                lines.append("")
        else:
            lines.append("No tasks currently queued")
            lines.append("")

        # Add timestamp
        lines.extend(
            [
                "## Last Updated",
                datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            ]
        )

        return "\n".join(lines)

    def generate(self) -> None:
        """Generate work queue and write to file."""
        print("Generating work queue from task sources...")

        # Get tasks from both sources
        file_tasks = self.get_file_tasks()
        github_issues = self.get_github_issues()

        all_tasks = file_tasks + github_issues

        print(f"Found {len(file_tasks)} tasks from files, {len(github_issues)} from GitHub issues")

        # Compute unblocking power for priority scoring
        self.compute_unblocking_power(all_tasks)

        # Get current run summary
        current_run = self.get_current_run_summary()

        # Generate work queue
        work_queue_content = self.generate_work_queue(all_tasks, current_run)

        # Write to file
        self.state_dir.mkdir(exist_ok=True)
        self.work_queue_file.write_text(work_queue_content, encoding="utf-8")

        print(f"✓ Work queue generated: {self.work_queue_file}")
        print(f"  Current run: {current_run}")
        print(f"  Planned next: {min(len(all_tasks), 5)} tasks")


@click.command("generate-queue")
@click.option(
    "--workspace",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=".",
    help="Path to agent workspace (default: current directory)",
)
@click.option(
    "--github-username",
    default=None,
    help="GitHub username for assignee filtering (default: from env/gh CLI)",
)
@click.option(
    "--user",
    default=None,
    help="Filter tasks by assigned_to field (e.g., 'human', 'agent', 'both')",
)
@click.option(
    "--journal-dir",
    default="journal",
    help="Journal directory name (default: journal)",
)
@click.option(
    "--tasks-dir",
    default="tasks",
    help="Tasks directory name (default: tasks)",
)
@click.option(
    "--state-dir",
    default="state",
    help="State directory name (default: state)",
)
@click.option(
    "--pool",
    "pool_filter",
    default=None,
    help="Only include tasks in this pool (e.g. 'frontier', 'general')",
)
@click.option(
    "--exclude-pool",
    "exclude_pool",
    default=None,
    help="Exclude tasks in this pool (e.g. '--exclude-pool frontier')",
)
def generate_queue(
    workspace: Path,
    github_username: str | None,
    user: str | None,
    journal_dir: str,
    tasks_dir: str,
    state_dir: str,
    pool_filter: str | None,
    exclude_pool: str | None,
) -> None:
    """Generate work queue from task files and GitHub issues."""
    # Get GitHub username if not provided
    if not github_username:
        github_username = os.environ.get("GITHUB_USERNAME")

    # Create generator and run
    generator = QueueGenerator(
        workspace_path=workspace,
        github_username=github_username,
        journal_dir=journal_dir,
        tasks_dir=tasks_dir,
        state_dir=state_dir,
        user=user,
        pool_filter=pool_filter,
        exclude_pool=exclude_pool,
    )

    generator.generate()


def main() -> int:
    """Backward-compatible entry point."""
    try:
        generate_queue(standalone_mode=False)
        return 0
    except click.ClickException as e:
        e.show()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
