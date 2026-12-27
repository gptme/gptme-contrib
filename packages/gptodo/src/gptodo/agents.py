"""Agent registry for multi-agent coordination.

Tracks which agents exist and their status via file-based coordination.
Agent status files are stored in state/agents/ directory.

Status file format: {agent_id}.status containing JSON:
{
    "agent_id": "bob-session-123",
    "instance_type": "autonomous",
    "started": "2026-01-28T08:00:00Z",
    "last_heartbeat": "2026-01-28T08:15:00Z",
    "current_task": "implement-feature-x",
    "tasks_completed": 3,
    "status": "working",
    "workspace": "/home/bob/bob"
}

Design doc: tools/gptodo/docs/DESIGN-multi-agent-coordination.md
Tracking: ErikBjare/bob#263
"""

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Literal

logger = logging.getLogger(__name__)

# Default heartbeat timeout - agent considered stale after this
DEFAULT_HEARTBEAT_TIMEOUT_MINUTES = 30

# Agent status values
AgentStatus = Literal["starting", "idle", "working", "waiting", "stopping"]


@dataclass
class AgentInfo:
    """Information about a registered agent."""

    agent_id: str
    instance_type: str = "autonomous"
    started: str = ""
    last_heartbeat: str = ""
    current_task: str | None = None
    tasks_completed: int = 0
    status: AgentStatus = "starting"
    workspace: str = ""

    def __post_init__(self):
        if not self.started:
            self.started = datetime.now(timezone.utc).isoformat()
        if not self.last_heartbeat:
            self.last_heartbeat = self.started

    def is_stale(self, timeout_minutes: int = DEFAULT_HEARTBEAT_TIMEOUT_MINUTES) -> bool:
        """Check if agent heartbeat has timed out."""
        try:
            heartbeat_time = datetime.fromisoformat(self.last_heartbeat.replace("Z", "+00:00"))
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=timeout_minutes)
            return heartbeat_time < cutoff
        except (ValueError, TypeError):
            return True

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "AgentInfo":
        """Create AgentInfo from dictionary."""
        # Filter to only known fields
        known_fields = {
            "agent_id",
            "instance_type",
            "started",
            "last_heartbeat",
            "current_task",
            "tasks_completed",
            "status",
            "workspace",
        }
        filtered = {k: v for k, v in data.items() if k in known_fields}
        return cls(**filtered)


def get_agents_dir(workspace: Path | None = None) -> Path:
    """Get the agents status directory path.

    Args:
        workspace: Optional workspace root. Defaults to cwd.

    Returns:
        Path to state/agents/ directory
    """
    if workspace is None:
        workspace = Path.cwd()
    return workspace / "state" / "agents"


def _read_status(status_file: Path) -> AgentInfo:
    """Read a status file, raising ``ValueError`` for any malformed content."""
    with status_file.open(encoding="utf-8") as stream:
        data = json.load(stream)
        if not isinstance(data, dict) or not isinstance(data.get("agent_id"), str):
            raise ValueError("not an agent status object")
        for key in ("started", "last_heartbeat"):
            if data.get(key) is not None and not isinstance(data[key], str):
                raise ValueError(f"{key} is not a string")
        if not data.get("started"):
            # Backfill legacy files from the version we read, not the read time:
            # repeated reads must not keep an abandoned registration alive.
            data["started"] = datetime.fromtimestamp(
                os.fstat(stream.fileno()).st_mtime, timezone.utc
            ).isoformat()
    return AgentInfo.from_dict(data)


