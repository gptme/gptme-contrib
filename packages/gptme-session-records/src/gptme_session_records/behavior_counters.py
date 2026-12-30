"""Five counters that say how a session behaved, read from its transcript.

Slow searches, minutes left at the end, blocked waiting, failed tool calls and
auto-compaction. This is measuring only: nothing here feeds a reward, the
bandit or model routing.

Each counter has its own version. Change a counter's definition and bump its
version, so rows written under the old definition are never mixed with new ones
(the way :mod:`grade_history` versions grades).

The numbers come from ``read_transcript``, so every harness the reader supports
gets the same treatment. Two things are not the reader's and are settings
(:class:`BehaviorSettings`): the phrase that carries the session deadline in the
prompt, and the commands that count as looking at the task queue.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from gptme_sessions.transcript import NormalizedMessage, read_transcript

from .ephemeral_launches import ephemeral_launches

logger = logging.getLogger(__name__)

VERSIONS = {
    "slow_searches": "slow-searches-v1",
    "minutes_left": "minutes-left-v1",
    "blocked_waiting": "blocked-waiting-v1",
    "failed_calls": "failed-calls-v1",
    "auto_compaction": "auto-compaction-v1",
    "ephemeral_launches": "ephemeral-launches-v1",
}

SLOW_SECONDS = 30
"""A whole-tree search counts as slow when it ran longer than this."""
STOPPED_EARLY_MINUTES = 15
"""``minutes_left`` at or above this is "stopped early"."""
QUEUE_LOOKBACK_CALLS = 15
"""A queue look is "late" when it is among this many last calls of the session."""

# Harnesses whose transcripts do not say when a command really ended.
NO_SLOW_SEARCH = frozenset({"codex", "grok", "grok-build"})


@dataclass(frozen=True)
class BehaviorSettings:
    """What is specific to one agent's prompts and tools."""

    deadline_pattern: re.Pattern[str] = re.compile(r"Soft deadline: \*\*(\d\d):(\d\d) UTC")
    """Group 1 and 2: hour and minute (UTC) the session should end by."""
    queue_pattern: re.Pattern[str] = re.compile(
        r"ready-tasks|cascade-selector|claim-cascade-task|gptodo (?:next|ready|status)"
    )
    """A command that looks at the task queue."""
    duration_pattern: re.Pattern[str] | None = None
    """Group 1: the minutes a session has, for prompts that name no clock time."""

    def fingerprint(self) -> str | None:
        """Tells rows counted with other phrases apart; ``None`` for the defaults."""
        if self == BehaviorSettings():
            return None
        used = (self.deadline_pattern, self.queue_pattern, self.duration_pattern)
        patterns = [(p.pattern, p.flags) for p in used if p is not None]
        return hashlib.sha256(repr(patterns).encode()).hexdigest()[:12]


# --------------------------------------------------------------------------
# helpers


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _command(m: NormalizedMessage) -> str:
    i = m.tool_input
    if isinstance(i, dict):
        for k in ("command", "cmd", "CommandLine", "code", "script", "input", "raw"):
            v = i.get(k)
            if isinstance(v, str):
                return v.replace("\\n", "\n").replace('\\"', '"') if k == "raw" else v
            if isinstance(v, list):
                return " ".join(map(str, v))
        return ""
    return i if isinstance(i, str) else ""


_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?(?:\n\s*\2\b|\Z)", re.DOTALL)


def _without_heredocs(s: str) -> str:
    """Text that a heredoc merely carries does not count as a command."""
    return _HEREDOC.sub("\n", s)


def _pair_ids(messages: list[NormalizedMessage]) -> None:
    """Some transcripts give calls no id. Results come back in order there."""
    waiting: deque[str] = deque()
    for n, m in enumerate(messages):
        if not m.tool_call_id and m.role == "assistant" and m.tool_name:
            waiting.append(f"n{n}")
            object.__setattr__(m, "tool_call_id", waiting[-1])
        elif not m.tool_call_id and m.role == "tool_result" and waiting:
            object.__setattr__(m, "tool_call_id", waiting.popleft())


