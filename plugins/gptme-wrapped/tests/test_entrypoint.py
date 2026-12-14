"""The installed entry point must expose the wrapped tool to gptme."""

from importlib.metadata import entry_points

from gptme.plugins.plugin import GptmePlugin
from gptme_wrapped.tools import tool


def test_installed_entry_point_exposes_wrapped_tool() -> None:
    (entry_point,) = entry_points(group="gptme.plugins", name="wrapped")
    plugin = entry_point.load()
    assert isinstance(plugin, GptmePlugin)
    assert plugin.name == "wrapped"
    assert plugin.tool_modules == ["gptme_wrapped.tools"]
    assert tool.name == "wrapped"
    assert {function.name for function in tool.functions} == {
        "wrapped_stats",
        "wrapped_report",
        "wrapped_heatmap",
        "wrapped_export",
    }
