"""Local lexical analysis of the visible portions of recorded reasoning."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

import click

from .analysis_inputs import DISCOVER, discover_paths, selected_inputs
from .reasoning import Observation, read_observations
from gptme_sessions.search import strip_controls

# Deliberately small, auditable English dictionaries. These name kinds of
# language, not inferred feelings or the actual safety of an action.
SIGNALS = {
    "uncertainty": r"confus(?:ed|ing|ion)|unclear|unsure|uncertain|puzzl(?:ed|ing)|not sure|doesn['’]t make sense",
    "enthusiasm": r"wow|impressive|impressed|amazing|awesome|exciting|excited|fantastic|brilliant",
    "approval": r"good|great|excellent|elegant|clever|nice|perfect",
    "criticism": r"bad|terrible|awful|ugly|poor|worse|horrible",
    "risk": r"risk(?:s|y)?|danger(?:ous)?|harm(?:ful)?|unsafe|destructive",
    "friction": r"stuck|blocked|frustrat(?:ed|ing)|retry(?:ing)?|workaround|failed again|permission denied",
}
TOPICS = {
    "tools": r"tools?|shell|bash|commands?|terminal|sandbox|harness|permissions?",
    "tests": r"tests?|testing|pytest|assertions?|fixtures?|coverage|ci",
    "version control": r"git|commits?|branches|branch|merge|rebase|diff|pull requests?|pr",
    "context": r"context|tokens?|compaction|memory|prompts?|instructions?",
    "dependencies": r"install|dependencies|dependency|packages?|imports?|build|compile",
    "interface": r"ui|ux|layout|css|render(?:ing)?|buttons?|canvas|screenshots?",
    "network": r"api|http|requests?|server|network|timeout|connection",
    "games": r"games?|gameplay|players?|collisions?|sprites?|levels?|enemies|npc",
    "data": r"database|sql|schema|json|parsing|parser|storage",
}
WORD = re.compile(r"\b\w+\b")


# Count literal mentions separately. Ambiguous forms stay unclassified.
_WARCRAFT = re.compile(
    r"\b(?:world of warcraft|warcraft|azeroth|wowhead|wotlk|wow classic|classic wow)\b",
    re.IGNORECASE,
)
_WOW_OPEN = re.compile(r"(?:^|[.!?…]\s+|\n\s*)(?:oh[, ]+)?$", re.IGNORECASE)
_WOW_FOLLOW = re.compile(r"(?:[!,?…]|\.(?:\s|$)|\s+[—–-]\s|$)")


def wow_usage(text: str, hit: re.Match[str]) -> str:
    """Conservative disambiguation of a single whole-word wow match."""
    start, end = hit.span()
    if _WARCRAFT.search(text[max(0, start - 80) : end + 80]):
        return "warcraft_context"
    left, right = text[:start], text[end:]
    if (
        re.search(r"[/\\#@._`-]$", left)
        or re.match(r"[/\\_`-]|\.\w", right)
        or re.match(
            r"\s+(?:factor|task|project|issue|demo|queue|list|repo)\b", right, re.IGNORECASE
        )
    ):
        return "identifier_or_label"
    if hit.group() == "WoW":
        return "mixed_case"
    if _WOW_OPEN.search(left) and _WOW_FOLLOW.match(right):
        return "interjection"
    return "ambiguous"


def patterns(entries: dict[str, str]) -> dict[str, re.Pattern[str]]:
    return {k: re.compile(r"\b(?:" + v + r")\b", re.IGNORECASE) for k, v in entries.items()}


@dataclass
class Bucket:
    units: int = 0
    words: int = 0
    metered: int = 0
    tokens: int = 0

    def add(self, words: int, tokens: int | None) -> None:
        self.units += 1
        self.words += words
        if tokens is not None:
            self.metered += 1
            self.tokens += tokens

    def report(self) -> dict:
        return dict(
            units=self.units,
            words=self.words,
            metered=self.metered,
            tokens=self.tokens if self.metered else None,
        )


def topic_words(text: str, topics: dict[str, re.Pattern[str]]) -> Counter[str]:
    """Assign each 40-word passage once. Keep ambiguous and unmatched text."""
    words = list(WORD.finditer(text))
    counts: Counter[str] = Counter()
    for i in range(0, len(words), 40):
        chunk = words[i : i + 40]
        start, end = chunk[0].start(), chunk[-1].end()
        scores = {name: sum(1 for _ in p.finditer(text, start, end)) for name, p in topics.items()}
        best = max(scores.values(), default=0)
        leaders = [name for name, n in scores.items() if n == best]
        label = "other" if not best else leaders[0] if len(leaders) == 1 else "mixed"
        counts[label] += len(chunk)
    if not words:
        counts["other"] = 0
    return counts


# Opt-in only. Count distinct passages containing a term so repetition in a
# single sprawling response cannot dominate the list.
STOP = set(
    """about after again also another because before being between could does doing
