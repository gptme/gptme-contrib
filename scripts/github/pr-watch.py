#!/usr/bin/env python3
"""Stream the events on a GitHub PR that should wake an agent: reviews, comments, CI results, pushes, merge/close.

Watching CI alone hides review comments that land while CI runs: the session
waits on a CI-only loop while a Greptile or human finding sits unread. This polls
the PR's REST endpoints with ETags: an unchanged resource answers 304, which
GitHub does not count against the rate limit (verified 2026-12-01), so a ~20 s
interval costs nothing while idle.

    scripts/pr-watch.py ActivityWatch/aw-webui#1376            # stream events, one line each
    scripts/pr-watch.py gptme/gptme#1 gptme/gptme#2            # several PRs, lines prefixed with the ref
    scripts/pr-watch.py OWNER/REPO#N --once                    # exit after the first event
    scripts/pr-watch.py OWNER/REPO#N --status                  # print current state, exit

Streaming mode is meant for an event-source tool that wakes the session per line:
gptme's `watch` tool (stream kind) or Claude Code's Monitor tool. --once suits a
plain background command that wakes the session when it exits. Lines are prefixed:
  REVIEW / COMMENT / INLINE   new or edited review, PR comment, inline comment
  CI-FAIL                     a check finished not-ok (sent right away)
  CI-DONE                     every check on the head commit finished (summary)
  PUSH / STATE                head commit moved; PR merged or closed (stream ends)
Your own and codecov's comments are ignored (see --include-self, --ignore). Exit 0 normally, 1 on error.
"""

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

API = "https://api.github.com"
OK = {"success", "skipped", "neutral"}
PER_PAGE = 100
# Bots whose comments never need action (coverage reports are re-edited on every push).
NOISE_BOTS = {"codecov[bot]"}


class GitHub:
    def __init__(self) -> None:
        tok = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, check=True
        ).stdout.strip()
        self._headers = {
            "Authorization": f"Bearer {tok}",
            "Accept": "application/vnd.github+json",
        }
        # url -> (etag, body)
        self._cache: dict[str, tuple[str, Any]] = {}

    def get(self, path: str) -> Any:
        """GET with ETag revalidation; unchanged resources come from the cache for free."""
        url = f"{API}/{path}"
        headers = dict(self._headers)
        if url in self._cache:
            headers["If-None-Match"] = self._cache[url][0]
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = json.load(r)
                self._cache[url] = (r.headers.get("ETag", ""), body)
                return body
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return self._cache[url][1]
            raise

    def get_all(self, path: str, key: str | None = None) -> list[Any]:
        """Every page of a list endpoint, each page ETag-cached.

        Pages are walked by number until a short page, not via Link headers: an
        unchanged full page answers 304, and a cached "no next page" would hide a
        new item that started the next page. New comments land on the last page.
        """
        out: list[Any] = []
        sep = "&" if "?" in path else "?"
        page = 1
        while True:
            body = self.get(f"{path}{sep}per_page={PER_PAGE}&page={page}")
            items = body[key] if key else body
            out.extend(items)
            if len(items) < PER_PAGE:
                return out
            page += 1


def first_line(s: str | None) -> str:
    return (s or "").strip().split("\n")[0][:160]


def snapshot(gh: GitHub, repo: str, num: int, ignore: set[str]) -> dict:
    pr = gh.get(f"repos/{repo}/pulls/{num}")
    sha = pr["head"]["sha"]
    items: dict[str, dict] = {}

    def add(kind: str, key: str, node: dict, updated: str, where: str = "") -> None:
        login = (node.get("user") or {}).get("login", "?")
        if login in ignore:
            return
        items[key] = {
            "kind": kind,
            "login": login,
            "updated": updated,
            "where": where,
            "text": first_line(node.get("body")),
            "url": node.get("html_url", ""),
        }

    for c in gh.get_all(f"repos/{repo}/issues/{num}/comments"):
        add("COMMENT", f"c{c['id']}", c, c["updated_at"])
    for r in gh.get_all(f"repos/{repo}/pulls/{num}/reviews"):
        # An empty COMMENTED review is only the wrapper for inline comments.
        if r["state"] == "COMMENTED" and not r.get("body"):
            continue
        # Reviews have no updated_at and submitted_at survives body edits, so the
        # change key is the state and body themselves.
        version = f"{r.get('submitted_at')}|{r['state']}|{r.get('body') or ''}"
        add("REVIEW", f"r{r['id']}", r, version, r["state"].lower())
    for c in gh.get_all(f"repos/{repo}/pulls/{num}/comments"):
        add(
            "INLINE",
            f"i{c['id']}",
            c,
            c["updated_at"],
            f"{c['path']}:{c.get('line') or c.get('original_line')}",
        )

    checks: dict[str, tuple[str, bool]] = {}
    for c in gh.get_all(f"repos/{repo}/commits/{sha}/check-runs", key="check_runs"):
        done = c["status"] == "completed"
        checks[c["name"]] = (
            (c["conclusion"] or c["status"]) if done else c["status"],
            done,
        )
    for s in gh.get(f"repos/{repo}/commits/{sha}/status")["statuses"]:
        checks[s["context"]] = (s["state"], s["state"] != "pending")

    state = "merged" if pr.get("merged") else pr["state"]
    return {"state": state, "sha": sha[:7], "items": items, "checks": checks}


