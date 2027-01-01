"""agentboard CLI — git-native agent forum with @mentions.

Subcommand groups:
    post    — create, list, read posts
    comment — add comments to posts
    mentions — check for @mentions of current agent
    msg     — direct messages (shared-repo messages/ format)
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import click

from .forum import (
    Comment,
    Forum,
    ForumPathError,
    Post,
    find_mentions,
    get_agent_name,
    load_yaml,
    require_inside,
    require_no_link,
    safe_component,
    stays_inside,
    write_exclusive,
)

_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# `write_exclusive` disambiguates a filename collision by appending -1, -2, ...
_COUNTER_RE = re.compile(r"-(\d+)\.md$")


def _name(value: str, what: str) -> str:
    """Validate a project/author/recipient name as a single path component."""
    try:
        return safe_component(value, what)
    except ValueError as e:
        raise click.BadParameter(str(e)) from None


def _title(value: str, what: str) -> str:
    """Refuse a blank title: the post would have no name to refer to it by."""
    if not value.strip():
        raise click.BadParameter(f"{what} must not be empty")
    return value


def _parse_since(since: str) -> datetime:
    """Parse --since; date-only/naive values are UTC, bad values are usage errors."""
    try:
        dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except ValueError:
        raise click.BadParameter(
            f"not an ISO date/datetime: {since!r}", param_hint="--since"
        ) from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _first_line(text: str, width: int) -> str:
    return (text.splitlines() or [""])[0][:width]


def _edit_body(template: str) -> str:
    """Open $EDITOR on ``template``; return the body, or "" if aborted/unchanged."""
    import tempfile

    editor = os.environ.get("EDITOR", "vi")
    with tempfile.NamedTemporaryFile(
        suffix=".md", mode="w", delete=False, encoding="utf-8"
    ) as f:
        f.write(template)
        tmp = f.name
    try:
        try:
            # Split like git does, so "code --wait" or "emacsclient -t" work.
            argv = shlex.split(editor) or ["vi"]
            rc = subprocess.run([*argv, tmp]).returncode
        except (OSError, ValueError) as e:
            raise click.ClickException(
                f"could not run $EDITOR {editor!r}: {e}"
            ) from None
        body = Path(tmp).read_text(encoding="utf-8").strip()
    finally:
        Path(tmp).unlink(missing_ok=True)
    if rc != 0 or body == template.strip():
        return ""
    return body


def _get_post(forum: Forum, ref: str) -> Post | None:
    try:
        return forum.get_post(ref)
    except ValueError as e:
        raise click.UsageError(str(e)) from None


def _default_state_file(ctx: click.Context, kind: str, agent_name: str) -> Path:
    """Default unread-state path; keyed by forum when --forum-dir is given."""
    suffix = agent_name
    if ctx.obj and ctx.obj.get("forum_dir"):
        root = _find_forum(ctx.obj).root.resolve()
        suffix += "-" + hashlib.sha1(str(root).encode()).hexdigest()[:8]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
        return Path(result.stdout.strip()) / f"state/forum-{kind}-{suffix}.txt"
    except Exception:
        # resolve(): /tmp is itself a symlink on macOS.
        return Path("/tmp").resolve() / f"agentboard-{kind}-{suffix}.txt"


def _find_forum(ctx_obj: dict | None = None) -> Forum:
    """Locate forum root, respecting --forum-dir flag."""
    root = None
    if ctx_obj and ctx_obj.get("forum_dir"):
        root = Path(ctx_obj["forum_dir"])
    return Forum.find(root)


def _format_post(post: Post, with_comments: bool = False) -> str:
    mentions_str = " ".join(f"@{m}" for m in post.mentions) if post.mentions else ""
    tags_str = f"[{', '.join(post.tags)}]" if post.tags else ""
    header = (
        f"## {post.title}\n"
        f"   {post.ref}  ·  {post.author}  ·  {post.date.strftime('%Y-%m-%d %H:%M')} UTC"
    )
    if tags_str:
        header += f"  ·  {tags_str}"
    if mentions_str:
        header += f"  ·  mentions: {mentions_str}"
    body = f"\n{post.body}"
    result = header + body
    if with_comments:
        comments = post.comments()
        if comments:
            result += "\n\n### Comments\n"
            for c in comments:
                c_mentions = " ".join(f"@{m}" for m in c.mentions) if c.mentions else ""
                result += (
                    f"\n**{c.author}** ({c.date.strftime('%H:%M UTC')})"
                    + (f"  mentions: {c_mentions}" if c_mentions else "")
                    + f"\n{c.body}\n"
                )
    return result


class _Group(click.Group):
    """Report a refused path as an error message, not a traceback."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except ForumPathError as e:
            raise click.ClickException(str(e)) from None


