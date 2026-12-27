"""Peer reviews on the agent's own Claude Code login instead of OpenRouter.

Opt in with ``AI_REVIEW_CLAUDE_MODEL=<model id>``. Every automatically routed
review then runs its passes as one-shot ``claude -p`` calls
(:func:`gptme_review.panel.claude_transport`) and needs no OpenRouter credits.
``--engine llm`` and an explicit ``--model`` still go to OpenRouter.

The passes are independent samples of one model, as the OpenRouter consensus
runs them, so a finding still has to be seen by ``--min-agreement`` passes.
Setting the variable is the consent to send the swept repositories, private ones
included, to that login. Failures are not retried on OpenRouter: a refused login
must show up as a failed review, not as a bill.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from types import SimpleNamespace

from gptme_review import panel, routing, writer
from gptme_review.core import ReviewError, build_review_prompt

MODEL_ENV = "AI_REVIEW_CLAUDE_MODEL"


def claude_samples(model: str, passes: int) -> list[panel.PanelReviewer]:
    """*passes* reviewers with distinct keys: agreement is counted per key."""
    key = f"claude-code:{model}"
    return [
        panel.PanelReviewer(
            key=key if i == 1 else f"{key}#{i}",
            family="anthropic",
            transport="claude",
            model=model,
            price_backend="claude-code",
            price_model=model,
            pool="claude-sub",
        )
        for i in range(1, passes + 1)
    ]


class ClaudeRouting:
    """Admit ``subscription`` with Claude samples; the rest is the peer default."""

    def __init__(self, model: str) -> None:
        self.model = model

    def resolve_route(
        self,
        repo: str,
        *,
        engine: str = "auto",
        model: str | None = None,
        passes: int = 1,
        min_agreement: int = 1,
    ) -> routing.ReviewRoute:
        if engine != "subscription":
            return routing.resolve_route(
                repo,
                backend=routing.OpenRouterBackend(),
                engine=engine,
                model=model,
                passes=passes,
                min_agreement=min_agreement,
            )
        if model:
            raise ReviewError(
                f"--engine subscription runs {MODEL_ENV}={self.model}; "
                "drop --model or use --engine llm"
            )
        if not 1 <= min_agreement <= passes:
            raise ReviewError("review agreement must be between 1 and requested passes")
        return routing.ReviewRoute(
            "subscription",
            f"{MODEL_ENV} is set",
            claude_samples(self.model, passes),
        )

    def openrouter_unavailable(self) -> bool:
        return False


class ClaudeHost(writer.DefaultWriterHost):
    """Peer host whose reviews run on Claude Code."""

    def __init__(self, model: str) -> None:
        self.model = model

    def route_override(self, args: argparse.Namespace) -> tuple[str, str] | None:
        return "subscription", f"{MODEL_ENV}={self.model}"

    def subscription_review_call(
        self,
        args: argparse.Namespace,
        pr: Mapping[str, object],
        *,
        diff: str,
        contents: dict[str, str],
        note: str,
        label: str = "",
    ) -> tuple[list[dict], dict]:
        owner, repo = args.repo.split("/", 1)
        prompt = build_review_prompt(
            owner=owner,
            repo=repo,
            pr_number=args.number,
            pr_title=str(pr.get("title") or ""),
            pr_body=str(pr.get("body") or ""),
            diff=diff,
            file_contents=contents,
            extra_context=note or None,
        )
        print(f"{label}prompt: {len(prompt)} chars; {len(args.panel_reviewers)} passes")
        timeout = min(float(args.timeout), panel.PANEL_TIMEOUT_S)
        findings, usage = panel.panel_review(
            prompt,
            args.panel_reviewers,
            timeout=writer._stage_timeout(args, timeout, "subscription panel"),
            min_agreement=args.min_agreement,
            deadline=getattr(args, "deadline", None),
        )
        return findings, usage


def configure_subscription_plan(args: argparse.Namespace) -> dict[str, object]:
    """Attach the admitted samples and describe the plan (see ``writer``)."""
    reviewers, _skipped = args.panel_available
    args.panel_reviewers = list(reviewers)
    return {
        "engine": "subscription",
        "requested_passes": args.passes,
        "effective_passes": len(reviewers),
        "requested_min_agreement": args.min_agreement,
        "effective_min_agreement": args.min_agreement,
        "timeout_s": min(float(args.timeout), panel.PANEL_TIMEOUT_S),
        "reviewers": [r.key for r in reviewers],
        "families": [r.family for r in reviewers],
    }


def use_claude(io: SimpleNamespace, model: str) -> SimpleNamespace:
    """Bind the Claude hooks into a peer namespace from ``writer.default_io``."""
    io.WRITER_HOST = ClaudeHost(model)
    io.routing = ClaudeRouting(model)
    io.configure_subscription_plan = configure_subscription_plan
    return io
