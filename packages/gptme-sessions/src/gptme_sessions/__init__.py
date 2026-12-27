"""gptme-sessions — session tracking and analytics for agents.

Supports trajectories from gptme, Claude Code, Codex, Copilot, Grok, and Pi.
Provides append-only JSONL-based session records with query, stats,
and analytics capabilities. Designed for any agent to track
operational metadata across sessions.

Usage:
    from gptme_sessions import SessionRecord, SessionStore

    store = SessionStore(Path("state/sessions"))
    store.append(SessionRecord(harness="claude-code", model="opus", outcome="productive"))
    stats = store.stats()

The transcript reader is imported here directly. The record ledger, analytics and
run-loop names load on first use, so importing the reader never pulls them in
(gptme/gptme-contrib#3328).
"""

from __future__ import annotations

import sys
from importlib import import_module
from importlib.util import find_spec
from types import ModuleType
from typing import TYPE_CHECKING, Any

from . import _moved  # noqa: F401  (old paths of the moved record modules)
from .discovery import (
    decode_cc_project_path,
    discover_cc_sessions,
    discover_codex_sessions,
    discover_cursor_sessions,
    discover_copilot_sessions,
    discover_gptme_sessions,
    discover_agy_sessions,
    discover_gptme_extra_sessions,
    discover_grok_sessions,
    discover_pi_sessions,
    find_cc_session_file,
    parse_gptme_config,
    session_date_from_path,
    session_datetime_from_path,
)
from .pi import extract_usage_pi
from .trajectory import detect_format
from .transcript import (
    NormalizedMessage,
    SessionTranscript,
    SessionTree,
    SubagentNode,
    TRANSCRIPT_SCHEMA_VERSION,
    normalize_letta,
    read_session_tree,
    read_transcript,
    subagent_record_files,
)

if TYPE_CHECKING:
    from .attribution import (
        CostAttributionReport,
        LoadedRecords,
        SourceSessionRecord,
        TenantConfig,
        TenantRule,
        build_attribution_record,
        build_report,
        load_session_records,
        load_tenant_config,
        render_jsonl as render_cost_attribution_jsonl,
        render_markdown as render_cost_attribution_markdown,
    )
    from .classification import (
        Category,
        ClassificationResult,
        DEFAULT_CATEGORIES,
        classify_by_keywords,
        classify_by_llm,
        classify_session,
        judge_and_classify,
        normalize_category,
    )
    from .harm_detect import (
        NoSearchReposError,
        batch_detect_harm_revert,
        check_precision_on_ground_truth,
        detect_harm_revert,
        extract_commit_shas,
    )
    from .post_session import PostSessionResult, post_session
    from .record import (
        HARM_CATEGORY_LABELS,
        HARM_CATEGORY_TAXONOMY,
        MODEL_ALIASES,
        SessionRecord,
        normalize_model,
    )
    from .signals import (
        extract_from_path,
        extract_signals,
        extract_signals_cc,
        extract_signals_codex,
        extract_signals_copilot,
        extract_signals_pi,
        extract_usage_cc,
        extract_usage_codex,
        extract_usage_gptme,
        bookkeeping_commit_files,
        grade_signals,
        is_productive,
        reclassify_bookkeeping_commits,
    )
    from .spans import (
        SpanAggregates,
        ToolSpan,
        extract_spans_from_cc_jsonl,
        extract_spans_from_gptme_jsonl,
    )
    from .store import SessionStore
    from .subagent_summary import (
        classify_agent,
        empty_summary,
        summarize_session_tree,
        summarize_subagents,
    )
    from .thompson_sampling import (
        Bandit,
        BanditArm,
        BanditState,
        UpdateHook,
        UpdateHookError,
        UpdatePlan,
        load_bandit_means,
    )