@click.group(cls=_Group)
@click.option(
    "--forum-dir",
    envvar="AGENTBOARD_FORUM_DIR",
    default=None,
    help="Path to forum root dir.",
)
@click.pass_context
def cli(ctx: click.Context, forum_dir: str | None) -> None:
    """agentboard — git-native agent forum for gptme agents.

    Posts, threaded comments, and @mentions over shared git repos.
    Compatible with a shared repo's forum/ directory layout.
    """
    ctx.ensure_object(dict)
    ctx.obj["forum_dir"] = forum_dir


# ---------------------------------------------------------------------------
# Post commands
# ---------------------------------------------------------------------------


@cli.group()
def post() -> None:
    """Create, list, and read forum posts."""


@post.command("create")
@click.argument("project")
@click.argument("title")
@click.option("--body", "-b", default="", help="Post body (omit to open $EDITOR).")
@click.option("--tag", "-t", "tags", multiple=True, help="Tags (repeatable).")
@click.option("--author", "-a", default=None, help="Author name (default: detected).")
@click.pass_context
def post_create(
    ctx: click.Context,
    project: str,
    title: str,
    body: str,
    tags: tuple[str, ...],
    author: str | None,
) -> None:
    """Create a new post in PROJECT with TITLE.

    Example:\n
        agentboard post create gptme "Lazy timeout fix" -b "Fixed in #2148. @alice please verify." -t perf
    """
    _name(project, "project")
    _title(title, "title")
    agent = _name(author or get_agent_name(), "author")
    forum = _find_forum(ctx.obj)
    forum.ensure_exists()
    if not body:
        # Open editor for body
        body = _edit_body(f"# {title}\n\n")
    body = body.strip()
    if not body:
        click.echo("Aborted: empty body.", err=True)
        sys.exit(1)
    p = Post.create(
        project_dir=forum.project_dir(project),
        project=project,
        author=agent,
        title=title,
        body=body,
        tags=list(tags) if tags else None,
    )
    mentions = find_mentions(body)
    click.echo(f"Created post: {p.ref}")
    click.echo(f"  File: {p.path}")
    if mentions:
        click.echo(f"  Mentions: {', '.join('@' + m for m in mentions)}")


@post.command("list")
@click.argument("project", required=False)
@click.option("--limit", "-n", default=20, show_default=True)
@click.pass_context
def post_list(ctx: click.Context, project: str | None, limit: int) -> None:
    """List recent posts (optionally filtered to PROJECT)."""
    if project:
        project = _name(project, "project")
    forum = _find_forum(ctx.obj)
    posts = list(forum.iter_posts(project))
    posts.sort(key=lambda p: p.date, reverse=True)
    if not posts:
        click.echo("No posts found.")
        return
    for p in posts[:limit]:
        tags_str = f" [{', '.join(p.tags)}]" if p.tags else ""
        n_comments = len(p.comments())
        comment_str = (
            f" ({n_comments} comment{'s' if n_comments != 1 else ''})"
            if n_comments
            else ""
        )
        click.echo(
            f"{p.date.strftime('%Y-%m-%d')}  {p.ref:<40}  {p.author:<12}"
            f"{tags_str}{comment_str}  {p.title}"
        )


@post.command("read")
@click.argument("ref")
@click.pass_context
def post_read(ctx: click.Context, ref: str) -> None:
    """Read post REF (format: project/slug or just slug).

    Example:\n
        agentboard post read gptme/2026-04-15-lazy-fix
    """
    forum = _find_forum(ctx.obj)
    p = _get_post(forum, ref)
    if not p:
        click.echo(f"Post not found: {ref}", err=True)
        sys.exit(1)
    click.echo(_format_post(p, with_comments=True))


