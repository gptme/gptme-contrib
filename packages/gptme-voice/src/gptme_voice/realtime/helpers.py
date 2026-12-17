"""Small pure helpers for the realtime clients."""


def _without_handoff_tool(tools: list[dict]) -> list[dict]:
    """Drop the handoff tool when there is no target to hand off to.

    Advertising ``handoff_to_agent`` with an empty (or unservable) roster
    makes the model offer transfers that then fail. Callers pass the built-in
    tool list when ``available_agents`` is empty.
    """
    return [tool for tool in tools if tool.get("name") != "handoff_to_agent"]


def _display_name(name: str) -> str:
    """Capitalize the first character, preserving the rest of the name.

    ``str.capitalize()`` lowercases every later character, so it mangles
    multi-word display names: ``"Alice Smith".capitalize() == "Alice smith"``.
    Workspace-declared names are display names, so only the first character
    should be normalized.
    """
    return name[:1].upper() + name[1:] if name else name