# Public name -> (module, attribute). Keep in step with the TYPE_CHECKING imports
# above; tests/test_package_lazy_exports.py compares the two.
_LAZY_EXPORTS = {
    "CostAttributionReport": ("attribution", "CostAttributionReport"),
    "LoadedRecords": ("attribution", "LoadedRecords"),
    "SourceSessionRecord": ("attribution", "SourceSessionRecord"),
    "TenantConfig": ("attribution", "TenantConfig"),
    "TenantRule": ("attribution", "TenantRule"),
    "build_attribution_record": ("attribution", "build_attribution_record"),
    "build_report": ("attribution", "build_report"),
    "load_session_records": ("attribution", "load_session_records"),
    "load_tenant_config": ("attribution", "load_tenant_config"),
    "render_cost_attribution_jsonl": ("attribution", "render_jsonl"),
    "render_cost_attribution_markdown": ("attribution", "render_markdown"),
    "Category": ("classification", "Category"),
    "ClassificationResult": ("classification", "ClassificationResult"),
    "DEFAULT_CATEGORIES": ("classification", "DEFAULT_CATEGORIES"),
    "classify_by_keywords": ("classification", "classify_by_keywords"),
    "classify_by_llm": ("classification", "classify_by_llm"),
    "classify_session": ("classification", "classify_session"),
    "judge_and_classify": ("classification", "judge_and_classify"),
    "normalize_category": ("classification", "normalize_category"),
    "NoSearchReposError": ("harm_detect", "NoSearchReposError"),
    "batch_detect_harm_revert": ("harm_detect", "batch_detect_harm_revert"),
    "check_precision_on_ground_truth": ("harm_detect", "check_precision_on_ground_truth"),
    "detect_harm_revert": ("harm_detect", "detect_harm_revert"),
    "extract_commit_shas": ("harm_detect", "extract_commit_shas"),
    "PostSessionResult": ("post_session", "PostSessionResult"),
    "post_session": ("post_session", "post_session"),
    "HARM_CATEGORY_LABELS": ("record", "HARM_CATEGORY_LABELS"),
    "HARM_CATEGORY_TAXONOMY": ("record", "HARM_CATEGORY_TAXONOMY"),
    "MODEL_ALIASES": ("record", "MODEL_ALIASES"),
    "SessionRecord": ("record", "SessionRecord"),
    "normalize_model": ("record", "normalize_model"),
    "bookkeeping_commit_files": ("signals", "bookkeeping_commit_files"),
    "extract_from_path": ("signals", "extract_from_path"),
    "extract_signals": ("signals", "extract_signals"),
    "extract_signals_cc": ("signals", "extract_signals_cc"),
    "extract_signals_codex": ("signals", "extract_signals_codex"),
    "extract_signals_copilot": ("signals", "extract_signals_copilot"),
    "extract_signals_pi": ("signals", "extract_signals_pi"),
    "extract_usage_cc": ("signals", "extract_usage_cc"),
    "extract_usage_codex": ("signals", "extract_usage_codex"),
    "extract_usage_gptme": ("signals", "extract_usage_gptme"),
    "grade_signals": ("signals", "grade_signals"),
    "is_productive": ("signals", "is_productive"),
    "reclassify_bookkeeping_commits": ("signals", "reclassify_bookkeeping_commits"),
    "SpanAggregates": ("spans", "SpanAggregates"),
    "ToolSpan": ("spans", "ToolSpan"),
    "extract_spans_from_cc_jsonl": ("spans", "extract_spans_from_cc_jsonl"),
    "extract_spans_from_gptme_jsonl": ("spans", "extract_spans_from_gptme_jsonl"),
    "SessionStore": ("store", "SessionStore"),
    "classify_agent": ("subagent_summary", "classify_agent"),
    "empty_summary": ("subagent_summary", "empty_summary"),
    "summarize_session_tree": ("subagent_summary", "summarize_session_tree"),
    "summarize_subagents": ("subagent_summary", "summarize_subagents"),
    "Bandit": ("thompson_sampling", "Bandit"),
    "BanditArm": ("thompson_sampling", "BanditArm"),
    "BanditState": ("thompson_sampling", "BanditState"),
    "UpdateHook": ("thompson_sampling", "UpdateHook"),
    "UpdateHookError": ("thompson_sampling", "UpdateHookError"),
    "UpdatePlan": ("thompson_sampling", "UpdatePlan"),
    "load_bandit_means": ("thompson_sampling", "load_bandit_means"),
}