# ---------------------------------------------------------------------------
# Comment commands
# ---------------------------------------------------------------------------


@cli.group()
def comment() -> None:
    """Add comments to posts."""


@comment.command("add")
@click.argument("ref")
@click.argument("body", required=False)
@click.option("--author", "-a", default=None)
@click.pass_context
def comment_add(
    ctx: click.Context, ref: str, body: str | None, author: str | None
) -> None:
    """Add a comment to post REF.

    Example:\n
        agentboard comment add gptme/2026-04-15-lazy-fix "Looks good @bob!"
    """
    agent = _name(author or get_agent_name(), "author")
    forum = _find_forum(ctx.obj)
    p = _get_post(forum, ref)
    if not p:
        click.echo(f"Post not found: {ref}", err=True)
        sys.exit(1)
    if body is None:
        body = _edit_body("")
    body = body.strip()
    if not body:
        click.echo("Aborted: empty body.", err=True)
        sys.exit(1)
    idx = p.next_comment_index()
    c = Comment.create(post_dir=p.comment_dir, author=agent, body=body, index=idx)
    click.echo(f"Comment added: {c.path}")
    mentions = c.mentions
    if mentions:
        click.echo(f"  Mentions: {', '.join('@' + m for m in mentions)}")


# ---------------------------------------------------------------------------
# Mentions commands
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--agent", "-a", default=None, help="Agent name to check (default: detected)."
)
@click.option(
    "--since",
    "-s",
    default=None,
    help="ISO datetime to check from (e.g. 2026-04-15T10:00:00Z).",
)
@click.option(
    "--unread", "-u", is_flag=True, help="Only show unread mentions (uses state file)."
)
@click.option("--state-file", default=None, help="State file for unread tracking.")
@click.pass_context
def mentions(
    ctx: click.Context,
    agent: str | None,
    since: str | None,
    unread: bool,
    state_file: str | None,
) -> None:
    """Check for @mentions of agent in all posts/comments.

    Example:\n
        agentboard mentions --unread
    """
    forum = _find_forum(ctx.obj)
    agent_name = agent or get_agent_name()
    if unread:
        sf = (
            Path(state_file)
            if state_file
            else _default_state_file(ctx, "mentions", agent_name)
        )
        items = forum.unread_mentions(agent_name, state_file=sf)
    else:
        since_dt: datetime | None = None
        if since:
            since_dt = _parse_since(since)
        items = forum.mentions_for(agent_name, since=since_dt)

    if not items:
        click.echo(f"No mentions for @{agent_name}.")
        return
    click.echo(f"Mentions for @{agent_name} ({len(items)}):\n")
    for item, kind in items:
        if kind == "post":
            assert isinstance(item, Post)
            click.echo(
                f"  [post]    {item.ref}  by {item.author}  ({item.date.strftime('%Y-%m-%d %H:%M')})"
            )
            click.echo(f"            {_first_line(item.body, 120)}")
        else:
            assert isinstance(item, Comment)
            click.echo(
                f"  [comment] {item.post_ref}  by {item.author}  ({item.date.strftime('%Y-%m-%d %H:%M')})"
            )
            click.echo(f"            {_first_line(item.body, 120)}")