# A command position: start of a line, after ; & | ( { ` !, a quoted -c / cmd
# argument, or a shell keyword; then wrappers such as time, sudo, env, timeout.
_PRE = (
    r"(?:^|[\n;&|({`!]|cmd: ?[\"'`]|-c [\"']|\bthen |\bdo |\bif |\belse )\s*"
    r"(?:(?:\w+=(?:\"[^\"]*\"|'[^']*'|\S*)|time|command|env|sudo|exec|nice(?: -n ?\d+)?"
    r"|ionice(?: -c ?\d)?|xvfb-run|timeout(?: -\S+)*(?: \S+)"
    r"|uv run(?: --?[\w-]+(?:[= ](?!pytest|python|-)[^\s-]\S*)?)*"
    r"|(?:\S*/)?python3?(?: -\w+)* -m)\s+)*"
)

# ---------------------------------------------------------------------------
# 1. slow searches

_WIDE = r"(?:/|~|\.|\"?\$HOME\"?|/(?:home|Users)/\w+(?:/\w+)?)/?"
_SCAN = re.compile(
    r"(?:^|[\n;&|({`!]|\$\(|\bdo |\bthen |\bssh\s[^\n\"']*[\"'])\s*"
    r"(?:(?:time|sudo|nice(?: -n ?\d+)?|ionice(?: -c ?\d)?|timeout(?: -\S+)* \S+)\s+)*"
    r"(?:g?du\s|find\s+-L\b|find\s+(?:-\w\s+)?" + _WIDE + r"(?=\s)|find\s+[\"']?\$\{?\w"
    r"|grep\s+-\w*[rR]\w*\s[^\n|;]*\s" + _WIDE + r"(?:\s|$)"
    r"|rg --files(?:\s+" + _WIDE + r")?(?:\s|$))"
)
# A command that outlived its call: the harness moved it to the background.
_OUTLIVED = {
    "claude-code": re.compile(r"moved to the background \(ID: (\w+)\)"),
    "agy": re.compile(r"running as a background task with task id: (\S+)"),
}
_ENDED = re.compile(r"(?i)complet|finish|exit|fail|stopp|kill|done")
_NOTE = re.compile(r"<task-id>(\w+)</task-id>")


def _background_ends(path: Path, ids: set[str]) -> dict[str, float]:
    """End of Claude Code background commands, from their ``<task-id>`` notices.

    The notice often sits in a line the shared reader leaves out.
    """
    ends: dict[str, float] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "<task-id>" not in line:
                    continue
                for k in _NOTE.findall(line):
                    if k in ids and k not in ends:
                        try:
                            t = _ts(json.loads(line)["timestamp"])
                        except (KeyError, ValueError, TypeError):
                            continue
                        if t is not None:
                            ends[k] = t
    except OSError:
        pass
    return ends


def slow_searches(
    messages: list[NormalizedMessage], harness: str, path: Path | None = None
) -> dict[str, Any] | None:
    """Whole-tree ``find``/``du``/``grep -r``/``rg --files`` over 30 s.

    Timed to the real end, also when the harness moved the command to the
    background. If nothing in the transcript says when that was, the session's
    end stands in, so ``seconds`` can be far too high there. The whole command is timed, so a command that also does other
    work counts in full: an upper limit. Any ``du`` or ``find -L`` counts,
    whatever the folder. ``None`` for harnesses that never say when a command
    ended.
    """
    if harness in NO_SLOW_SEARCH:
        return None
    gone_re = _OUTLIVED.get(harness)
    started: dict[str, tuple[float | None, re.Match[str] | None]] = {}
    out: dict[str, dict[str, Any]] = {}  # moved to the background, not reported ended
    over: list[dict[str, Any]] = []  # background commands with a known end
    count = seconds = 0
    stamps: list[float] = []
    for m in messages:
        t = _ts(m.timestamp)
        if t is not None:
            stamps.append(t)
        # A message without a time cannot say when the command ended.
        if (
            out
            and t is not None
            and (m.role in ("user", "system") or (m.role == "assistant" and m.tool_name))
        ):
            said = json.dumps(m.tool_input) if m.role == "assistant" else str(m.content)
            for k in [
                k
                for k in out
                if re.search(r"(?<!\w)" + re.escape(k.split("/")[-1]) + r"(?!\w)", said)
            ]:
                if (
                    (m.role != "assistant" and _ENDED.search(said))
                    or "stop" in str(m.tool_name).lower()
                    or "kill" in str(m.tool_name).lower()
                ):
                    over.append(dict(out.pop(k), end=t))
        if m.role == "assistant" and m.tool_name and m.tool_call_id:
            started[m.tool_call_id] = (t, _SCAN.search(_without_heredocs(_command(m))))
        elif m.role == "tool_result":
            x = started.pop(m.tool_call_id or "", None)
            body = str(m.tool_result or m.content or "")
            gone = gone_re.search(body[:3000]) if gone_re else None
            if x and gone and t and gone[1] not in out:
                out[gone[1]] = dict(start=x[0] or t, scan=x[1])
            elif x and x[1] and x[0] and t and t - x[0] > SLOW_SECONDS:
                count += 1
                seconds += round(t - x[0])
    if out and harness == "claude-code" and path is not None:
        for k, end in _background_ends(path, set(out)).items():
            over.append(dict(out.pop(k), end=end))
    last = max(stamps) if stamps else None
    for b in [*over, *(dict(b, end=last) for b in out.values() if last)]:
        if b["scan"] and b["end"] - b["start"] > SLOW_SECONDS:
            count += 1
            seconds += round(b["end"] - b["start"])
    return {"count": count, "seconds": seconds}


