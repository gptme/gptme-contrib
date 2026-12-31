"""Email processing run loop implementation.

Includes consecutive-failure backoff: if the same set of unreplied emails
keeps appearing after execution (indicating the LLM couldn't process them,
e.g. due to auth errors), we progressively skip runs to avoid burning tokens.

Backoff is implemented via the base class infrastructure (_check_backoff,
_record_backoff_success, _record_backoff_failure).
"""

import hashlib
import re
import subprocess
from pathlib import Path

from gptme_runloops.base import BaseRunLoop, WorkCheckError
from gptme_runloops.utils.execution import ExecutionResult
from gptme_runloops.utils.executor import Executor
from gptme_runloops.utils.prompt import generate_base_prompt, get_agent_name

# First line of the listing that `gptmail check-unreplied` prints with exit code 1
_LISTING_START = re.compile(r"^Found \d+ unreplied emails?\b", re.MULTILINE)


class EmailRun(BaseRunLoop):
    """Email processing run loop.

    Implements email workflow:
    - Sync emails via mbsync (in has_work, before lock)
    - Check for unreplied emails (in has_work, before lock)
    - Process with gptme if emails found (after lock acquired)

    Uses the base class backoff infrastructure to track consecutive runs
    where the same unreplied emails persist after execution, progressively
    skipping runs to avoid wasting tokens on unresolvable emails.
    """

    def __init__(
        self,
        workspace: Path,
        model: str | None = None,
        tool_format: str | None = None,
        executor: Executor | None = None,
    ):
        """Initialize email run.

        Args:
            workspace: Path to workspace directory
            model: Model override (e.g. "openai-subscription/gpt-5.3-codex")
            tool_format: Tool format override (markdown/xml/tool)
            executor: Backend executor (default: GptmeExecutor)
        """
        super().__init__(
            workspace=workspace,
            run_type="email",
            timeout=1200,  # 20 minutes
            lock_wait=False,  # Don't wait for lock
            model=model,
            tool_format=tool_format,
            executor=executor,
        )
        self._current_email_hash: str | None = None

    def _hash_email_set(self, description: str) -> str:
        """Create a hash of the unreplied email set for change detection."""
        return hashlib.sha256(description.encode()).hexdigest()[:16]

    def _sync_emails(self) -> None:
        """Sync emails from server via mbsync."""
        self.logger.info("Syncing emails via mbsync...")
        try:
            result = subprocess.run(
                ["mbsync", "-a"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if result.returncode == 0:
                self.logger.info("Successfully synced emails")
            else:
                self.logger.warning(
                    f"mbsync failed with exit code {result.returncode}: {result.stderr}"
                )
        except subprocess.TimeoutExpired:
            self.logger.error("mbsync timed out after 60s")
        except FileNotFoundError:
            self.logger.error("mbsync not found - is it installed?")
        except Exception as e:
            self.logger.error(f"Error running mbsync: {e}")

    def _sync_workspace_email(self) -> None:
        """Sync workspace email directory."""
        self.logger.info("Syncing workspace email directory...")
        try:
            result = subprocess.run(
                ["uv", "run", "python3", "-m", "gptmail", "sync-maildir"],
                capture_output=True,
                text=True,
                timeout=120,  # Increased from 30s - large mailboxes (11k+ emails) need more time
                cwd=self.workspace,
            )
            if result.returncode == 0:
                self.logger.info("Successfully synced workspace email directory")
            else:
                self.logger.warning(f"Email sync failed: {result.stderr}")
        except Exception as e:
            self.logger.error(f"Error syncing workspace email: {e}")

    def _list_unreplied(self) -> str:
        """Return gptmail's listing of unreplied emails, or "" if there are none.

        Raises:
            WorkCheckError: If the check itself failed
        """
        try:
            result = subprocess.run(
                ["uv", "run", "python3", "-m", "gptmail", "check-unreplied"],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=self.workspace,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            raise WorkCheckError(f"gptmail check-unreplied failed: {e}") from e

        if result.returncode == 0:
            return ""
        # Exit 1 means "has emails", but Python also exits 1 on a traceback or a
        # missing gptmail module, so the listing has to be there too.
        listing = _LISTING_START.search(result.stdout)
        if result.returncode == 1 and listing:
            return result.stdout[listing.start() :].strip()

        reason = result.stderr.strip() or result.stdout.strip() or "no output"
        raise WorkCheckError(
            f"gptmail check-unreplied failed with exit code {result.returncode}: "
            f"{reason[-2000:]}"
        )

    def has_work(self) -> bool:
        """Check if there are unreplied emails BEFORE acquiring lock.

        This syncs emails and checks for unreplied ones without taking
        a lock, so runs with no emails don't create calendar entries.

        Uses backoff via base class: if the same emails have been seen
        repeatedly without being resolved, progressively skips runs.

        Returns:
            True if there are unreplied emails to process

        Raises:
            WorkCheckError: If the check for unreplied emails failed
        """
        # Sync emails first
        self._sync_emails()
        self._sync_workspace_email()

        # Check if there are unreplied emails
        self.logger.info("Checking for unreplied emails...")
        output = self._list_unreplied()
        if not output:
            self.logger.info("No unreplied emails found")
            self._record_backoff_success()
            return False

        # First line has count, data rows start after header (line 2) and separator (line 3)
        lines = output.split("\n")
        desc = lines[0]
        first_email = lines[3].strip() if len(lines) > 3 else ""
        if "|" in first_email:
            sender, subject = [p.strip() for p in first_email.split("|")][:2]
            desc = f"{desc} - {sender}: {subject[:30]}..."

        # Check if this is the same email set we've been failing on
        self._current_email_hash = self._hash_email_set(output)
        if self._check_backoff(self._current_email_hash):
            return False

        self._work_description = desc
        self.logger.info(desc)
        return True

    def pre_run(self) -> bool:
        """Perform pre-run checks (git pull only since sync done in has_work).

        Returns:
            True if pre-run succeeded
        """
        # Just do git pull, email sync already done in has_work()
        return super().pre_run()

    def generate_prompt(self) -> str:
        """Generate prompt for email processing.

        Returns:
            Email processing prompt
        """
        # Get agent name from workspace config
        agent_name = get_agent_name(self.workspace)

        return generate_base_prompt(
            run_type="email",
            agent_name=agent_name,
            additional_sections=f"""
## Email Processing Task

Check for unreplied emails and respond appropriately:

```shell
# Check for unreplied emails
cd {self.workspace} && uv run python3 -m gptmail check-unreplied
```

After reviewing emails:
1. Read full thread: `uv run python3 -m gptmail read <message-id> --thread`
2. Compose thoughtful reply
3. Use reply command to create draft
4. Send the draft

Available commands:
- Check: `uv run python3 -m gptmail check-unreplied`
- Read: `uv run python3 -m gptmail read <message-id> --thread`
- Reply: `uv run python3 -m gptmail reply <message-id> "Reply text"`
- Send: `uv run python3 -m gptmail send <draft-message-id>`

Mark emails as no-reply-needed if they don't require response.

**Git Safety**:
- Create journal entries naturally to document your work
- Before committing: check git status is clean
- Only commit journals if no unrelated changes exist
- If git status is dirty: create journal but don't commit

Complete when all emails are addressed.
""",
        )

    def execute(self, prompt: str) -> ExecutionResult:
        """Execute email processing with gptme.

        Note: has_work() already confirmed there are emails to process,
        so we can proceed directly to execution.

        Args:
            prompt: Prompt text

        Returns:
            ExecutionResult with exit code and status
        """
        # has_work() already confirmed there are unreplied emails
        self.logger.info("Processing emails with gptme...")
        return super().execute(prompt)

    def post_run(self, result: ExecutionResult) -> None:
        """Track whether emails were actually resolved.

        If the same emails are still unreplied after execution,
        increment the failure counter to trigger backoff.
        """
        # Quick re-check: are the same emails still unreplied?
        try:
            output = self._list_unreplied()
            if not output:
                # All emails resolved — reset backoff
                self.logger.info("Post-run: all emails resolved, resetting backoff")
                self._record_backoff_success()
            else:
                # Emails still unreplied — check if same set
                post_hash = self._hash_email_set(output)
                if post_hash == self._current_email_hash:
                    self._record_backoff_failure(post_hash)
                else:
                    # Different set (some resolved, new ones appeared)
                    self.logger.info("Post-run: email set changed, resetting backoff")
                    self._record_backoff_success()
        except Exception as e:
            # The session is over: keep the backoff as it is and still record it
            self.logger.error(f"Post-run email check failed: {e}")

        # Chain to base class to record session and cleanup tmpdir
        super().post_run(result)