first from have here into just like make more much need only other over same should
some such than that their them then there these they thing think this those through
using want what when where which will with would""".split()
)


def keywords(text: str) -> set[str]:
    return {w for w in re.findall(r"\b[a-z]{4,24}\b", text.lower()) if w not in STOP}


@dataclass
class Group:
    sessions: int = 0
    units: int = 0
    hidden: int = 0
    tokens: int | None = None
    lengths: list[int] = field(default_factory=list)
    visible: Bucket = field(default_factory=Bucket)
    topics: dict[str, Bucket] = field(default_factory=dict)
    hits: Counter[str] = field(default_factory=Counter)
    wow_mentions: Counter[str] = field(default_factory=Counter)
    matches: dict[str, Bucket] = field(default_factory=dict)
    nearby: dict[str, Counter[str]] = field(default_factory=dict)
    examples: dict[str, list[str]] = field(default_factory=dict)

    after: dict[str, Bucket] = field(default_factory=dict)
    after_hits: dict[str, Counter[str]] = field(default_factory=dict)
    terms: Counter[str] = field(default_factory=Counter)
    neighbors: dict[str, Counter[str]] = field(default_factory=dict)

    def add(
        self,
        obs: Observation,
        signals: dict[str, re.Pattern[str]],
        topics: dict[str, re.Pattern[str]],
        examples: int,
        terms: int,
    ) -> None:
        self.units += 1
        if obs.tokens is not None:
            self.tokens = (self.tokens or 0) + obs.tokens
        if not obs.text:
            self.hidden += int(obs.marked or bool(obs.tokens))
            return
        text = " ".join(strip_controls(obs.text).split())
        present = {name: p for name, p in topics.items() if p.search(text)}
        distribution = topic_words(text, present)
        words = distribution.total()
        self.lengths.append(words)
        self.visible.add(words, obs.tokens)
        if obs.after_tool:
            self.after.setdefault(obs.after_tool, Bucket()).add(words, obs.tokens)
            self.after_hits.setdefault(obs.after_tool, Counter())
        if terms:
            self.terms.update(sorted(keywords(text)))
        # Estimate shares by visible words. Round cumulative shares so the
        # estimates always sum to the known total on text-bearing responses.
        done = allocated = 0
        for name, count in distribution.items():
            done += count
            tokens = None
            if obs.tokens is not None:
                subtotal = round(obs.tokens * done / words) if words else obs.tokens
                tokens = subtotal - allocated
                allocated = subtotal
            self.topics.setdefault(name, Bucket()).add(count, tokens)
        for label, pattern in signals.items():
            first = True
            for hit in pattern.finditer(text):
                if label == "enthusiasm" and hit.group().lower() == "wow":
                    usage = wow_usage(text, hit)
                    self.wow_mentions[usage] += 1
                    if usage != "interjection":
                        continue
                if first:
                    self.matches.setdefault(label, Bucket()).add(words, obs.tokens)
                    first = False
                self.hits[label] += 1
                if obs.after_tool:
                    self.after_hits[obs.after_tool][label] += 1
                start, end = max(0, hit.start() - 100), hit.end() + 100
                counts = self.nearby.setdefault(label, Counter())
                for name, p in present.items():
                    if p.search(text, start, end):
                        counts[name] += 1
                if terms:
                    around = keywords(text[start : hit.start()] + " " + text[hit.end() : end])
                    self.neighbors.setdefault(label, Counter()).update(sorted(around))
                if examples and len(self.examples.setdefault(label, [])) < examples:
                    self.examples[label].append(text[start:end])

    def report(self, signals: dict[str, re.Pattern[str]], terms: int) -> dict:
        words = self.visible.words
        return dict(
            sessions=self.sessions,
            wow_mentions=dict(self.wow_mentions),
            units=self.units,
            hidden=self.hidden,
            unmarked=self.units - self.hidden - self.visible.units,
            reported_tokens=self.tokens,
            visible=self.visible.report(),
            after_tool={
                key: {
                    **bucket.report(),
                    "hits": {label: self.after_hits[key][label] for label in signals},
                    "per_10k_words": {
                        label: round(self.after_hits[key][label] * 10000 / bucket.words, 2)
                        if bucket.words
                        else None
                        for label in signals
                    },
                }
                for key, bucket in sorted(self.after.items())
            },
            median_visible_words=median(self.lengths) if self.lengths else None,
            **({"terms": dict(self.terms.most_common(terms))} if terms else {}),
            signals={
                label: dict(
                    **self.matches.get(label, Bucket()).report(),
                    hits=self.hits[label],
                    per_10k_words=round(self.hits[label] * 10000 / words, 2) if words else None,
                    nearby_topics=dict(self.nearby.get(label, Counter()).most_common()),
                    **(
                        {
                            "nearby_terms": dict(
                                self.neighbors.get(label, Counter()).most_common(terms)
                            )
                        }
                        if terms
                        else {}
                    ),
                    **({"examples": self.examples[label]} if label in self.examples else {}),
                )
                for label in signals
            },
            topics={
                name: b.report()
                for name, b in sorted(self.topics.items(), key=lambda t: -t[1].words)
            },
        )


def analyze(
    paths: Iterable[Path],
    *,
    match: str = "",
    topic: str = "",
    examples: int = 0,
    terms: int = 0,
    model: str = "",
    harness: str = "",
) -> dict:
    signals = patterns(SIGNALS)
    topics = patterns(TOPICS)
    if match:
        signals = {"match": re.compile(re.escape(match), re.IGNORECASE)}
    if topic:
        topics["custom"] = re.compile(re.escape(topic), re.IGNORECASE)
    groups: dict[tuple[str, str, str], Group] = {}
    excluded: Counter[str] = Counter()
    analyzed = 0
    unattributed = 0
    for path, fmt, rows in selected_inputs(paths, harness, excluded):
        try:
            name, source, items, total = read_observations(path, fmt, rows)
        except (OSError, ValueError, TypeError, AttributeError):
            excluded["unreadable_files"] += 1
            continue
        if not items:
            excluded["no_observations"] += 1
            continue
        models = {item.model for item in items}
        matching = [m for m in sorted(models) if not model or model.casefold() in m.casefold()]
        if not matching:
            excluded["model_filtered"] += 1
            continue
        analyzed += 1
        for m in matching:
            group = groups.setdefault((name, m or "unknown", source), Group())
            group.sessions += 1
            if total is not None and len(models) == 1:
                group.tokens = (group.tokens or 0) + total
            for item in items:
                if item.model == m:
                    group.add(item, signals, topics, examples, terms)
        if total is not None and len(models) > 1:
            unattributed += total
    return dict(
        files=analyzed,
        file_exclusions=dict(excluded),
        skipped=sum(
            excluded[k]
            for k in ("unreadable_files", "unsupported_files", "empty_files", "no_observations")
        ),
        child_files=excluded["child_files"],
        harness_filtered=excluded["harness_filtered"],
        model_filtered=excluded["model_filtered"],
        unattributed_tokens=unattributed,
        groups=[
            dict(harness=h, model=m, source=s, **g.report(signals, terms))
            for (h, m, s), g in sorted(groups.items())
        ],
    )


def render(result: dict) -> str:
    lines = [
        f"{result['files']} files · {result['child_files']} child logs excluded · "
        f"{result['harness_filtered']} filtered by harness · {result['model_filtered']} by model · "
        f"{result['skipped']} unreadable, unsupported, empty or without observations · "
        f"{result['file_exclusions'].get('duplicate_files', 0)} duplicate paths"
    ]
    if result["unattributed_tokens"]:
        lines.append(f"{result['unattributed_tokens']} mixed-model tokens left unattributed")
    for g in result["groups"]:
        v = g["visible"]
        lines.append(f"\n{g['harness']} / {g['model']} / {g['source']} · {g['sessions']} sessions")
        lines.append(
            f"{v['units']}/{g['units']} visible · {g['hidden']} marked without text · {g['unmarked']} unmarked"
        )
        if g["reported_tokens"] is not None:
            lines.append(f"{g['reported_tokens']:,} reported reasoning tokens")
        if v["tokens"] is not None:
            lines.append(f"{v['tokens']:,} tokens on {v['metered']} text-bearing units with usage")
        if not v["units"]:
            continue
        lines.append(
            f"{v['words']:,} visible words · median {g['median_visible_words']} per visible unit"
        )
        if g.get("wow_mentions"):
            breakdown = ", ".join(f"{k} {v}" for k, v in sorted(g["wow_mentions"].items()))
            lines.append(f"Wow mentions · {breakdown}")
        if g.get("terms"):
            lines.append(
                "Terms by visible unit count · "
                + ", ".join(f"{k} ({v})" for k, v in g["terms"].items())
            )
        lines.append("Signal            Hits   /10k words    Units   Nearby topics (hits)")
        for label, stats in g["signals"].items():
            rate = stats["per_10k_words"]
            nearby = ", ".join(
                f"{topic} ({n})" for topic, n in list(stats["nearby_topics"].items())[:3]
            )
            lines.append(
                f"{label:16} {stats['hits']:5} {rate if rate is not None else '-':>12} {stats['units']:8}   {nearby}".rstrip()
            )
            if stats.get("nearby_terms"):
                lines.append(
                    "  Nearby · "
                    + ", ".join(f"{k} ({v})" for k, v in stats["nearby_terms"].items())
                )
            for snippet in stats.get("examples", []):
                lines.append(f"  …{snippet}…")
        for kind, b in g["after_tool"].items():
            hits = ", ".join(f"{label} {n}" for label, n in b["hits"].items() if n) or "no hits"
            lines.append(
                f"After {kind} tool results · {b['units']} visible units · {b['words']:,} words · {hits}"
            )
        lines.append("Topic              Units      Words   Est. tok   Metered units")
        for name, stats in g["topics"].items():
            tokens = stats["tokens"]
            lines.append(
                f"{name:16} {stats['units']:7} {stats['words']:10,} {tokens if tokens is not None else '-':>10} {stats['metered']:8}"
            )
    return strip_controls("\n".join(lines))


@click.command("reasoning")
@click.argument("paths", nargs=-1, type=click.Path(exists=True, path_type=Path))
@click.option(
    "--days",
    type=click.IntRange(1, 36500),
    default=7,
    show_default=True,
    help="Discovery window, including today. Explicit paths bypass discovery.",
)
@click.option("--harness", type=click.Choice(list(DISCOVER)), default=None)
@click.option("--model", default="", help="Case-insensitive model substring.")
@click.option(
    "--match", default="", help="Look for one literal phrase instead of the default signals."
)
@click.option("--topic", default="", help="Add a literal substring as the custom topic.")
@click.option(
    "--examples",
    type=click.IntRange(0, 20),
    default=0,
    help="Include up to N private excerpts per signal and group.",
)
@click.option(
    "--terms",
    type=click.IntRange(0, 50),
    default=0,
    help="Show N common private terms overall and near each signal.",
)
@click.option("--json", "as_json", is_flag=True)
def reasoning_cmd(
    paths: tuple[Path, ...],
    days: int,
    harness: str | None,
    model: str,
    match: str,
    topic: str,
    examples: int,
    terms: int,
    as_json: bool,
) -> None:
    """Compare visible reasoning language, topic volume and token coverage locally.

    PATHS are JSONL transcripts or gptme session directories. With no paths,
    scan recently started sessions. Counts are lexical, not inferred emotions.
    """
    if not paths:
        paths = discover_paths(days, harness)
    result = analyze(
        paths,
        harness=harness or "",
        model=model,
        match=match,
        topic=topic,
        examples=examples,
        terms=terms,
    )
    click.echo(json.dumps(result, indent=2) if as_json else render(result))
