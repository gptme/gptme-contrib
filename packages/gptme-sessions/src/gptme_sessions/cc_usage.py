"""Shared usage helpers: Claude Code response identity and served-model fields."""

from typing import NamedTuple


def token_counter(value: object) -> int | None:
    """Return integer token counters without accepting bools or lossy floats."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


class CCUsage(NamedTuple):
    input_tokens: int | None
    output_tokens: int | None
    cache_creation_tokens: int | None
    cache_read_tokens: int | None

    @classmethod
    def parse(cls, usage: object) -> "CCUsage":
        data = usage if isinstance(usage, dict) else {}
        return cls(
            token_counter(data.get("input_tokens")),
            token_counter(data.get("output_tokens")),
            token_counter(data.get("cache_creation_input_tokens")),
            token_counter(data.get("cache_read_input_tokens")),
        )

    def key(self, message_id: object) -> tuple[str, int, int, int, int] | None:
        """Only consecutive blocks with a real id and unchanged usage may share a turn."""
        if not isinstance(message_id, str) or not message_id:
            return None
        return (
            message_id,
            self.input_tokens or 0,
            self.output_tokens or 0,
            self.cache_creation_tokens or 0,
            self.cache_read_tokens or 0,
        )


def _served_model_fields(served: list[str]) -> dict[str, object]:
    """Usage keys for the model(s) the provider reported serving.

    ``served_model`` is the last reported value (same last-seen rule as
    ``model``); ``served_models`` lists the distinct values, only when a
    session saw more than one (a mid-session fallback or reroute).
    """
    if not served:
        return {}
    fields: dict[str, object] = {"served_model": served[-1]}
    distinct = sorted(set(served))
    if len(distinct) > 1:
        fields["served_models"] = distinct
    return fields


def _served_model_value(value: object) -> str | None:
    if isinstance(value, str) and value and value != "<synthetic>":
        return value
    return None
