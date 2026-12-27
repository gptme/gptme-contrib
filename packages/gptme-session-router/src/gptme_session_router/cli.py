"""``session-router``: send a request to the running agent session it belongs to.

session-router route "add the test for the alias case"   # decide, then send or ask
session-router list                                       # live sessions and their cards
session-router inbox                                      # recent requests and answers
session-router jump r-1a2b3c4d                            # go to where it was answered
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time

import click
from gptme_session_adapters.live import LiveSession, list_live_sessions

from . import actions, cards, config, records
from .router import route as route_request

CARD_BUILD_BUDGET_S = 30


def _candidates(scope: list[str] | None = None) -> list[LiveSession]:
    """Steerable live sessions; with ``scope``, only those in these tmux sessions."""
    out = [s for s in list_live_sessions(fresh=True) if s.steerable]
    if scope:
        out = [s for s in out if (s.tmux_target or "").split(":", 1)[0] in scope]
    return out


def _fresh_cards(sessions: list[LiveSession]) -> list[dict]:
    """Cards for these sessions, in the same order. Metadata is re-read; a
    summary is only made for sessions that have none yet (the turn-end hook
    keeps the rest fresh), in parallel threads of this one process."""
    out: dict[str, dict] = {}
    need = []
    for s in sessions:
        card = cards.build_card(s, summarize=False)
        out[s.session_id] = card
        if not card.get("summary") and s.transcript_path:
            need.append(s)
    if need:
        out.update(_build_summaries(need, CARD_BUILD_BUDGET_S))
    return [out[s.session_id] for s in sessions]


def _build_summaries(sessions: list[LiveSession], budget_s: float) -> dict[str, dict]:
    """Build cards with summaries in daemon threads (at most 6 at a time) and
    return those ready within ``budget_s``. Routing goes ahead with the rest
    unsummarized; unfinished threads are abandoned, not waited for, and their
    card files are written atomically if they finish later."""
    ready: dict[str, dict] = {}
    lock = threading.Lock()
    slots = threading.Semaphore(6)

    def work(s: LiveSession) -> None:
        with slots:
            try:
                card = cards.build_card(s)
            except Exception:
                return
        with lock:
            ready[s.session_id] = card

    threads = [threading.Thread(target=work, args=(s,), daemon=True) for s in sessions]
    for t in threads:
        t.start()
    deadline = time.monotonic() + budget_s
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    with lock:
        return dict(ready)


def _label(card: dict | None, session_id: str | None) -> str:
    if not session_id:
        return "a new session"
    card = card or cards.load_card(session_id) or {}
    return card.get("title") or card.get("name") or session_id[:8]


@click.group()
def cli() -> None:
    """Route requests to running agent sessions (Claude Code for now)."""


@cli.command("list")
@click.option("--json", "as_json", is_flag=True)
def list_cmd(as_json: bool) -> None:
    """Live sessions with their cards (cached; no model calls)."""
    rows = []
    for s in list_live_sessions(fresh=True):
        card = cards.load_card(s.session_id) or {}
        rows.append({**s.to_dict(), "card": card})
    if as_json:
        click.echo(json.dumps(rows, indent=1))
        return
    for r in rows:
        c = r["card"]
        age = (
            f"{(time.time() - c['summary_at']) / 60:.0f}m"
            if c.get("summary_at")
            else "-"
        )
        where = (
            f"{r['tmux_target']}.{r['tmux_pane']}"
            if r.get("tmux_pane")
            else (r.get("kind") or "")
        )
        flag = "" if r["steerable"] else " (read-only)"
        click.echo(
            f"{r['session_id'][:8]}  {r['status'] or '?':<5} {where:<22} card {age:>4}  {c.get('title') or r['name'] or ''}{flag}"
        )


@cli.command("card")
@click.argument("session_id")
@click.option("--refresh", is_flag=True, help="Remake the summary now")
def card_cmd(session_id: str, refresh: bool) -> None:
    """Show (or refresh) one session's card."""
    match = [
        s for s in list_live_sessions(fresh=True) if s.session_id.startswith(session_id)
    ]
    if len(match) != 1:
        raise click.ClickException(f"{len(match)} live sessions match {session_id!r}")
    card = cards.build_card(match[0], force=refresh) if refresh else (
        cards.load_card(match[0].session_id) or cards.build_card(match[0], summarize=False)
    )  # fmt: skip
    click.echo(cards.render_card(card))


