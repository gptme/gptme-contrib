"""GitHub issue hygiene: at most one warning-only comment per issue.

Three steps, so that the model never runs next to a token that can write:

    prepare   reads the issue and recent titles from GitHub into a JSON file
    generate  asks the model once, without tools; has no GitHub token
    post      checks the model's text and posts it; has no model key

``prepare`` and ``generate`` run in a job that can only read. The one thing that
reaches ``post`` is a small text file. The repository and issue number come from
the workflow's trigger, never from that file.

An issue that already has a comment with MARKER is left alone.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import stat
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

# Make the sibling `github_actions_common` package importable when the script
# is run directly inside the Action workflow (no editable install).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from github_actions_common import (  # noqa: E402
    fetch_issue,
    gh,
    has_marker_comment,
    post_issue_comment,
)

MARKER = "<!-- gptme-issue-hygiene: v1 -->"
SKIP_TOKEN = "NO_ISSUES"
MAX_RECENT_ISSUES = 15
MAX_RESULT_BYTES = 4000
PROMPT_FILE = Path(__file__).parent / "prompts" / "issue-hygiene.md"

# How gptme writes a tool call that the model made: "@save(call_1): {...}".
TOOL_CALL = re.compile(r"^\s*@[\w.-]+\([^)\n]*\):", re.MULTILINE)
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# The sections need nothing but "#N". A link or HTML in text that the model wrote
# after reading a stranger's issue would stand under our bot's name.
LINK_OR_HTML = re.compile(
    r"//|\]\(|^\s*\[[^\]\n]+\]:|www\.|<[a-z/]", re.IGNORECASE | re.MULTILINE
)

# Key prefix -> (gptme provider, its key variable, default model)
PROVIDERS = {
    "sk-ant-": ("anthropic", "ANTHROPIC_API_KEY", "claude-sonnet-4-6"),
    "sk-or-": ("openrouter", "OPENROUTER_API_KEY", "deepseek/deepseek-v4-flash"),
}


class Refused(Exception):
    """The model's output is not something to post."""


@dataclass
class RecentIssue:
    number: int
    title: str


def fetch_recent_issues(
    repo: str, *, limit: int = MAX_RECENT_ISSUES, exclude: int | None = None
) -> list[RecentIssue]:
    raw = gh(
        [
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--limit",
            str(limit + 1),
            "--json",
            "number,title",
        ]
    )
    rows = json.loads(raw)
    out: list[RecentIssue] = []
    for row in rows:
        num = int(row["number"])
        if exclude is not None and num == exclude:
            continue
        out.append(RecentIssue(number=num, title=row["title"]))
        if len(out) >= limit:
            break
    return out


def check_result(raw: bytes) -> str:
    """The model's text, if it is a warning or ``NO_ISSUES`` and nothing else."""
    if len(raw) > MAX_RESULT_BYTES:
        raise Refused(f"longer than {MAX_RESULT_BYTES} bytes")
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise Refused("not UTF-8") from None
    if not text:
        raise Refused("empty")
    if CONTROL.search(text):
        raise Refused("contains control characters")
    if TOOL_CALL.search(text):
        raise Refused("contains a tool call")
    if LINK_OR_HTML.search(text):
        raise Refused("contains a link or HTML")
    # The prompt shows the token in backticks, and models copy that.
    if text.strip("`*. \n") == SKIP_TOKEN:
        return SKIP_TOKEN
    if SKIP_TOKEN in text:
        raise Refused(f"mixes {SKIP_TOKEN} with other text")
    return text