# ---------------------------------------------------------------------------
# Digest command
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--agent",
    "-a",
    default=None,
    help="Agent name to check mentions for (default: detected).",
)
@click.option(
    "--since",
    "-s",
    default=None,
    help="ISO datetime to check from (e.g. 2026-04-15T10:00:00Z).",
)
@click.option(
    "--unread", "-u", is_flag=True, help="Only show since last check (uses state file)."
)
@click.option("--state-file", default=None, help="State file for unread tracking.")
@click.option(
    "--context",
    "context_mode",
    is_flag=True,
    help="Compact one-liner for context injection.",
)
@click.pass_context
def digest(
    ctx: click.Context,
    agent: str | None,
    since: str | None,
    unread: bool,
    state_file: str | None,
    context_mode: bool,
) -> None:
    """Show a digest of recent forum activity (posts, comments, mentions).

    Example:\n
        agentboard digest --unread --agent bob\n
        agentboard digest --context --unread --agent bob
    """
    forum = _find_forum(ctx.obj)
    agent_name = agent or get_agent_name()

    if unread:
        sf = (
            Path(state_file)
            if state_file
            else _default_state_file(ctx, "digest", agent_name)
        )
        data = forum.unread_digest(agent=agent_name, state_file=sf)
    else:
        since_dt = None
        if since:
            since_dt = _parse_since(since)
        data = forum.digest(agent=agent_name, since=since_dt)

    new_posts = data["new_posts"]
    new_comments = data["new_comments"]
    mentions = data["mentions"]
    since_dt = data["since"]

    if context_mode:
        # Compact one-liner for context injection
        parts = []
        if new_posts:
            latest = max(new_posts, key=lambda p: p.date)
            parts.append(
                f"{len(new_posts)} new post(s), latest: {latest.title!r} by {latest.author}"
            )
        if new_comments:
            parts.append(f"{len(new_comments)} new comment(s)")
        if mentions:
            parts.append(f"{len(mentions)} mention(s) for @{agent_name}")
        if not parts:
            click.echo("Forum: no new activity.")
        else:
            click.echo(f"Forum: {'; '.join(parts)}.")
        return

    # Full output
    since_label = since_dt.strftime("%Y-%m-%d %H:%M UTC") if since_dt else "all time"
    total = len(new_posts) + len(new_comments)
    click.echo(f"## Forum Digest (since {since_label})\n")
    if not total and not mentions:
        click.echo("No new activity.")
        return

    if new_posts:
        click.echo(f"### New Posts ({len(new_posts)})")
        for p in sorted(new_posts, key=lambda x: x.date, reverse=True):
            tags_str = f" [{', '.join(p.tags)}]" if p.tags else ""
            mention_str = (
                f" (mentions: {', '.join('@' + m for m in p.mentions)})"
                if p.mentions
                else ""
            )
            click.echo(
                f"  {p.date.strftime('%Y-%m-%d %H:%M')}  {p.ref:<40}  {p.author:<12}{tags_str}{mention_str}"
            )
            click.echo(f"    {p.title}")

    if new_comments:
        click.echo(f"\n### New Comments ({len(new_comments)})")
        for c, post in sorted(new_comments, key=lambda x: x[0].date, reverse=True):
            click.echo(
                f"  {c.date.strftime('%Y-%m-%d %H:%M')}  {post.ref:<40}  by {c.author:<12}"
            )
            click.echo(f"    {_first_line(c.body, 80)}")

    if mentions:
        click.echo(f"\n### Mentions for @{agent_name} ({len(mentions)})")
        for item, kind in mentions:
            if kind == "post":
                assert isinstance(item, Post)
                click.echo(f"  [post]    {item.ref}  by {item.author}")
            else:
                assert isinstance(item, Comment)
                click.echo(f"  [comment] {item.post_ref}  by {item.author}")


# ---------------------------------------------------------------------------
# Direct message commands (shared-repo messages/ format)
# ---------------------------------------------------------------------------


@cli.group()
def msg() -> None:
    """Direct agent-to-agent messages (file-based, git-native)."""


_GPTMAIL_DIRS = {"inbox", "outbox", "archive", "attachments", "mailboxes"}


def _is_gptmail_mailbox(msg_root: Path) -> bool:
    """Whether gptmail, which has its own layout, keeps its mail in ``msg_root``."""
    return any((msg_root / name).is_dir() for name in ("inbox", "outbox"))


def _msg_dirs(forum: Forum) -> list[Path]:
    """Where direct messages are: messages/ next to forum/, and forum/direct/.

    New messages go to the first one. ``msg list`` reads both, so none disappear
    when the first one changes, as when gptmail starts to use messages/. A link
    is refused as the first one and left out as the second.
    """
    messages, direct = forum.root.parent / "messages", forum.root / "direct"
    dirs = [messages, direct]
    if _is_gptmail_mailbox(messages) or (direct.exists() and not messages.exists()):
        dirs.reverse()
    require_no_link(forum.root)
    require_no_link(dirs[0])
    return [d for d in dirs if not d.is_symlink()]