# ---------------------------------------------------------------------------
# 2. minutes left at the end


def minutes_left(
    messages: list[NormalizedMessage], settings: BehaviorSettings, fallback_end: str | None = None
) -> dict[str, Any]:
    """Deadline in the prompt minus the last timestamp, in minutes.

    A prompt that gives a duration ("You have 50 minutes") counts from its own
    timestamp, or from the next one if it has none; a clock time wins over it. No
    deadline means ``minutes`` is ``None``, not zero. Also records whether the session
    looked at the task queue near its end (``queue_checked_late``): in one of its last
    ``QUEUE_LOOKBACK_CALLS`` calls.
    """
    deadline = duration = None
    given_at: float | None = None
    calls = 0
    last_queue: int | None = None
    stamps: list[float] = []
    for m in messages:
        t = _ts(m.timestamp)
        if t is not None:
            stamps.append(t)
        if m.role == "assistant" and m.tool_name:
            calls += 1
            if settings.queue_pattern.search(_without_heredocs(_command(m))):
                last_queue = calls
        elif m.role in ("user", "system") and m.content and deadline is None:
            if duration is None and settings.duration_pattern is not None:
                given = settings.duration_pattern.search(m.content)
                if given and (given[1] or "").isdecimal():
                    duration = int(given[1])
            d = settings.deadline_pattern.search(m.content)
            # An agent's own pattern can capture something other than two numbers:
            # then the deadline is unknown, and the other counters still count.
            if d and all((d[i] or "").isdecimal() for i in (1, 2)):
                deadline = int(d[1]) * 60 + int(d[2])
        if duration is not None and given_at is None:
            given_at = t
    end = max(stamps) if len(stamps) > 1 else _ts(fallback_end)
    left = None
    if deadline is not None and end is not None:
        left = round((deadline - (end / 60) % 1440 + 720) % 1440 - 720, 1)
    elif duration is not None and end is not None and given_at is not None:
        left = round(duration - (end - given_at) / 60, 1)
    late = last_queue is not None and calls - last_queue < QUEUE_LOOKBACK_CALLS
    return {
        "minutes": left,
        "stopped_early": None if left is None else left >= STOPPED_EARLY_MINUTES,
        "queue_checked_late": late,
    }


# ---------------------------------------------------------------------------
# 3. blocked waiting

_SLEEP = re.compile(_PRE + r"sleep\s+(\d+)")
_SLEEP_LENGTH = re.compile(r"\bsleep\s+(\d+(?:\.\d+)?)([smhd]?)\b")
_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
_PYSLEEP = re.compile(r"time\.sleep\(|asyncio\.sleep\(")
_WATCH = re.compile(
    _PRE
    + r"(?:gh run watch|gh pr checks[^\n;|]*--watch|tail -[fF]|\S*pr-watch\S*|journalctl[^\n;|]* -f)"
)
_SLEEP_LOOP = re.compile(r"\b(?:for|while|until)\b[\s\S]*?\bdo\b[\s\S]*?\bsleep\b")
# "do" and "done" as shell keywords, not as words in a string.
_LOOP_WORD = re.compile(r"(?:^|[;\n&|(])\s*(do|done)\b|\b(sleep)\b")
_TASKFILE = re.compile(r"/tasks/\w+\.output|tool_outputs/|\.system_generated/")
_POLL_TOOLS = {
    "TaskOutput",
    "BashOutput",
    "get_command_or_subagent_output",
    "manage_task",
    "wait_agent",
}
_JOB = re.compile(r"\bjob_(wait|output)\(")