def read_result(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused("not a regular file")
        return check_result(f.read(MAX_RESULT_BYTES + 1))


def ask_model(request: str, *, key: str, model: str) -> str:
    """One request to the model, without tools, hooks, plugins or local config."""
    for prefix, (provider, variable, default) in PROVIDERS.items():
        if key.startswith(prefix):
            break
    else:
        raise SystemExit("needs an Anthropic (sk-ant-) or OpenRouter (sk-or-) key")
    model = f"{provider}/{model.removeprefix(provider + '/') or default}"

    with tempfile.TemporaryDirectory() as home:
        kept = {
            name: os.environ[name]
            for name in ("PATH", "ANTHROPIC_BASE_URL")
            if name in os.environ
        }
        os.environ.clear()
        os.environ.update(kept, HOME=home, LLM_API_TIMEOUT="120")
        os.environ[variable] = key
        os.chdir(home)

        # Imported here: only this step has gptme, and it reads the environment.
        from gptme.context import strip_reasoning
        from gptme.llm import _chat_complete, get_provider_from_model, init_llm
        from gptme.message import Message

        init_llm(get_provider_from_model(model))
        # Not reply(): that runs hooks. This returns a tool call as text.
        text, _ = _chat_complete(
            [
                Message("system", PROMPT_FILE.read_text(encoding="utf-8")),
                Message("user", request),
            ],
            model,
            tools=None,
            max_tokens=4096,
        )
        os.chdir("/")
    visible: str = strip_reasoning(text)[0]
    return visible


def build_comment(verdict: str) -> str:
    preface = (
        "**Automated issue hygiene check** — warning-only, posted by "
        "[gptme](https://github.com/gptme/gptme). "
        "If anything below is wrong, just reply and a human will sort it out.\n\n"
    )
    # The verdict is written by a model that read a stranger's text: it must not
    # notify people or add an HTML comment, such as our own marker.
    verdict = verdict.replace("<!--", "&lt;!--")
    verdict = re.sub(r"@(?=\w)", "@\u200b", verdict)
    return f"{MARKER}\n\n{preface}{verdict.strip()}\n"


def prepare(repo: str, issue_number: int, out: Path) -> None:
    if has_marker_comment(repo, issue_number, MARKER):
        print(f"Already commented on {repo}#{issue_number}; skipping.")
        return
    issue = fetch_issue(repo, issue_number)
    recent = fetch_recent_issues(repo, exclude=issue.number)
    request = {
        "repository": repo,
        "issue": asdict(issue),
        "recent_open_issues": [asdict(r) for r in recent],
    }
    out.write_text(json.dumps(request, ensure_ascii=False, indent=1), encoding="utf-8")


def generate(request: Path, out: Path, *, timeout: int) -> None:
    # No handler: the process ends, whatever the provider's library is doing.
    signal.alarm(timeout)
    out = out.absolute()
    text = ask_model(
        request.read_text(encoding="utf-8"),
        key=os.environ.get("HYGIENE_MODEL_KEY", ""),
        model=os.environ.get("HYGIENE_MODEL", ""),
    )
    out.write_text(check_result(text.encode("utf-8")) + "\n", encoding="utf-8")


def post(repo: str, issue_number: int, result: Path, *, dry_run: bool) -> None:
    verdict = read_result(result)
    if verdict == SKIP_TOKEN:
        print("Nothing to say about this issue.")
        return
    body = build_comment(verdict)
    if dry_run:
        print(body)
        return
    if has_marker_comment(repo, issue_number, MARKER):
        print(f"Already commented on {repo}#{issue_number}; skipping.")
        return
    post_issue_comment(repo, issue_number, body)
    print(f"Posted hygiene comment on {repo}#{issue_number}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "post"):
        command = commands.add_parser(name)
        command.add_argument("--repo", required=True, help="owner/repo")
        command.add_argument("--issue", type=int, required=True)
    commands.choices["prepare"].add_argument("--out", type=Path, required=True)
    commands.choices["post"].add_argument("--result", type=Path, required=True)
    commands.choices["post"].add_argument("--dry-run", action="store_true")
    command = commands.add_parser("generate")
    command.add_argument("--request", type=Path, required=True)
    command.add_argument("--out", type=Path, required=True)
    command.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args(argv)

    try:
        if args.command == "prepare":
            prepare(args.repo, args.issue, args.out)
        elif args.command == "generate":
            generate(args.request, args.out, timeout=args.timeout)
        else:
            post(args.repo, args.issue, args.result, dry_run=args.dry_run)
    except Refused as error:
        print(f"Refused the model's output: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
