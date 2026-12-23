"""Tests for gptodo tool plugin."""

from gptme_gptodo.tools.gptodo_tool import tool


def test_tool_spec():
    """Test that tool spec is properly defined."""
    assert tool.name == "gptodo"
    assert tool.desc
    assert tool.instructions
    assert tool.functions
    assert len(tool.functions) == 6


def test_functions_registered():
    """Test that all expected functions are registered."""
    func_names = {f.name for f in tool.functions}
    expected = {
        "delegate",
        "check_agent",
        "list_agents",
        "list_tasks",
        "task_status",
        "add_task",
    }
    assert func_names == expected


def test_list_tasks_requests_unbounded_output(monkeypatch):
    """The tool hands the whole listing to the agent.

    `gptodo list` now bounds its table to the newest 50 tasks by default, which
    would silently hide older tasks from an agent using this tool.
    """
    from gptme_gptodo.tools import gptodo_tool

    calls: list[tuple[str, ...]] = []

    def fake_run(*args: str, timeout: int = 30) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(gptodo_tool, "_run_gptodo", fake_run)
    gptodo_tool.list_tasks(state="all")
    gptodo_tool.list_tasks()
    assert calls == [
        ("list", "--limit", "0"),
        ("list", "--limit", "0", "--active-only"),
    ]
