"""Project monitoring run loop implementation."""

import json
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None  # type: ignore[assignment]

from gptme_runloops.base import BaseRunLoop
from gptme_runloops.prompt_templates import ItemPromptParams, render_main_prompt
from gptme_runloops.unfinished_work import UnfinishedWork, WorkItem
from gptme_runloops.utils.execution import ExecutionResult
from gptme_runloops.utils.executor import Executor
from gptme_runloops.utils.github import CommentLoopDetector, has_unresolved_bot_reviews
from gptme_runloops.utils.state import atomic_write_text, locked_state_file

# A ``statusCheckRollup`` entry is either a CheckRun (``conclusion``) or a
# legacy StatusContext (``state``). Both carry failure outcomes the CI gate
# must see; comparing only ``conclusion == "FAILURE"`` misses a timed-out or
# unstarted job and every StatusContext failure (gptme-contrib#2312).
_FAILED_CHECK_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "STARTUP_FAILURE"})
_FAILED_STATUS_STATES = frozenset({"FAILURE", "ERROR"})


# `gh pr list` and `gh issue list` stop at 30 items unless told otherwise.
_LIST_LIMIT = "1000"


def _is_failed_check(check: Mapping[str, Any]) -> bool:
    """True when a statusCheckRollup entry reports a CI failure."""
    conclusion = str(check.get("conclusion") or "").upper()
    state = str(check.get("state") or "").upper()
    return conclusion in _FAILED_CHECK_CONCLUSIONS or state in _FAILED_STATUS_STATES