@cli.command("route")
@click.argument("text", nargs=-1, required=True)
@click.option("--dry-run", is_flag=True, help="Decide only; send nothing")
@click.option("--pick", "force_pick", is_flag=True, help="Always choose in the picker")
@click.option("--source", default="cli", help="Where the request came from (recorded)")
@click.option(
    "--scope",
    envvar="SESSION_ROUTER_SCOPE",
    help="Only consider sessions in these tmux sessions (comma-separated); new sessions start in the first",
)
@click.option("--json", "as_json", is_flag=True)
def route_cmd(
    text: tuple[str, ...],
    dry_run: bool,
    force_pick: bool,
    source: str,
    scope: str | None,
    as_json: bool,
) -> None:
    """Send TEXT to the session it belongs to, or start a new one.

    At or above the confidence gate it is sent at once; below it (or with
    --pick) a picker opens with the best candidates and "new session"."""
    request = " ".join(text).strip()
    scopes = [x.strip() for x in scope.split(",") if x.strip()] if scope else None
    sessions = _candidates(scopes)
    card_list = _fresh_cards(sessions)
    by_id = {c["session_id"]: c for c in card_list}
    decision = route_request(request, card_list)
    rec = records.save({
        "id": records.new_id(), "created_at": time.time(), "text": request, "source": source,
        "status": "routed", "choice": decision.choice, "confidence": decision.confidence,
        "ranked": decision.ranked, "reason": decision.reason, "route_seconds": round(decision.seconds, 2),
        "session_id": decision.choice, "pid": next((s.pid for s in sessions if s.session_id == decision.choice), None),
        "tmux_socket": actions.tmux_socket(),
        "scope": scopes,
    })  # fmt: skip
    label = _label(by_id.get(decision.choice or ""), decision.choice)
    if dry_run:
        _, rec = records.update(rec["id"], status="dry-run")
        _say(
            rec,
            f"would send to {label} ({decision.confidence:.2f}): {decision.reason}",
            as_json,
        )
        return
    if decision.auto and not force_pick:
        rec = (
            actions.deliver(rec)
            if decision.choice
            else actions.start_new(rec, tmux_session=scopes[0] if scopes else None)
        )
        _report(rec, label, as_json)
        return
    if sys.stdin.isatty() and sys.stdout.isatty():
        _pick_and_send(rec)
        return
    opened = _popup(rec)
    _say(rec, f"picker opened ({decision.confidence:.2f} for {label})" if opened
         else f"not sure ({decision.confidence:.2f} for {label}); run: session-router pick {rec['id']}", as_json)  # fmt: skip


def _say(rec: dict, line: str, as_json: bool) -> None:
    click.echo(json.dumps({**rec, "summary": line}) if as_json else line)


def _report(rec: dict, label: str, as_json: bool) -> None:
    if rec["status"] == "queued":
        _say(
            rec,
            f"queued for {label} ({rec['confidence']:.2f}); you'll be notified when it answers",
            as_json,
        )
    elif rec["status"] == "started":
        _say(rec, f"started a new session in {rec.get('tmux_target')}", as_json)
    elif rec["status"] == "answered":
        # The session read and answered it before the courier returned; the
        # turn-end hook has already posted the notification.
        excerpt = (rec.get("reply_excerpt") or "").replace("\n", " ")[:120]
        _say(
            rec,
            f"{label} already answered: {excerpt}"
            if excerpt
            else f"{label} already answered",
            as_json,
        )
    else:
        _say(rec, f"not sent: {rec.get('error')}", as_json)
        raise SystemExit(1)


def _popup(rec: dict) -> bool:
    if not shutil.which("tmux"):
        return False
    cmd = f"{actions.cli_path()} pick {rec['id']}"
    args = ["tmux", *(["-S", rec["tmux_socket"]] if rec.get("tmux_socket") else []),
            "display-popup", "-E", "-w", "90%", "-h", "60%", cmd]  # fmt: skip
    # display-popup blocks until the popup closes; detach it.
    try:
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    return True


def _pick_and_send(rec: dict) -> None:
    live = {s.session_id: s for s in _candidates(rec.get("scope"))}
    ranked = [sid for sid in rec.get("ranked") or [] if sid in live]
    rest = [sid for sid in live if sid not in ranked]

    def line(sid: str, mark: str) -> str:
        c = cards.load_card(sid) or {}
        return f"{sid}\t{mark} {_label(c, sid)}  ·  {c.get('cwd') or ''}  ·  {live[sid].tmux_target or ''}"

    # Best candidates first, "new" always visible right after them, then the rest.
    lines = (
        [line(s, "*") for s in ranked]
        + ["new\t+ start a new session"]
        + [line(s, " ") for s in rest]
    )
    header = (
        f"Send to which session? (router: {rec['confidence']:.2f}) {rec['text'][:120]}"
    )
    fzf = shutil.which("fzf")
    if not fzf:
        raise click.ClickException("fzf is not installed")
    out = subprocess.run(
        [fzf, "--delimiter", "\t", "--with-nth", "2..", "--no-sort", "--reverse", "--no-preview", "--header", header],
        input="\n".join(lines), capture_output=True, text=True, check=False,
    )  # fmt: skip
    chosen = out.stdout.strip().split("\t", 1)[0]
    if not chosen:
        records.update(rec["id"], status="cancelled")
        click.echo("cancelled")
        return
    if chosen == "new":
        _, rec = records.update(rec["id"], session_id=None, choice=None, picked=True)
        scopes = rec.get("scope") or [None]
        rec = actions.start_new(rec, tmux_session=scopes[0])
    else:
        _, rec = records.update(
            rec["id"],
            session_id=chosen,
            choice=chosen,
            pid=live[chosen].pid,
            picked=True,
        )
        rec = actions.deliver(rec)
    _report(rec, _label(None, rec.get("session_id")), False)