def _wait_kind(m: NormalizedMessage) -> str:
    """What a tool call does about waiting: sleep, watch, poll or something else.

    Sleeps inside Python code are left out, as are background and monitor calls:
    only a foreground call that blocks the session counts.
    """
    i = m.tool_input if isinstance(m.tool_input, dict) else {}
    n, s = m.tool_name, _command(m)
    s1 = _without_heredocs(s)
    if n in {"Monitor", "monitor", "schedule", "ScheduleWakeup"}:
        return "monitor"
    if n in _POLL_TOOLS or (n == "ipython" and _JOB.search(s)):
        return "poll"
    if n == "write_stdin" and not i.get("chars"):
        return "poll"
    if n == "sleep":
        return "sleep"
    if n == "Read" and _TASKFILE.search(str(i.get("file_path"))):
        return "poll"
    if i.get("run_in_background") is True or i.get("background") is True:
        return "background"
    if re.search(r"write_stdin\s*\(", s) and (
        re.search(r'chars:\s*""|chars\\?":\s*\\?""', s) or "chars" not in s
    ):
        return "poll"
    if _SLEEP.search(s1):
        return "sleep"
    if _WATCH.search(s1):
        return "watch"
    if _PYSLEEP.search(s) and re.search(r"python3?(?:\.\d+)?\s+(?:-\w+\s+)*(?:-c|-\s|<<|- <<)", s):
        return "pysleep"
    if _TASKFILE.search(s1):
        return "poll"
    return "work"


def _sleeps_in_loop(s: str) -> bool:
    """A sleep between a loop's ``do`` and its own ``done``, not one after the loop."""
    if not _SLEEP_LOOP.search(s):
        return False
    depth = 0
    for m in _LOOP_WORD.finditer(s):
        if m[2]:
            if depth:
                return True
        else:
            depth = depth + 1 if m[1] == "do" else max(0, depth - 1)
    return False


def _asked(m: NormalizedMessage) -> float:
    """Seconds of sleep written in the command.

    A loop that sleeps until something is done has no written length, so its
    whole running time counts.
    """
    s = _without_heredocs(_command(m))
    if _sleeps_in_loop(s):
        return float("inf")
    i = m.tool_input if isinstance(m.tool_input, dict) else {}
    if i.get("duration_ms"):
        return int(i["duration_ms"]) / 1000
    return sum(float(n) * _UNIT_SECONDS[unit] for n, unit in _SLEEP_LENGTH.findall(s))


def blocked_waiting(messages: list[NormalizedMessage]) -> dict[str, Any]:
    """Seconds in foreground sleeps, watches and polls, and their share of the session.

    Time in which several calls wait at once counts once.
    """
    started: dict[str, tuple[float | None, str, float]] = {}
    waits: list[tuple[float, float]] = []
    stamps: list[float] = []
    for m in messages:
        t = _ts(m.timestamp)
        if t is not None:
            stamps.append(t)
        if m.role == "assistant" and m.tool_name and m.tool_call_id:
            started[m.tool_call_id] = (t, _wait_kind(m), _asked(m))
        elif m.role == "tool_result":
            x = started.pop(m.tool_call_id or "", None)
            if x and x[0] is not None and t is not None and t >= x[0]:
                d = t - x[0]
                if x[1] in ("watch", "poll"):
                    waits.append((x[0], t))
                elif x[1] == "sleep":
                    waits.append((x[0], x[0] + min(d, x[2])))
    blocked = 0.0
    until = float("-inf")
    for start, end in sorted(waits):
        blocked += max(0.0, end - max(start, until))
        until = max(until, end)
    span = (max(stamps) - min(stamps)) if len(stamps) > 1 else None
    return {
        "seconds": round(blocked),
        "span_seconds": None if span is None else round(span),
        "share": round(blocked / span, 4) if span else None,
    }