def ci_summary(s: dict) -> str:
    bad = [f"{n}={c}" for n, (c, d) in s["checks"].items() if d and c not in OK]
    pending = [n for n, (_, d) in s["checks"].items() if not d]
    out = f"{len(s['checks'])} checks on {s['sha']}"
    if pending:
        out += f"; running: {', '.join(pending)}"
    out += f"; not ok: {', '.join(bad)}" if bad else ("; all ok" if not pending else "")
    return out


def all_done(s: dict) -> bool:
    return bool(s["checks"]) and all(d for _, d in s["checks"].values())


def events(old: dict, new: dict) -> list[str]:
    out = []
    if new["sha"] != old["sha"]:
        out.append(f"PUSH head {old['sha']} -> {new['sha']}")
    for key, it in new["items"].items():
        prev = old["items"].get(key)
        if prev is None or prev["updated"] != it["updated"]:
            verb = "new" if prev is None else "edited"
            where = f" [{it['where']}]" if it["where"] else ""
            out.append(
                f"{it['kind']} {verb} by {it['login']}{where}: {it['text']}  {it['url']}"
            )
    same_head = new["sha"] == old["sha"]
    for name, (concl, done) in new["checks"].items():
        was = old["checks"].get(name) if same_head else None
        if done and concl not in OK and (was is None or not was[1]):
            out.append(f"CI-FAIL {name}={concl} on {new['sha']}")
    if all_done(new) and not (same_head and all_done(old)):
        out.append(f"CI-DONE {ci_summary(new)}")
    if new["state"] != old["state"]:
        out.append(f"STATE PR is now {new['state']}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("prs", nargs="+", help="one or more OWNER/REPO#N or PR URLs")
    ap.add_argument(
        "--interval",
        type=int,
        default=20,
        help="seconds between polls (default 20; 304s are free)",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=4 * 3600,
        help="stop after this many seconds (default 4h)",
    )
    ap.add_argument(
        "--once", action="store_true", help="exit after the first batch of events"
    )
    ap.add_argument(
        "--status", action="store_true", help="print current state and exit"
    )
    ap.add_argument(
        "--include-self", action="store_true", help="also report your own comments"
    )
    ap.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="LOGIN",
        help="also ignore comments by LOGIN (repeatable; codecov[bot] is always ignored)",
    )
    a = ap.parse_args()

    refs = []
    for ref in a.prs:
        m = re.search(r"([\w.-]+/[\w.-]+)(?:#|/pull/)(\d+)", ref)
        if not m:
            print(f"can't parse PR ref: {ref}", file=sys.stderr)
            return 1
        refs.append((m.group(1), int(m.group(2))))
    gh = GitHub()
    ignore = set() if a.include_self else {gh.get("user")["login"]}
    ignore |= NOISE_BOTS | set(a.ignore)

    state = {}
    for repo, num in refs:
        cur = snapshot(gh, repo, num, ignore)
        state[(repo, num)] = cur
        print(
            f"WATCH {repo}#{num} {cur['state']}; {ci_summary(cur)}; {len(cur['items'])} comments/reviews so far",
            flush=True,
        )
        if a.status:
            for it in cur["items"].values():
                print(f"  {it['kind']} by {it['login']}: {it['text']}")
    if a.status:
        return 0

    tag = len(refs) > 1
    deadline = time.time() + a.timeout
    while any(s["state"] == "open" for s in state.values()) and time.time() < deadline:
        time.sleep(a.interval)
        fired = False
        for (repo, num), cur in state.items():
            if cur["state"] != "open":
                continue
            try:
                new = snapshot(gh, repo, num, ignore)
            except Exception as e:  # transient network/API errors: keep watching
                print(
                    f"poll failed for {repo}#{num}, retrying: {e}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            state[(repo, num)] = new
            for ev in events(cur, new):
                print(f"{repo}#{num} {ev}" if tag else ev, flush=True)
                fired = True
        if fired and a.once:
            return 0
    if any(s["state"] == "open" for s in state.values()):
        print(f"TIMEOUT after {a.timeout}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