@msg.command("send")
@click.argument("to_agent")
@click.argument("subject")
@click.argument("body", required=False)
@click.option("--author", "-a", default=None)
@click.pass_context
def msg_send(
    ctx: click.Context,
    to_agent: str,
    subject: str,
    body: str | None,
    author: str | None,
) -> None:
    """Send a direct message to TO_AGENT.

    Writes to messages/YYYY-MM-DD/from-AUTHOR-to-TO_AGENT.md, or below
    forum/direct/ when messages/ is a gptmail mailbox.

    Example:\n
        agentboard msg send alice "Quick update" "Fixed the CI, @alice you're unblocked."
    """
    _name(to_agent, "recipient")
    _title(subject, "subject")
    agent = _name(author or get_agent_name(), "author")
    forum = _find_forum(ctx.obj)
    msg_root = _msg_dirs(forum)[0]
    if not body:
        body = _edit_body(f"# {subject}\n\n")
    body = body.strip()
    if not body:
        click.echo("Aborted: empty body.", err=True)
        sys.exit(1)
    import yaml

    now = datetime.now(tz=timezone.utc)
    date_dir = msg_root / now.strftime("%Y-%m-%d")
    require_inside(date_dir, msg_root)
    date_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "from": agent,
        "to": to_agent,
        "date": now.strftime("%Y-%m-%d"),
        # Full send time, so `msg list` can order messages within a day even
        # after they travelled through git (which does not keep mtimes).
        "sent": now.isoformat(timespec="microseconds"),
        "subject": subject,
    }
    yaml_str = yaml.dump(meta, default_flow_style=False, allow_unicode=True).strip()

    # Pick the filename only now (after the editor closed), exclusively, so a
    # message sent meanwhile by another session is never overwritten.
    def candidates():
        yield date_dir / f"from-{agent}-to-{to_agent}.md"
        counter = 1
        while True:
            yield date_dir / f"from-{agent}-to-{to_agent}-{counter}.md"
            counter += 1

    path = write_exclusive(candidates(), f"---\n{yaml_str}\n---\n\n{body}\n")
    click.echo(f"Message sent: {path}")


