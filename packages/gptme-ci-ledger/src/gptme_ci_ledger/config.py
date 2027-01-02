"""The list of repositories and the guard limits, from one TOML file."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

GUARDS = (
    "cost",
    "slower_tests",
    "suite_growth",
    "repeats",
    "missed_faults",
    "false_alarms",
)


@dataclass(frozen=True)
class Repo:
    name: str
    #: Runner minutes per merged PR, used until the repository has a budget file.
    budget: float | None = None
    #: Workflow files whose pull request runs test only a part of the suite.
    partial_on_pr: tuple[str, ...] = ()
    #: Workflow files that publish something from every master commit, such as an image.
    publish_on_master: tuple[str, ...] = ()
    #: Artifacts with junit files, as name patterns. Needed for slower_tests and
    #: missed_faults.
    junit_artifacts: tuple[str, ...] = ()
    #: Guards that may raise an alert. The others are measured and shown only.
    guards: tuple[str, ...] = ()
    #: The jobs that write those artifacts, one each, as name patterns. Needed for
    #: suite_growth: without them nobody can tell a deleted test from a lost report.
    junit_jobs: tuple[str, ...] = ()
    #: Workflow files with the checks a merge requires. Needed for latency.
    required: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    repos: tuple[Repo, ...]
    limits: dict[str, float] = field(default_factory=dict)


DEFAULT_LIMITS = {
    "cost_over_budget": 0.25,
    "slower_seconds": 60.0,
    # Measured on 408 full runs of gptme/gptme, 12 December 2026 to 1 January 2027: with
    # no growth, 999 of 1,000 weeks stay below 2.7 minutes at eight runs a day.
    "suite_growth_minutes": 3.0,
    "repeat_share": 0.02,
    "missed_per_merge": 0.01,
    "false_alarms": 3.0,
}


def load(path: Path) -> Config:
    with path.open("rb") as f:
        data: dict[str, Any] = tomllib.load(f)
    unknown = set(data.get("limits", {})) - set(DEFAULT_LIMITS)
    if unknown:
        raise ValueError(f"{path}: unknown limits {sorted(unknown)}")
    repos = []
    for name, raw in data["repos"].items():
        guards = tuple(raw.get("guards", ()))
        if bad := set(guards) - set(GUARDS):
            raise ValueError(f"{path}: {name}: unknown guards {sorted(bad)}")
        repos.append(
            Repo(
                name=name,
                budget=raw.get("budget"),
                partial_on_pr=tuple(raw.get("partial_on_pr", ())),
                publish_on_master=tuple(raw.get("publish_on_master", ())),
                junit_artifacts=tuple(raw.get("junit_artifacts", ())),
                junit_jobs=tuple(raw.get("junit_jobs", ())),
                required=tuple(raw.get("required", ())),
                guards=guards,
            )
        )
    return Config(tuple(repos), {**DEFAULT_LIMITS, **data.get("limits", {})})
