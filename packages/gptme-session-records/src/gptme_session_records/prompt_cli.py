"""Summarize likely human inputs and parent-authored assignments separately."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import click

from .analysis_inputs import DISCOVER, discover_paths, selected_inputs
from .prompt_attention import Attention
from .prompts import Prompt, read_prompts
from .reasoning_cli import TOPICS, WORD, keywords, patterns, topic_words
from gptme_sessions.search import strip_controls

STYLE = patterns(
    {
        "checks": r"tests?|verify|validate|confirm|check|reproduce",
        "constraints": r"only|never|avoid|must|do not|don['’]t|read-only",
        "return_format": r"return|report|summarize|summary|output|reply",
        "question": r"what|why|how|where|when|which|could you|can you",
        "correction": r"actually|i meant|instead|correction|misunderstood|that['’]s wrong",
    }
)
TOPIC_PATTERNS = patterns(TOPICS)


def _time(p: Prompt, *, allow_naive: bool = False) -> datetime | None:
    if isinstance(p.timestamp, str):
        try:
            t = datetime.fromisoformat(p.timestamp.replace("Z", "+00:00"))
            if t.tzinfo:
                return t.astimezone(timezone.utc)
            if allow_naive:
                return t
        except (ValueError, OverflowError):
            pass
    return None


def _apply_zone(p: Prompt, zone: ZoneInfo) -> None:
    """Resolve local time only if it denotes a unique instant on the input host."""
    stamp = _time(p, allow_naive=True)
    if stamp is None or stamp.tzinfo:
        return
    local = stamp.replace(tzinfo=zone)
    # A clock change can skip a local time or make it occur twice.
    if local.utcoffset() == local.replace(fold=1).utcoffset():
        p.timestamp = local.isoformat()


# Count prompts containing each cue once. A prompt can have several.
DESIGN = patterns(
    {
        "prior_work": (
            r"(?:prior|earlier|previous|past) (?:work|sessions?|decisions?|attempts?|implementation|commits?)"
            r"|(?:inspect|search|check|grep|look (?:through|at|up)) (?:the )?(?:git )?(?:logs?|history|commits?)"
            r"|(?:existing|similar|other) (?:tools?|systems?|implementations?|solutions?|helpers?|scripts?|projects?)"
            r"|already (?:exists?|(?:have|does|do) (?:a|an|this|that|something)|support\w*|implement\w*)"
            r"|(?:done|tried|evaluated|benchmarked) (?:this|that|it) before"
            r"|(?:what|which) other (?:places|tools|systems)|existing (?:workflows?|playbooks?|libraries)"
        ),
        "reuse": (
            r"re-?us(?:e|es|ed|ing)|share (?:the |a )?(?:code|logic|implementation|helper)"
            r"|shared (?:code|logic|implementation|helper|constant|library|component)"
            r"|(?:share|sharing) (?:the )?same|(?:not |avoid )?duplicating (?:the |all )?features"
            r"|(?:avoid|stop) duplicat\w*|dedup(?:e|licat\w*)?|consolidat\w*|unify(?:ing)?|unification|reinvent\w*"
            r"|(?:hook|plug) into (?:the |our )?existing|(?:extend|build on) (?:the |our )?existing"
            r"|(?:other|any) (?:places|callers|places in the code) [^.?!]{0,80}(?:should use|use the same)"
        ),
        "placement": (
            r"belong(?:s)? (?:in|under|to|here|there)|(?:proper|right|better|wrong) (?:place|repo|location|layer|package)"
            r"|upstream(?:ing|ed)?|(?:put|move|extract|port) [^.?!]{0,65}?(?:to|into|in|under) "
            r"(?:the )?(?:[\w-]+(?:-core|-contrib)|core|contrib|[\w-]+ (?:repo|package|module))"
        ),
        "retirement": (
            r"deprecat\w*|obsolete|redundant|supersed\w*|retire (?:the |this |that )?\w+"
            r"|(?:remove|drop|replace|clean up|delete) (?:the )?(?:old|legacy|duplicate|unused|stale|existing)"
            r"|(?:still )?need both|(?:stale|obsolete) (?:tools?|scripts?|folders?|packages?)"
            r"|(?:remove|drop|replace) (?:the )?[\w-]+ (?:fallbacks?|workarounds?)"
        ),
        "redesign": (
            r"refactor\w*|re-?writ(?:e|ing|ten)\w*|re-?wrote|redesign\w*|restructur\w*"
            r"|(?:simplify|rethink) (?:the |this |our )?(?:architecture|design|approach|implementation|things)"
            r"|(?:start|build|implement) (?:it |this )?from scratch|technical debt"
        ),
    }
)


def _monthly(items: list[Prompt], files: dict[int, int]) -> list[dict]:
    months: dict[str, list[Prompt]] = defaultdict(list)
    for p in items:
        stamp = _time(p, allow_naive=True)
        months[stamp.strftime("%Y-%m") if stamp else "undated"].append(p)
    return [
        {
            "month": month,
            "files": len({files[id(p)] for p in rows}),
            "count": len(rows),
            "words": sum(len(WORD.findall(p.text)) for p in rows if p.text),
            "design_cues": dict(_design_counts(rows)),
        }
        for month, rows in sorted(months.items())
    ]


def _design_counts(items: list[Prompt]) -> Counter[str]:
    return Counter(
        name for p in items if p.text for name, pat in DESIGN.items() if pat.search(p.text)
    )


QUESTION_CUES = patterns(
    {
        "delivery": r"commit|push|merge|ship|pull request|pr|branch|release|deploy|ci",
        "continue": r"continue|proceed|go ahead|implement|start|keep going|tackle",
        "choice": r"which|prefer|rather|choose|option|instead|scope",
        "verification": r"test|tests|verify|check|confirm|reproduce|try|see",
        "handoff": r"issue|delegate|assign|document|record|journal|track",
        "migration": r"migrat\w*|consolidat\w*|re-?use|dedup\w*|clean ?up|remove|delete|replace",
    }
)
ASSENT = re.compile(
    r"(?:y|yes|yep|yeah|sure|ok|okay|do it|do that|please do|go|go ahead|proceed|agreed|continue|sounds good)[.! ]*",
    re.IGNORECASE,
)


def _question_followups(items: list[Prompt]) -> dict:
    """Count question cues and the *next input* separately. Cues can overlap."""
    groups: dict[str, list[Prompt]] = defaultdict(list)
    for p in items:
        if not p.question:
            continue
        cues = [k for k, pat in QUESTION_CUES.items() if pat.search(p.question)]
        for cue in cues or ["other"]:
            groups[cue].append(p)
    return {
        cue: {
            "count": len(rows),
            "words": sum(len(WORD.findall(p.text)) for p in rows)
            if any(p.text for p in rows)
            else None,
            "bare_assent": sum(
                bool(ASSENT.fullmatch(p.text.strip())) and not p.pasted_words for p in rows
            ),
            "design_cues": dict(_design_counts(rows)),
        }
        for cue, rows in groups.items()
    }


def _summary(items: list[Prompt], terms: int, examples: int) -> dict:
    sizes = [len(WORD.findall(p.text)) for p in items if p.text]
    topics: Counter[str] = Counter()
    styles: Counter[str] = Counter()
    questions: Counter[str] = Counter()
    words: Counter[str] = Counter()
    for p in items:
        if p.text:
            topics.update(topic_words(p.text, TOPIC_PATTERNS))
            styles.update(name for name, pattern in STYLE.items() if pattern.search(p.text))
        if p.question:
            questions.update(topic_words(p.question, TOPIC_PATTERNS))
        if terms:
            words.update(sorted(keywords(p.text)))
    return {
        "count": len(items),
        "words": sum(sizes) if sizes else None,
        "text_inputs": len(sizes),
        "pasted_words": sum(p.pasted_words for p in items),
        "median_words": median(sizes) if sizes else None,
        "evidence": dict(Counter(p.evidence for p in items)),
        "topic_words": dict(topics.most_common()),
        "style_cues": dict(styles),
        "design_cues": dict(_design_counts(items)),
        "following_questions": sum(bool(p.question) for p in items),
        "question_followups": _question_followups(items),
        "preceding_question_topic_words": dict(questions.most_common()),
        **({"terms": dict(words.most_common(terms))} if terms else {}),
        **(
            {"examples": [" ".join(strip_controls(p.text).split())[:220] for p in items[:examples]]}
            if examples
            else {}
        ),
    }


def _activity(items: list[Prompt], aw: Attention) -> dict:
    stamps = sorted(t for p in items if (t := _time(p)) is not None)
    states = Counter(aw.match(p.timestamp) for p in items)
    # The union is across sessions. A quick pair of replies shares time.
    seconds = 0.0
    covered = 0
    previous = None
    for end in stamps:
        start = end - timedelta(seconds=60)
        if previous is not None:
            start = max(start, previous)
        value = aw.active_seconds(start.isoformat(), end.isoformat())
        if value is not None:
            seconds += value
            covered += 1
        previous = end
    return {
        "at_submission": dict(states),
        "windows_with_data": covered,
        "terminal_seconds_in_preceding_minute_union": round(seconds, 1) if covered else None,
    }


def prompt_report(
    paths: tuple[Path, ...],
    harness: str | None = None,
    terms: int = 0,
    examples: int = 0,
    aw_file: Path | None = None,
    aw_host: str | None = None,
    monthly: bool = False,
    naive_timezone: str | None = None,
) -> dict:
    try:
        zone = ZoneInfo(naive_timezone) if naive_timezone is not None else None
    except ZoneInfoNotFoundError as e:
        raise ValueError("Unknown input time zone") from e
    groups: dict[tuple[str, str, str], list[Prompt]] = defaultdict(list)
    file_exclusions: Counter[str] = Counter()
    turn_exclusions: Counter[str] = Counter()
    files: dict[int, int] = {}
    analyzed = 0
    for _, fmt, rows in selected_inputs(paths, harness, file_exclusions):
        try:
            counts: Counter[str] = Counter()
            prompts = list(read_prompts(rows, fmt, counts))
        except (OSError, ValueError, TypeError, AttributeError):
            file_exclusions["unreadable_files"] += 1
            continue
        analyzed += 1
        turn_exclusions.update(counts)
        for p in prompts:
            if zone is not None:
                _apply_zone(p, zone)
            if monthly:
                files[id(p)] = analyzed
            groups[p.harness, p.source, p.model].append(p)
    report: dict = {
        "files": analyzed,
        **({"naive_timezone": zone.key} if zone is not None else {}),
        "file_exclusions": dict(file_exclusions),
        "excluded": dict(file_exclusions + turn_exclusions),
        "groups": [
            {
                "harness": h,
                "source": s,
                "parent_model": m or None,
                **_summary(items, terms, examples),
                **({"monthly": _monthly(items, files)} if monthly else {}),
            }
            for (h, s, m), items in sorted(groups.items())
        ],
    }
    if aw_file:
        # Fetch activity for every reported input, even if none has strong
        # provenance. Only explicit human submissions and structured replies
        # contribute to the combined attention estimate.
        sources = ("human", "reply", "likely", "unknown")
        inputs = [p for (_, s, _), items in groups.items() if s in sources for p in items]
        stamps = [t for p in inputs if (t := _time(p)) is not None]
        aw = (
            Attention.from_file(
                aw_file, host=aw_host, since=(min(stamps) - timedelta(seconds=61)).isoformat()
            )
            if stamps
            else Attention([])
        )
        human = [p for p in inputs if p.source in ("human", "reply")]
        report["activity"] = _activity(human, aw)
        replies = [p for p in human if p.question or p.source == "reply"]
        report["reply_activity"] = _activity(replies, aw)
        for group in report["groups"]:
            if group["source"] in sources:
                group["at_submission"] = dict(
                    Counter(
                        aw.match(p.timestamp) for p in groups[group["harness"], group["source"], ""]
                    )
                )
    return report


def render_prompts(report: dict) -> str:
    def counts(values: dict) -> str:
        return ", ".join(f"{key} {n}" for key, n in values.items())

    lines = [f"{report['files']} files · excluded {counts(report['excluded']) or 'none'}"]
    for g in report["groups"]:
        name = g["source"] + (" by " + g["parent_model"] if g["parent_model"] else "")
        volume = (
            f"{g['words']:,} words · median {g['median_words']}"
            if g["text_inputs"]
            else "no analyzed text"
        )
        lines.append(f"\n{g['harness']} / {name} · {g['count']} inputs · {volume}")
        if g["pasted_words"]:
            lines.append(f"  Excluded {g['pasted_words']:,} marked paste words")
        lines.append("  Evidence · " + counts(g["evidence"]))
        if g.get("at_submission"):
            lines.append("  Activity at submission · " + counts(g["at_submission"]))
        for key, label in (
            ("topic_words", "Topic words"),
            ("style_cues", "Prompts with cues"),
            ("design_cues", "Design and maintenance cues"),
            ("terms", "Terms"),
        ):
            if g.get(key):
                lines.append(f"  {label} · " + counts(g[key]))
        for month in g.get("monthly", []):
            volume = f"{month['count']} inputs · {month['files']} files · {month['words']} words"
            cues = counts(month["design_cues"])
            lines.append(f"  {month['month']} · {volume}" + (f" · {cues}" if cues else ""))
        if g["following_questions"]:
            lines.append(
                f"  {g['following_questions']} after a question · preceding question words by topic · "
                + counts(g["preceding_question_topic_words"])
            )
            for cue, data in g["question_followups"].items():
                detail = ""
                if data["words"] is not None:
                    detail = f" · {data['words']} words · {data['bare_assent']} bare assents"
                if data["design_cues"]:
                    detail += " · " + counts(data["design_cues"])
                lines.append(f"    {cue} · {data['count']} follow-ups{detail}")
        for example in g.get("examples", []):
            lines.append("  " + example)
    if "activity" in report:
        a = report["activity"]
        lines.append(
            "\nHuman-labelled inputs and structured replies · "
            + (counts(a["at_submission"]) or "none")
        )
        seconds = a.get("terminal_seconds_in_preceding_minute_union")
        if seconds is not None:
            lines.append(
                f"{seconds}s active in a terminal in the union of preceding minutes (any session)"
            )
    reply = report.get("reply_activity", {}).get("terminal_seconds_in_preceding_minute_union")
    if reply is not None:
        lines.append(f"{reply}s in the subset before structured replies or question follow-ups")
    return strip_controls("\n".join(lines))


@click.command("prompts")
@click.argument("paths", nargs=-1, type=click.Path(exists=True, path_type=Path))
@click.option(
    "--days",
    type=click.IntRange(1, 36500),
    default=7,
    show_default=True,
    help="Discovery window unless explicit paths are supplied.",
)
@click.option("--harness", type=click.Choice(list(DISCOVER)))
@click.option(
    "--terms", type=click.IntRange(0, 50), default=0, help="Show N private terms by prompt count."
)
@click.option(
    "--examples", type=click.IntRange(0, 20), default=0, help="Show N private excerpts per group."
)
@click.option(
    "--aw",
    "aw_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Local ActivityWatch export or Python v2 SQLite database.",
)
@click.option(
    "--monthly",
    is_flag=True,
    help="Group by UTC month, or recorded month for timestamps without offsets.",
)
@click.option(
    "--naive-timezone", help="IANA zone of the recording device for timestamps without offsets."
)
@click.option("--aw-host", help="Device used for input when ActivityWatch covers multiple hosts.")
@click.option("--json", "as_json", is_flag=True)
def prompts_cmd(
    paths: tuple[Path, ...],
    days: int,
    harness: str | None,
    terms: int,
    examples: int,
    aw_file: Path | None,
    aw_host: str | None,
    monthly: bool,
    naive_timezone: str | None,
    as_json: bool,
) -> None:
    """Compare input provenance, question follow-ups and subagent assignments.

    Human means the harness marked a human submission. Pasted or scripted
    content can still appear. ActivityWatch only corroborates focus.
    """
    if aw_host and not aw_file:
        raise click.UsageError("--aw-host requires --aw")
    try:
        report = prompt_report(
            paths or discover_paths(days, harness),
            harness,
            terms,
            examples,
            aw_file,
            aw_host,
            monthly,
            naive_timezone,
        )
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(report, indent=2) if as_json else render_prompts(report))
