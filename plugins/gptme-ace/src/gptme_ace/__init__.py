"""
ACE - Agentic Context Engineering plugin for gptme.

Provides hybrid retrieval, semantic matching, and context optimization
for gptme's lesson system.

Based on ACE research (Stanford/SambaNova/UC Berkeley, October 2025):
- Treat prompts as "living playbooks" that evolve through generation, reflection, curation
- Addresses brevity bias and context collapse in LLM context management

Key Features:
- Hybrid lesson matching (keyword + semantic + effectiveness + recency)
- Semantic deduplication via embeddings
- Retrieval analytics and tracking
- Generator-Reflector-Curator pipeline for insight extraction and lesson evolution
"""

from gptme.tools import ToolSpec

from .applier import ApplierError, DeltaApplier
from .curator import CuratorAgent, Delta, DeltaOperation
from .embedder import LessonEmbedder
from .generator import (
    GeneratorAgent,
    Insight,
    ThoughtActionObservation,
    TrajectoryParser,
)
from .gptme_integration import GptmeHybridMatcher
from .hybrid_retriever import HybridConfig, HybridLessonMatcher
from .metrics import (
    CurationRun,
    InsightQuality,
    LessonImpact,
    MetricsCalculator,
    MetricsDB,
    get_default_metrics_db,
)
from .reflector import Pattern, RefinedInsight, ReflectorAgent
from .reviewer import DeltaReviewer, ReviewCriterion, ReviewDecision, ReviewResult
from .storage import InsightStorage, StoredInsight
from .visualization import cli as visualization_cli

__all__ = [
    "GptmeHybridMatcher",
    "HybridConfig",
    "HybridLessonMatcher",
    "LessonEmbedder",
    # Phase 2: Curator module
    "InsightStorage",
    "StoredInsight",
    "CuratorAgent",
    "Delta",
    "DeltaOperation",
    # Phase 5: Applier module
    "DeltaApplier",
    "ApplierError",
    # Phase 3: Generator module
    "GeneratorAgent",
    "TrajectoryParser",
    "Insight",
    "ThoughtActionObservation",
    # Phase 4: Reflector module
    "ReflectorAgent",
    "Pattern",
    "RefinedInsight",
    # Phase 5: Metrics module
    "CurationRun",
    "InsightQuality",
    "LessonImpact",
    "MetricsDB",
    "MetricsCalculator",
    "get_default_metrics_db",
    # Phase 5: Visualization CLI
    "visualization_cli",
    # Phase 5: Reviewer module
    "DeltaReviewer",
    "ReviewResult",
    "ReviewDecision",
    "ReviewCriterion",
    "plugin",
]

# Plugin instructions for gptme
_instructions = """
ACE is a set of command-line tools and a Python API for curating a `lessons/`
directory. Enabling it does not change which lessons gptme loads. Run the
commands from the workspace root, the folder that holds `lessons/`.

- `python -m gptme_ace.generator analyze LOG -o insights.json`: propose insights
  from a session log in which thoughts are `<think>` blocks and results `<system>`
  blocks. gptme's own `conversation.jsonl` can't be read.
- `python -m gptme_ace.reflector analyze insights.json -o patterns.json`: patterns
  across insights. This and the generator need `ANTHROPIC_API_KEY`.
- `python -m gptme_ace.reviewer status`, `review --delta-id ID`: score a proposed
  lesson change in `deltas/pending/`; `approve` or `reject` decides on it.
- `python -m gptme_ace.applier apply --delta-id ID --dry-run`: show what an
  approved change does to its lesson; without `--dry-run` it is written.
- `ace-viz dashboard`: counts of proposed, approved and applied changes.

Each command explains its options with `--help`.
"""

# Define the plugin specification
plugin = ToolSpec(
    name="ace",
    desc="Curate a lessons/ directory: propose, review and apply lesson changes",
    instructions=_instructions,
    available=True,
)
