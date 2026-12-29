"""Old import paths for the modules that moved to ``gptme_session_records``.

The record ledger, analytics and run-loop modules live in the
``gptme-session-records`` package (gptme/gptme-contrib#3328 step 3c).
``import gptme_sessions.store`` and friends keep working: this finder maps each
moved name to the same module object in ``gptme_session_records``, so
``mock.patch("gptme_sessions.store.X")`` patches the module the code uses.

A source checkout that has not installed the new package yet (an editable
``gptme-sessions`` whose workspace predates the split) falls back to the sibling
``packages/gptme-session-records/src`` directory. When neither is available the
finder declines, and the import fails with the usual ``ModuleNotFoundError``
for ``gptme_sessions.<name>``, which the reader CLI treats as a reader-only
install.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import CodeType, ModuleType

TARGET = "gptme_session_records"

MOVED = frozenset(
    {
        "accepted_yield",
        "analysis_inputs",
        "attribution",
        "blame",
        "classification",
        "cli",
        "cost",
        "comparison",
        "comparison_cli",
        "tool_breakdown",
        "deliverables",
        "dispatch_cause",
        "export_record",
        "failure_capture",
        "gptme_tool_calls",
        "grade_history",
        "harm_detect",
        "journal_path",
        "judge",
        "lesson_events",
        "post_session",
        "prompt_attention",
        "prompt_cli",
        "prompts",
        "reasoning",
        "reasoning_cli",
        "record",
        "replay",
        "repo_commits",
        "session_identity",
        "session_rows",
        "signals",
        "smell",
        "spans",
        "store",
        "subagent_summary",
        "thompson_sampling",
        "thread_inputs",
        "threads",
        "wake_summary",
        "workflow_cli",
    }
)


def _sibling_src() -> Path | None:
    """packages/gptme-sessions/src/gptme_sessions/_moved.py -> packages/gptme-session-records/src."""
    parents = Path(__file__).resolve().parents
    if len(parents) < 4:  # a frozen or vendored copy has no source tree around it
        return None
    # Only trust the checkout layout packages/<pkg>/src/<module>/_moved.py.
    # A non-checkout install (e.g. ``pip install --target /tmp/deps/vendor``)
    # has an arbitrary ancestor at parents[3]; appending a records tree found
    # there would import code the user never installed.
    if parents[1].name != "src" or parents[2].name != "gptme-sessions":
        return None
    sibling = parents[3] / "gptme-session-records" / "src"
    if not (sibling / TARGET / "__init__.py").is_file():
        return None
    return sibling


def records_available() -> bool:
    """True when ``gptme_session_records`` is importable, using the sibling fallback."""
    if TARGET in sys.modules:
        return True
    if importlib.util.find_spec(TARGET) is not None:
        return True
    sibling = _sibling_src()
    if sibling is not None and (sibling / TARGET / "__init__.py").is_file():
        sys.path.append(str(sibling))
        importlib.invalidate_caches()
        return importlib.util.find_spec(TARGET) is not None
    return False


def _target(fullname: str) -> str:
    return f"{TARGET}.{fullname.partition('.')[2]}"


class _MovedModuleAlias(importlib.abc.MetaPathFinder, importlib.abc.InspectLoader):
    def find_spec(
        self,
        fullname: str,
        path: object = None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        pkg, _, sub = fullname.partition(".")
        if pkg != "gptme_sessions" or sub not in MOVED or not records_available():
            return None
        # runpy uses the origin as sys.argv[0] for ``python -m``.
        target_spec = importlib.util.find_spec(_target(fullname))
        origin = target_spec.origin if target_spec is not None else None
        return importlib.machinery.ModuleSpec(fullname, self, origin=origin)

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType | None:
        return None

    def exec_module(self, module: ModuleType) -> None:
        # The import system returns sys.modules[name] after exec_module, so the
        # old name and the new one are the same object.
        name = module.__spec__.name  # type: ignore[union-attr]
        sys.modules[name] = importlib.import_module(_target(name))

    def is_package(self, fullname: str) -> bool:
        return False

    def get_source(self, fullname: str) -> str | None:
        spec = importlib.util.find_spec(_target(fullname))
        if spec is None or not isinstance(spec.loader, importlib.abc.InspectLoader):
            return None
        return spec.loader.get_source(_target(fullname))

    def get_code(self, fullname: str) -> CodeType | None:
        # ``python -m gptme_sessions.<moved>`` runs this code as __main__.
        spec = importlib.util.find_spec(_target(fullname))
        if spec is None or not isinstance(spec.loader, importlib.abc.InspectLoader):
            return None
        return spec.loader.get_code(_target(fullname))


if not any(isinstance(f, _MovedModuleAlias) for f in sys.meta_path):
    sys.meta_path.append(_MovedModuleAlias())