# ``import gptme_sessions; gptme_sessions.store`` worked for every module the
# eager ``__init__`` loaded. Only those are imported on attribute access: probing
# any other name (``hasattr(gptme_sessions, "cli")``) must not run a module.
_LAZY_MODULES = {module for module, _ in _LAZY_EXPORTS.values()} | {
    "cost",
    "deliverables",
    "failure_capture",
    "github_refs",
    "gptme_tool_calls",
    "lesson_events",
    "repo_commits",
    "session_identity",
    "session_rows",
    "shell_parse",
    "smell",
    "trajectory_identity",
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        module_name, attribute = _LAZY_EXPORTS[name]
        value = getattr(import_module(f"{__name__}.{module_name}"), attribute)
        globals()[name] = value
        return value
    if name in _LAZY_MODULES and find_spec(f"{__name__}.{name}") is not None:
        return import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})


class _Package(ModuleType):
    """Keep ``gptme_sessions.post_session`` bound to the function.

    The import system binds a submodule on its package after loading it. The
    eager import then replaced that with the function of the same name; without
    it, the public name would depend on who imported the submodule first.
    """

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "post_session" and isinstance(value, ModuleType):
            value = value.post_session
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _Package

__all__ = [
    "CostAttributionReport",
    "LoadedRecords",
    "SourceSessionRecord",
    "TenantConfig",
    "TenantRule",
    "build_attribution_record",
    "build_report",
    "load_session_records",
    "load_tenant_config",
    "render_cost_attribution_jsonl",
    "render_cost_attribution_markdown",
    "Category",
    "ClassificationResult",
    "DEFAULT_CATEGORIES",
    "classify_by_keywords",
    "classify_by_llm",
    "classify_session",
    "judge_and_classify",
    "normalize_category",
    "SessionRecord",
    "SessionStore",
    "HARM_CATEGORY_LABELS",
    "HARM_CATEGORY_TAXONOMY",
    "MODEL_ALIASES",
    "normalize_model",
    "detect_format",
    "extract_usage_cc",
    "extract_usage_codex",
    "extract_usage_gptme",
    "extract_usage_pi",
    "extract_from_path",
    "extract_signals",
    "extract_signals_cc",
    "extract_signals_codex",
    "extract_signals_copilot",
    "extract_signals_pi",
    "bookkeeping_commit_files",
    "grade_signals",
    "is_productive",
    "reclassify_bookkeeping_commits",
    "discover_gptme_sessions",
    "discover_cc_sessions",
    "find_cc_session_file",
    "discover_codex_sessions",
    "discover_cursor_sessions",
    "discover_copilot_sessions",
    "discover_agy_sessions",
    "discover_gptme_extra_sessions",
    "discover_grok_sessions",
    "discover_pi_sessions",
    "parse_gptme_config",
    "decode_cc_project_path",
    "session_date_from_path",
    "session_datetime_from_path",
    "Bandit",
    "BanditArm",
    "BanditState",
    "UpdateHook",
    "UpdateHookError",
    "UpdatePlan",
    "load_bandit_means",
    "post_session",
    "PostSessionResult",
    "NormalizedMessage",
    "SessionTranscript",
    "SessionTree",
    "SubagentNode",
    "TRANSCRIPT_SCHEMA_VERSION",
    "normalize_letta",
    "read_session_tree",
    "read_transcript",
    "subagent_record_files",
    "classify_agent",
    "empty_summary",
    "summarize_session_tree",
    "summarize_subagents",
    "SpanAggregates",
    "ToolSpan",
    "extract_spans_from_cc_jsonl",
    "extract_spans_from_gptme_jsonl",
    "NoSearchReposError",
    "batch_detect_harm_revert",
    "check_precision_on_ground_truth",
    "detect_harm_revert",
    "extract_commit_shas",
]
