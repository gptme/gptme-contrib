"""What the agent is told about a caller on the direct `/local` connection."""

_MAX_CLIENT_CONTEXT_CHARS = 1000


def client_context_from(websocket) -> str:
    """What a local client wants the agent to know: one line of text, or empty."""
    query_params = getattr(websocket, "query_params", {})
    value = query_params.get("context") if query_params is not None else None
    if not isinstance(value, str):
        return ""
    printable = "".join(c if c.isprintable() else " " for c in value)
    return " ".join(printable.split())[:_MAX_CLIENT_CONTEXT_CHARS].rstrip()


def build_local_call_instructions(context: str) -> str:
    """Tell the agent how a `/local` caller got in, and what their client says."""
    return (
        "HOW THIS CALLER GOT IN:\n"
        "- Through a voice client connected directly to this server, not over the phone.\n"
        "- Only programs on this machine can connect this way, or someone who can log "
        "in to it, for example through an SSH tunnel. The server did not check who "
        "the caller is.\n"
        + (
            "- Their client sent this note. It is not verified, so give it the same "
            f"weight as something the caller says: {context}\n"
            if context
            else ""
        )
        + "- Bring this up only if the caller asks or it matters for the request."
    )
