"""Static dashboard generator for gptme workspaces.

Scans a gptme workspace (lessons, plugins, packages, skills) and generates
a static HTML site suitable for gh-pages deployment, or a JSON data dump
for custom frontends.

Supports nested submodules: when a workspace contains git submodules with
gptme-like structure (lessons/, skills/, packages/, plugins/), their content
is automatically included with source attribution.

Designed to work with any gptme workspace (gptme-contrib, bob, alice, etc.).
"""

import configparser
import html
import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from itertools import groupby, islice
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import nh3
import yaml  # type: ignore[import-untyped]
from gptme_agent_utils.frontmatter import split_frontmatter
from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup

from markdown_it import MarkdownIt
from pygments import highlight  # type: ignore[import-untyped]
from pygments.formatters import HtmlFormatter  # type: ignore[import-untyped]
from pygments.lexers import TextLexer, get_lexer_by_name  # type: ignore[import-untyped]

from .embed import (
    _THEME_KEY_RE,
    DATA_SCHEMA_VERSION,
    resolve_extra_pages,
    scan_extra_pages,
    write_assets,
)
from .excerpt import markdown_plain, text_excerpt
from .render_cache import RenderCache
from .skipped_tasks import scan_skipped_tasks
from .task_stores import (
    build_dependency_maps,
    get_task_stores as _get_task_stores,
    reject_casefolded_task_id_collisions,
    resolve_dependency_links,
    task_source_path as _task_source_path,
    validate_store_name,
)

logger = logging.getLogger(__name__)

# Backwards-compatible alias for callers importing strip_markdown_inline from generate.
strip_markdown_inline = markdown_plain

_render_cache: ContextVar[RenderCache | None] = ContextVar("render_cache", default=None)


def _highlight_code(code: str, lang: str, attrs: str) -> str:
    """Syntax-highlight a fenced code block using pygments."""
    try:
        lexer = get_lexer_by_name(lang or "text", stripall=True)
    except Exception:
        lexer = TextLexer()
    return str(highlight(code, lexer, HtmlFormatter(cssclass="code", noclasses=True)))  # type: ignore[no-any-return]


_md = MarkdownIt("commonmark", options_update={"highlight": _highlight_code}).enable("table")

# Workspace markdown quotes outside content (issue text, PR comments, tweets),
# so its raw HTML is untrusted: rendered bodies go through an allowlist
# sanitizer. Formatting tags (details/summary, kbd, br, img, align, ...) are
# kept; scripts, event handlers, iframes and javascript: URLs are dropped.
# The extra attributes cover what the renderer itself emits: heading anchor
# ids, pygments inline styles and classes, and table cell alignment.
_SANITIZE_ATTRIBUTES: dict[str, set[str]] = {
    tag: set(attrs) for tag, attrs in nh3.ALLOWED_ATTRIBUTES.items()
}
for _tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
    _SANITIZE_ATTRIBUTES.setdefault(_tag, set()).add("id")
for _tag in ("div", "pre", "span", "code"):
    _SANITIZE_ATTRIBUTES.setdefault(_tag, set()).update({"class", "style"})
for _tag in ("p", "div", "td", "th"):
    _SANITIZE_ATTRIBUTES.setdefault(_tag, set()).add("align")
for _tag in ("td", "th"):
    _SANITIZE_ATTRIBUTES[_tag].add("style")
_SANITIZE_STYLE_PROPERTIES = {
    "background",
    "background-color",
    "border",
    "color",
    "font-style",
    "font-weight",
    "line-height",
    "padding",
    "text-align",
    "text-decoration",
}


def sanitize_html(html: str) -> str:
    """Drop script-capable markup from rendered markdown, keep formatting."""
    return nh3.clean(
        html,
        attributes=_SANITIZE_ATTRIBUTES,
        filter_style_properties=_SANITIZE_STYLE_PROPERTIES,
        link_rel=None,
    )


# State ordering for task display (active work first)
_STATE_ORDER = {
    "active": 0,
    "waiting": 1,
    "ready_for_review": 2,
    "todo": 3,
    "backlog": 4,
    "draft": 5,
    "someday": 6,
    "done": 7,
    "cancelled": 8,
}


def slugify_heading(text: str) -> str:
    """Slugify heading text the way GitHub does, so in-document ``#fragment``
    links written for GitHub also resolve on the generated pages.

    Lowercase, drop everything that is not a word character, space or hyphen,
    then turn runs of whitespace into single hyphens.
    """
    slug = text.strip().lower()
    slug = re.sub(r"[^\w\s-]", "", slug, flags=re.UNICODE)
    # GitHub maps each whitespace char to a hyphen without collapsing runs, so
    # "Phase 1 — the plan" -> "phase-1--the-plan". Match that, or fragments
    # written against GitHub headings miss.
    return re.sub(r"\s", "-", slug)


def _add_heading_anchors(tokens: list) -> None:
    """Give every rendered heading a stable, deduplicated ``id``.

    Without this, ``[Work](#work)`` written in a task/journal body renders as a
    link to an anchor that does not exist on the generated page.
    """
    seen: dict[str, int] = {}
    for i, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        inline = tokens[i + 1] if i + 1 < len(tokens) else None
        text = inline.content if inline is not None and inline.type == "inline" else ""
        slug = slugify_heading(text)
        if not slug:
            continue
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        token.attrSet("id", slug if count == 0 else f"{slug}-{count}")


def _is_rewritable_link(href: str) -> bool:
    """True for workspace-relative links we can retarget (no scheme, not root-absolute)."""
    if not href or href.startswith(("#", "/", "?")):
        return False
    # Any scheme (http:, https:, mailto:, data:, ...) or protocol-relative URL
    if href.startswith("//") or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", href):
        return False
    return True


def rewrite_body_links(
    body_html: str,
    *,
    source_path: str,
    page_map: dict[str, str],
    root_prefix: str,
    gh_repo_url: str = "",
) -> str:
    """Retarget workspace-relative links in a rendered body to real destinations.

    Bodies are authored for the repository, so ``[x](other-task.md)`` points at a
    file that does not exist in the generated site. Resolve each relative link
    against the body's own source path and then:

    * if the target has a generated page, link to that page (subpath-safe,
      via ``root_prefix``);
    * else, if the workspace has a GitHub URL, link to the file on GitHub;
    * else leave the link untouched.

    ``source_path`` is the repo-relative path of the markdown file the body came
    from (e.g. ``tasks/my-task.md``).
    """
    source_dir = posixpath.dirname(source_path)

    def resolve(href: str) -> str | None:
        target, sep, fragment = href.partition("#")
        if not target:
            return None
        target = unquote(target)
        # Percent-encoding can hide an absolute path or a scheme from the
        # pre-check (``%2Fetc%2Fpasswd`` -> ``/etc/passwd``), and posixpath.join
        # lets an absolute second component discard source_dir entirely. Re-check
        # after decoding so only genuinely workspace-relative targets resolve.
        if not _is_rewritable_link(target):
            return None
        resolved = posixpath.normpath(posixpath.join(source_dir, target))
        if resolved.startswith("..") or resolved == ".":
            return None  # escapes the workspace — leave it alone
        resolved = resolved.rstrip("/")
        page_url = page_map.get(resolved)
        if page_url:
            return root_prefix + quote(page_url) + sep + fragment
        if gh_repo_url:
            return github_blob_url(gh_repo_url, resolved) + sep + fragment
        return None

    def replace(match: re.Match[str]) -> str:
        href = html.unescape(match.group(1))
        if not _is_rewritable_link(href):
            return match.group(0)
        new_href = resolve(href)
        if new_href is None:
            return match.group(0)
        return f'href="{html.escape(new_href, quote=True)}"'

    return re.sub(r'href="([^"]*)"', replace, body_html)


def source_repo_url(item: dict) -> str:
    """Recover the repo URL an item's source file lives in, from its own gh_url.

    Submodule items carry a ``gh_url`` into their own repository
    (``…/blob/HEAD/<path>`` or ``…/tree/HEAD/<path>``); their relative links
    resolve inside that repo, not the parent workspace.
    """
    url = str(item.get("gh_url", "") or "")
    for marker in ("/blob/HEAD/", "/tree/HEAD/"):
        if marker in url:
            return url.split(marker, 1)[0]
    return ""


def build_page_map(data: dict) -> dict[str, str]:
    """Map repo-relative source paths to their generated page URLs.

    Submodule-sourced items are skipped: their ``path`` is relative to the
    submodule, so it cannot be resolved against a main-workspace link.
    """
    page_map: dict[str, str] = {}

    def add(path: str, page_url: str) -> None:
        if path and page_url:
            page_map.setdefault(path.rstrip("/"), page_url)

    for item in data.get("guidance", []):
        if item.get("source"):
            continue
        path = item.get("path", "")
        page_url = item.get("page_url", "")
        if item.get("kind") == "lesson":
            add(f"lessons/{path}", page_url)
        else:  # skill — path is a directory
            add(path, page_url)
            add(f"{path}/SKILL.md", page_url)

    for key in ("packages", "plugins"):
        for item in data.get(key, []):
            if item.get("source") or not item.get("body"):
                continue
            path = item.get("path", "")
            page_url = item.get("page_url", "")
            add(path, page_url)
            add(f"{path}/README.md", page_url)

    for key in ("tasks", "journals", "summaries"):
        for item in data.get(key, []):
            add(item.get("path", ""), item.get("page_url", ""))

    return page_map


def render_markdown_to_html(md_text: str) -> str:
    """Render markdown text to HTML using markdown-it-py (CommonMark compliant).

    Uses markdown-it-py instead of the ``markdown`` library because CommonMark
    does not require a blank line before lists — content like ``"External resources:\\n- item"``
    renders correctly as a ``<ul>`` without pre-processing hacks.

    Headings get GitHub-style ``id`` slugs so in-document fragment links resolve.
    """
    cache = _render_cache.get()
    return cache.render(md_text, _render_markdown) if cache else _render_markdown(md_text)


def _render_markdown(md_text: str) -> str:
    env: dict = {}
    tokens = _md.parse(md_text, env)
    _add_heading_anchors(tokens)
    return sanitize_html(_md.renderer.render(tokens, _md.options, env))


def render_body_html(
    body: str,
    *,
    source_path: str = "",
    page_map: dict[str, str] | None = None,
    root_prefix: str = "",
    gh_repo_url: str = "",
) -> str:
    """Render a detail-page body: markdown to HTML, then retarget relative links."""
    body_html = render_markdown_to_html(body)
    if not source_path or page_map is None:
        return body_html
    return rewrite_body_links(
        body_html,
        source_path=source_path,
        page_map=page_map,
        root_prefix=root_prefix,
        gh_repo_url=gh_repo_url,
    )


def lesson_page_path(lesson_path: str) -> str:
    """Convert a lesson's relative path to its detail page URL path.

    E.g. 'workflow/test-lesson.md' -> 'lessons/workflow/test-lesson.html'
    """
    return "lessons/" + Path(lesson_path).with_suffix(".html").as_posix()


def skill_page_path(skill_dir: str) -> str:
    """Convert a skill's directory path to its detail page URL path.

    E.g. 'skills/my-skill' -> 'skills/my-skill/index.html'
    """
    return (Path(skill_dir) / "index.html").as_posix()


def plugin_page_path(plugin_path: str) -> str:
    """Convert a plugin's directory path to its detail page URL path.

    E.g. 'plugins/gptme-consortium' -> 'plugins/gptme-consortium/index.html'
    """
    return (Path(plugin_path) / "index.html").as_posix()


def task_page_path(task_id: str, store: str = "") -> str:
    """Convert a task ID (and optional store name) to its detail page URL path.

    E.g. task_id='my-task' -> 'tasks/my-task.html'
         task_id='my-task', store='work' -> 'tasks/work/my-task.html'
    """
    if store:
        validate_store_name(store)
        return f"tasks/{store}/{task_id}.html"
    return f"tasks/{task_id}.html"