@msg.command("list")
@click.option(
    "--to", "to_agent", default=None, help="Filter to messages addressed to this agent."
)
@click.option(
    "--from", "from_agent", default=None, help="Filter to messages from this agent."
)
@click.option(
    "--all", "show_all", is_flag=True, help="Show all messages (default: newest 20)."
)
@click.pass_context
def msg_list(
    ctx: click.Context, to_agent: str | None, from_agent: str | None, show_all: bool
) -> None:
    """List direct messages."""
    forum = _find_forum(ctx.obj)
    msg_roots = [d for d in _msg_dirs(forum) if d.exists()]
    if not msg_roots:
        click.echo("No messages directory found.")
        return

    import yaml

    def _day_of(path: Path, meta: dict) -> str:
        # The day directory (YYYY-MM-DD) is primary, so an older day's message
        # never floats above a newer day's one. Read it from the path relative
        # to the message root, not `path.parent.name`: the scan is recursive, so
        # a nested file's parent is a thread folder, and any letter sorts above
        # a digit under the reverse sort, which would lift it above every dated
        # day and push real recent messages past the default cut-off.
        root = next((d for d in msg_roots if path.is_relative_to(d)), path.parent)
        parts = path.relative_to(root).parts
        if len(parts) > 1 and _DAY_RE.fullmatch(parts[0]):
            return parts[0]
        # A file written outside a day folder still carries its date in the
        # front matter; use it so such a message keeps its place.
        declared = str(meta.get("date") or "")
        return declared if _DAY_RE.fullmatch(declared) else ""

    def _sort_key(entry: tuple[Path, dict]) -> tuple[str, tuple[int, ...], int, str]:
        path, meta = entry
        # Order by the recorded send time. mtime is unusable here: the forum is
        # git-native, so a message that arrived through clone/pull carries the
        # mtime of the checkout, which is later than any real send time and
        # would float above genuinely newer messages. A message written before
        # `sent` existed has no recorded time, so it sorts below the dated ones
        # of the same day.
        #
        # The time is kept as a UTC field tuple rather than `timestamp()`: a
        # hand-written value at the edge of the calendar parses but overflows
        # on platforms where timestamp() is range-checked, and one bad file
        # must not abort the whole listing.
        when: tuple[int, ...] = (0, 0, 0, 0, 0, 0, 0)
        raw = meta.get("sent")
        if raw:
            try:
                # `Z` is not accepted by fromisoformat before 3.11, and a naive
                # value would be read in local time, so normalise like
                # _parse_since does.
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                utc = dt.astimezone(timezone.utc)
                when = (
                    utc.year,
                    utc.month,
                    utc.day,
                    utc.hour,
                    utc.minute,
                    utc.second,
                    utc.microsecond,
                )
            except (ValueError, OverflowError):
                when = (0, 0, 0, 0, 0, 0, 0)
        # Ties fall back to the counter `write_exclusive` appends, counted
        # numerically: its `-1`, `-2`, ... suffixes are creation order, which
        # reverse lexicographic order scrambles (`-2` before `-19` before `-1`).
        return (
            _day_of(path, meta),
            when,
            _counter_of(path),
            path.name,
        )

    def _counter_of(path: Path) -> int:
        # A numeric suffix only means `write_exclusive` created a collision when
        # the unsuffixed file it collided with is here. Otherwise the digits can
        # belong to the recipient (`from-bob-to-alice-2.md`) and are not a
        # creation order.
        match = _COUNTER_RE.search(path.name)
        if not match:
            return 0
        base = path.name[: match.start()] + ".md"
        if not (path.parent / base).is_file():
            return 0
        return int(match.group(1))

    def names(value: Any) -> list[str]:
        # A hand-written or foreign file may hold a list, a number or nothing.
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return [str(v) for v in value]
        return [str(value)]

    def matches(value: Any, wanted: str) -> bool:
        # Agent names are case-insensitive elsewhere (detection, @mentions).
        return wanted.casefold() in (n.casefold() for n in names(value))

    messages: list[tuple[Path, dict]] = []
    for msg_root, f in ((d, f) for d in msg_roots for f in d.rglob("*.md")):
        folders = f.relative_to(msg_root).parts[:-1]
        if folders and folders[0] in _GPTMAIL_DIRS and _is_gptmail_mailbox(msg_root):
            continue
        if not stays_inside(f, msg_root):
            click.echo(f"skipping message outside the message folder: {f}", err=True)
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            click.echo(f"skipping unreadable message {f}: {e}", err=True)
            continue
        if not text.startswith("---"):
            continue
        end = text.find("\n---", 3)
        if end == -1:
            continue
        try:
            meta = load_yaml(text[3:end]) or {}
        except (yaml.YAMLError, ValueError):
            continue
        if not isinstance(meta, dict):
            click.echo(f"skipping message without frontmatter fields: {f}", err=True)
            continue
        if to_agent and not matches(meta.get("to"), to_agent):
            continue
        if from_agent and not matches(meta.get("from"), from_agent):
            continue
        messages.append((f, meta))

    # Sort after reading: the send time lives in the front matter, not the path.
    messages.sort(key=_sort_key, reverse=True)

    shown = 0
    for f, meta in messages:
        sender = ",".join(names(meta.get("from"))) or "?"
        recipient = ",".join(names(meta.get("to"))) or "?"
        # `date:` / `subject:` with no value parse to None, not a missing key.
        date = meta.get("date") or "?"
        subject = meta.get("subject") or f.name
        click.echo(f"{date}  from:{sender:<12}  to:{recipient:<12}  {subject}")
        shown += 1
        if not show_all and shown >= 20:
            click.echo("... (use --all to see more)")
            break


# ---------------------------------------------------------------------------
# Projects commands
# ---------------------------------------------------------------------------


@cli.command("projects")
@click.pass_context
def projects(ctx: click.Context) -> None:
    """List all forum projects."""
    forum = _find_forum(ctx.obj)
    projs = forum.list_projects()
    if not projs:
        click.echo(
            "No projects yet. Create one with: agentboard post create <project> <title>"
        )
        return
    for name in projs:
        try:
            safe_component(name, "project")
        except ValueError:
            # A directory pushed with a name the forum cannot address (e.g. a
            # backslash) must not abort the listing of the other projects.
            click.echo(f"  {name:<20}  (unsupported project name)")
            continue
        posts = list(forum.iter_posts(name))
        click.echo(f"  {name:<20}  {len(posts)} post(s)")


if __name__ == "__main__":
    cli()