@cli.command("pick")
@click.argument("request_id")
def pick_cmd(request_id: str) -> None:
    """Choose the session for a routed request (the picker)."""
    rec = records.load(request_id)
    if not rec or rec.get("status") != "routed":
        raise click.ClickException(f"no request {request_id} waiting for a pick")
    _pick_and_send(rec)


@cli.command("send")
@click.argument("session_id")
@click.argument("text", nargs=-1, required=True)
def send_cmd(session_id: str, text: tuple[str, ...]) -> None:
    """Queue TEXT into a specific session (no routing)."""
    match = [s for s in _candidates() if s.session_id.startswith(session_id)]
    if len(match) != 1:
        raise click.ClickException(
            f"{len(match)} steerable sessions match {session_id!r}"
        )
    s = match[0]
    rec = records.save({
        "id": records.new_id(), "created_at": time.time(), "text": " ".join(text), "source": "send",
        "status": "routed", "session_id": s.session_id, "pid": s.pid, "confidence": 1.0,
        "tmux_socket": actions.tmux_socket(),
    })  # fmt: skip
    _report(actions.deliver(rec), _label(None, s.session_id), False)


@cli.command("new")
@click.argument("text", nargs=-1, required=True)
@click.option("--cwd", help="Directory for the new session (default: home)")
@click.option("--tmux-session", help="tmux session for the new window")
def new_cmd(text: tuple[str, ...], cwd: str | None, tmux_session: str | None) -> None:
    """Start a new session with TEXT as its first prompt."""
    rec = records.save({
        "id": records.new_id(), "created_at": time.time(), "text": " ".join(text), "source": "new",
        "status": "routed", "confidence": 1.0, "tmux_socket": actions.tmux_socket(),
    })  # fmt: skip
    _report(
        actions.start_new(rec, cwd=cwd, tmux_session=tmux_session),
        "a new session",
        False,
    )


def _format_created_at(rec: dict) -> str:
    ts = records.created_at_timestamp(rec)
    if ts is None:
        return "??:??"
    try:
        return time.strftime("%H:%M", time.localtime(ts))
    except (OSError, OverflowError, ValueError):
        return "??:??"


@cli.command("inbox")
@click.option("-n", "limit", default=15)
@click.option("--json", "as_json", is_flag=True)
def inbox_cmd(limit: int, as_json: bool) -> None:
    """Recent requests: where they went and whether they were answered."""
    recs = records.all_records()[:limit]
    if as_json:
        click.echo(json.dumps(recs, indent=1))
        return
    for r in recs:
        when = _format_created_at(r)
        to = (
            _label(None, r.get("session_id"))
            if r.get("session_id") or r.get("status") != "routed"
            else "?"
        )
        extra = (r.get("reply_excerpt") or r.get("error") or "").replace("\n", " ")[:80]
        click.echo(
            f"{r['id']}  {when}  {r.get('status', '?'):<9} → {to[:30]:<30} {r.get('text', '')[:50]!r}  {extra}"
        )


@cli.command("jump")
@click.argument("target")
def jump_cmd(target: str) -> None:
    """Go to the pane of a request (r-...) or a session id."""
    rec = records.load(target)
    if rec is None:
        match = [
            s for s in list_live_sessions(fresh=True) if s.session_id.startswith(target)
        ]
        if len(match) != 1:
            raise click.ClickException(
                f"no request or single session matches {target!r}"
            )
        s = match[0]
        rec = {
            "tmux_target": s.tmux_target,
            "tmux_pane": s.tmux_pane,
            "tmux_socket": actions.tmux_socket(),
        }
    if not actions.jump(rec):
        raise click.ClickException("could not switch tmux to that pane")


@cli.command("turn-end", hidden=True)
def turn_end_cmd() -> None:
    """Hook entry (Claude Code Stop): reads the hook JSON on stdin."""
    from .hook import turn_end

    turn_end(sys.stdin.read())


@cli.command("worker", hidden=True)
@click.argument("spool_file")
def worker_cmd(spool_file: str) -> None:
    from .hook import worker

    worker(spool_file)


def main() -> None:
    try:
        cli()
    except config.MissingKey as e:
        click.echo(f"error: {e}", err=True)
        raise SystemExit(2) from None