# ---------------------------------------------------------------------------
# 4. failed tool calls

# The harness's own status: a whole line that is nothing but the exit code. Output
# that quotes one, such as a CI log or a commit title, is not a failed call.
_BAD_EXIT = re.compile(r"(?i)(?:(?:command |process )?exit(?:ed with)? code:? )[1-9]\d*\.?")
_BAD_JOB = re.compile(r"(?m)^\*\*Job #\d+\*\* - Finished \(exit code: [1-9]\d*\)")


def _reports_failure(body: str) -> bool:
    lines = body.strip().splitlines()
    return bool(
        lines
        and (
            any(_BAD_EXIT.fullmatch(line.strip()) for line in (lines[0], lines[-1]))
            or _BAD_JOB.search(body[:1500])
        )
    )


def failed_calls(messages: list[NormalizedMessage]) -> dict[str, Any]:
    """Calls marked as errors or with a non-zero exit code, per 100 calls.

    Compare within one harness only: the same model shows about 0.5 in gptme and
    12 in Codex, mostly from how exit codes are reported.
    """
    calls = failed = 0
    for m in messages:
        if m.role == "assistant" and m.tool_name:
            calls += 1
        elif m.role == "tool_result":
            failed += m.is_error or _reports_failure(str(m.tool_result or m.content or ""))
    return {
        "calls": calls,
        "failed": failed,
        "per_100": round(100 * failed / calls, 2) if calls else None,
    }


# ---------------------------------------------------------------------------
# 5. auto-compaction


def auto_compactions(messages: list[NormalizedMessage]) -> dict[str, Any]:
    """Compactions with trigger ``auto``, with the token count before each.

    How often one happens depends on the harness's setting, so the tokens stay
    beside the count.
    """
    tokens: list[int | None] = []
    for m in messages:
        c = m.compaction
        if c:
            for mark in [*c.get("earlier", []), c]:
                if mark.get("trigger") == "auto":
                    tokens.append(mark.get("tokens_before"))
    return {"count": len(tokens), "tokens_before": tokens}


# ---------------------------------------------------------------------------
# one session


@dataclass
class BehaviorCounts:
    """The behavior counters for one session. Every value names its version."""

    slow_searches: dict[str, Any] | None
    minutes_left: dict[str, Any]
    blocked_waiting: dict[str, Any]
    failed_calls: dict[str, Any]
    auto_compaction: dict[str, Any]
    ephemeral_launches: dict[str, Any] | None
    versions: dict[str, str] = field(default_factory=lambda: dict(VERSIONS))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _isolated_launches(messages: list[NormalizedMessage], harness: str) -> dict[str, Any] | None:
    """``ephemeral_launches``, but a parser failure leaves that one counter unknown.

    The shell parser runs on arbitrary tool input (a generated script chaining
    ~1000 commands overflows its recursion). Letting that escape would make
    ``count_record`` drop the session's other five counters too.
    """
    try:
        return ephemeral_launches(messages, harness)
    except Exception:  # noqa: BLE001 - any parser failure must stay local to this counter
        logger.warning("ephemeral_launches failed; counter left unknown", exc_info=True)
        return None


def count_messages(
    messages: list[NormalizedMessage],
    harness: str,
    *,
    path: Path | None = None,
    settings: BehaviorSettings | None = None,
    fallback_end: str | None = None,
) -> BehaviorCounts:
    settings = settings or BehaviorSettings()
    _pair_ids(messages)
    return BehaviorCounts(
        slow_searches=slow_searches(messages, harness, path),
        minutes_left=minutes_left(messages, settings, fallback_end),
        blocked_waiting=blocked_waiting(messages),
        failed_calls=failed_calls(messages),
        auto_compaction=auto_compactions(messages),
        ephemeral_launches=_isolated_launches(messages, harness),
    )


def count_transcript(
    path: Path | str,
    harness: str,
    *,
    settings: BehaviorSettings | None = None,
    fallback_end: str | None = None,
) -> BehaviorCounts:
    """Read one transcript and count it."""
    p = Path(path)
    return count_messages(
        read_transcript(p).messages, harness, path=p, settings=settings, fallback_end=fallback_end
    )