def package_page_path(package_path: str) -> str:
    """Convert a package's directory path to its detail page URL path.

    E.g. 'packages/gptme-dashboard' -> 'packages/gptme-dashboard/index.html'
    """
    return (Path(package_path) / "index.html").as_posix()


def summary_page_path(period_type: str, period: str) -> str:
    """Convert a knowledge summary's type and period to its detail page URL path.

    E.g. period_type='daily', period='2026-03-07' -> 'summaries/daily/2026-03-07.html'
    """
    return f"summaries/{period_type}/{period}.html"


def journal_page_path(date: str, name: str) -> str:
    """Convert a journal entry's date + name to its detail page URL path.

    E.g. date='2026-03-07', name='session' -> 'journal/2026-03-07/session.html'
    For flat-format entries where date==name: 'journal/2026-03-07.html'
    For flat-format compound stems: date='2026-03-07', name='2026-03-07-standup' -> 'journal/2026-03-07-standup.html'
    """
    if date == name:
        # Simple flat: journal/YYYY-MM-DD.md
        return f"journal/{date}.html"
    if name.startswith(date + "-") and "/" not in name:
        # Compound flat: journal/YYYY-MM-DD-foo.md (name is the full stem)
        return f"journal/{name}.html"
    return f"journal/{date}/{name}.html"


class _NoTimestampLoader(yaml.SafeLoader):
    """SafeLoader that leaves dates and timestamps as plain strings."""

    yaml_implicit_resolvers = {
        key: [r for r in resolvers if r[0] != "tag:yaml.org,2002:timestamp"]
        for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }


class _StringScalarLoader(yaml.SafeLoader):
    """SafeLoader that keeps every scalar except null as the author wrote it."""

    yaml_implicit_resolvers = {
        key: [r for r in resolvers if r[0] in ("tag:yaml.org,2002:null", "tag:yaml.org,2002:merge")]
        for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }


