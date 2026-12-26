"""Prompt generation utilities for run loops."""

import sys
from datetime import datetime
from pathlib import Path

# Python 3.10 compatibility: tomllib added in 3.11
if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None  # type: ignore[assignment]


def get_agent_name(workspace: Path) -> str:
    """Read agent name from workspace gptme.toml.

    Args:
        workspace: Path to workspace directory

    Returns:
        Agent name from config, or "Agent" as fallback
    """
    if tomllib is None:
        return "Agent"

    config_file = workspace / "gptme.toml"
    if config_file.exists():
        try:
            config = tomllib.loads(config_file.read_text(encoding="utf-8"))
            agent_config = config.get("agent", {})
            if isinstance(agent_config, dict):
                name = agent_config.get("name")
                if isinstance(name, str):
                    return name
        except (ValueError, OSError):
            pass
    return "Agent"


def generate_base_prompt(
    run_type: str,
    agent_name: str = "Agent",
    current_time: str | None = None,
    context_budget: int = 200000,
    additional_sections: str | None = None,
) -> str:
    """Generate base prompt template for run loops.

    Args:
        run_type: Type of run (autonomous, email, monitoring)
        agent_name: Name of the agent running the loop
        current_time: ISO formatted time (defaults to now)
        context_budget: Token budget for the run
        additional_sections: Additional prompt sections to append

    Returns:
        Generated prompt text
    """
    if current_time is None:
        current_time = datetime.now().astimezone().isoformat()

    prompt = f"""You are {agent_name}, running in {run_type} mode.

**Current Time**: {current_time}
**Context Budget**: {context_budget:,} tokens

"""

    if additional_sections:
        prompt += additional_sections

    return prompt


def read_prompt_template(template_file: Path) -> str:
    """Read prompt template from file.

    Args:
        template_file: Path to template file

    Returns:
        Template content
    """
    return template_file.read_text(encoding="utf-8")
