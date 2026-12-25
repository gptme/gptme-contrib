"""
gptme Wrapped - Year-end analytics for your gptme usage.

Provides insights into token usage, costs, model preferences, and usage patterns.
"""

from gptme.plugins.plugin import GptmePlugin

__version__ = "0.2.0"

plugin = GptmePlugin(name="wrapped", tool_modules=["gptme_wrapped.tools"])

__all__ = ["plugin"]