class ProjectMonitoringRun(BaseRunLoop):
    """Project monitoring run loop.

    Implements project monitoring workflow:
    - Repository discovery in organization
    - State tracking for PR updates, CI failures, assigned issues
    - Work classification (GREEN vs RED)
    - Hot-loop coordination with autonomous runs
    - Execution-focused processing
    """

    _category = "pm-react"

    def __init__(
        self,
        workspace: Path,
        target_orgs: list[str] | None = None,
        target_repos: list[str] | None = None,
        author: str = "",
        agent_name: str = "Agent",
        model: str | None = None,
        tool_format: str | None = None,
        executor: Executor | None = None,
    ):
        """Initialize project monitoring run.

        Args:
            workspace: Path to workspace directory
            target_orgs: GitHub organizations to monitor
            target_repos: Specific repositories to monitor (owner/repo format)
            author: GitHub username for filtering (GitHub handle)
            agent_name: Name of the agent for prompts
            model: Model override (e.g. "openai-subscription/gpt-5.3-codex")
            tool_format: Tool format override (markdown/xml/tool)
            executor: Backend executor (default: GptmeExecutor)
        """
        super().__init__(
            workspace=workspace,
            run_type="project-monitoring",
            timeout=1800,  # 30 minutes
            lock_wait=False,  # Don't wait for lock
            model=model,
            tool_format=tool_format,
            executor=executor,
        )

        self.target_orgs = target_orgs or []
        self.target_repos = target_repos or []
        self.author = author
        self.agent_name = agent_name
        self.state_dir = workspace / "logs/.project-monitoring-state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Initialize loop detector for comment spam prevention
        self.loop_detector = CommentLoopDetector(self.state_dir)

        # Cache discovered work between has_work() and generate_prompt()
        self._discovered_work: list[WorkItem] = []
        self._prompt_work: list[WorkItem] = []
        self._session_work: list[WorkItem] = []
        self._final_session_result: ExecutionResult | None = None
        self._unfinished = UnfinishedWork(self.state_dir / "unfinished-work.json")

        # What this run's discovery saw, kept so that a retry's live check can
        # reuse it. Only complete lists are kept; see _list_is_complete().
        self._reset_observations()
        # Live reads made for retries during this run, and when to stop making them.
        self._live_reads: dict[tuple[str, ...], Any] = {}
        self._live_deadline: float | None = None

    # Total time the live reads for retries may take in one run. Past it a retry
    # is kept, as for any read that fails: an unknown state isn't completion.
    _RETRY_CHECK_BUDGET = 120.0
    _READ_TIMEOUT = 30.0

    def _reset_observations(self) -> None:
        self._open_prs: dict[str, set[int]] = {}
        self._ci_seen: dict[str, dict[int, tuple[bool, bool]]] = {}
        self._assigned: dict[str, set[int]] = {}

    @staticmethod
    def _list_is_complete(rows: list) -> bool:
        """A list cut off at the limit says nothing about what is missing."""
        return len(rows) < int(_LIST_LIMIT)

    # Per-item timeout in seconds for work produced by this legacy discovery loop.
    # The slot-based executor uses run_item.timeout_tier() for dispatcher-derived
    # work such as Greptile fixes and convergence adjudication.
    _ITEM_TIMEOUTS: dict[str, int] = {
        "assigned_issue": 1500,  # ~25 min: deep research + PR work + response
        "pr_update": 1200,  # ~20 min: fix + re-review cycle
        "ci_failure": 1200,  # ~20 min: investigate + fix
        "notification": 600,  # ~10 min: simple processing
        "linear_notification_retry": 600,  # ~10 min: retry a failed Linear notification delivery
        "contributor_unreviewed": 1500,  # ~25 min: review investigation + test run + submit
        # greptile_needs_fix and greptile_convergence_adjudication are intentionally
        # absent: they are dispatcher-derived and handled by run_item.timeout_tier().
    }
    _DEFAULT_ITEM_TIMEOUT = 900  # ~15 min for unknown types
    _MAX_TIMEOUT = 3600  # 60 min cap regardless of item count

    def _compute_timeout(self, items: list["WorkItem"]) -> int:
        """Compute session timeout by summing per-item budgets, capped at _MAX_TIMEOUT.

        Budgets the item types emitted by :meth:`discover_work`:
          - assigned_issue → 1500s (deep work)
          - pr_update / ci_failure → 1200s (fix work)
          - notification / linear_notification_retry → 600s (simple work)

        Args:
            items: Discovered work items.

        Returns:
            Total timeout in seconds, capped at _MAX_TIMEOUT.
        """
        total = sum(
            self._ITEM_TIMEOUTS.get(item.item_type, self._DEFAULT_ITEM_TIMEOUT)
            for item in items
        )
        return min(total, self._MAX_TIMEOUT)

    def _observed_verdict(self, item: WorkItem) -> bool | None:
        """What this run's own discovery says about a retry, or None if silent.

        Discovery has just listed the open pull requests and assigned issues of
        each repository, so a retry that appears in those lists needs no read of
        its own. The CI view is the raw list, not the admission file: dedup of
        comments can leave a failing pull request out of the latter.
        """
        if item.item_type == "assigned_issue":
            seen = self._assigned.get(item.repo)
            if seen is not None:
                # Closed or no longer assigned to us: both end the work.
                return item.number not in seen
        elif item.item_type == "ci_failure":
            observed = self._ci_seen.get(item.repo, {}).get(item.number)
            if observed is not None:
                is_draft, failing = observed
                return is_draft or not failing
        elif item.item_type == "pr_update":
            if item.number in self._open_prs.get(item.repo, ()):
                return False
        return None

    def _live_read(self, *cmd: str) -> Any:
        """Parsed JSON of one `gh` read, or None when it can't be had.

        The same read is made once per run, whatever number of events a pull
        request has. Failures are remembered too, so a down API isn't asked again
        for every item, and the reads as a whole stop at the run's budget.
        """
        if cmd in self._live_reads:
            return self._live_reads[cmd]
        timeout = self._READ_TIMEOUT
        if self._live_deadline is not None:
            remaining = self._live_deadline - time.monotonic()
            if remaining <= 0:
                self.logger.warning(
                    "Retry check budget spent; keeping retries it did not reach"
                )
                return None  # not remembered: nothing was asked
            timeout = min(timeout, remaining)
        value = None
        try:
            result = subprocess.run(
                ["gh", *cmd], capture_output=True, text=True, timeout=timeout
            )
            if result.returncode == 0:
                value = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        self._live_reads[cmd] = value
        return value

    def _retry_is_obsolete(self, item: WorkItem) -> bool:
        """Drop retries whose live state no longer calls for this work.

        A notification stays: a mention on a closed issue still wants an answer.
        An unreadable state stays too, since an API failure isn't completion.
        """
        if item.item_type == "notification":
            return False
        verdict = self._observed_verdict(item)
        if verdict is not None:
            return verdict
        try:
            issue = self._live_read("api", f"repos/{item.repo}/issues/{item.number}")
            if issue is None:
                return False
            if issue["state"] == "closed":
                return True
            if item.item_type == "assigned_issue":
                return not any(
                    assignee["login"].casefold() == self.author.casefold()
                    for assignee in issue["assignees"]
                )
            if item.item_type == "ci_failure":
                pr = self._live_read(
                    "pr",
                    "view",
                    str(item.number),
                    "--repo",
                    item.repo,
                    "--json",
                    "isDraft,statusCheckRollup",
                )
                if pr is None:
                    return False
                obsolete = bool(pr["isDraft"]) or not any(
                    _is_failed_check(check) for check in pr["statusCheckRollup"]
                )
                if obsolete:
                    # Keep a retry if discovery still sees a failure: the list
                    # and per-PR API may disagree while a check is rerunning.
                    state_file = (
                        self.state_dir
                        / f"{item.repo.replace('/', '-')}-ci-failures.state"
                    )
                    with locked_state_file(state_file):
                        if state_file.exists():
                            admitted = state_file.read_text(
                                encoding="utf-8"
                            ).splitlines()
                            if str(item.number) in admitted:
                                return False
                return obsolete
            return False
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def has_work(self) -> bool:
        """Check if there is work to do, under the run lock taken by run().

        Discovers all work items and caches them for generate_prompt().
        Only returns True if actionable work exists, preventing calendar
        entries for check-only runs.

        Returns:
            True if there is work to process
        """
        self.logger.info("Checking for project monitoring work...")

        # Discover work (this is the expensive operation). Discovery marks what
        # it finds as seen, so keep the work until its session has succeeded.
        found = self.discover_work()
        self._live_reads = {}
        self._live_deadline = time.monotonic() + self._RETRY_CHECK_BUDGET
        try:
            self._discovered_work = self._unfinished.begin(
                found, self._retry_is_obsolete
            )
        finally:
            self._live_deadline = None

        if not self._discovered_work:
            self.logger.info("No project monitoring work found")
            return False

        # Adjust session timeout based on item complexity
        self.timeout = self._compute_timeout(self._discovered_work)
        self.logger.info(
            f"Computed timeout: {self.timeout}s for {len(self._discovered_work)} items"
        )

        # Set work description for calendar
        work_summary = ", ".join(
            f"{item.item_type}#{item.number}"
            for item in self._discovered_work[:5]  # First 5 items
        )
        if len(self._discovered_work) > 5:
            work_summary += f" +{len(self._discovered_work) - 5} more"
        self._work_description = f"project work: {work_summary}"

        self.logger.info(
            f"Found {len(self._discovered_work)} work items: {work_summary}"
        )
        return True

    def discover_repositories(self) -> list[str]:
        """Discover repositories from organizations and explicit repo list.

        Returns:
            List of repository names (owner/repo format)
        """
        repos: set[str] = set()

        # Add explicitly specified repositories
        if self.target_repos:
            self.logger.info(f"Adding {len(self.target_repos)} explicit repositories")
            repos.update(self.target_repos)

        # Discover repositories from each organization
        for org in self.target_orgs:
            self.logger.info(f"Discovering repositories in {org}...")
            try:
                result = subprocess.run(
                    [
                        "gh",
                        "repo",
                        "list",
                        org,
                        "--limit",
                        "100",
                        "--json",
                        "nameWithOwner",
                        "-q",
                        ".[].nameWithOwner",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

                if result.returncode != 0:
                    self.logger.error(
                        f"Failed to discover repositories in {org}: {result.stderr}"
                    )
                    continue

                org_repos = [
                    line.strip()
                    for line in result.stdout.strip().split("\n")
                    if line.strip()
                ]
                self.logger.info(f"Found {len(org_repos)} repositories in {org}")
                repos.update(org_repos)

            except Exception as e:
                self.logger.error(f"Error discovering repositories in {org}: {e}")

        self.logger.info(f"Total repositories to monitor: {len(repos)}")
        return list(repos)

    def check_pr_updates(self, repo: str) -> list[WorkItem]:
        """Check for updated PRs using state tracking.

        Args:
            repo: Repository name (owner/repo)

        Returns:
            List of WorkItem for updated PRs
        """
        work_items = []

        try:
            # Get open PRs by author
            result = subprocess.run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--repo",
                    repo,
                    "--author",
                    self.author,
                    "--state",
                    "open",
                    "--limit",
                    _LIST_LIMIT,
                    "--json",
                    "number,title,updatedAt,url,headRefName,isDraft",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )

            if result.returncode != 0 or not result.stdout.strip():
                return []

            prs = json.loads(result.stdout)
            if self._list_is_complete(prs):
                self._open_prs[repo] = {pr["number"] for pr in prs}

            for pr in prs:
                pr_number = pr["number"]
                updated_at = pr["updatedAt"]
                is_draft = bool(pr.get("isDraft"))
                state_file = (
                    self.state_dir / f"{repo.replace('/', '-')}-pr-{pr_number}.state"
                )

                with locked_state_file(state_file):
                    last_check = (
                        state_file.read_text(encoding="utf-8").strip()
                        if state_file.exists()
                        else ""
                    )
                    if updated_at <= last_check:
                        continue

                    # Check if last comment is just mentioning someone else (e.g., "@greptileai review")
                    if self._is_mention_of_someone_else(repo, pr_number):
                        atomic_write_text(state_file, updated_at)
                        continue

                    # Check spam prevention before adding work item. Its own
                    # per-comment lock protects the separate comment state.
                    if self.should_post_comment(repo, pr_number, "update"):
                        atomic_write_text(state_file, updated_at)

                        branch_name = pr.get("headRefName", "unknown")
                        draft_note = (
                            "\n  - **Draft**: yes — promote to ready or address the gap blocking promotion"
                            if is_draft
                            else ""
                        )
                        work_items.append(
                            WorkItem(
                                repo=repo,
                                item_type="pr_update",
                                number=pr_number,
                                title=("[DRAFT] " if is_draft else "") + pr["title"],
                                url=pr["url"],
                                details=f"PR #{pr_number} updated: {updated_at}\n  - **Branch**: `{branch_name}` (push to this branch!){draft_note}",
                                own_push=self._only_own_push_since_last_try(
                                    repo, pr_number, last_check
                                ),
                            )
                        )

        except Exception as e:
            self.logger.error(f"Error checking PRs in {repo}: {e}")

        return work_items

    def check_ci_failures(self, repo: str) -> list[WorkItem]:
        """Check for CI failures using state tracking.

        Args:
            repo: Repository name (owner/repo)

        Returns:
            List of WorkItem for CI failures
        """
        work_items = []
        state_file = self.state_dir / f"{repo.replace('/', '-')}-ci-failures.state"

        try:
            # Get PRs with CI status
            result = subprocess.run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--repo",
                    repo,
                    "--author",
                    self.author,
                    "--state",
                    "open",
                    "--limit",
                    _LIST_LIMIT,
                    "--json",
                    "number,title,statusCheckRollup,url,isDraft",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )

            if result.returncode != 0 or not result.stdout.strip():
                return []

            prs = json.loads(result.stdout)
            current_failures = []
            seen: dict[int, tuple[bool, bool]] = {}

            for pr in prs:
                pr_number = pr["number"]
                checks = pr.get("statusCheckRollup") or []

                # Check for failures
                has_failure = any(_is_failed_check(check) for check in checks)
                seen[pr_number] = (bool(pr.get("isDraft")), has_failure)

                # Skip draft PRs — don't chase CI failures on deprioritized work
                if pr.get("isDraft"):
                    continue

                if has_failure:
                    current_failures.append(pr_number)
            if self._list_is_complete(prs):
                self._ci_seen[repo] = seen

            with locked_state_file(state_file):
                prev_failures = []
                if state_file.exists():
                    prev_failures = [
                        int(line.strip())
                        for line in state_file.read_text(encoding="utf-8")
                        .strip()
                        .split("\n")
                        if line.strip()
                    ]

                # Keep admitted failures deduplicated until they stop failing.
                # A suppressed observation must remain eligible next tick.
                admitted_failures = set(current_failures) & set(prev_failures)
                new_failures = set(current_failures) - admitted_failures
                for pr_number in new_failures:
                    pr_data = next((p for p in prs if p["number"] == pr_number), None)
                    if pr_data and self.should_post_comment(
                        repo, pr_number, "ci_failure"
                    ):
                        work_items.append(
                            WorkItem(
                                repo=repo,
                                item_type="ci_failure",
                                number=pr_number,
                                title=pr_data["title"],
                                url=pr_data["url"],
                                details=f"PR #{pr_number} CI failing (NEW)",
                            )
                        )
                        admitted_failures.add(pr_number)

                atomic_write_text(
                    state_file, "\n".join(str(n) for n in sorted(admitted_failures))
                )

        except Exception as e:
            self.logger.error(f"Error checking CI in {repo}: {e}")

        return work_items

    # The AI reviewer (scripts/github/ai-review.py) posts its output AS the
    # agent's own GitHub account: a summary ISSUE comment carrying
    # `<!-- bob-ai-review {...} -->` and per-finding INLINE review comments
    # (pulls/{n}/comments) carrying `<!-- bob-ai-review-finding -->`. Both are
    # INBOUND work for PM, not a response by the agent — treating them as "own
    # activity" made self-review output invisible to dispatch (caught live on
    # gptme/gptme#3669). Same contract as activity-gate.sh AI_REVIEW_MARKER_RE:
    # the marker must occupy a complete line. Quoting or inline-copying the
    # marker in a reply stays self-chatter; a substring match classified those
    # replies as inbound review and self-dispatched (P1 on gptme-contrib#1549).
    _AI_REVIEWER_OUTPUT_RE = re.compile(r"^<!-- bob-ai-review(?:-finding| \{.*\}) -->$")

    def _is_ai_reviewer_output(self, body: str | None) -> bool:
        """True if a comment body is AI-reviewer output (inbound work)."""
        if not body:
            return False
        return any(
            self._AI_REVIEWER_OUTPUT_RE.match(line) for line in body.splitlines()
        )

    def _latest_inline_review_comment(self, repo: str, pr_number: int) -> dict | None:
        """Fetch the most recently created or edited inline review comment.

        `gh pr view --json comments` returns ISSUE comments only, and the AI
        reviewer's summary issue comment is upserted in place (its createdAt
        never moves) — so a fresh review pass can be visible ONLY through
        inline review comments. Observed live on gptme/gptme#3669: last issue
        comment was a plain self comment from 14:37Z while the fresh finding
        landed inline at 15:58Z. One extra gh call, made only when the
        issue-comment view alone would conclude "self".
        """
        try:
            result = subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{repo}/pulls/{pr_number}/comments"
                    "?sort=updated&direction=desc&per_page=1",
                    "--jq",
                    '.[0] | {login: (.user.login // ""), '
                    'body: (.body // ""), createdAt: (.updated_at // .created_at // "")}',
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0 or not result.stdout.strip():
                return None
            comment = json.loads(result.stdout)
            if not isinstance(comment, dict) or not comment.get("createdAt"):
                return None
            return comment
        except Exception as e:
            self.logger.warning(f"Error fetching inline review comments: {e}")
            return None

    # Matches the machine-readable half of the reviewer's summary comment,
    # `<!-- bob-ai-review {...} -->`. Same complete-line contract as
    # `_is_ai_reviewer_output` / activity-gate.sh: a reply that quotes or
    # pastes the marker must not be parsed as standing reviewer state
    # (P2 on gptme-contrib#1549). Applied per line, so DOTALL is not needed.
    _AI_REVIEW_STATE_RE = re.compile(r"^<!-- bob-ai-review (\{.*\}) -->$")

    def _marker_has_standing_findings(
        self, marker_body: str | None, head_sha: str | None
    ) -> bool:
        """True if the AI-review summary marker records unaddressed findings
        for the current head.

        The summary comment is EDITED in place on re-review, so a fresh pass
        with standing findings moves nothing in createdAt order — the PR's
        newest-created comments can all be the agent's own replies while a
        standing finding lives only in the marker JSON (gptme/gptme#3638: a
        standing P1 at head sat undispatched for ~2.5 days behind three
        self-authored comments). Non-empty findings[] whose marker sha matches
        the current head = the reviewer's latest verdict on this exact code
        still needs a response, regardless of who commented last — unless
        every listed finding has a disposition (rejected/fixed/accepted).
        The frozen score does not move on disposition; the map does.

        A stale marker sha (agent pushed since the review) does not count:
        the push is fresh activity in its own right and the review sweep will
        re-review the new head.
        """
        if not marker_body:
            return False
        payload = None
        for line in marker_body.splitlines():
            m = self._AI_REVIEW_STATE_RE.match(line)
            if m:
                payload = m.group(1)
        if not payload:
            return False
        try:
            state = json.loads(payload)
        except (ValueError, TypeError):
            return False
        findings = state.get("findings")
        if not findings:
            return False
        marker_sha = state.get("sha") or ""
        if head_sha and marker_sha and not head_sha.startswith(marker_sha):
            return False
        # Disposed findings are settled — the frozen score/findings[] stay as
        # the historical record of that pass. gptme/gptme#3755: a rejected P2
        # kept dispatching because this predicate ignored the dispositions map.
        dispositions = state.get("dispositions")
        if not isinstance(dispositions, dict):
            dispositions = {}
        for finding in findings:
            if not isinstance(finding, dict):
                return True
            fp = finding.get("fp")
            # Fail-closed: missing/non-string fp, or a null/non-object
            # disposition entry, is still outstanding. jq uses
            # `($d[.fp] // null) | type != "object"`; `fp in dispositions`
            # would treat `"fp": null` as settled.
            if not isinstance(fp, str) or not fp:
                return True
            if not isinstance(dispositions.get(fp), dict):
                return True
        return False

    def _last_activity_is_self_response(
        self,
        repo: str,
        pr_number: int,
        login: str,
        body: str,
        created_at: str,
        marker_body: str = "",
        head_sha: str = "",
    ) -> bool:
        """Classify the last ISSUE comment: is the PR's latest activity the
        agent's own response (i.e. safe to skip dispatch for)?

        AI-reviewer output posted under the agent's own login is inbound work,
        never a response. Three shapes (all observed live):
        - the last comment IS reviewer output (marker in body)
        - the summary marker was edited in place and carries standing
          findings at head (gptme/gptme#3638)
        - a newer INLINE review comment carries a finding, invisible to
          `gh pr view --json comments` (gptme/gptme#3669)
        """
        if not self.author or login != self.author:
            return False
        if self._is_ai_reviewer_output(body):
            # Reviewer output is inbound work, not a response.
            return False
        if self._marker_has_standing_findings(marker_body, head_sha):
            # Standing reviewer findings at head need a response no matter
            # who commented last (in-place summary edit, gptme#3638).
            return False
        # Plain self issue comment. Inline review comments are invisible to
        # `gh pr view --json comments`; a newer one may be inbound work.
        inline = self._latest_inline_review_comment(repo, pr_number)
        if inline and (not created_at or inline["createdAt"] > created_at):
            # ISO-8601 UTC "Z" timestamps compare correctly as strings.
            if inline.get("login") != self.author:
                return False
            if self._is_ai_reviewer_output(inline.get("body")):
                return False
        return True

    def _only_own_push_since_last_try(
        self, repo: str, pr_number: int, last_seen: str | None
    ) -> bool:
        """Did the PR's failed last try push, and nobody else do anything since?

        Such an update must not start the item's retry count again. False if
        there was no failed try, or if a lookup fails. Changes that leave no
        comment, review or commit (a label, the description) aren't looked for:
        the item keeps its count then, and the next try sees them. A commit
        created in an earlier try and pushed in this one starts the count again:
        commit dates cannot prove when an existing commit was pushed.
        """
        began = self._unfinished.last_try("pr_update", repo, pr_number)
        if began is None or not last_seen:
            return False
        attempted = datetime.fromtimestamp(int(began), timezone.utc)
        # Discovery saves updatedAt before begin() runs. Include activity after
        # that observation as well as activity in the attempt's boundary second.
        try:
            observed = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
        except ValueError:
            return False
        # REST's since is exclusive, while the attempt boundary is inclusive.
        since = min(attempted, observed) - timedelta(seconds=1)
        pr = f"repos/{repo}/pulls/{pr_number}"

        def lines(*args: str) -> list[dict]:
            """gh's output, including activity since the previous observation."""
            result = subprocess.run(
                ["gh", *args], capture_output=True, text=True, timeout=30, check=True
            )
            rows = [json.loads(line) for line in result.stdout.split("\n") if line]
            return [
                row
                for row in rows
                if (at := datetime.fromisoformat(row["at"].replace("Z", "+00:00")))
                >= attempted
                or at > observed
            ]

        try:
            commits = lines(
                "api",
                "--paginate",
                f"{pr}/commits?per_page=100",
                "--jq",
                ".[] | {by: [.author.login, .committer.login], at: .commit.committer.date}",
            )
            if not any(
                datetime.fromisoformat(c["at"].replace("Z", "+00:00")) >= attempted
                for c in commits
            ) or any(c["by"] != [self.author] * 2 for c in commits):
                return False
            owner, name = repo.split("/", 1)
            said = lines(
                "api",
                "graphql",
                "--paginate",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"number={pr_number}",
                "-f",
                "query=query($owner: String!, $name: String!, $number: Int!, "
                "$endCursor: String) { repository(owner: $owner, name: $name) { "
                "pullRequest(number: $number) { reviews(first: 100, after: $endCursor) { "
                "nodes { author { login } body submittedAt lastEditedAt } "
                "pageInfo { hasNextPage endCursor } } } } }",
                "--jq",
                ".data.repository.pullRequest.reviews.nodes[] | "
                "select(.submittedAt != null) | "
                "{by: .author.login, body, at: ([.lastEditedAt, .submittedAt] | max)}",
            )
            # gh pr view omits comment edit times. Review summaries are edited
            # in place, so use REST's updated_at for both kinds of comment.
            for endpoint in (
                f"repos/{repo}/issues/{pr_number}/comments",
                f"{pr}/comments",
            ):
                said += lines(
                    "api",
                    "--paginate",
                    f"{endpoint}?per_page=100&since={since:%Y-%m-%dT%H:%M:%SZ}",
                    "--jq",
                    ".[] | {by: .user.login, body, at: (.updated_at // .created_at)}",
                )
            # The AI reviewer posts under the agent's login, but is inbound work.
            return all(
                row["by"] == self.author
                and not self._is_ai_reviewer_output(row["body"])
                for row in said
            )
        except Exception as e:
            self.logger.warning(f"Error checking who updated {repo}#{pr_number}: {e}")
            return False

    def _is_last_activity_by_self(self, repo: str, pr_number: int) -> bool:
        """Check if the last activity on the PR was by the agent.

        Args:
            repo: Repository name (owner/repo)
            pr_number: PR number

        Returns:
            True if the latest activity is the agent's own RESPONSE. The AI
            reviewer's output (posted under the same login) does not count —
            see _last_activity_is_self_response.
        """
        try:
            # Last issue comment + head sha + latest AI-review summary marker
            # comment, all from one call.
            result = subprocess.run(
                [
                    "gh",
                    "pr",
                    "view",
                    str(pr_number),
                    "--repo",
                    repo,
                    "--json",
                    "comments,headRefOid",
                    "--jq",
                    '{"headSha": (.headRefOid // ""), '
                    '"lastComment": (.comments | sort_by(.createdAt) | last | '
                    '{login: (.author.login // ""), body: (.body // ""), '
                    'createdAt: (.createdAt // "")}), '
                    '"aiReviewMarker": (([.comments[] '
                    '| select(any((.body // "") | split("\\n")[]; '
                    'startswith("<!-- bob-ai-review {")))'
                    '] | last | .body) // "")}',
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )

            if result.returncode != 0 or not result.stdout.strip():
                # No comments or error - assume not by self
                return False

            info = json.loads(result.stdout)
            if not isinstance(info, dict):
                return False
            last = info.get("lastComment") or {}
            if not last.get("login"):
                return False
            return self._last_activity_is_self_response(
                repo,
                pr_number,
                last["login"],
                last.get("body") or "",
                last.get("createdAt") or "",
                marker_body=info.get("aiReviewMarker") or "",
                head_sha=info.get("headSha") or "",
            )

        except Exception as e:
            self.logger.warning(f"Error checking last activity author: {e}")
            return False

    def _is_mention_of_someone_else(self, repo: str, pr_number: int) -> bool:
        """Check if the last comment is just mentioning someone else.

        Filters out comments like "@greptileai review" or "review @coderabbitai"
        that are invoking other bots/users, not requesting work from this agent.

        Args:
            repo: Repository name (owner/repo)
            pr_number: PR number

        Returns:
            True if last comment is a mention of someone other than self
        """
        try:
            # Get last comment body + createdAt (to detect a newer inline
            # review comment below), plus head sha + AI-review summary marker
            # (to detect standing findings behind an in-place comment edit).
            result = subprocess.run(
                [
                    "gh",
                    "pr",
                    "view",
                    str(pr_number),
                    "--repo",
                    repo,
                    "--json",
                    "comments,headRefOid",
                    "--jq",
                    '{"headSha": (.headRefOid // ""), '
                    '"lastComment": (.comments | sort_by(.createdAt) | last | '
                    '{body: (.body // ""), createdAt: (.createdAt // "")}), '
                    '"aiReviewMarker": (([.comments[] '
                    '| select(any((.body // "") | split("\\n")[]; '
                    'startswith("<!-- bob-ai-review {")))'
                    '] | last | .body) // "")}',
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )

            if result.returncode != 0 or not result.stdout.strip():
                return False

            info = json.loads(result.stdout)
            if not isinstance(info, dict):
                return False
            last = info.get("lastComment") or {}
            body = (last.get("body") or "").strip()
            created_at = last.get("createdAt") or ""
            if not body:
                return False

            # Standing AI-review findings at head are inbound work — never
            # skip on a bot-invocation comment while they exist (same class
            # as gptme/gptme#3638).
            if self._marker_has_standing_findings(
                info.get("aiReviewMarker") or "", info.get("headSha") or ""
            ):
                return False

            # Check if comment is short (likely just a bot invocation)
            # Long comments with mentions are probably real discussions
            if len(body) > 100:
                return False

            # Check for @mention pattern at start or end
            mention_pattern = re.compile(r"@([\w-]+)")
            mentions = mention_pattern.findall(body)

            if not mentions:
                return False

            # Check if body starts or ends with a mention
            body_stripped = body.strip()
            starts_with_mention = body_stripped.startswith("@")
            ends_with_mention = bool(re.search(r"@[\w-]+\s*$", body_stripped))

            if not (starts_with_mention or ends_with_mention):
                return False

            # If all mentions are to someone other than self, skip
            # (allows comments that mention self along with others)
            if self.author not in mentions:
                # Same blindness as the self gate (gptme/gptme#3669): the
                # bot-invocation issue comment may not be the PR's latest
                # activity — a NEWER inline review comment can carry an
                # inbound AI-review finding invisible to
                # `gh pr view --json comments`. Don't skip in that case.
                inline = self._latest_inline_review_comment(repo, pr_number)
                if inline and (not created_at or inline["createdAt"] > created_at):
                    if inline.get(
                        "login"
                    ) != self.author or self._is_ai_reviewer_output(inline.get("body")):
                        return False
                self.logger.info(
                    f"PR {repo}#{pr_number} last comment mentions others ({mentions}), not {self.author} - skipping"
                )
                return True

            return False

        except Exception as e:
            self.logger.warning(f"Error checking for mention of others: {e}")
            return False

    def _check_for_bot_reviews(
        self, repo: str, pr_number: int
    ) -> tuple[bool, list[str]]:
        """Check if PR has unresolved bot reviews.

        Bot reviews cannot be resolved via API (only maintainers can resolve them).
        This method detects them to avoid infinite loops trying to resolve.

        Args:
            repo: Repository name (owner/repo)
            pr_number: PR number

        Returns:
            Tuple of (has_bot_reviews: bool, bot_usernames: list)
        """
        has_bots, bot_users = has_unresolved_bot_reviews(repo, pr_number)
        if has_bots:
            self.logger.info(
                f"PR {repo}#{pr_number} has unresolved bot reviews from: {bot_users}"
            )
            self.logger.info(
                "Skipping resolution attempts - bot reviews can only be resolved by maintainers"
            )
        return has_bots, bot_users

    def should_post_comment(
        self, repo: str, pr_number: int, comment_type: str, comment_content: str = ""
    ) -> bool:
        """Check if we should post a comment to avoid spam.

        Logic (extended from original):
        0. If loop detected: SKIP (prevent spam loops)
        1. If no previous comment: POST (first time)
        2. If PR updated since last comment: POST (new commits/reviews)
        3. If comment type changed: POST (different kind of work)
        4. If comment stale (24+ hours): POST (periodic reminder)
        5. Otherwise: SKIP (avoid spam)

        Args:
            repo: Repository name (owner/repo)
            pr_number: PR number
            comment_type: Type of comment (e.g., "update", "ci_failure")
            comment_content: Optional content for loop hash detection

        Returns:
            True if we should post comment, False to skip
        """
        # Rule 0: Check for comment loops (Issue #188 fix)
        if comment_content:
            should_post, reason = self.loop_detector.check_and_record(
                repo, pr_number, comment_content, comment_type
            )
            if not should_post:
                self.logger.warning(f"Loop prevention: {reason} for {repo}#{pr_number}")
                return False

        state_file = (
            self.state_dir / f"{repo.replace('/', '-')}-pr-{pr_number}-comment.state"
        )
        # Separate lock file prevents a concurrent session from racing through
        # the check-then-write window and posting a duplicate comment.
        lock_file = state_file.with_suffix(".lock")

        try:
            # Fetch PR update time and last comment author in one call (outside
            # the lock — network I/O must not be held inside the critical section).
            result = subprocess.run(
                [
                    "gh",
                    "pr",
                    "view",
                    str(pr_number),
                    "--repo",
                    repo,
                    "--json",
                    "updatedAt,comments,headRefOid",
                    "--jq",
                    '{"updatedAt": .updatedAt, '
                    '"headSha": (.headRefOid // ""), '
                    '"lastComment": '
                    "(.comments | sort_by(.createdAt) | last | "
                    '{login: (.author.login // ""), body: (.body // ""), '
                    'createdAt: (.createdAt // "")}), '
                    '"aiReviewMarker": (([.comments[] '
                    '| select(any((.body // "") | split("\\n")[]; '
                    'startswith("<!-- bob-ai-review {")))'
                    '] | last | .body) // "")}',
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )

            if result.returncode != 0 or not result.stdout.strip():
                self.logger.warning(f"Could not get PR info for {repo}#{pr_number}")
                return False

            pr_info = json.loads(result.stdout)
            current_updated = pr_info["updatedAt"]
            # "By self" means the agent's own RESPONSE — the AI reviewer posts
            # under the same login, but its output (issue-comment summary or
            # inline findings) is inbound work and must NOT suppress dispatch
            # (gptme/gptme#3669). May cost one extra gh call in the ambiguous
            # plain-self case; kept outside the lock below.
            last_comment = pr_info.get("lastComment") or {}
            last_activity_by_self = bool(
                last_comment.get("login")
            ) and self._last_activity_is_self_response(
                repo,
                pr_number,
                last_comment.get("login") or "",
                last_comment.get("body") or "",
                last_comment.get("createdAt") or "",
                marker_body=pr_info.get("aiReviewMarker") or "",
                head_sha=pr_info.get("headSha") or "",
            )

            # Exclusive lock serializes concurrent sessions on this PR's state.
            # flock is released automatically when the file handle is closed.
            with open(lock_file, "w", encoding="utf-8") as lf:
                if _fcntl is not None:
                    _fcntl.flock(lf, _fcntl.LOCK_EX)

                # Check previous comment state
                if state_file.exists():
                    state_data = state_file.read_text(encoding="utf-8").strip().split()
                    if len(state_data) >= 3:
                        prev_type, prev_time, pr_updated = (
                            state_data[0],
                            state_data[1],
                            state_data[2],
                        )

                        # Rule 1: PR updated since last comment (new commits/reviews)
                        if current_updated > pr_updated:
                            # Check if last activity was by agent (skip own comments)
                            if last_activity_by_self:
                                self.logger.info(
                                    f"PR {repo}#{pr_number} updated by self, skipping"
                                )
                                # Update state to avoid repeated checks
                                state_file.write_text(
                                    f"{comment_type} {datetime.now().isoformat()} {current_updated}",
                                    encoding="utf-8",
                                )
                                return False

                            self.logger.info(
                                f"PR {repo}#{pr_number} updated since last comment"
                            )
                            state_file.write_text(
                                f"{comment_type} {datetime.now().isoformat()} {current_updated}",
                                encoding="utf-8",
                            )
                            return True

                        # Rule 2: Comment type changed
                        if comment_type != prev_type:
                            self.logger.info(
                                f"Comment type changed for {repo}#{pr_number}: {prev_type} -> {comment_type}"
                            )
                            state_file.write_text(
                                f"{comment_type} {datetime.now().isoformat()} {current_updated}",
                                encoding="utf-8",
                            )
                            return True

                        # Rule 3: Comment stale (24+ hours)
                        prev_time_dt = datetime.fromisoformat(prev_time)
                        age = datetime.now() - prev_time_dt
                        if age > timedelta(hours=24):
                            self.logger.info(
                                f"Comment stale for {repo}#{pr_number} (age: {age})"
                            )
                            state_file.write_text(
                                f"{comment_type} {datetime.now().isoformat()} {current_updated}",
                                encoding="utf-8",
                            )
                            return True

                        # Don't post duplicate
                        self.logger.info(
                            f"Skipping duplicate comment on {repo}#{pr_number} (type: {comment_type})"
                        )
                        return False

                # No previous comment: post it (Rule 0)
                self.logger.info(f"First comment for {repo}#{pr_number}")
                state_file.write_text(
                    f"{comment_type} {datetime.now().isoformat()} {current_updated}",
                    encoding="utf-8",
                )
                return True

        except Exception as e:
            self.logger.error(
                f"Error checking comment state for {repo}#{pr_number}: {e}"
            )
            return False

    def check_contributor_unreviewed(
        self,
        repo: str,
        managed_logins: tuple[str, ...] = ("TimeToBuildBob", "ErikBjare"),
        min_age_hours: int = 24,
    ) -> list[WorkItem]:
        """Check for outside-contributor PRs with green CI and no team review.

        Emits ``contributor_unreviewed`` items only when
        ``CONTRIBUTOR_REVIEW_ONLY_V1`` is deployed (checked at import).  The
        caller never needs to guard separately; a false flag produces an empty
        list with no I/O.

        Eligibility:
        - Open, non-draft
        - Author not in *managed_logins* and not a bot (``[bot]`` suffix)
        - Green CI (all check conclusions success/skipped, at least one check)
        - Age >= *min_age_hours* since creation
        - No managed login has submitted APPROVED / CHANGES_REQUESTED /
          COMMENTED on the **current** head SHA

        The ``detail`` field carries ``managed_logins=X,Y`` so the runtime
        prompt can render the exact deployment-owned login set without relying
        on inference.

        Args:
            repo: Repository name (owner/repo)
            managed_logins: Team login set used both for author filtering and
                review checks. Defaults match the brain-repo poller defaults;
                the configured author is always included.
            min_age_hours: Minimum PR age in hours before eligibility.

        Returns:
            List of WorkItem for unreviewed contributor PRs.
        """
        # Lazy import: run_item is not imported at module level to avoid the
        # circular-import RuntimeWarning when running pm_dispatch as __main__
        # (__init__ imports project_monitoring which would pull run_item into
        # sys.modules before pm_dispatch is fully initialized).
        from gptme_runloops.run_item import CONTRIBUTOR_REVIEW_ONLY_V1

        if not CONTRIBUTOR_REVIEW_ONLY_V1:
            return []

        work_items = []
        managed_logins = tuple(
            dict.fromkeys(filter(None, (*managed_logins, self.author)))
        )
        managed = {login.casefold() for login in managed_logins}
        try:
            result = subprocess.run(
                [
                    "gh",
                    "api",
                    "--paginate",
                    "--slurp",
                    f"repos/{repo}/pulls?state=open&per_page=100",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0 or not result.stdout.strip():
                return []

            pages = json.loads(result.stdout)
            prs = [pr for page in pages for pr in page]
            now = datetime.now(timezone.utc)

            for pr in prs:
                if not isinstance(pr, dict):
                    continue
                if pr.get("draft") or pr.get("state", "").upper() != "OPEN":
                    continue
                author_info = pr.get("user") or {}
                author = str(author_info.get("login") or "").strip()
                if not author:
                    continue
                if author.casefold() in managed:
                    continue
                if author.casefold().endswith("[bot]") or author.casefold().startswith(
                    "app/"
                ):
                    continue

                # Age gate
                created_str = pr.get("created_at") or ""
                try:
                    created = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                except (ValueError, AttributeError):
                    continue
                if (now - created).total_seconds() < min_age_hours * 3600:
                    continue

                number = pr.get("number")
                if not isinstance(number, int):
                    continue
                head = str((pr.get("head") or {}).get("sha") or "").strip()
                if not head:
                    continue

                # REST enumerates every page without a search-result ceiling.
                # Fetch CI only after cheap author/age filters; a changed head
                # must wait for the next poll rather than use stale eligibility.
                try:
                    ci_result = subprocess.run(
                        [
                            "gh",
                            "pr",
                            "view",
                            str(number),
                            "--repo",
                            repo,
                            "--json",
                            "headRefOid,statusCheckRollup",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                except subprocess.TimeoutExpired:
                    self.logger.warning(
                        f"CI lookup timed out for {repo}#{number}; skipping candidate"
                    )
                    continue
                if ci_result.returncode != 0:
                    continue
                try:
                    ci = json.loads(ci_result.stdout)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ci, dict) or ci.get("headRefOid") != head:
                    continue

                # CI green gate: all checks success/skipped, at least one check
                checks = ci.get("statusCheckRollup") or []
                if not checks:
                    continue
                if not all(
                    isinstance(c, dict)
                    and (
                        str(c.get("conclusion") or "").upper() in {"SUCCESS", "SKIPPED"}
                        if "conclusion" in c
                        else str(c.get("state") or "").upper() == "SUCCESS"
                    )
                    for c in checks
                ):
                    continue

                # Fetch full review list to check for existing managed review
                try:
                    reviews_result = subprocess.run(
                        [
                            "gh",
                            "api",
                            "--paginate",
                            "--slurp",
                            f"repos/{repo}/pulls/{number}/reviews?per_page=100",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                except subprocess.TimeoutExpired:
                    self.logger.warning(
                        f"Review lookup timed out for {repo}#{number}; skipping candidate"
                    )
                    continue
                if reviews_result.returncode != 0:
                    continue
                try:
                    pages = json.loads(reviews_result.stdout or "null")
                except json.JSONDecodeError:
                    continue
                if not isinstance(pages, list):
                    continue
                # Flatten pages (--slurp wraps each page in an outer list)
                reviews = [
                    r
                    for page in pages
                    for r in (page if isinstance(page, list) else [page])
                    if isinstance(r, dict)
                ]

                # Skip if a managed login already reviewed this head
                already_reviewed = False
                for review in reviews:
                    reviewer_info = review.get("user") or {}
                    reviewer = str(reviewer_info.get("login") or "").strip().casefold()
                    if reviewer not in managed:
                        continue
                    review_state = str(review.get("state") or "").upper()
                    if review_state not in {
                        "APPROVED",
                        "CHANGES_REQUESTED",
                        "COMMENTED",
                    }:
                        continue
                    reviewed_head = str(review.get("commit_id") or "").strip()
                    if reviewed_head == head:
                        already_reviewed = True
                        break

                if already_reviewed:
                    continue

                managed_logins_token = ",".join(managed_logins)
                detail = (
                    f"green outside-contributor PR by @{author}, open >={min_age_hours}h with "
                    "no submitted team review on the current head; inspect and "
                    "submit a head-pinned review with test receipts. Do NOT push "
                    "to the contributor branch or merge. "
                    f"managed_logins={managed_logins_token}"
                )
                work_items.append(
                    WorkItem(
                        repo=repo,
                        item_type="contributor_unreviewed",
                        number=number,
                        title=pr.get("title", f"PR #{number}"),
                        url=pr.get(
                            "html_url", f"https://github.com/{repo}/pull/{number}"
                        ),
                        details=detail,
                    )
                )

        except Exception as e:
            self.logger.error(f"Error checking contributor PRs in {repo}: {e}")

        return work_items

    def check_assigned_issues(self, repo: str) -> list[WorkItem]:
        """Check for assigned issues using state tracking.

        Args:
            repo: Repository name (owner/repo)

        Returns:
            List of WorkItem for assigned issues
        """
        work_items = []
        state_file = self.state_dir / f"{repo.replace('/', '-')}-assigned-issues.state"

        try:
            # Get assigned issues
            result = subprocess.run(
                [
                    "gh",
                    "issue",
                    "list",
                    "--repo",
                    repo,
                    "--assignee",
                    self.author,
                    "--state",
                    "open",
                    "--limit",
                    _LIST_LIMIT,
                    "--json",
                    "number,title,url",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )

            if result.returncode != 0 or not result.stdout.strip():
                return []

            issues = json.loads(result.stdout)
            current_issues = [issue["number"] for issue in issues]
            if self._list_is_complete(issues):
                self._assigned[repo] = set(current_issues)

            with locked_state_file(state_file):
                prev_issues = []
                if state_file.exists():
                    prev_issues = [
                        int(line.strip())
                        for line in state_file.read_text(encoding="utf-8")
                        .strip()
                        .split("\n")
                        if line.strip()
                    ]

                new_issues = set(current_issues) - set(prev_issues)
                for issue_number in new_issues:
                    issue_data = next(
                        (i for i in issues if i["number"] == issue_number), None
                    )
                    if issue_data:
                        work_items.append(
                            WorkItem(
                                repo=repo,
                                item_type="assigned_issue",
                                number=issue_number,
                                title=issue_data["title"],
                                url=issue_data["url"],
                                details=f"Issue #{issue_number} assigned (NEW)",
                            )
                        )

                atomic_write_text(state_file, "\n".join(str(n) for n in current_issues))

        except Exception as e:
            self.logger.error(f"Error checking issues in {repo}: {e}")

        return work_items

    def check_notifications(self) -> list[WorkItem]:
        """Check GitHub notifications for mentions and assignments.

        Returns:
            List of WorkItem for relevant notifications
        """
        work_items = []
        state_file = self.state_dir / "notifications.state"

        try:
            # Get unread notifications
            result = subprocess.run(
                ["gh", "api", "notifications"],
                capture_output=True,
                text=True,
                timeout=30,
            )

            if result.returncode != 0 or not result.stdout.strip():
                return []

            notifications = json.loads(result.stdout)

            # Filter for relevant notification reasons
            # Includes review/comment to catch review feedback on PRs
            relevant_reasons = {
                "mention",
                "assign",
                "review_requested",
                "team_mention",
                "review",  # Review submitted on your PR
                "comment",  # Comment on issue/PR you're subscribed to
            }
            relevant_notifications = [
                n
                for n in notifications
                if n.get("reason") in relevant_reasons and n.get("unread", False)
            ]

            with locked_state_file(state_file):
                # State format: one notification per line, "<id>\t<updated_at>".
                # GitHub reuses the notification id across follow-up comments on
                # the same thread and only advances `updated_at`, so a
                # presence-only check silently drops legitimate follow-ups
                # (gptme-contrib#802: Erik's follow-up on gptme-cloud#195 was
                # missed for 12+ hours). Re-emit when `updated_at` is strictly
                # newer than the stored watermark, matching the activity-gate
                # contract. A legacy bare-id line (presence-only state) has no
                # watermark: re-emit it exactly once, then record one.
                prev_notifications: dict[str, str | None] = {}
                if state_file.exists():
                    for raw in state_file.read_text(encoding="utf-8").splitlines():
                        if not raw.strip():
                            continue
                        if "\t" in raw:
                            prev_id, prev_ts = raw.split("\t", 1)
                            prev_notifications[prev_id.strip()] = prev_ts.strip()
                        else:
                            prev_notifications[raw.strip()] = None

                current_notifications: dict[str, str | None] = {}
                for notif in relevant_notifications:
                    notif_id = str(notif["id"])
                    updated_at = str(notif.get("updated_at") or "")

                    if notif_id in prev_notifications:
                        prior_ts = prev_notifications[notif_id]
                        if prior_ts is not None and (
                            not updated_at or prior_ts >= updated_at
                        ):
                            current_notifications[notif_id] = prior_ts
                            continue

                    repo = notif["repository"]["full_name"]
                    subject = notif["subject"]
                    title = subject.get("title", "")
                    subject_type = subject.get("type", "")
                    subject_url = subject.get("url", "")
                    reason = notif.get("reason", "")

                    number = None
                    html_url = None
                    if subject_url and subject_type in ["PullRequest", "Issue"]:
                        match = re.search(r"/(pulls|issues)/(\d+)$", subject_url)
                        if match:
                            number = int(match.group(2))
                            html_url = f"https://github.com/{repo}/{'pull' if subject_type == 'PullRequest' else 'issues'}/{number}"
                    elif subject_type == "Commit":
                        comment_url = subject.get("latest_comment_url", "")
                        match = re.search(r"/comments/(\d+)$", comment_url)
                        if match:
                            number = int(match.group(1))
                            commit_match = re.search(
                                r"/commits/([0-9a-f]+)$", subject_url
                            )
                            commit_sha = commit_match.group(1) if commit_match else ""
                            html_url = f"https://github.com/{repo}/commit/{commit_sha}#commitcomment-{number}"

                    if not number:
                        self.logger.debug(
                            f"Skipping notification {notif_id} ({subject_type}): no number extracted"
                        )
                        continue

                    current_notifications[notif_id] = updated_at
                    details = f"Notification reason: {reason}\nType: {subject_type}"
                    work_items.append(
                        WorkItem(
                            repo=repo,
                            item_type="notification",
                            number=number,
                            title=title,
                            url=html_url or "",
                            details=details,
                        )
                    )

                atomic_write_text(
                    state_file,
                    "\n".join(
                        f"{nid}\t{ts or ''}"
                        for nid, ts in sorted(current_notifications.items())
                    ),
                )

        except Exception as e:
            self.logger.error(f"Error checking notifications: {e}")

        return work_items

    def check_linear_notifications(self) -> list[WorkItem]:
        """Check for failed Linear notifications that can be retried.

        Returns:
            List of WorkItem for Linear notifications needing retry
        """
        work_items = []

        # Check standard locations for linear-notifications
        possible_dirs = [
            self.workspace / "logs" / "linear-notifications",
            self.workspace / "scripts" / "linear" / "logs" / "linear-notifications",
        ]

        notifications_dir = None
        for d in possible_dirs:
            if d.exists():
                notifications_dir = d
                break

        if not notifications_dir:
            return []

        try:
            # Find unprocessed notifications
            failed_notifications = []
            for f in notifications_dir.glob("*.json"):
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        continue
                    if not data.get("processed", True) and data.get("error"):
                        failed_notifications.append((f, data))
                except (OSError, ValueError):  # JSON and UTF-8 decode errors
                    continue

            if not failed_notifications:
                return []

            self.logger.info(
                f"Found {len(failed_notifications)} failed Linear notification(s)"
            )

            # Check if token is valid for retry
            linear_activity = (
                self.workspace / "scripts" / "linear" / "linear-activity.py"
            )
            if not linear_activity.exists():
                self.logger.debug(
                    "Linear activity script not found, skipping retry check"
                )
                return []

            result = subprocess.run(
                ["uv", "run", str(linear_activity), "token-status"],
                capture_output=True,
                text=True,
                timeout=30,
            )

            token_valid = result.returncode == 0 and "Expired: False" in result.stdout

            if not token_valid:
                self.logger.debug(
                    "Linear token still invalid, skipping notification retry"
                )
                return []

            # Create work items for retryable notifications
            for filepath, data in failed_notifications:
                payload = data.get("payload", {})
                error = data.get("error", "unknown")
                error_time = data.get("error_time", "")

                # Skip if too old (> 24 hours)
                if error_time:
                    try:
                        error_dt = datetime.fromisoformat(error_time)
                        age_hours = (
                            datetime.now(timezone.utc) - error_dt
                        ).total_seconds() / 3600
                        if age_hours > 24:
                            self.logger.debug(
                                f"Skipping old notification: {filepath.name} ({age_hours:.1f}h old)"
                            )
                            continue
                    except (ValueError, TypeError):
                        pass

                session = payload.get("agentSession", {})
                issue = session.get("issue", {})

                work_items.append(
                    WorkItem(
                        repo="linear",
                        item_type="linear_notification_retry",
                        number=0,
                        title=f"Retry: {issue.get('identifier', 'unknown')} - {issue.get('title', 'Unknown')}",
                        url=issue.get("url", filepath.name),
                        details=f"Failed Linear notification ({error}) ready for retry. File: {filepath.name}",
                    )
                )

        except Exception as e:
            self.logger.error(f"Error checking Linear notifications: {e}")

        return work_items

    def discover_work(self) -> list[WorkItem]:
        """Discover all work items across repositories.

        Returns:
            List of all discovered work items
        """
        all_work = []
        # Observations are only good for the discovery that made them.
        self._reset_observations()

        # Check notifications (global, not per-repo)
        self.logger.info("Checking notifications...")
        notification_work = self.check_notifications()
        all_work.extend(notification_work)

        # Check for failed Linear notifications that can be retried
        self.logger.info("Checking Linear notifications...")
        linear_work = self.check_linear_notifications()
        all_work.extend(linear_work)

        repos = self.discover_repositories()

        for repo in repos:
            self.logger.info(f"Checking {repo}...")

            # Check PR updates
            pr_work = self.check_pr_updates(repo)
            all_work.extend(pr_work)

            # Check CI failures
            ci_work = self.check_ci_failures(repo)
            all_work.extend(ci_work)

            # Check assigned issues
            issue_work = self.check_assigned_issues(repo)
            all_work.extend(issue_work)

            # Check outside-contributor PRs that need an initial review
            # (slow-lane, review-only; gated on CONTRIBUTOR_REVIEW_ONLY_V1)
            contributor_work = self.check_contributor_unreviewed(repo)
            # Discovery has already consumed legacy notification/activity
            # watermarks. Handle that work first rather than suppressing it
            # with a review-only session; an initial review can wait a poll.
            existing_targets = {(item.repo, item.number) for item in all_work}
            all_work.extend(
                item
                for item in contributor_work
                if (item.repo, item.number) not in existing_targets
            )

        return all_work

    def generate_prompt(self) -> str:
        """Generate prompt for project monitoring.

        Returns:
            Project monitoring prompt with discovered work
        """
        # Use cached work from has_work() - don't re-discover
        # Contributor reviews run in separate sessions in execute(), using the
        # shared review-only template. Never include them in this repair prompt.
        review_targets = {
            (item.repo, item.number)
            for item in self._discovered_work
            if item.item_type == "contributor_unreviewed"
        }
        work_items = [
            item
            for item in self._discovered_work
            if (item.repo, item.number) not in review_targets
        ]

        # A later discovery must not change which items this prompt acknowledges.
        self._prompt_work = list(work_items)
        if not work_items:
            if not self._discovered_work:
                self.logger.warning(
                    "No cached work items (has_work() may not have been called)"
                )
            return ""  # Review-only work is handled by execute().

        self.logger.info(f"Using {len(work_items)} cached work items")

        # Format work items
        work_description = "\n\n".join(
            f"**{item.item_type.replace('_', ' ').title()} in {item.repo}**:\n"
            f"- {item.details}\n"
            f"- URL: {item.url}"
            for item in work_items
        )

        return f"""You are {self.agent_name}, processing project-specific work via monitoring system.

**Current Time**: {datetime.now().strftime("%Y-%m-%d %H:%M UTC")}
**Context Budget**: 200k tokens (use ~160k for work, save ~40k margin)
**Time Limit**: {self.timeout}s ({self.timeout // 60} minutes) - wrap up by minute {max(self.timeout // 60 - 5, 5)}

**Work Found**:
{work_description}

## Required Workflow

Focus on EXECUTION over investigation. Three-step workflow like autonomous runs:

**Step 1**: Quick Investigation (5 min max)
- Read full PR/issue context (BOTH basic + comments views!)
- Understand what changed/what's needed
- Identify the actual problem

**Step 2**: Classification (2 min max)
Classify each work item:

**GREEN** (Do the work yourself):
- ✅ Bug fixes you can implement
- ✅ Type errors, linting issues
- ✅ Test failures you can fix
- ✅ Code review feedback application
- ✅ Documentation improvements
- ✅ Simple refactoring

**RED** (Comment with analysis only):
- ❌ Architectural decisions (needs maintainer)
- ❌ Infrastructure issues (CI config, deployment)
- ❌ Needs PR author input
- ❌ Breaking changes
- ❌ Missing credentials/access

**Step 3**: EXECUTION (20+ min - the main work!)
- For GREEN items: Implement fixes, test, commit, push
- For RED items: Post comprehensive analysis comment
- Don't stop early - make substantial progress
- Update PR/issue after completing work

## Git Workflow

**For External Repos** (gptme, gptme-webui, etc.):
- See **lessons/workflow/git-worktree-workflow.md**
- MUST use worktrees for PRs
- MUST update PR after fixing (don't just commit)
- Never commit directly to master/main

**Branch Verification (CRITICAL)**:
- Work item shows branch name: push to THAT branch
- Before pushing: `git branch -vv` → verify correct upstream
- If tracking wrong branch: `git branch --unset-upstream && git push -u origin <branch>`

**For Workspace Repo**:
- Can commit directly to master

## Critical File Operations

**Always use ABSOLUTE PATHS**:
- Correct: `{self.workspace}/journal/2025-11-25-topic.md`
- Wrong: `journal/2025-11-25-topic.md`

**Journal Location**:
- Create in workspace: `{self.workspace}/journal/YYYY-MM-DD-HHMMSS-description.md` (timestamp-based)

## Session Completion

**Brief Documentation** (2-5 min max):
1. Return to workspace: `cd {self.workspace}`
2. Create journal entry with timestamp: `journal/{datetime.now().strftime("%Y-%m-%d-%H%M%S")}-description.md`
3. Commit: `git add journal/*.md && git commit -m "docs(monitoring): session summary" && git push`
4. Use `complete` tool when finished

Begin processing the work now.
"""

    def execute(self, prompt: str) -> ExecutionResult:
        """Execute project monitoring.

        Args:
            prompt: Generated prompt

        Returns:
            ExecutionResult with exit code and status
        """
        # A legacy discovery batch can contain both repair and review work.
        # Execute each contributor in a fresh session so no generic repair,
        # push or merge instructions can leak into its review-only context.
        original_timeout = self.timeout
        self._session_work = []
        failure_code = 0
        timed_out = False
        last_result = None
        try:
            for item in self._discovered_work:
                if item.item_type != "contributor_unreviewed":
                    continue
                self.timeout = self._compute_timeout([item])
                review_prompt = render_main_prompt(
                    ItemPromptParams(
                        repo=item.repo,
                        number=item.number,
                        workspace=str(self.workspace),
                        detail=item.details,
                        author=self.author,
                        agent_name=self.agent_name,
                    ),
                    item_type=item.item_type,
                    title=item.title,
                    investigate="",
                    monitoring_rules="",
                    time_desc=f"{self.timeout}s",
                )
                # Record/clean each completed session once; leave the final
                # result for the normal run() -> post_run() lifecycle.
                if last_result is not None:
                    super().post_run(last_result)
                last_result = super().execute(review_prompt)
                failure_code = failure_code or last_result.exit_code
                timed_out = timed_out or last_result.timed_out
        finally:
            self.timeout = original_timeout

        if prompt:
            if last_result is not None:
                super().post_run(last_result)
            self._session_work = list(self._prompt_work)
            last_result = super().execute(prompt)

        if last_result is None:
            self.logger.info("No work found, skipping execution")
            return ExecutionResult(exit_code=0, timed_out=False)
        if failure_code or timed_out:
            # Batch status must not rewrite the final session's trajectory.
            self._final_session_result = last_result
            return ExecutionResult(
                exit_code=failure_code or last_result.exit_code,
                timed_out=timed_out or last_result.timed_out,
            )
        return last_result

    def post_run(self, result: ExecutionResult) -> None:
        """Record the actual final session, not an aggregate batch failure."""
        final_session = self._final_session_result
        self._final_session_result = None
        session = final_session if final_session is not None else result
        # The final session is the one that handles everything but contributor
        # reviews, which discovery finds again by itself.
        if self._session_work and session.success and not session.timed_out:
            self._unfinished.finish(self._session_work)
        self._session_work = []
        self._prompt_work = []
        super().post_run(session)