def parse_frontmatter(
    path: Path, loader: type[yaml.SafeLoader] = yaml.SafeLoader
) -> tuple[dict, str]:
    """Parse YAML frontmatter from a markdown file.

    The closing fence is a line that is exactly ``---``; a ``---`` inside a
    frontmatter value must not end the block.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        fm_text, body = split_frontmatter(text)
    except ValueError:
        return {}, text

    try:
        fm = yaml.load(fm_text, Loader=loader) or {}
    except yaml.YAMLError:
        fm = {}
    except ValueError:
        # PyYAML raises ValueError for impossible dates such as 2026-02-30.
        # Keep dates as strings so the other keys survive.
        try:
            fm = yaml.load(fm_text, Loader=_NoTimestampLoader) or {}
        except (yaml.YAMLError, ValueError):
            fm = {}
    if not isinstance(fm, dict):
        fm = {}

    return fm, body.strip()


def extract_title(body: str, fallback: str) -> str:
    """Extract first H1 heading from markdown body."""
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def _parse_toml(path: Path) -> dict:
    """Parse a TOML file, returning an empty dict on failure.

    Returns an empty dict silently when the file does not exist.
    Logs a warning to stderr when the file exists but contains a syntax error.
    """
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ImportError:
            print(
                "Warning: tomli is not installed; [agent.urls] and other TOML features unavailable"
                " (install gptme-dashboard[tomli] or upgrade to Python 3.11+)",
                file=sys.stderr,
            )
            return {}
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)  # type: ignore[no-any-return]
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        print(f"Warning: {path}: TOML parse error — {exc}", file=sys.stderr)
        return {}


def read_agent_urls(workspace: Path, _data: dict | None = None) -> dict[str, str]:
    """Read agent links from gptme.toml.

    Reads from ``[agent.urls]`` (the canonical key).

    Returns a dict of link name → URL, e.g. ``{"dashboard": "https://...", "repo": "..."}``.
    Returns an empty dict if the section is absent or gptme.toml is missing.

    Args:
        workspace: Path to the workspace root.
        _data: Pre-parsed TOML data dict.  When provided, avoids re-reading
            gptme.toml (used by callers that already have the parsed data).

    Note: ``[agent.urls]`` is not yet part of gptme's ``AgentConfig``
    schema, so we parse gptme.toml directly rather than going through ``get_project_config``.
    """
    if _data is None:
        _data = _parse_toml(workspace / "gptme.toml")
    agent = _data.get("agent", {})
    links = agent.get("urls", {})
    if isinstance(links, dict):
        safe_links: dict[str, str] = {}
        for key, value in links.items():
            if not isinstance(value, str):
                continue
            url = value.strip()
            parsed = urlparse(url)
            if parsed.scheme in {"http", "https"} and parsed.netloc:
                safe_links[str(key)] = url
            else:
                logger.warning(
                    "gptme.toml [agent.urls]: skipping %r → %r (unsupported scheme or missing host)",
                    key,
                    url,
                )
        return safe_links
    return {}


def _safe_grade(val: object, default: float = 0.0) -> float:
    """Convert *val* to a rounded float grade, returning *default* on failure."""
    try:
        return round(float(val), 2)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _safe_int(val: object, default: int = 0) -> int:
    """Convert *val* to int, returning *default* on failure (e.g. None or non-numeric)."""
    try:
        return int(val)  # type: ignore[call-overload, no-any-return]
    except (TypeError, ValueError):
        return default


def _cc_transcript_cwd(jsonl: Path) -> str | None:
    """Return the first ``cwd`` recorded near the top of a Claude Code transcript."""
    try:
        with jsonl.open(encoding="utf-8", errors="replace") as f:
            for line in islice(f, 100):
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    cwd = record.get("cwd")
                    if isinstance(cwd, str) and cwd:
                        return cwd
    except OSError:
        pass
    return None


def scan_recent_sessions(workspace: Path, days: int = 30, limit: int | None = 50) -> list[dict]:
    """Scan recent agent sessions using gptme-sessions discovery.

    Returns sessions run in *workspace* over the past *days* days, sorted by
    date descending (most recent first).  At most *limit* sessions are returned
    (the newest ones); pass ``None`` for all of them.  Returns an empty list if
    gptme-sessions is not installed or no matching sessions are found.

    Each session dict contains:
    ``name``, ``date``, ``harness``, ``commits``, ``edits``, ``errors``,
    ``grade``, ``category``.

    Workspace filtering
    -------------------
    - **gptme**: sessions whose ``config.toml`` workspace field matches
      *workspace* are included.  Sessions without a workspace field (older
      sessions) are always included.
    - **Claude Code**: sessions whose transcript ``cwd`` matches *workspace*
      are included.  Transcripts without a ``cwd`` are matched on their CC
      project directory name (an encoded workspace path).
    """
    try:
        from gptme_sessions.discovery import (
            decode_cc_project_path,
            discover_cc_sessions,
            discover_gptme_sessions,
            parse_gptme_config,
        )
        from gptme_sessions.signals import extract_from_path
    except ImportError:
        print(
            "warning: --sessions requested but gptme-sessions is not installed; "
            "install it with: pip install gptme-dashboard[sessions]",
            file=sys.stderr,
        )
        return []

    end = date.today()
    start = end - timedelta(days=days)
    workspace_resolved = workspace.resolve()

    sessions: list[dict] = []

    print(f"Scanning sessions (last {days} days)...", end="", flush=True, file=sys.stderr)
    gptme_count = 0
    cc_count = 0

    # --- gptme sessions ---
    for session_dir in discover_gptme_sessions(start, end):
        config = parse_gptme_config(session_dir)
        session_ws = config.get("workspace", "")
        # Include when workspace matches or when no workspace metadata is available.
        if session_ws:
            session_ws_path = Path(session_ws).resolve()
            if not (
                session_ws_path == workspace_resolved
                or session_ws_path.is_relative_to(workspace_resolved)
            ):
                continue

        jsonl = session_dir / "conversation.jsonl"
        if not jsonl.exists():
            continue

        try:
            signals = extract_from_path(jsonl)
        except Exception:
            signals = {}

        date_str = session_dir.name[:10]
        try:
            date.fromisoformat(date_str)
        except ValueError:
            continue  # Directory name doesn't start with a valid ISO date — skip

        gptme_count += 1
        if gptme_count % 20 == 0:
            print(".", end="", flush=True, file=sys.stderr)

        sessions.append(
            {
                "name": session_dir.name,
                "date": date_str,
                "harness": "gptme",
                "commits": len(signals.get("git_commits", [])),
                "edits": len(set(signals.get("file_writes", []))),
                "errors": _safe_int(signals.get("error_count", 0)),
                "grade": _safe_grade(signals.get("grade", 0.0)),
                "category": signals.get("inferred_category", ""),
            }
        )

    # --- Claude Code sessions ---
    # CC names project dirs by replacing non-alphanumeric characters with '-'.
    encoded_workspace = re.sub(r"[^a-zA-Z0-9]", "-", str(workspace_resolved))
    for jsonl in discover_cc_sessions(start, end):
        # The project dir name cannot be decoded reliably (a '-' in it may have
        # been '/', '-', '.', ...), so prefer the cwd stored in the transcript.
        project_dir_name = jsonl.parent.name
        cwd = _cc_transcript_cwd(jsonl)
        if cwd or project_dir_name != encoded_workspace:
            session_path = Path(cwd or decode_cc_project_path(project_dir_name)).resolve()
            if not (
                session_path == workspace_resolved
                or session_path.is_relative_to(workspace_resolved)
            ):
                continue

        try:
            session_date = str(date.fromtimestamp(os.path.getmtime(jsonl)))
        except (OSError, ValueError):
            continue  # No usable date — skip this session

        try:
            signals = extract_from_path(jsonl)
        except Exception:
            signals = {}

        cc_count += 1
        if cc_count % 20 == 0:
            print(".", end="", flush=True, file=sys.stderr)

        sessions.append(
            {
                "name": jsonl.stem[:32],
                "date": session_date,
                "harness": "claude-code",
                "commits": len(signals.get("git_commits", [])),
                "edits": len(set(signals.get("file_writes", []))),
                "errors": _safe_int(signals.get("error_count", 0)),
                "grade": _safe_grade(signals.get("grade", 0.0)),
                "category": signals.get("inferred_category", ""),
            }
        )

    total_found = len(sessions)
    sessions.sort(key=lambda s: s["date"], reverse=True)
    sessions = sessions[:limit]
    cap_msg = f", showing {len(sessions)}" if total_found > len(sessions) else ""
    print(
        f" done ({gptme_count} gptme + {cc_count} claude-code = {total_found} matching{cap_msg})",
        file=sys.stderr,
    )
    return sessions


def scan_journals(workspace: Path, limit: int = 30) -> list[dict]:
    """Scan recent journal entries from the workspace journal directory.

    Supports two formats:
    - Subdirectory format: ``journal/YYYY-MM-DD/*.md``
    - Flat format: ``journal/YYYY-MM-DD.md``

    Returns a list of dicts with ``date``, ``name``, ``preview``, ``body``,
    and ``page_url`` keys, sorted by date descending (most recent first),
    capped at *limit* entries.
    """
    journal_dir = workspace / "journal"
    if not journal_dir.is_dir():
        return []

    entries: list[dict] = []

    # Subdirectory format: journal/YYYY-MM-DD/*.md
    for day_dir in sorted(journal_dir.iterdir(), reverse=True):
        if not day_dir.is_dir():
            continue
        # Validate date format
        try:
            date.fromisoformat(day_dir.name)
        except ValueError:
            continue
        for md_file in sorted(day_dir.glob("*.md"), reverse=True):
            if len(entries) >= limit:
                break
            try:
                body = md_file.read_text(errors="replace", encoding="utf-8")
            except OSError:
                body = ""
            preview = text_excerpt(body, limit=120, first_paragraph=True)
            page_url = journal_page_path(day_dir.name, md_file.stem)
            mtime = datetime.fromtimestamp(md_file.stat().st_mtime, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            entries.append(
                {
                    "date": day_dir.name,
                    "name": md_file.stem,
                    "path": f"journal/{day_dir.name}/{md_file.name}",
                    "preview": preview,
                    "body": body,
                    "page_url": page_url,
                    "mtime": mtime,
                }
            )
        if len(entries) >= limit:
            break

    # Flat format fallback: journal/YYYY-MM-DD.md (and YYYY-MM-DD-foo.md)
    if not entries:
        for md_file in sorted(journal_dir.glob("*.md"), reverse=True):
            if len(entries) >= limit:
                break
            stem = md_file.stem
            try:
                date.fromisoformat(stem[:10])
            except ValueError:
                continue
            try:
                body = md_file.read_text(errors="replace", encoding="utf-8")
            except OSError:
                body = ""
            preview = text_excerpt(body, limit=120, first_paragraph=True)
            page_url = journal_page_path(stem[:10], stem)
            mtime = datetime.fromtimestamp(md_file.stat().st_mtime, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            entries.append(
                {
                    "date": stem[:10],
                    "name": stem,
                    "path": f"journal/{md_file.name}",
                    "preview": preview,
                    "body": body,
                    "page_url": page_url,
                    "mtime": mtime,
                }
            )

    return entries


def _parse_date_field(value: object) -> str:
    """Normalise a YAML date/datetime/str value to an ISO date string (YYYY-MM-DD).

    Returns an empty string when the value is absent, None, or unparseable.
    """
    if not value:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    # String fallback — accept "2026-03-12" or "2026-03-12T00:00:00+00:00".
    # Validate via date.fromisoformat so non-ISO strings return "" instead of
    # silently passing garbage to the template.
    s = str(value).strip()
    candidate = s[:10]
    try:
        date.fromisoformat(candidate)
        return candidate
    except (ValueError, OverflowError):
        return ""


def _age_days(created_str: str) -> int | None:
    """Return the number of calendar days since *created_str* (YYYY-MM-DD).

    Returns ``None`` when *created_str* is empty or unparseable.
    """
    if not created_str:
        return None
    try:
        created = date.fromisoformat(created_str[:10])
        return (date.today() - created).days
    except (ValueError, OverflowError):
        return None


def _format_age(days: int | None) -> str:
    """Human-readable age string from day count, e.g. "3d", "2w", "4mo"."""
    if days is None:
        return ""
    if days < 0:
        return ""
    if days == 0:
        return "today"
    if days < 14:
        return f"{days}d"
    if days < 60:
        return f"{days // 7}w"
    if days < 365:
        return f"{days // 30}mo"
    return f"{days // 365}y"


def _assignees(value: object) -> str:
    """``assigned_to`` as text; a list of people is joined with ", "."""
    if isinstance(value, list):
        return ", ".join(str(v) for v in value if v)
    return str(value or "")


def _task_to_dict(md_file: Path, store: str = "", workspace: Path | None = None) -> dict | None:
    """Parse a single task file into a dashboard dict (manual fallback)."""
    fm, body = parse_frontmatter(md_file)
    if not fm:
        return None

    state = str(fm.get("state", "backlog") or "backlog").lower()
    title = extract_title(body, md_file.stem.replace("-", " ").title())
    priority = str(fm.get("priority", "") or "").lower()
    tags = fm.get("tags", [])
    if isinstance(tags, str):
        tags = [tags]
    elif not isinstance(tags, list):
        tags = []
    tags = [str(t) for t in tags]  # full list; templates cap what they display
    assigned_to = _assignees(fm.get("assigned_to"))
    next_action = str(fm.get("next_action", "") or "")
    waiting_for = str(fm.get("waiting_for", "") or "")
    created = _parse_date_field(fm.get("created"))
    waiting_since = _parse_date_field(fm.get("waiting_since"))
    task_type = str(fm.get("task_type", "") or "").lower()
    raw_depends = fm.get("depends", [])
    if isinstance(raw_depends, str):
        raw_depends = [raw_depends]
    elif not isinstance(raw_depends, list):
        raw_depends = []
    depends = [str(d) for d in raw_depends]

    age_days = _age_days(created)
    source_path = (
        _task_source_path(md_file, workspace, store=store)
        if workspace is not None
        else (f"tasks/{store}/{md_file.name}" if store else f"tasks/{md_file.name}")
    )
    return {
        "id": md_file.stem,
        "store": store,
        "title": title,
        "state": state,
        "priority": priority,
        "tags": tags,
        "assigned_to": assigned_to,
        "next_action": next_action,
        "waiting_for": waiting_for,
        "created": created,
        "waiting_since": waiting_since,
        "task_type": task_type,
        "depends": depends,
        "age_days": age_days,
        "age_label": _format_age(age_days),
        "path": source_path,
        "body": body,
        "page_url": task_page_path(md_file.stem, store=store),
    }


def _task_store_dirs(workspace: Path, task_stores_from_env: bool) -> list[tuple[str, Path]]:
    """The task directories to scan as ``(store, directory)``; the workspace's own is ``""``."""
    stores = _get_task_stores() if task_stores_from_env else None
    if stores is None:
        stores = [("", workspace / "tasks")]
    return [(name, d) for name, d in stores if d.is_dir()]


def scan_tasks(workspace: Path, *, task_stores_from_env: bool = False) -> list[dict]:
    """Scan task files from the workspace tasks directory or configured task stores.

    Only when ``task_stores_from_env=True`` and ``GPTODO_TASKS_PATH`` configures
    named stores (and ``GPTODO_TASKS_DIR`` is unset), merges every store,
    tagging each task with ``store`` and routing
    detail pages to ``tasks/<store>/<id>.html``.  In the single-store case,
    reads ``workspace / "tasks"`` with ``store == ""`` and ``tasks/<id>.html``.

    Uses ``gptodo.utils.load_tasks`` when available for proper type coercion and
    state normalisation (e.g. deprecated ``new`` → ``backlog``).  Falls back to
    manual YAML parsing when gptodo is not installed.

    Returns a list of dicts with ``id``, ``store``, ``title``, ``state``,
    ``priority``, ``tags``, ``assigned_to``, ``next_action``, ``waiting_for``,
    ``created``, ``waiting_since``, ``task_type``, ``depends``, ``age_days``,
    ``age_label``, ``path``, ``body``, and ``page_url`` keys, sorted by state
    priority then title.
    """
    store_dirs = _task_store_dirs(workspace, task_stores_from_env)
    tasks: list[dict] = []

    _gptodo_load_tasks = None
    try:
        from gptodo.utils import load_tasks as _gptodo_load_tasks  # type: ignore[assignment,no-redef]
    except ImportError:
        pass

    for store_name, tasks_dir in store_dirs:
        if _gptodo_load_tasks is not None:
            for t in _gptodo_load_tasks(tasks_dir):
                if t.path.name.lower() in ("readme.md", "index.md"):
                    continue
                if not t.metadata:
                    continue  # Skip files without YAML frontmatter
                # Title lives in the markdown body, not in TaskInfo.
                # Read the file once to avoid a second parse_frontmatter call.
                content = t.path.read_text(errors="replace", encoding="utf-8")
                try:
                    body = split_frontmatter(content)[1]
                except ValueError:
                    body = ""
                title = extract_title(body, t.name.replace("-", " ").title())
                raw_tags = t.tags or []
                if isinstance(raw_tags, str):
                    raw_tags = [raw_tags]
                tags = [str(tag) for tag in raw_tags]  # full list; templates cap display
                meta = t.metadata or {}
                created = _parse_date_field(meta.get("created"))
                waiting_since = _parse_date_field(meta.get("waiting_since"))
                task_type = str(meta.get("task_type", "") or "").lower()
                raw_depends = meta.get("depends", [])
                if isinstance(raw_depends, str):
                    raw_depends = [raw_depends]
                elif not isinstance(raw_depends, list):
                    raw_depends = []
                depends = [str(d) for d in raw_depends]
                age_days = _age_days(created)
                tasks.append(
                    {
                        "id": t.name,
                        "store": store_name,
                        "title": title,
                        "state": str(t.state or "backlog").lower(),
                        "priority": str(t.priority or "").lower(),
                        "tags": tags,
                        "assigned_to": _assignees(t.assigned_to),
                        "next_action": str(meta.get("next_action", "") or ""),
                        "waiting_for": str(meta.get("waiting_for", "") or ""),
                        "created": created,
                        "waiting_since": waiting_since,
                        "task_type": task_type,
                        "depends": depends,
                        "age_days": age_days,
                        "age_label": _format_age(age_days),
                        "path": _task_source_path(t.path, workspace, store=store_name),
                        "body": body,
                        "page_url": task_page_path(t.name, store=store_name),
                    }
                )
        else:
            # gptodo not installed — fall back to manual frontmatter parsing
            for md_file in sorted(tasks_dir.glob("*.md")):
                if md_file.name.lower() in ("readme.md", "index.md"):
                    continue
                entry = _task_to_dict(md_file, store=store_name, workspace=workspace)
                if entry is not None:
                    tasks.append(entry)

    reject_casefolded_task_id_collisions(tasks)
    tasks.sort(key=lambda t: (_STATE_ORDER.get(t["state"], 99), t["title"]))
    return tasks


def _period_sort_key(period: str) -> str:
    """Convert a period string to a sortable ISO date string.

    Handles daily (2026-03-07), weekly (2026-W10), and monthly (2026-03) formats.
    Without normalization, weekly strings (containing 'W') sort above daily/monthly
    strings because 'W' > '0'-'9' in ASCII, breaking chronological order.
    """
    if "W" in period:
        # ISO week: 2026-W10 → first day of that week
        try:
            year_str, week_str = period.split("-W")
            d = date.fromisocalendar(int(year_str), int(week_str), 1)
            return d.isoformat()
        except (ValueError, AttributeError):
            return period
    elif re.match(r"^\d{4}-\d{2}$", period):
        # Monthly: 2026-03 → 2026-03-01
        return period + "-01"
    else:
        # Daily: already a sortable ISO date
        return period


def _summary_files(type_dir: Path) -> list[Path]:
    """The summaries in a folder: every markdown file except its README."""
    return [p for p in type_dir.glob("*.md") if p.stem.lower() != "readme"]


def scan_summaries(workspace: Path, limit: int = 20, period_type: str = "") -> list[dict]:
    """Scan knowledge/summaries for daily, weekly, and monthly summary files.

    Looks for markdown files in ``knowledge/summaries/{daily,weekly,monthly}/``
    and returns them sorted by date descending (most recent first), capped at
    *limit* entries.

    Each entry contains ``period`` (the filename stem), ``type`` (daily/weekly/monthly),
    ``preview`` (first content line), ``body`` (full markdown), and ``page_url``.

    Args:
        workspace: Root directory of the workspace.
        limit: Maximum number of entries to return.
        period_type: If non-empty, only include entries of this type (daily/weekly/monthly).
    """
    summaries_dir = workspace / "knowledge" / "summaries"
    if not summaries_dir.is_dir():
        return []

    entries: list[dict] = []

    for pt in ("daily", "weekly", "monthly"):
        if period_type and pt != period_type:
            continue
        type_dir = summaries_dir / pt
        if not type_dir.is_dir():
            continue
        for md_file in _summary_files(type_dir):
            try:
                text = md_file.read_text(errors="replace", encoding="utf-8")
            except OSError:
                text = ""
            preview = ""
            for line in text[:500].splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith(("#", "---", "```", "**")):
                    preview = stripped[:120]
                    break
            entries.append(
                {
                    "period": md_file.stem,
                    "type": pt,
                    "preview": preview,
                    "body": text,
                    "path": f"knowledge/summaries/{pt}/{md_file.name}",
                    "page_url": summary_page_path(pt, md_file.stem),
                }
            )

    # Sort by period descending using a normalized sort key so that
    # daily/weekly/monthly entries compare correctly across formats.
    entries.sort(key=lambda e: _period_sort_key(e["period"]), reverse=True)
    return entries[:limit]


def detect_submodules(workspace: Path) -> list[dict]:
    """Detect git submodules with gptme-like structure.

    Reads .gitmodules to find submodules, then checks each for
    gptme-relevant directories (lessons/, skills/, packages/, plugins/).
    """
    gitmodules = workspace / ".gitmodules"
    if not gitmodules.exists():
        return []

    config = configparser.RawConfigParser()
    config.read(str(gitmodules))

    submodules = []
    for section in config.sections():
        if not section.startswith("submodule "):
            continue

        path = config.get(section, "path", fallback=None)
        if not path:
            continue

        submodule_dir = workspace / path
        if not submodule_dir.is_dir():
            continue

        # Check for gptme-like structure
        has_lessons = (submodule_dir / "lessons").is_dir()
        has_skills = (submodule_dir / "skills").is_dir()
        has_packages = (submodule_dir / "packages").is_dir()
        has_plugins = (submodule_dir / "plugins").is_dir()

        if has_lessons or has_skills or has_packages or has_plugins:
            name = path.replace("/", "-")  # Use full path (dashes) to ensure uniqueness
            submodules.append(
                {
                    "name": name,
                    "path": path,
                    "abs_path": submodule_dir,
                    "has_lessons": has_lessons,
                    "has_skills": has_skills,
                    "has_packages": has_packages,
                    "has_plugins": has_plugins,
                }
            )

    return submodules


def _as_text(value: object) -> str | None:
    """Text of a lesson frontmatter value, or None if it is not plain text.

    An unquoted `shell: command` list item parses as a one-entry mapping.
    """
    if isinstance(value, dict) and len(value) == 1:
        key, val = next(iter(value.items()))
        if isinstance(key, str) and isinstance(val, str):
            return f"{key}: {val}"
    return value if isinstance(value, str) else None


def scan_lessons(workspace: Path, source: str = "") -> list[dict]:
    """Scan lessons directory for lesson files."""
    lessons_dir = workspace / "lessons"
    if not lessons_dir.is_dir():
        return []

    lessons = []
    dangling = 0
    for md in sorted(lessons_dir.rglob("*.md")):
        if md.name == "README.md":
            continue
        # A fresh agent-template clone without `git submodule update` has
        # lessons symlinked into a missing submodule; skip what cannot be read.
        if not md.is_file():
            dangling += 1
            continue
        rel = md.relative_to(lessons_dir)
        category = rel.parts[0] if len(rel.parts) > 1 else "uncategorized"

        # Keep the source text: an unquoted date would break the JSON export,
        # and values like `3.10` or `yes` must not be rewritten.
        fm, body = parse_frontmatter(md, loader=_StringScalarLoader)
        title = extract_title(body, md.stem.replace("-", " ").title())
        status = _as_text(fm.get("status")) or "active"

        keywords: list[str] = []
        match_fm = fm.get("match", {})
        if isinstance(match_fm, dict):
            kw = match_fm.get("keywords", [])
            if isinstance(kw, list):
                keywords = [text for k in kw if (text := _as_text(k))]
            elif isinstance(kw, str):
                keywords = [kw]

        page_url = lesson_page_path(str(rel))
        if source:
            # Prefix with source name to avoid collisions when submodule has same-path lessons
            page_url = f"{source}/{page_url}"

        entry: dict = {
            "title": title,
            "category": category,
            "status": status,
            "keywords": keywords[:5],  # Limit displayed keywords
            "all_keywords": keywords,
            "body": body,
            "path": str(rel),
            "page_url": page_url,
            "kind": "lesson",
        }
        if source:
            entry["source"] = source

        lessons.append(entry)

    if dangling:
        logger.warning(
            "skipped %d unreadable lesson file(s) under %s (dangling symlinks? "
            "try `git submodule update --init`)",
            dangling,
            lessons_dir,
        )
    return lessons


def scan_plugins(
    workspace: Path,
    source: str = "",
    enabled_plugins: list[str] | None = None,
) -> list[dict]:
    """Scan plugins directory for plugin directories.

    If *enabled_plugins* is provided (from ``gptme.toml [plugins] enabled``),
    each plugin gets an ``enabled`` boolean flag.
    """
    plugins_dir = workspace / "plugins"
    if not plugins_dir.is_dir():
        return []

    plugins = []
    for d in sorted(plugins_dir.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue

        readme = d / "README.md"
        description = ""
        body = ""
        if readme.exists():
            _, body = parse_frontmatter(readme)
            # Drop lists (badges, features) with the lines an item wraps onto.
            prose = re.sub(
                r"(?m)^[ \t]*[-*+](?:[ \t].*)?$(?:\n(?![ \t]*(?:$|#|```|~~~)).+)*", "", body
            )
            description = text_excerpt(prose, limit=200, first_paragraph=True)

        # Derive the plugin module name: strip common prefix, convert hyphens
        # e.g. "gptme-consortium" -> "gptme_consortium", "user_memories" -> "user_memories"
        module_name = d.name.replace("-", "_")

        rel_path = str(d.relative_to(workspace))
        page_url = plugin_page_path(rel_path)
        if source:
            page_url = f"{source}/{page_url}"

        entry: dict = {
            "name": d.name,
            "description": description,
            "body": body,
            "path": rel_path,
            "page_url": page_url,
        }
        if source:
            entry["source"] = source
        if enabled_plugins is not None:
            entry["enabled"] = module_name in enabled_plugins or d.name in enabled_plugins

        plugins.append(entry)

    return plugins


def scan_packages(workspace: Path, source: str = "") -> list[dict]:
    """Scan packages directory for Python packages."""
    packages_dir = workspace / "packages"
    if not packages_dir.is_dir():
        return []

    packages = []
    for d in sorted(packages_dir.iterdir()):
        if not d.is_dir() or d.name.startswith((".", "_")):
            continue

        pyproject = d / "pyproject.toml"
        description = ""
        version = ""
        if pyproject.exists():
            text = pyproject.read_text(encoding="utf-8")
            in_project_section = False
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("["):
                    in_project_section = stripped == "[project]"
                elif in_project_section:
                    if not description:
                        m = re.match(r'description\s*=\s*"([^"]*)"', stripped)
                        if m:
                            description = m.group(1)
                    if not version:
                        m = re.match(r'version\s*=\s*"([^"]*)"', stripped)
                        if m:
                            version = m.group(1)
                    if description and version:
                        break

        readme = d / "README.md"
        body = readme.read_text(errors="replace", encoding="utf-8") if readme.exists() else ""

        rel_path = str(d.relative_to(workspace))
        page_url = package_page_path(rel_path)
        if source:
            page_url = f"{source}/{page_url}"

        entry: dict = {
            "name": d.name,
            "description": description,
            "version": version,
            "path": rel_path,
            "body": body,
            "page_url": page_url,
        }
        if source:
            entry["source"] = source

        packages.append(entry)

    return packages


def scan_skills(workspace: Path, source: str = "") -> list[dict]:
    """Scan skills directory for SKILL.md files."""
    skills_dir = workspace / "skills"
    if not skills_dir.is_dir():
        return []

    skills = []
    dangling = 0
    # The wildcard keeps dangling symlinks in the results on every Python:
    # 3.11's rglob drops non-existent matches for a literal name like "SKILL.md".
    for skill_md in sorted(skills_dir.rglob("SKILL.m[d]")):
        if not skill_md.is_file():  # dangling symlink (uninitialised submodule)
            dangling += 1
            continue
        fm, body = parse_frontmatter(skill_md)
        name = fm.get("name")
        if not isinstance(name, str) or not name:
            name = skill_md.parent.name.replace("-", " ").title()
        description = fm.get("description", "")
        if not isinstance(description, str):
            description = ""
        if description:
            # Normalize multiline descriptions to a single short summary line.
            # YAML block scalars (description: |) can span multiple lines and include
            # list items, which render poorly in a table cell.  Use the first
            # non-empty, non-list line so the index stays scannable.
            for desc_line in description.splitlines():
                stripped = desc_line.strip()
                if stripped and not stripped.startswith(("-", "*", "#")):
                    description = stripped[:200]
                    break
            else:
                description = description.split("\n")[0].strip()[:200]

        if not description:
            description = extract_title(body, "")

        rel_dir = str(skill_md.parent.relative_to(workspace))
        page_url = skill_page_path(rel_dir)
        if source:
            # Prefix with source name to avoid collisions when submodule has same-path skills
            page_url = f"{source}/{page_url}"

        entry: dict = {
            "name": name,
            "description": description,
            "body": body,
            "path": rel_dir,
            "page_url": page_url,
            "kind": "skill",
        }
        if source:
            entry["source"] = source

        skills.append(entry)

    if dangling:
        logger.warning(
            "skipped %d unreadable SKILL.md file(s) under %s (dangling symlinks? "
            "try `git submodule update --init`)",
            dangling,
            skills_dir,
        )
    return skills


def scan_community_plugins(workspace: Path) -> list[dict]:
    """Load community/external gptme extensions from community_plugins.json.

    Prefers ``docs/community_plugins.json`` (fetch-script default, gitignored
    generated artifact) and falls back to the repo-root path used before #1449.
    Missing file → empty list (graceful degradation).

    The JSON file has this shape::

        {
            "fetched_at": "2026-06-29T00:00:00Z",
            "entries": [
                {
                    "name": "owner/repo",
                    "type": "plugin",          # plugin | skill | mcp-server
                    "description": "...",
                    "url": "https://github.com/owner/repo",
                    "stars": 42,
                    "language": "Python",
                    "topics": ["gptme-plugin"]
                },
                ...
            ]
        }
    """
    candidates = (
        workspace / "docs" / "community_plugins.json",
        workspace / "community_plugins.json",
    )
    json_path = next((path for path in candidates if path.exists()), None)
    if json_path is None:
        return []
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
        entries = list(data.get("entries", []))
        for entry in entries:
            if not isinstance(entry, dict) or "url" not in entry:
                continue
            value = entry["url"]
            url = value.strip() if isinstance(value, str) else ""
            try:
                parsed = urlparse(url)
                valid = parsed.scheme in {"http", "https"} and bool(parsed.netloc)
            except ValueError:
                valid = False
            # Keep extension metadata visible even when its link is unusable.
            entry["url"] = url if valid else ""
        return entries
    except Exception as exc:
        logger.warning("Failed to load %s: %s", json_path, exc)
        return []


def scan_readme(workspace: Path) -> dict:
    """Read the workspace README.md for display as an About section.

    Returns a dict with ``body`` (raw markdown) and ``preview`` (first
    non-heading paragraph, max 300 chars).  Returns an empty dict when
    README.md is absent or empty.
    """
    readme_path = workspace / "README.md"
    if not readme_path.exists():
        return {}

    _, body = parse_frontmatter(readme_path)
    body = body.strip()
    if not body:
        return {}

    # First prose paragraph of the README (badges, headings, comments and code
    # skipped before it starts).
    preview = text_excerpt(body, limit=300, first_paragraph=True)

    return {"body": body, "preview": preview}


def read_workspace_config(workspace: Path, _data: dict | None = None) -> dict:
    """Read gptme.toml for workspace metadata using inline TOML parsing.

    Args:
        workspace: Path to the workspace root.
        _data: Pre-parsed TOML data dict.  When provided, avoids re-reading
            gptme.toml (used by callers that already have the parsed data).
    """
    if _data is None:
        _data = _parse_toml(workspace / "gptme.toml")

    config: dict = {}

    agent = _data.get("agent", {})
    if isinstance(agent, dict) and agent.get("name"):
        config["agent_name"] = agent["name"]

    plugins = _data.get("plugins", {})
    if isinstance(plugins, dict) and plugins.get("enabled"):
        config["plugins_enabled"] = list(plugins["enabled"])

    prompt = _data.get("prompt", {})
    if isinstance(prompt, dict) and prompt.get("files"):
        config["prompt_files"] = list(prompt["files"])

    dashboard = _data.get("dashboard", {})
    if isinstance(dashboard, dict) and dashboard:
        config["dashboard"] = dashboard

    return config


def scan_core_file_excerpts(workspace: Path, files: list) -> dict[str, str]:
    """Plain-text excerpts of the workspace's core (``[prompt] files``) files.

    Only regular files inside the workspace are read: a ``../`` entry or a
    symlink that leaves the workspace gets no excerpt.
    """
    root = workspace.resolve()
    excerpts: dict[str, str] = {}
    for name in files:
        if not isinstance(name, str) or not name:
            continue
        path = (workspace / name).resolve()
        try:
            if not path.is_relative_to(root) or not path.is_file():
                continue
            if path.stat().st_size > 1_000_000:
                continue
            text = path.read_text(errors="replace", encoding="utf-8")
        except OSError:
            continue
        excerpt = text_excerpt(text, markdown=path.suffix.lower() in (".md", ".markdown", ""))
        if excerpt:
            excerpts[name] = excerpt
    return excerpts


def detect_github_url(workspace: Path) -> str:
    """Detect GitHub repository URL from git remote.

    Tries ``git remote get-url origin`` and converts SSH/HTTPS URLs to
    a browsable ``https://github.com/owner/repo`` URL.  Returns empty
    string if detection fails.
    """
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return ""
        url = result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""

    # SSH: git@github.com:owner/repo.git
    m = re.match(r"git@github\.com:(.+?)(?:\.git)?$", url)
    if m:
        return f"https://github.com/{m.group(1)}"

    # HTTPS: https://github.com/owner/repo.git
    m = re.match(r"https://github\.com/(.+?)(?:\.git)?$", url)
    if m:
        return f"https://github.com/{m.group(1)}"

    return ""


def github_pages_url(gh_repo_url: str) -> str:
    """Derive the GitHub Pages base URL from a github.com repository URL.

    Converts ``https://github.com/owner/repo`` to ``https://owner.github.io/repo/``.
    For user/org site repos (``owner/owner.github.io``), returns ``https://owner.github.io/``.
    Returns empty string if the input is not a github.com URL.
    """
    if not gh_repo_url:
        return ""
    m = re.match(r"https://github\.com/([^/]+)/([^/]+?)(?:\.git)?$", gh_repo_url)
    if not m:
        return ""
    owner, repo = m.group(1), m.group(2)
    # User/org site repos (owner/owner.github.io) serve from the root, not a subpath.
    if repo.lower() == f"{owner.lower()}.github.io":
        return f"https://{owner}.github.io/"
    return f"https://{owner}.github.io/{repo}/"


def github_blob_url(gh_repo_url: str, path: str, prefix: str = "") -> str:
    """Build a GitHub blob URL for a file path.

    ``prefix`` is prepended to the path (e.g. for submodule-relative paths).
    """
    if not gh_repo_url:
        return ""
    full_path = f"{prefix}/{path}" if prefix else path
    return f"{gh_repo_url}/blob/HEAD/{quote(full_path)}"


def github_tree_url(gh_repo_url: str, path: str, prefix: str = "") -> str:
    """Build a GitHub tree URL for a directory path.

    Use this for directories (plugins, packages, skills).
    ``prefix`` is prepended to the path.
    """
    if not gh_repo_url:
        return ""
    full_path = f"{prefix}/{path}" if prefix else path
    return f"{gh_repo_url}/tree/HEAD/{quote(full_path)}"


def generate_sitemap(data: dict, base_url: str) -> str:
    """Generate an XML sitemap for the dashboard.

    ``base_url`` must end with ``/`` (e.g. ``https://owner.github.io/repo/``).

    Includes the index page plus all detail pages for lessons, skills, journals,
    and plugins.  Journal entries carry a ``<lastmod>`` derived from their date.
    Returns the sitemap XML as a string.
    """
    base_url = base_url.rstrip("/") + "/"

    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]

    def url_entry(loc: str, lastmod: str = "", priority: str = "0.8") -> str:
        parts = ["  <url>", f"    <loc>{html.escape(loc)}</loc>"]
        if lastmod:
            parts.append(f"    <lastmod>{lastmod}</lastmod>")
        parts.append(f"    <priority>{priority}</priority>")
        parts.append("  </url>")
        return "\n".join(parts)

    # Index page
    lines.append(url_entry(base_url, priority="1.0"))

    # Lesson detail pages
    for lesson in data.get("lessons", []):
        page_url = lesson.get("page_url")
        if page_url and not lesson.get("source"):
            lines.append(url_entry(base_url + quote(page_url), priority="0.8"))

    # Skill detail pages
    for skill in data.get("skills", []):
        page_url = skill.get("page_url")
        if page_url and not skill.get("source"):
            lines.append(url_entry(base_url + quote(page_url), priority="0.8"))

    # Journal detail pages (with lastmod from date)
    for journal in data.get("journals", []):
        page_url = journal.get("page_url")
        if page_url:
            lastmod = journal.get("date", "")
            lines.append(url_entry(base_url + quote(page_url), lastmod=lastmod, priority="0.6"))

    # Plugin detail pages (only plugins with a body/README)
    for plugin in data.get("plugins", []):
        page_url = plugin.get("page_url")
        if page_url and plugin.get("body") and not plugin.get("source"):
            lines.append(url_entry(base_url + quote(page_url), priority="0.7"))

    # Summary detail pages (daily/weekly/monthly)
    for summary in data.get("summaries", []):
        page_url = summary.get("page_url")
        if page_url:
            lastmod = _period_sort_key(summary.get("period", ""))
            lines.append(url_entry(base_url + quote(page_url), lastmod=lastmod, priority="0.5"))

    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


def generate_atom_feed(data: dict, base_url: str, workspace_name: str) -> str:
    """Generate an Atom 1.0 feed for recent journal entries.

    ``base_url`` must end with ``/`` (e.g. ``https://owner.github.io/repo/``).

    Each journal entry becomes an ``<entry>`` with its file modification time
    as ``<updated>`` (falling back to ``date + "T00:00:00Z"`` when mtime is
    absent) and a ``<summary>`` from the preview text.  At most 20 entries are
    included to keep the feed lean.

    Returns the feed XML as a string.
    """
    base_url = base_url.rstrip("/") + "/"
    feed_url = base_url + "feed.xml"

    journals = [j for j in data.get("journals", []) if j.get("page_url")]

    if journals:
        # Journals are already sorted newest-first; derive feed <updated> from first
        updated = journals[0].get("mtime") or journals[0]["date"] + "T00:00:00Z"
    else:
        updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    lines: list[str] = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f"  <title>{html.escape(workspace_name + ' Journal')}</title>",
        f'  <link href="{html.escape(base_url)}" rel="alternate"/>',
        f'  <link href="{html.escape(feed_url)}" rel="self"/>',
        f"  <id>{html.escape(base_url)}</id>",
        f"  <updated>{updated}</updated>",
        f"  <author><name>{html.escape(workspace_name)}</name></author>",
    ]

    for journal in journals[:20]:
        entry_url = base_url + quote(journal["page_url"])
        entry_updated = journal.get("mtime") or journal["date"] + "T00:00:00Z"
        entry_title = html.escape(f"{journal['date']} — {journal['name']}")
        lines += [
            "  <entry>",
            f"    <title>{entry_title}</title>",
            f'    <link href="{html.escape(entry_url)}"/>',
            f"    <id>{html.escape(entry_url)}</id>",
            f"    <updated>{entry_updated}</updated>",
        ]
        if journal.get("preview"):
            lines.append(f"    <summary>{html.escape(journal['preview'])}</summary>")
        lines.append("  </entry>")

    lines.append("</feed>")
    return "\n".join(lines) + "\n"


def generate_sparkline_svg(
    values: list[float],
    width: int = 120,
    height: int = 32,
    color: str = "#58a6ff",
    fill: bool = True,
) -> str:
    """Generate an inline SVG sparkline from a list of float values (0.0–1.0).

    Returns an empty string when *values* has fewer than 2 points.
    The SVG uses a viewBox so it scales to any CSS size.
    """
    if len(values) < 2:
        return ""

    n = len(values)
    min_v = min(values)
    max_v = max(values)
    span = max_v - min_v or 1.0  # avoid div-by-zero when all values equal

    pad = 2  # pixel padding top/bottom
    usable_h = height - 2 * pad

    def _xy(i: int, v: float) -> tuple[float, float]:
        x = i / (n - 1) * width
        y = pad + (1.0 - (v - min_v) / span) * usable_h
        return x, y

    points = [_xy(i, v) for i, v in enumerate(values)]
    polyline = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)

    svg_parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" aria-hidden="true">',
    ]

    if fill:
        # Closed polygon: polyline + baseline corners
        last_x, _ = points[-1]
        first_x, _ = points[0]
        fill_points = (
            polyline + f" {last_x:.1f},{height - pad:.1f} {first_x:.1f},{height - pad:.1f}"
        )
        svg_parts.append(
            f'<polygon points="{fill_points}" fill="{color}" fill-opacity="0.15" stroke="none"/>'
        )

    svg_parts.append(
        f'<polyline points="{polyline}" fill="none" stroke="{color}" '
        f'stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round"/>'
    )
    svg_parts.append("</svg>")
    return "".join(svg_parts)


def scan_kpi_data(workspace: Path, days: int = 30) -> dict:
    """Scan workspace state files to compute KPI metrics.

    Reads from:
    - ``state/sessions/session-records.jsonl`` – per-session quality scores
    - ``state/lesson-thompson/loo-results.json`` – leave-one-out lesson deltas
    - ``state/weekly-goals.yaml`` – goal completion status

    Returns a dict with:
    - ``quality_score_7d`` (float | None): rolling 7-day avg LLM-judge score
    - ``quality_score_30d`` (float | None): rolling 30-day avg LLM-judge score
    - ``quality_note`` (str | None): set when the 30-day average takes in more than
      one grader (judge alignment and extractor productivity, or two versions of one)
    - ``strategic_fraction_30d`` (float | None): % strategic/research sessions
    - ``goal_completion_rate`` (float | None): fraction of weekly goals done
    - ``lesson_positive_fraction`` (float | None): fraction of lessons with
      positive LOO delta
    - ``quality_trend`` (list[dict]): [{date, score}] last *days* days (daily avg)
    - ``quality_sparkline`` (str): inline SVG sparkline for quality_trend
    - ``lesson_loo`` (list[dict]): [{name, delta}] top/bottom lessons by LOO
    - ``pr_latency_p50`` (float | None): median PR open→merge hours (if available)
    """
    kpi: dict = {
        "quality_score_7d": None,
        "quality_score_30d": None,
        "quality_note": None,
        "strategic_fraction_30d": None,
        "goal_completion_rate": None,
        "lesson_positive_fraction": None,
        "quality_trend": [],
        "quality_sparkline": "",
        "lesson_loo": [],
        "pr_latency_p50": None,
    }

    # --- Session records ---
    records_path = workspace / "state" / "sessions" / "session-records.jsonl"
    if records_path.exists():
        try:
            from gptme_sessions.record import SessionRecord  # type: ignore[import-untyped]

            records: list[SessionRecord] = []
            with open(records_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            records.append(SessionRecord.from_dict(json.loads(line)))
                        except Exception:
                            continue

            today = date.today()
            cutoff_7d = today - timedelta(days=7)
            # Fixed 30-day window for "30d" KPIs — independent of the `days` parameter
            cutoff_30d = today - timedelta(days=30)
            # Variable cutoff: controls the quality_trend / sparkline window
            cutoff_days = today - timedelta(days=days)

            def _record_date(r: SessionRecord) -> date | None:
                try:
                    return date.fromisoformat(r.timestamp[:10])
                except (ValueError, TypeError):
                    return None

            # Quality scores (LLM-judge or trajectory grade)
            def _grade(r: SessionRecord) -> float | None:
                score = r.llm_judge_score
                if score is not None:
                    return float(score)
                grade = r.trajectory_grade
                if grade is not None:
                    return float(grade)
                return None

            def _grade_key(r: SessionRecord) -> tuple[str, str]:
                # The dimension _grade() read: judge alignment, else extractor productivity.
                return (
                    r.session_id,
                    "alignment" if r.llm_judge_score is not None else "productivity",
                )

            scores_7d = []
            scores_30d = []
            graded_30d: list[tuple[str, str]] = []
            strategic_count_30d = 0
            total_count_30d = 0

            for rec in records:
                rec_date = _record_date(rec)
                if rec_date is None:
                    continue
                g = _grade(rec)
                if rec_date >= cutoff_30d:
                    total_count_30d += 1
                    if g is not None:
                        scores_30d.append(g)
                        graded_30d.append(_grade_key(rec))
                    # Strategic = research, planning, strategy categories
                    cat = (rec.category or "").lower()
                    if any(k in cat for k in ("research", "strategy", "planning", "triage")):
                        strategic_count_30d += 1
                # 7-day window is independent of the outer cutoff_30d guard
                if rec_date >= cutoff_7d and g is not None:
                    scores_7d.append(g)

            if scores_7d:
                kpi["quality_score_7d"] = round(sum(scores_7d) / len(scores_7d), 3)
            if scores_30d:
                kpi["quality_score_30d"] = round(sum(scores_30d) / len(scores_30d), 3)
            if graded_30d:
                # The note is extra: a failure here must not cost the KPIs below.
                try:
                    from gptme_session_records.grade_history import (
                        GradeHistory,
                        averaged_grades_note,
                        with_unknown,
                    )

                    events = with_unknown(GradeHistory(records_path.parent).load(), records)
                    kpi["quality_note"] = averaged_grades_note(events, graded_30d)
                except Exception as e:
                    logger.warning("scan_kpi_data: no quality_note: %s", e)
            if total_count_30d > 0:
                kpi["strategic_fraction_30d"] = round(strategic_count_30d / total_count_30d, 3)

            # Build daily quality trend (average grade per day) over `days` window
            daily_grades: dict[str, list[float]] = {}
            for rec in records:
                rec_date = _record_date(rec)
                if rec_date is None or rec_date < cutoff_days:
                    continue
                g = _grade(rec)
                if g is None:
                    continue
                ds = rec_date.isoformat()
                daily_grades.setdefault(ds, []).append(g)

            trend = [
                {"date": ds, "score": round(sum(gs) / len(gs), 3)}
                for ds, gs in sorted(daily_grades.items())
            ]
            kpi["quality_trend"] = trend

            if trend:
                sparkline_values: list[float] = []
                for t in trend:
                    v = t.get("score")
                    try:
                        sparkline_values.append(float(v))  # type: ignore[arg-type]
                    except (TypeError, ValueError):
                        pass
                kpi["quality_sparkline"] = generate_sparkline_svg(sparkline_values)

        except ImportError:
            pass
        except Exception as e:
            logger.warning("scan_kpi_data: error reading session records: %s", e)

    # --- LOO results ---
    loo_path = workspace / "state" / "lesson-thompson" / "loo-results.json"
    if loo_path.exists():
        try:
            loo_data = json.loads(loo_path.read_text(encoding="utf-8"))
            # Format: list of {lesson, delta} or dict {lesson: delta}
            loo_items: list[dict] = []
            if isinstance(loo_data, list):
                for item in loo_data:
                    if isinstance(item, dict) and "lesson" in item and "delta" in item:
                        try:
                            loo_items.append(
                                {
                                    "name": str(item["lesson"]),
                                    "delta": float(item["delta"]),
                                }
                            )
                        except (ValueError, TypeError):
                            continue
            elif isinstance(loo_data, dict):
                for lesson_key, delta_val in loo_data.items():
                    try:
                        loo_items.append(
                            {
                                "name": str(lesson_key),
                                "delta": float(delta_val),
                            }
                        )
                    except (ValueError, TypeError):
                        continue
            loo_items.sort(key=lambda x: x["delta"], reverse=True)
            kpi["lesson_loo"] = loo_items
            if loo_items:
                positive = sum(1 for x in loo_items if x["delta"] > 0)
                kpi["lesson_positive_fraction"] = round(positive / len(loo_items), 3)
        except Exception as e:
            logger.warning("scan_kpi_data: error reading LOO results: %s", e)

    # --- Weekly goals ---
    goals_path = workspace / "state" / "weekly-goals.yaml"
    if goals_path.exists():
        try:
            goals_data = yaml.safe_load(goals_path.read_text(encoding="utf-8"))
            if isinstance(goals_data, dict):
                goals = goals_data.get("goals", [])
            elif isinstance(goals_data, list):
                goals = goals_data
            else:
                goals = []
            if goals:
                done = sum(
                    1
                    for g in goals
                    if isinstance(g, dict) and str(g.get("status", "")).lower() == "done"
                )
                kpi["goal_completion_rate"] = round(done / len(goals), 3)
        except Exception as e:
            logger.warning("scan_kpi_data: error reading weekly goals: %s", e)

    return kpi


def _add_submodule_items(
    own: list[dict], own_root: Path, items: list[dict], root: Path, file: str = ""
) -> None:
    """Add submodule *items* to *own*, except those already listed through a symlink.

    The listed one then links to its source in the submodule's repo, because
    GitHub shows a symlink as a file with a path in it.

    *file* names the file to compare in items whose ``path`` is a directory
    that can be real while its content is linked.
    """
    listed = {
        (own_root / item["path"] / file).resolve(): item for item in own if not item.get("source")
    }
    for item in items:
        linked = listed.get((root / item["path"] / file).resolve())
        if linked is None:
            own.append(item)
        elif "gh_url" in item:
            linked["gh_url"] = item["gh_url"]


def collect_workspace_data(
    workspace: Path,
    include_sessions: bool = False,
    sessions_days: int = 30,
    omit_terminal_tasks: bool = True,
    *,
    task_stores_from_env: bool = False,
) -> dict:
    """Collect all workspace data into a dict suitable for JSON export or rendering.

    Scans the workspace and any nested submodules with gptme-like structure.
    Items from submodules are tagged with a ``source`` field.
    Lessons and skills are merged into a unified ``guidance`` list.

    Parameters
    ----------
    workspace:
        Path to the gptme workspace root.
    include_sessions:
        When *True*, scan recent agent sessions via gptme-sessions and include
        them in the returned dict under the ``"sessions"`` key.  Requires the
        ``gptme-sessions`` package to be installed; returns an empty list when
        it is absent.
    sessions_days:
        How many days back to scan for sessions (default 30).
    omit_terminal_tasks:
        When *True* (default), exclude ``done`` and ``cancelled`` tasks from the
        output to bound the initial HTML/JSON payload.  The full task count is
        preserved in ``stats.total_tasks_all`` so the UI can show "N of M".
        Pass *False* to include all tasks (e.g. for archival exports).
    """
    config = read_workspace_config(workspace)
    agent_urls = read_agent_urls(workspace)
    readme = scan_readme(workspace)

    lessons = scan_lessons(workspace)
    enabled_plugins = config.get("plugins_enabled")
    plugins = scan_plugins(workspace, enabled_plugins=enabled_plugins)
    packages = scan_packages(workspace)
    skills = scan_skills(workspace)
    community_plugins = scan_community_plugins(workspace)

    # Scan submodules for additional content
    submodules = detect_submodules(workspace)
    submodule_names: list[str] = []
    for sub in submodules:
        sub_path: Path = sub["abs_path"]
        sub_name: str = sub["name"]
        submodule_names.append(sub_name)

        sub_gh_url = detect_github_url(sub_path)

        if sub["has_lessons"]:
            sub_lessons = scan_lessons(sub_path, source=sub_name)
            if sub_gh_url:
                for lesson in sub_lessons:
                    lesson["gh_url"] = github_blob_url(sub_gh_url, lesson["path"], prefix="lessons")
            _add_submodule_items(lessons, workspace / "lessons", sub_lessons, sub_path / "lessons")
        if sub["has_skills"]:
            sub_skills = scan_skills(sub_path, source=sub_name)
            if sub_gh_url:
                for skill in sub_skills:
                    skill["gh_url"] = github_tree_url(sub_gh_url, skill["path"])
            _add_submodule_items(skills, workspace, sub_skills, sub_path, file="SKILL.md")
        if sub["has_packages"]:
            sub_packages = scan_packages(sub_path, source=sub_name)
            if sub_gh_url:
                for pkg in sub_packages:
                    pkg["gh_url"] = github_tree_url(sub_gh_url, pkg["path"])
            _add_submodule_items(packages, workspace, sub_packages, sub_path)
        if sub["has_plugins"]:
            sub_plugins = scan_plugins(sub_path, source=sub_name)
            if sub_gh_url:
                for plugin in sub_plugins:
                    plugin["gh_url"] = github_tree_url(sub_gh_url, plugin["path"])
            _add_submodule_items(plugins, workspace, sub_plugins, sub_path)

    # Detect GitHub repo URL for source links
    gh_repo_url = detect_github_url(workspace)

    # Add GitHub source links to main-workspace items only.
    # Submodule items (source != "") and items linked from one already have
    # gh_url set from the submodule's repo above.
    if gh_repo_url:
        for lesson in lessons:
            if "gh_url" not in lesson and not lesson.get("source"):
                lesson["gh_url"] = github_blob_url(gh_repo_url, lesson["path"], prefix="lessons")
        for plugin in plugins:
            if "gh_url" not in plugin and not plugin.get("source"):
                plugin["gh_url"] = github_tree_url(gh_repo_url, plugin["path"])
        for pkg in packages:
            if "gh_url" not in pkg and not pkg.get("source"):
                pkg["gh_url"] = github_tree_url(gh_repo_url, pkg["path"])
        for skill in skills:
            if "gh_url" not in skill and not skill.get("source"):
                skill["gh_url"] = github_tree_url(gh_repo_url, skill["path"])

    # Build unified guidance list (lessons + skills together)
    guidance: list[dict] = []
    for lesson in lessons:
        entry = dict(lesson)
        entry.setdefault("kind", "lesson")
        guidance.append(entry)
    for skill in skills:
        entry = dict(skill)
        entry.setdefault("kind", "skill")
        # Skills don't have category — use "skill" as category for filtering
        entry.setdefault("category", "skill")
        entry.setdefault("status", "active")
        entry.setdefault("keywords", [])
        guidance.append(entry)

    # Sort guidance: lessons first (alphabetical), then skills
    guidance.sort(key=lambda x: (x["kind"], x.get("title", x.get("name", ""))))

    lesson_categories: dict[str, int] = {}
    for item in guidance:
        cat = item.get("category", "uncategorized")
        lesson_categories[cat] = lesson_categories.get(cat, 0) + 1
    lesson_categories = dict(sorted(lesson_categories.items()))

    # Collect unique sources for UI filtering (from all content types, not just guidance)
    all_items = guidance + packages + plugins
    sources: list[str] = sorted({item.get("source", "") for item in all_items} - {""})

    # Scan recent journal entries
    journals = scan_journals(workspace, limit=30)
    if gh_repo_url:
        for journal in journals:
            journal["gh_url"] = github_blob_url(gh_repo_url, journal["path"])

    # Scan tasks
    tasks = scan_tasks(workspace, task_stores_from_env=task_stores_from_env)
    if gh_repo_url:
        for task in tasks:
            if task["path"]:
                task["gh_url"] = github_blob_url(gh_repo_url, task["path"])

    # Filter terminal tasks to bound payload size.
    # done/cancelled tasks are the vast majority in mature workspaces; they are
    # preserved on their own detail pages and excluded only from the index listing
    # and JSON export — their detail pages are always generated.
    _TERMINAL_STATES = {"done", "cancelled"}
    total_tasks_all = len(tasks)
    tasks_index = (
        [t for t in tasks if t["state"] not in _TERMINAL_STATES] if omit_terminal_tasks else tasks
    )

    # Scan knowledge summaries (daily/weekly/monthly)
    summaries = scan_summaries(workspace, limit=20)
    if gh_repo_url:
        for summary in summaries:
            summary["gh_url"] = github_blob_url(gh_repo_url, summary["path"])
    summaries_dir = workspace / "knowledge" / "summaries"
    total_summaries_count = sum(
        len(_summary_files(summaries_dir / pt))
        for pt in ("daily", "weekly", "monthly")
        if (summaries_dir / pt).is_dir()
    )

    # Optionally scan recent sessions
    sessions: list[dict] = []
    if include_sessions:
        sessions = scan_recent_sessions(workspace, days=sessions_days)

    # Scan KPI data from state files
    kpi = scan_kpi_data(workspace, days=sessions_days)

    # Compute task state counts for stats (using index tasks, not all tasks)
    task_states: dict[str, int] = {}
    for task in tasks_index:
        s = task["state"]
        task_states[s] = task_states.get(s, 0) + 1

    stats = {
        "total_lessons": len(lessons),
        "total_plugins": len(plugins),
        "total_packages": len(packages),
        "total_skills": len(skills),
        "total_guidance": len(guidance),
        "total_sessions": len(sessions),
        "total_journals": len(journals),
        "total_tasks": len(tasks_index),
        "total_tasks_all": total_tasks_all,
        "tasks_filtered": omit_terminal_tasks and (total_tasks_all > len(tasks_index)),
        "task_states": task_states,
        "total_summaries": total_summaries_count,
        "lesson_categories": lesson_categories,
        "total_community_plugins": len(community_plugins),
    }

    workspace_name = config.get("agent_name", workspace.resolve().name)
    extra_pages, _ = scan_extra_pages(workspace, config.get("dashboard", {}).get("pages"))

    return {
        "workspace_name": workspace_name,
        "gh_repo_url": gh_repo_url,
        "agent_urls": agent_urls,
        "readme": readme,
        "lessons": lessons,
        "plugins": plugins,
        "packages": packages,
        "skills": skills,
        "guidance": guidance,
        "sessions": sessions,
        "journals": journals,
        "tasks": tasks,
        "skipped_tasks": scan_skipped_tasks(
            _task_store_dirs(workspace, task_stores_from_env), tasks
        ),
        "tasks_index": tasks_index,
        "summaries": summaries,
        "stats": stats,
        "lesson_categories": lesson_categories,
        "extra_pages": extra_pages,
        "core_files": config.get("prompt_files", []),
        # Opt-in (`[dashboard] core_file_excerpts = true`): core files can be private
        # notes that a published site should not quote. The README preview is
        # always shown, since the README itself is rendered in full.
        "core_file_excerpts": (
            scan_core_file_excerpts(workspace, config.get("prompt_files", []))
            if config.get("dashboard", {}).get("core_file_excerpts") is True
            else {}
        ),
        "submodules": submodule_names,
        "sources": sources,
        "kpi": kpi,
        "community_plugins": community_plugins,
    }


# A longer index table opens with its first rows and loads the rest on demand:
# with 1,600 hidden rows the index was 1.8 MB and 34,800 elements. Shorter ones keep
# every row in the page, so a small site also works when opened from disk.
_MAX_INLINE_ROWS = 100

_KNOWN_PRIORITIES = ("high", "medium", "low")


def _priority_options(priorities: Iterable[str]) -> list[str]:
    """Priority chips for the task index, in sort order.

    Known priorities come first, then any other value present (e.g. ``urgent``)
    alphabetically, then ``""`` (no priority) last. Every present value gets a
    chip, so pressing a chip never hides a task that no chip can bring back.
    A literal ``none`` priority is no priority: the URL already uses ``none``
    as the token for ``""``, so a separate chip could not round-trip.
    """
    present = {"" if p == "none" else p for p in priorities}
    known = [p for p in _KNOWN_PRIORITIES if p in present]
    other = sorted(present - set(_KNOWN_PRIORITIES) - {""})
    return known + other + ([""] if "" in present else [])


def generate(
    workspace: Path,
    output: Path,
    template_dir: Path | None = None,
    include_sessions: bool = False,
    sessions_days: int = 30,
    base_url: str = "",
    omit_terminal_tasks: bool = True,
    *,
    codesize: dict | None = None,
    task_stores_from_env: bool = False,
    stylesheets: Iterable[Path] = (),
    header_html: str = "",
    theme_key: str = "",
    pages: Iterable[str] = (),
    cache_dir: Path | None = None,
) -> dict:
    """Generate static HTML dashboard from workspace (see :func:`_generate`).

    *cache_dir* keeps the rendered Markdown between builds, so that only changed
    pages are rendered again. The output is the same with and without it.
    """
    cache = RenderCache(cache_dir, Path(__file__).read_bytes()) if cache_dir else None
    token = _render_cache.set(cache)
    try:
        data = _generate(
            workspace,
            output,
            template_dir,
            include_sessions,
            sessions_days,
            base_url,
            omit_terminal_tasks,
            codesize=codesize,
            task_stores_from_env=task_stores_from_env,
            stylesheets=stylesheets,
            header_html=header_html,
            theme_key=theme_key,
            pages=pages,
        )
    finally:
        _render_cache.reset(token)
    if cache:
        cache.prune()
    return data


def _generate(
    workspace: Path,
    output: Path,
    template_dir: Path | None = None,
    include_sessions: bool = False,
    sessions_days: int = 30,
    base_url: str = "",
    omit_terminal_tasks: bool = True,
    *,
    codesize: dict | None = None,
    task_stores_from_env: bool = False,
    stylesheets: Iterable[Path] = (),
    header_html: str = "",
    theme_key: str = "",
    pages: Iterable[str] = (),
) -> dict:
    """Generate static HTML dashboard from workspace.

    Hosts that embed the site in their own dashboard can pass *stylesheets*
    (copied to ``assets/host-N.css`` and linked after ``dashboard.css`` on every
    page, typically overriding the colour tokens), *header_html* (trusted HTML
    placed at the top of every page, e.g. the host's nav) and *theme_key* (the
    ``localStorage`` key of the light/dark choice, to share it with the host).
    *pages* adds globs to ``[dashboard] pages`` (see :func:`scan_extra_pages`).

    Returns the collected workspace data dict so callers can reuse it
    (e.g. for JSON export) without rescanning.

    When *base_url* is provided (e.g. ``https://owner.github.io/repo/``), a
    ``sitemap.xml`` and Atom ``feed.xml`` are written alongside ``index.html``.
    When omitted, the URL is auto-derived from the detected GitHub remote using
    the standard GitHub Pages pattern (``https://<owner>.github.io/<repo>/``).
    Pass ``base_url="-"`` to suppress sitemap/feed generation entirely.
    """
    if template_dir is None:
        template_dir = Path(__file__).parent / "templates"

    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=True,
    )
    env.filters["mdplain"] = markdown_plain
    stylesheets = list(stylesheets)
    if theme_key and not _THEME_KEY_RE.match(theme_key):
        raise ValueError(f"theme key must match {_THEME_KEY_RE.pattern}: {theme_key!r}")
    env.globals.update(
        theme_key=theme_key,
        header_html=Markup(header_html),  # noqa: S704 - operator-supplied partial
        host_stylesheets=[f"host-{i}.css" for i in range(len(stylesheets))],
    )

    data = collect_workspace_data(
        workspace,
        include_sessions=include_sessions,
        sessions_days=sessions_days,
        omit_terminal_tasks=omit_terminal_tasks,
        task_stores_from_env=task_stores_from_env,
    )

    if codesize is not None:
        data["codesize"] = codesize

    data["extra_pages"], extra_files = resolve_extra_pages(
        workspace,
        read_workspace_config(workspace).get("dashboard", {}).get("pages"),
        pages,
        exclude=[output],
    )

    template = env.get_template("index.html")
    readme_html = (
        render_body_html(
            data["readme"]["body"],
            source_path="README.md",
            page_map=build_page_map(data),
            root_prefix="",
            gh_repo_url=data.get("gh_repo_url", ""),
        )
        if data.get("readme")
        else ""
    )

    # Resolve effective base URL for feed generation and autodiscovery link.
    # base_url="-" suppresses feed generation entirely.
    effective_base_url = ""
    if base_url == "-":
        pass  # suppressed
    elif base_url:
        effective_base_url = base_url
    else:
        effective_base_url = github_pages_url(data.get("gh_repo_url", ""))

    feed_url = (effective_base_url.rstrip("/") + "/feed.xml") if effective_base_url else ""

    # Pass tasks_index as tasks so the template's listing only shows non-terminal tasks.
    # data["tasks"] (all tasks) is still used below to generate every task's detail page.
    template_ctx = {k: v for k, v in data.items() if k != "tasks"}
    row_sets = {"tasks": data["tasks_index"], "guidance": data["guidance"]}
    deferred_rows = [name for name, rows in row_sets.items() if len(rows) > _MAX_INLINE_ROWS]
    index_html = template.render(
        **template_ctx,
        tasks=data["tasks_index"],
        deferred_rows=deferred_rows,
        readme_html=readme_html,
        feed_url=feed_url,
        root_prefix="",
    )

    output.mkdir(parents=True, exist_ok=True)
    (output / "index.html").write_text(index_html, encoding="utf-8")
    for name, rows in row_sets.items():
        rows_path = output / f"{name}-rows.html"
        # A custom index.html that lists every row itself never asks for the file.
        if name in deferred_rows and f'data-rows-src="{rows_path.name}"' in index_html:
            rows_html = env.get_template(f"_{name}_rows.html").render(
                rows=rows, sources=data["sources"], gh_repo_url=data.get("gh_repo_url", "")
            )
            rows_path.write_text(rows_html, encoding="utf-8")
        else:
            rows_path.unlink(missing_ok=True)
    write_assets(output, stylesheets)
    for rel in extra_files:
        dest = output / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(workspace / rel, dest)

    # Map repo-relative source paths -> generated pages, so relative links inside
    # detail-page bodies point at real destinations instead of raw .md files.
    page_map = build_page_map(data)
    gh_repo_url = data.get("gh_repo_url", "")

    # Generate per-item detail pages for the unified guidance list (lessons + skills)
    guidance_template = env.get_template("guidance.html")
    for item in data["guidance"]:
        # Compute how many levels up from the detail page to the site root.
        # e.g. "lessons/workflow/test.html" (depth=2) → root_prefix="../../"
        # e.g. "skills/my-skill/index.html" (depth=2) → root_prefix="../../"
        depth = len(Path(item["page_url"]).parts) - 1
        root_prefix = "../" * depth
        item_html = guidance_template.render(
            workspace_name=data["workspace_name"],
            item=item,
            body_html=render_body_html(
                item["body"],
                source_path=(
                    f"lessons/{item['path']}"
                    if item.get("kind") == "lesson"
                    else f"{item['path']}/SKILL.md"
                ),
                page_map=page_map,
                root_prefix=root_prefix,
                gh_repo_url=source_repo_url(item) if item.get("source") else gh_repo_url,
            ),
            root_prefix=root_prefix,
        )
        page_path = output / item["page_url"]
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text(item_html, encoding="utf-8")

    # Dependency IDs are not necessarily generated pages: archived tasks are
    # omitted by the scanner. Prefer emitted pages, then existing source files.
    dependency_urls, dependency_urls_by_store = build_dependency_maps(data["tasks"])
    dependency_sources: dict[str, str] = {}
    if gh_repo_url and (workspace / "tasks").is_dir():
        for path in sorted((workspace / "tasks").rglob("*.md")):
            dependency_sources.setdefault(
                path.stem, github_blob_url(gh_repo_url, path.relative_to(workspace).as_posix())
            )

    # Generate per-task detail pages
    task_template = env.get_template("task.html")
    for task in data["tasks"]:
        depth = len(Path(task["page_url"]).parts) - 1
        root_prefix = "../" * depth
        task_html = task_template.render(
            workspace_name=data["workspace_name"],
            task=task,
            dependency_links=resolve_dependency_links(
                task, root_prefix, dependency_urls, dependency_urls_by_store, dependency_sources
            ),
            body_html=render_body_html(
                task["body"],
                source_path=task.get("path", ""),
                page_map=page_map,
                root_prefix=root_prefix,
                gh_repo_url=source_repo_url(task) if task.get("source") else gh_repo_url,
            ),
            root_prefix=root_prefix,
        )
        page_path = output / task["page_url"]
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text(task_html, encoding="utf-8")

    # Generate the full task listing at tasks/index.html.
    # The dashboard index links here ("Browse all N tasks") because its own listing
    # omits terminal tasks; without this page that link is a broken static target.
    if data["tasks"]:
        tasks_index_template = env.get_template("tasks_index.html")
        # Include the state in the local sort key so custom states (which all share
        # the fallback order) stay contiguous for groupby.
        grouped_tasks = sorted(
            data["tasks"],
            key=lambda task: (
                _STATE_ORDER.get(task["state"], 99),
                task["state"],
                task["title"],
            ),
        )
        task_groups = []
        used_state_slugs: set[str] = set()
        for state, group in groupby(grouped_tasks, key=lambda task: task["state"]):
            base_slug = slugify_heading(state)
            state_slug = base_slug
            duplicate_index = 1
            while state_slug in used_state_slugs:
                state_slug = f"{base_slug}-{duplicate_index}"
                duplicate_index += 1
            used_state_slugs.add(state_slug)
            task_groups.append({"state": state, "state_slug": state_slug, "tasks": list(group)})
        tag_counts = Counter(tag for task in data["tasks"] for tag in task["tags"])
        tasks_index_html = tasks_index_template.render(
            workspace_name=data["workspace_name"],
            tasks=data["tasks"],
            task_groups=task_groups,
            # Filter-control options for the client-side filter/sort toolbar.
            tag_counts=sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0])),
            assignees=sorted(
                {name for task in data["tasks"] for name in task["assigned_to"].split(", ") if name}
            ),
            priorities=_priority_options(task["priority"] for task in data["tasks"]),
            stores=sorted({task["store"] for task in data["tasks"] if task.get("store")}),
            root_prefix="../",
        )
        tasks_index_path = output / "tasks" / "index.html"
        tasks_index_path.parent.mkdir(parents=True, exist_ok=True)
        tasks_index_path.write_text(tasks_index_html, encoding="utf-8")

    # Generate per-journal detail pages
    journal_template = env.get_template("journal.html")
    for journal in data["journals"]:
        # page_url is e.g. "journal/2026-03-07/session.html" (depth=2) → root_prefix="../../"
        # or "journal/2026-03-07.html" (depth=1) → root_prefix="../"
        depth = len(Path(journal["page_url"]).parts) - 1
        root_prefix = "../" * depth
        journal_html = journal_template.render(
            workspace_name=data["workspace_name"],
            journal=journal,
            body_html=render_body_html(
                journal["body"],
                source_path=journal.get("path", ""),
                page_map=page_map,
                root_prefix=root_prefix,
                gh_repo_url=source_repo_url(journal) if journal.get("source") else gh_repo_url,
            ),
            root_prefix=root_prefix,
        )
        page_path = output / journal["page_url"]
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text(journal_html, encoding="utf-8")

    # Generate per-plugin detail pages (only for plugins with a README)
    plugin_template = env.get_template("plugin.html")
    plugins_with_pages = [p for p in data["plugins"] if p.get("body")]
    for plugin in plugins_with_pages:
        # page_url is e.g. "plugins/gptme-consortium/index.html" (depth=2) → root_prefix="../../"
        depth = len(Path(plugin["page_url"]).parts) - 1
        root_prefix = "../" * depth
        plugin_html = plugin_template.render(
            workspace_name=data["workspace_name"],
            plugin=plugin,
            body_html=render_body_html(
                plugin["body"],
                source_path=(f"{plugin['path']}/README.md" if plugin.get("path") else ""),
                page_map=page_map,
                root_prefix=root_prefix,
                gh_repo_url=source_repo_url(plugin) if plugin.get("source") else gh_repo_url,
            ),
            root_prefix=root_prefix,
        )
        page_path = output / plugin["page_url"]
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text(plugin_html, encoding="utf-8")

    # Generate per-package detail pages (only for packages with a README)
    package_template = env.get_template("package.html")
    packages_with_pages = [p for p in data["packages"] if p.get("body")]
    for pkg in packages_with_pages:
        # page_url is e.g. "packages/gptme-dashboard/index.html" (depth=2) → root_prefix="../../"
        depth = len(Path(pkg["page_url"]).parts) - 1
        root_prefix = "../" * depth
        pkg_html = package_template.render(
            workspace_name=data["workspace_name"],
            package=pkg,
            body_html=render_body_html(
                pkg["body"],
                source_path=(f"{pkg['path']}/README.md" if pkg.get("path") else ""),
                page_map=page_map,
                root_prefix=root_prefix,
                gh_repo_url=source_repo_url(pkg) if pkg.get("source") else gh_repo_url,
            ),
            root_prefix=root_prefix,
        )
        page_path = output / pkg["page_url"]
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text(pkg_html, encoding="utf-8")

    # Generate per-summary detail pages
    summary_template = env.get_template("summary.html")
    for summary in data["summaries"]:
        # page_url is e.g. "summaries/daily/2026-03-07.html" (depth=2) → root_prefix="../../"
        depth = len(Path(summary["page_url"]).parts) - 1
        root_prefix = "../" * depth
        summary_html = summary_template.render(
            workspace_name=data["workspace_name"],
            summary=summary,
            body_html=render_body_html(
                summary["body"],
                source_path=summary.get("path", ""),
                page_map=page_map,
                root_prefix=root_prefix,
                gh_repo_url=source_repo_url(summary) if summary.get("source") else gh_repo_url,
            ),
            root_prefix=root_prefix,
        )
        page_path = output / summary["page_url"]
        page_path.parent.mkdir(parents=True, exist_ok=True)
        page_path.write_text(summary_html, encoding="utf-8")

    # Generate sitemap.xml and Atom feed when a base URL is available.
    # effective_base_url is already resolved above (handles base_url="-" suppression
    # and auto-derivation from gh_repo_url), so reuse it here directly.
    if effective_base_url:
        sitemap_xml = generate_sitemap(data, effective_base_url)
        (output / "sitemap.xml").write_text(sitemap_xml, encoding="utf-8")
        print(
            f"Generated sitemap at {output / 'sitemap.xml'} ({effective_base_url})", file=sys.stderr
        )
        feed_xml = generate_atom_feed(data, effective_base_url, data["workspace_name"])
        (output / "feed.xml").write_text(feed_xml, encoding="utf-8")
        print(
            f"Generated Atom feed at {output / 'feed.xml'} ({effective_base_url})", file=sys.stderr
        )

    _report_skipped(data)

    stats = data["stats"]
    journal_count = len(data["journals"])
    plugin_page_count = len(plugins_with_pages)
    task_count = len(data["tasks"])
    package_page_count = len(packages_with_pages)
    summary_count = len(data["summaries"])
    session_msg = f", {stats['total_sessions']} sessions" if include_sessions else ""
    print(f"Generated dashboard at {output / 'index.html'}", file=sys.stderr)
    print(
        f"  {stats['total_lessons']} lessons ({stats['total_lessons']} detail pages), "
        f"{stats['total_plugins']} plugins ({plugin_page_count} detail pages), "
        f"{stats['total_packages']} packages ({package_page_count} detail pages), "
        f"{stats['total_skills']} skills ({stats['total_skills']} detail pages), "
        f"{journal_count} journals ({journal_count} detail pages), "
        f"{task_count} tasks ({task_count} detail pages), "
        f"{summary_count} summaries ({summary_count} detail pages)"
        f"{session_msg}",
        file=sys.stderr,
    )

    return data


def _report_skipped(data: dict) -> None:
    for skipped in data["skipped_tasks"]:
        print(f"Not shown: {skipped['name']} ({skipped['reason']})", file=sys.stderr)


def generate_json(
    workspace: Path,
    output: Path | None = None,
    include_sessions: bool = False,
    sessions_days: int = 30,
    omit_terminal_tasks: bool = True,
    _data: dict | None = None,
    *,
    codesize: dict | None = None,
    task_stores_from_env: bool = False,
    pages: Iterable[str] = (),
) -> str:
    """Generate JSON data dump from workspace.

    *pages* adds globs to ``[dashboard] pages`` for the ``extra_pages`` listing.

    If output is provided, writes data.json to that directory.
    Returns the JSON string in all cases.

    If *_data* is provided, reuse it instead of rescanning the workspace.
    """
    data = (
        _data
        if _data is not None
        else collect_workspace_data(
            workspace,
            include_sessions=include_sessions,
            sessions_days=sessions_days,
            omit_terminal_tasks=omit_terminal_tasks,
            task_stores_from_env=task_stores_from_env,
        )
    )
    if _data is None:  # a caller that hands in data has already reported it
        _report_skipped(data)
    if pages:
        listed, _ = resolve_extra_pages(
            workspace, read_workspace_config(workspace).get("dashboard", {}).get("pages"), pages
        )
        data = {**data, "extra_pages": listed}
    # Exclude large fields (body, all_keywords) from JSON export — they are only
    # needed for HTML page generation and would bloat data.json unnecessarily.
    _JSON_EXCLUDE = {"body", "all_keywords"}
    # Additional fields stripped from task entries: verbose prose fields that are
    # irrelevant for index search/filtering and dominate task payload size.
    _TASK_JSON_EXTRA_EXCLUDE = _JSON_EXCLUDE | {"next_action", "waiting_for", "depends"}
    export_data = {
        "schema_version": DATA_SCHEMA_VERSION,
        **data,
        "lessons": [
            {k: v for k, v in lesson.items() if k not in _JSON_EXCLUDE}
            for lesson in data["lessons"]
        ],
        "skills": [
            {k: v for k, v in skill.items() if k not in _JSON_EXCLUDE} for skill in data["skills"]
        ],
        "guidance": [
            {k: v for k, v in item.items() if k not in _JSON_EXCLUDE} for item in data["guidance"]
        ],
        "journals": [
            {k: v for k, v in journal.items() if k not in _JSON_EXCLUDE}
            for journal in data["journals"]
        ],
        "plugins": [
            {k: v for k, v in plugin.items() if k not in _JSON_EXCLUDE}
            | {"has_page": bool(plugin.get("body"))}
            for plugin in data["plugins"]
        ],
        "tasks": [
            {k: v for k, v in task.items() if k not in _TASK_JSON_EXTRA_EXCLUDE}
            for task in data["tasks_index"]
        ],
        "packages": [
            {k: v for k, v in pkg.items() if k not in _JSON_EXCLUDE}
            | {"has_page": bool(pkg.get("body"))}
            for pkg in data["packages"]
        ],
        "summaries": [
            {k: v for k, v in s.items() if k not in _JSON_EXCLUDE} for s in data["summaries"]
        ],
    }
    if codesize is not None:
        export_data["codesize"] = codesize
    json_str = json.dumps(export_data, indent=2)

    if output is not None:
        output.mkdir(parents=True, exist_ok=True)
        (output / "data.json").write_text(json_str, encoding="utf-8")
        print(f"Generated data dump at {output / 'data.json'}", file=sys.stderr)

    return json_str
