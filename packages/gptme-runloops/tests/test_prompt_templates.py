"""Golden tests for the Greptile prompt templates.

The goldens under ``tests/goldens/prompt_templates/`` are the *captured
output of the bash builders* in ErikBjare/bob
``scripts/github/project-monitoring-lib.sh`` @
ca7aa17a2899dbe676fba7074fc5c4dd61d25fe4 (lines 425-470, 474-517, 886-912,
913-932), rendered for two parameter sets. :func:`render_instruction` must
match them byte-for-byte — this is what lets the later brain-side switchover
PR prove "same prompts out".

The two investigate goldens were re-captured from
c7f4ac657549d3254b716f4d8590617dcd853dba (ErikBjare/bob#1067), which fixed
the unbalanced-paren jq malformation in both ``build_item_investigate``
greptile arms.

Regenerate the goldens from a checkout of the brain repo with::

    source scripts/github/project-monitoring-lib.sh
    export item_repo=gptme/gptme-contrib item_number=1234 WORKSPACE=/home/bob/bob
    _build_local_greptile_fix_instructions > local_greptile_fix.bob.txt
    _build_cross_repo_greptile_refresh_instructions > cross_repo_greptile_refresh.bob.txt
    item_types="greptile_needs_fix"; build_item_investigate
    printf '%s' "$INVESTIGATE" > greptile_needs_fix.bob.txt
    item_types="greptile_needs_improvement"; build_item_investigate
    printf '%s' "$INVESTIGATE" > greptile_needs_improvement.bob.txt
    # ...and again with the second parameter set (see CONTEXTS below).

The shared closeout block now requires explicit prior-finding outcomes and actual
fix evidence, matching the shell helper's evidence contract rather than its old
claim that reviewer omission verifies repair. Those sections are Python drift
locks; preserve the surrounding captured bytes when refreshing them.

Two kinds now have goldens **ahead of the bash builders**:

- ``local_greptile_fix`` and ``cross_repo_greptile_refresh`` were hand-edited
  in gptme-contrib#1463 to add the ``pm-review-and-push`` step before the
  corresponding bash builders in ErikBjare/bob were updated.  For these two
  kinds the goldens serve as *drift locks on the Python output*, not parity
  proofs vs. bash.  Regenerating from bash will not produce matching goldens
  until ``_build_local_greptile_fix_instructions`` and
  ``_build_cross_repo_greptile_refresh_instructions`` in ErikBjare/bob are
  updated to emit the pm-review-and-push instruction.

``ai_review_fix`` is the one kind with **no bash source**: the bash never
routed the AI-review-below-floor block to a fix session, so there is nothing
to capture. Its goldens are generated from :func:`render_instruction` itself
and serve only as drift locks, not as parity proofs.

The ``gh api .../comments`` and ``.../reviews`` commands carry ``--paginate`` in
these goldens and in ``goldens/run_item/prompts.json``, ahead of the bash builders
(gptme-contrib#4311).

Newline conventions locked in here (see the module docstring):

- fix-instruction kinds render the heredoc's stdout **with** its trailing
  newline (the bash ``$(...)`` call site strips it);
- investigate kinds render the ``INVESTIGATE+=`` string **with** its leading
  and trailing newline.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from gptme_runloops import prompt_templates
from gptme_runloops.merge_lifecycle import InstructionKind
from gptme_runloops.prompt_templates import PromptContext, render_instruction

GOLDEN_DIR = Path(__file__).parent / "goldens" / "prompt_templates"

# Two parameter sets: the brain's own values (proving parity with what the
# bash renders in production) and a non-Bob agent (proving the Bob-specific
# bits are really parameters — Alice consumes this package too).
CONTEXTS: dict[str, PromptContext] = {
    "bob": PromptContext(
        repo="gptme/gptme-contrib", number=1234, workspace="/home/bob/bob"
    ),
    "alice": PromptContext(
        repo="ErikBjare/alice", number=7, workspace="/srv/agents/alice/workspace"
    ),
}

ALL_KINDS = tuple(InstructionKind)


# --- Golden parity ---


@pytest.mark.parametrize("kind", ALL_KINDS, ids=lambda k: k.value)
@pytest.mark.parametrize("ctx_name", sorted(CONTEXTS))
def test_render_matches_golden(kind: InstructionKind, ctx_name: str) -> None:
    golden = (GOLDEN_DIR / f"{kind.value}.{ctx_name}.txt").read_text()
    assert render_instruction(kind, CONTEXTS[ctx_name]) == golden


def test_every_kind_has_a_template() -> None:
    ctx = CONTEXTS["bob"]
    for kind in InstructionKind:
        assert render_instruction(kind, ctx)


def test_every_kind_and_context_has_a_golden() -> None:
    expected = {
        f"{kind.value}.{ctx}.txt" for kind in InstructionKind for ctx in CONTEXTS
    }
    assert {p.name for p in GOLDEN_DIR.glob("*.txt")} == expected


# --- Newline conventions ---


@pytest.mark.parametrize(
    "kind",
    [InstructionKind.LOCAL_GREPTILE_FIX, InstructionKind.CROSS_REPO_GREPTILE_REFRESH],
    ids=lambda k: k.value,
)
def test_fix_instruction_kinds_render_heredoc_stdout(kind: InstructionKind) -> None:
    out = render_instruction(kind, CONTEXTS["bob"])
    assert out.startswith("### Also: Address Greptile Review Findings")
    assert out.endswith(".\n") and not out.endswith("\n\n")


@pytest.mark.parametrize(
    "kind",
    [InstructionKind.REVIEWER_NEEDS_FIX, InstructionKind.REVIEWER_NEEDS_IMPROVEMENT],
    ids=lambda k: k.value,
)
def test_investigate_kinds_render_append_string(kind: InstructionKind) -> None:
    out = render_instruction(kind, CONTEXTS["bob"])
    assert out.startswith("\n### Greptile Score ")
    assert out.endswith(".\n") and not out.endswith("\n\n")


# --- Parameterization (nothing Bob-specific baked in) ---


@pytest.mark.parametrize("kind", ALL_KINDS, ids=lambda k: k.value)
def test_no_bob_paths_leak_into_other_agents_render(kind: InstructionKind) -> None:
    out = render_instruction(kind, CONTEXTS["alice"])
    assert "/home/bob" not in out
    assert "gptme/gptme-contrib" not in out


def test_helper_paths_derive_from_workspace() -> None:
    ctx = PromptContext(repo="o/r", number=1, workspace="/ws")
    assert ctx.resolved_greptile_helper == "/ws/scripts/github/greptile-helper.sh"
    assert (
        ctx.resolved_pr_address_script
        == "/ws/scripts/github/pr-address-wait-and-merge.sh"
    )


def test_explicit_helper_paths_override_workspace_derivation() -> None:
    ctx = PromptContext(
        repo="o/r",
        number=1,
        workspace="/ws",
        greptile_helper="/opt/tools/greptile.sh",
        pr_address_script="/opt/tools/pr-wait.sh",
        dispose_script="/opt/tools/dispose.py",
        pm_review_and_push="/opt/tools/pm-review-and-push.py",
    )
    cross = render_instruction(InstructionKind.CROSS_REPO_GREPTILE_REFRESH, ctx)
    assert "bash /opt/tools/greptile.sh trigger o/r 1" in cross
    assert "bash /opt/tools/pr-wait.sh --repo o/r 1" in cross
    assert "python3 /opt/tools/dispose.py o/r 1 --list" in cross
    assert "python3 /opt/tools/pm-review-and-push.py" in cross
    # Every helper path must be overridable together: one un-overridden default
    # is enough to point a non-Bob agent at a script that does not exist there.
    assert "/ws/scripts" not in cross


def test_dispose_script_defaults_to_the_workspace() -> None:
    cross = render_instruction(
        InstructionKind.CROSS_REPO_GREPTILE_REFRESH, PromptContext("o/r", 1, "/ws")
    )
    assert "python3 /ws/scripts/github/ai-review-dispose.py o/r 1 --list" in cross


def test_poll_budget_is_a_parameter_with_bash_default() -> None:
    default = render_instruction(
        InstructionKind.LOCAL_GREPTILE_FIX, PromptContext("o/r", 1, "/ws")
    )
    assert "POLL_BUDGET_SEC=1800 bash" in default
    custom = render_instruction(
        InstructionKind.LOCAL_GREPTILE_FIX,
        PromptContext("o/r", 1, "/ws", poll_budget_sec=600),
    )
    assert "POLL_BUDGET_SEC=600 bash" in custom


def test_number_accepts_str_and_int() -> None:
    as_int = render_instruction(
        InstructionKind.REVIEWER_NEEDS_FIX, PromptContext("o/r", 42, "/ws")
    )
    as_str = render_instruction(
        InstructionKind.REVIEWER_NEEDS_FIX, PromptContext("o/r", "42", "/ws")
    )
    assert as_int == as_str


# --- Preserved quirks (NOTE(parity) anchors) ---


@pytest.mark.parametrize(
    "kind",
    [InstructionKind.REVIEWER_NEEDS_FIX, InstructionKind.REVIEWER_NEEDS_IMPROVEMENT],
    ids=lambda k: k.value,
)
def test_investigate_jq_is_well_formed(kind: InstructionKind) -> None:
    # NOTE(parity): the bash investigate arms originally shipped a jq object
    # whose `body: (...` group was never closed — a runtime jq syntax error
    # the sibling pr_update arm did not have. The port preserved the quirk
    # (pinned here as test_investigate_jq_malformation_is_preserved) until
    # the bash was fixed in ErikBjare/bob#1067; both sides now render
    # balanced, parseable jq and this test pins the FIXED form.
    out = render_instruction(kind, CONTEXTS["bob"])
    jq_line = next(
        line for line in out.splitlines() if "split(" in line and "join(" in line
    )
    assert jq_line.count("(") == jq_line.count(")")


def test_step2_qualifier_drift_is_preserved() -> None:
    # NOTE(parity): "usually just P2 nits" (local) vs "usually P2 nits"
    # (cross-repo) — one-word drift between the two heredocs, preserved.
    ctx = CONTEXTS["bob"]
    local = render_instruction(InstructionKind.LOCAL_GREPTILE_FIX, ctx)
    cross = render_instruction(InstructionKind.CROSS_REPO_GREPTILE_REFRESH, ctx)
    assert "(usually just P2 nits, a SUBSET)" in local
    assert "(usually P2 nits, a SUBSET)" in cross


def test_local_fix_never_names_the_greptile_helper() -> None:
    # NOTE(parity): local PRs re-trigger via pr-address-wait-and-merge.sh
    # (internal trigger); only the cross-repo variant instructs an explicit
    # greptile-helper trigger. Intentional lane difference.
    ctx = CONTEXTS["bob"]
    local = render_instruction(InstructionKind.LOCAL_GREPTILE_FIX, ctx)
    cross = render_instruction(InstructionKind.CROSS_REPO_GREPTILE_REFRESH, ctx)
    assert "greptile-helper.sh" not in local
    assert f"greptile-helper.sh trigger {ctx.repo} {ctx.number}" in cross


# --- Disposition path must exist on every AI-review arm ---
#
# Regression guard for the gptme/gptme#3615 loop (2026-08-26): the
# `reviewer_needs_fix` arm told the worker to FIX and PUSH but gave it no way to
# dispose of a finding it judged a false positive. The worker did the only thing
# left — a top-level PR comment — which PM's `--require-inline-thread-reply`
# delivery check correctly refuses to count. Two dispatches graded effect=none,
# the retry budget burned down, and a stuck-PR escalation task was filed for a
# PR whose findings had actually been adjudicated. A golden alone does not guard
# this: goldens get regenerated. Assert the capability, not the bytes.

_AI_REVIEW_KINDS = tuple(k for k in InstructionKind if k.value.startswith("ai_review"))


@pytest.mark.parametrize("kind", _AI_REVIEW_KINDS, ids=lambda k: k.value)
def test_ai_review_arms_offer_a_disposition_path(kind: InstructionKind) -> None:
    """Every AI-review arm must name the reply-AND-resolve disposition tool."""
    rendered = render_instruction(kind, CONTEXTS["bob"])
    assert "ai-review-dispose.py" in rendered, (
        f"{kind.value} gives a worker no way to dispose of a false-positive "
        "finding; it will fall back to a top-level comment, which the PM "
        "delivery check grades as no effect"
    )


@pytest.mark.parametrize("kind", _AI_REVIEW_KINDS, ids=lambda k: k.value)
def test_ai_review_arms_warn_that_pr_comments_do_not_close_threads(
    kind: InstructionKind,
) -> None:
    """The distinction that caused the loop must be stated, not implied."""
    rendered = render_instruction(kind, CONTEXTS["bob"])
    assert "does not touch it" in rendered
    assert "Never resolve a human's review thread" in rendered


@pytest.mark.parametrize("ctx_name", sorted(CONTEXTS))
@pytest.mark.parametrize(
    "kind",
    [
        InstructionKind.LOCAL_GREPTILE_FIX,
        InstructionKind.CROSS_REPO_GREPTILE_REFRESH,
        InstructionKind.AI_REVIEW_FIX,
        InstructionKind.AI_REVIEW_NEEDS_FIX,
        InstructionKind.AI_REVIEW_NEEDS_IMPROVEMENT,
    ],
    ids=lambda k: k.value,
)
def test_closeout_requires_actual_fix_evidence_not_review_omission(kind, ctx_name):
    rendered = render_instruction(kind, CONTEXTS[ctx_name])
    assert "**fixed**" in rendered
    assert "**refuted/accepted**" in rendered
    assert "**still present**" in rendered
    assert "**unknown**" in rendered
    assert "summary-only findings" in rendered
    assert "regression test or code-path" in rendered
    assert "Omission from a re-review or an auto-resolved thread does not" in rendered
    assert "normal full review for new defects" in rendered
    assert "explicit maintainer request" in rendered
    assert "fix SHA or commit series" in rendered
    assert "--reason fixed" in rendered
    assert "--resolve-only" in rendered
    assert "Never resolve a human's review thread" in rendered
    assert "Re-running the review verifies" not in rendered
    assert "{dispose_script}" not in rendered


def test_comment_and_review_reads_get_every_page() -> None:
    """Without --paginate gh returns the 30 oldest and hides the newest findings."""
    source = Path(prompt_templates.__file__).read_text(encoding="utf-8")
    reads = re.findall(
        r"gh api repos/\{repo\}/(?:pulls|issues)/\{number\}/(?:comments|reviews) [^\n]*",
        source,
    )
    assert reads
    assert [r for r in reads if "--paginate" not in r and "-f " not in r] == []