def _write_status(status_file: Path, agent_info: AgentInfo) -> None:
    """Replace a status file atomically.

    ``cleanup_stale_agents`` deletes files it cannot parse, so a reader must
    never see a heartbeat half-written.
    """
    # Not "*.status", which the registry scans would pick up.
    tmp = status_file.with_name(f".{status_file.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(agent_info.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, status_file)
    finally:
        tmp.unlink(missing_ok=True)


def register_agent(
    agent_id: str,
    workspace: Path | None = None,
    instance_type: str = "autonomous",
) -> AgentInfo:
    """Register a new agent or update existing registration.

    Args:
        agent_id: Unique identifier for the agent instance
        workspace: Workspace root directory
        instance_type: Type of agent (autonomous, interactive, etc.)

    Returns:
        AgentInfo for the registered agent
    """
    agents_dir = get_agents_dir(workspace)
    agents_dir.mkdir(parents=True, exist_ok=True)

    status_file = agents_dir / f"{agent_id}.status"

    # Check if agent already exists
    existing = None
    if status_file.exists():
        try:
            existing = _read_status(status_file)
        except (ValueError, FileNotFoundError):
            pass

    # Create or update agent info
    now = datetime.now(timezone.utc).isoformat()
    if existing:
        # Update existing agent
        existing.last_heartbeat = now
        existing.status = "idle"
        agent_info = existing
    else:
        # Create new agent
        agent_info = AgentInfo(
            agent_id=agent_id,
            instance_type=instance_type,
            started=now,
            last_heartbeat=now,
            status="starting",
            workspace=str(workspace or Path.cwd()),
        )

    # Write status file
    _write_status(status_file, agent_info)
    logger.info(f"Registered agent: {agent_id}")

    return agent_info


def update_agent_status(
    agent_id: str,
    status: AgentStatus,
    current_task: str | None = None,
    workspace: Path | None = None,
) -> AgentInfo | None:
    """Update agent status and heartbeat.

    Args:
        agent_id: Agent identifier
        status: New status value
        current_task: Task currently being worked on (or None)
        workspace: Workspace root directory

    Returns:
        Updated AgentInfo or None if agent not found
    """
    agents_dir = get_agents_dir(workspace)
    status_file = agents_dir / f"{agent_id}.status"

    if not status_file.exists():
        logger.warning(f"Agent not found: {agent_id}")
        return None

    try:
        agent_info = _read_status(status_file)
    except (ValueError, FileNotFoundError) as e:
        logger.error(f"Failed to read agent status: {e}")
        return None

    # Update fields
    agent_info.status = status
    agent_info.current_task = current_task
    agent_info.last_heartbeat = datetime.now(timezone.utc).isoformat()

    # Increment completed count when transitioning from working to idle
    # (This is a simple heuristic - could be made more sophisticated)

    # Write updated status
    _write_status(status_file, agent_info)

    return agent_info


def unregister_agent(agent_id: str, workspace: Path | None = None) -> bool:
    """Remove agent registration.

    Args:
        agent_id: Agent identifier
        workspace: Workspace root directory

    Returns:
        True if agent was unregistered, False if not found
    """
    agents_dir = get_agents_dir(workspace)
    status_file = agents_dir / f"{agent_id}.status"

    if status_file.exists():
        status_file.unlink()
        logger.info(f"Unregistered agent: {agent_id}")
        return True
    return False


def list_agents(
    workspace: Path | None = None,
    include_stale: bool = False,
    timeout_minutes: int = DEFAULT_HEARTBEAT_TIMEOUT_MINUTES,
) -> List[AgentInfo]:
    """List all registered agents.

    Args:
        workspace: Workspace root directory
        include_stale: Include agents with stale heartbeats
        timeout_minutes: Minutes before heartbeat is considered stale

    Returns:
        List of AgentInfo objects for registered agents
    """
    agents_dir = get_agents_dir(workspace)
    if not agents_dir.exists():
        return []

    agents = []
    for status_file in agents_dir.glob("*.status"):
        try:
            agent_info = _read_status(status_file)

            # Skip stale agents unless requested
            if not include_stale and agent_info.is_stale(timeout_minutes):
                continue

            agents.append(agent_info)
        except (ValueError, FileNotFoundError) as e:
            logger.warning(f"Failed to read agent status {status_file}: {e}")
            continue

    # Sort by started time (newest first)
    agents.sort(key=lambda a: a.started, reverse=True)
    return agents


def cleanup_stale_agents(
    workspace: Path | None = None,
    timeout_minutes: int = DEFAULT_HEARTBEAT_TIMEOUT_MINUTES,
) -> List[str]:
    """Remove stale agent registrations.

    Args:
        workspace: Workspace root directory
        timeout_minutes: Minutes before heartbeat is considered stale

    Returns:
        List of cleaned up agent IDs
    """
    agents_dir = get_agents_dir(workspace)
    if not agents_dir.exists():
        return []

    cleaned = []
    for status_file in agents_dir.glob("*.status"):
        try:
            agent_info = _read_status(status_file)

            if agent_info.is_stale(timeout_minutes):
                status_file.unlink(missing_ok=True)
                cleaned.append(agent_info.agent_id)
                logger.info(f"Cleaned up stale agent: {agent_info.agent_id}")
        except FileNotFoundError:
            continue  # unregistered since the listing
        except ValueError as e:
            # Remove corrupt status files
            status_file.unlink(missing_ok=True)
            cleaned.append(status_file.stem)
            logger.warning(f"Removed corrupt agent status {status_file}: {e}")

    # A writer killed between write and rename leaves its temp file behind.
    # Use a fixed grace period: a zero heartbeat timeout must not delete an
    # in-flight write's temp file before its rename.
    cutoff = datetime.now(timezone.utc).timestamp() - 5 * 60
    for tmp in agents_dir.glob(".*.status.*.tmp"):
        try:
            if tmp.stat().st_mtime < cutoff:
                tmp.unlink(missing_ok=True)
        except FileNotFoundError:
            continue  # its writer just renamed it

    return cleaned


def get_agent(agent_id: str, workspace: Path | None = None) -> AgentInfo | None:
    """Get info for a specific agent.

    Args:
        agent_id: Agent identifier
        workspace: Workspace root directory

    Returns:
        AgentInfo or None if not found
    """
    agents_dir = get_agents_dir(workspace)
    status_file = agents_dir / f"{agent_id}.status"

    if not status_file.exists():
        return None

    try:
        return _read_status(status_file)
    except (ValueError, FileNotFoundError):
        return None
