#!/usr/bin/env python3
"""Stream the events on a GitHub PR or issue that should wake an agent: reviews, comments, CI results, pushes, linked PRs, merge/close.

Watching CI alone hides review comments that land while CI runs: the session
waits on a CI-only loop while a Greptile or human finding sits unread. This polls
the PR's REST endpoints with ETags: an unchanged resource answers 304, which
GitHub does not count against the rate limit (verified 2026-12-01), so a ~20 s
interval costs nothing while idle.

    scripts/pr-watch.py ActivityWatch/aw-webui#1376            # stream events, one line each
    scripts/pr-watch.py gptme/gptme#1 gptme/gptme#2            # several PRs, lines prefixed with the ref
    scripts/pr-watch.py OWNER/REPO#N --once                    # exit after the first event
    scripts/pr-watch.py OWNER/REPO#N --status                  # print current state, exit
    scripts/pr-watch.py https://github.com/OWNER/REPO/issues/N # an issue works too

Streaming mode is meant for an event-source tool that wakes the session per line:
gptme's `watch` tool (stream kind) or Claude Code's Monitor tool. --once suits a
plain background command that wakes the session when it exits. Lines are prefixed:
  REVIEW / COMMENT / INLINE   new or edited review, PR comment, inline comment
  CI-FAIL                     checks finished not-ok (one line per PR per poll)
  CI-CANCELLED                checks were cancelled (kept apart from real failures)
  CI-DONE                     every check on the head finished, same set on two polls
  THREAD                      an unresolved review thread: every one at start,
                              then any new one a slower sweep finds
  PUSH / STATE                head commit moved; PR merged or closed, issue closed (stream ends)
  LINKED-PR                   (issues) a PR referenced the issue, or a linked PR's
                              state changed (open -> merged/closed)
  ERROR                       the watch itself failed and stopped (exit 1)
Your own and codecov's comments are ignored, and so are pushes of commits you
committed (see --include-self, --ignore): each line wakes the watching session,
and those only echo what it just did. The startup WATCH line goes to stderr
when streaming, for the same reason (--status prints it to stdout).
Settling. A burst of activity (a reviewer posting several comments, a push that
re-triggers a dozen checks, one agent touching several watched PRs) would wake
the session once per poll per PR, seconds apart. So lines are held until a full
poll of every watched PR finds nothing new, re-polling every --settle seconds
(default 10) while lines wait, and then written in one go, which event-source
tools deliver as a single wake. --settle-max (default 60) caps the wait for a PR
that never goes quiet; --settle 0 prints each poll's lines at once. Edits of the
same comment within one batch collapse to the last. Comments that only ask a bot
for a review (`@greptileai review`, `@TimeToBuildBob review`) are not reported:
the review they ask for is.

Issues. A ref whose pulls endpoint answers 404 is looked up as an issue once at
start, then watched for comments, PRs that reference it (the timeline's
cross-referenced events, with each PR's open/merged/closed state) and its own
state; it has no CI, pushes or review threads. Whoever handles the issue
(e.g. an agent it is assigned to) usually answers with a comment or a PR, so
those are the lines that wake. A PR you linked yourself is skipped like your
own comments, but its later merge or close is still reported.

Exit 0 normally. On a 401/404, or 5 failed polls in a row, it prints an ERROR
line (so the watcher wakes) and exits 1. At startup a transient error (5xx,
network) is tried up to 5 times, 10 s apart doubling to 60 s, logged to stderr;
any other startup error is an ERROR at once.

Unresolved review threads. The REST polls only report what changes after the
watch starts, so a reviewer's inline finding that predates the watch (or that
REST already had in the starting baseline before GraphQL listed its thread)
would never be reported. So at start every unresolved thread on each open PR is
printed as a THREAD line, and a sweep re-checks every --threads-interval seconds
(default 300; 0 turns both off), reporting each thread id once per run. GraphQL
has no ETags: every sweep costs one GraphQL point per open PR (one query,
reviewThreads(first:100); more pages only past 100 threads), from the separate
5000-point/hour GraphQL budget, which is why the sweep is slow. Merged and closed
PRs are not swept. A thread first reported live as an INLINE line is not
reported again. The startup list includes threads you opened yourself, since an
unresolved thread needs action whoever opened it (e.g. a human reviewing from
the same account); later sweeps skip them like INLINE does, unless
--include-self. --ignore applies to both. Resolutions are not reported. --status
lists the unresolved threads too; --once exits after the startup list if there
is one, as it does for a CI failure that predates the watch. A failed sweep is
logged to stderr and retried (a failed startup list after a minute); it never
stops the watch.
"""

import argparse
import datetime
import email.utils
import html
import http.client
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, TypeVar

T = TypeVar("T")

API = "https://api.github.com"
OK = {"success", "skipped", "neutral"}
STATUS_FINAL = {"success", "failure", "error"}
PER_PAGE = 100
# Consecutive failed polls of one PR before the watch gives up (401/404 stop at once).
# Startup requests get as many tries for a transient error (5xx, network).
MAX_FAILURES = 5
# Pause before a startup retry: doubles per failure up to the max (10, 20, 40, 60 s).
RETRY_PAUSE = 10.0
RETRY_PAUSE_MAX = 60.0
# Bots whose comments never need action (coverage reports are re-edited on every push).
NOISE_BOTS = {"codecov[bot]"}
# A comment that only asks a review bot to run: the review itself is what matters.
# Only the review request itself: "@TimeToBuildBob fix ..." and other commands are
# instructions to an agent and stay reported.
TRIGGER_RE = re.compile(
    r"^@(greptileai|greptile|greptile-apps|timetobuildbob|coderabbitai|codex|claude)"
    r"\s+(full\s+)?(re-?)?review[.!]?$",
    re.IGNORECASE,
)
# Failing check names shown on one CI-FAIL line before "+N more".
FAIL_NAMES = 4
# Characters of a thread's first comment shown on its THREAD line.
THREAD_TEXT = 150
# Tags that review bots (Greptile, bob-ai-review, GitHub) put in comment bodies.
HTML_TAG_NAMES = (
    "details|summary|h[1-6]|p|br|hr|b|i|em|strong|a|code|pre|sub|sup|img|"
    "ul|ol|li|blockquote|table|thead|tbody|tr|th|td|div|span|kbd|picture|source"
).split("|")

THREADS_QUERY = """
query($owner: String!, $name: String!, $num: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $num) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isResolved isOutdated path line originalLine
          comments(first: 1) {
            nodes { databaseId author { __typename login } body url }
          }
        }
      }
    }
  }
}
"""


class GraphQLError(Exception):
    def __init__(self, errors: list[dict]) -> None:
        super().__init__("; ".join(str(e.get("message", e)) for e in errors))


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

    def graphql(self, query: str, variables: dict[str, Any]) -> Any:
        """POST a GraphQL query; no ETags here, so each call spends rate limit."""
        req = urllib.request.Request(
            f"{API}/graphql",
            data=json.dumps({"query": query, "variables": variables}).encode(),
            headers=self._headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.load(r)
        if body.get("errors"):
            raise GraphQLError(body["errors"])
        return body["data"]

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


def _parse_retry_after(value: str) -> float | None:
    """Parse a Retry-After header (delay-seconds or HTTP-date per RFC 9110)."""
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return max(0.0, dt.timestamp() - time.time())


def rate_limit_wait(e: Exception) -> float | None:
    """Seconds to wait if e is a primary/secondary rate-limit response, else None."""
    if not isinstance(e, urllib.error.HTTPError) or e.code not in (403, 429):
        return None
    h = e.headers
    if h.get("Retry-After"):
        wait = _parse_retry_after(h["Retry-After"])
        if wait is not None:
            return wait
    if h.get("X-RateLimit-Remaining") == "0" and h.get("X-RateLimit-Reset"):
        try:
            return max(0.0, float(h["X-RateLimit-Reset"]) - time.time()) + 1
        except ValueError:
            pass
    if e.code == 429:
        return 60.0
    # Secondary (abuse) limits can be a bare 403 with quota left; GitHub says wait >= 60 s.
    try:
        msg = e.read().decode("utf-8", "replace").lower()
    except Exception:
        msg = ""
    if "rate limit" in msg:
        return 60.0
    return None  # a plain 403 (no access) is a real failure


def transient(e: Exception) -> bool:
    """A failure a later try may not hit: HTTP 5xx, URLError, timeouts, dropped connections.

    http.client.HTTPException covers a body cut off mid-read (IncompleteRead), which
    json.load raises after urlopen has returned, outside any URLError wrapping.
    """
    if isinstance(e, urllib.error.HTTPError):  # an HTTPError is also a URLError
        return e.code >= 500
    return isinstance(
        e,
        urllib.error.URLError
        | TimeoutError
        | ConnectionError
        | http.client.HTTPException,
    )


def with_backoff(fn: Callable[[], T], deadline: float, what: str = "request") -> T:
    """Call fn, waiting out rate limits and retrying transient errors.

    Startup calls get the poll loop's patience: up to MAX_FAILURES tries for a
    transient error, RETRY_PAUSE seconds apart and doubling up to RETRY_PAUSE_MAX,
    never past the deadline. Anything else (401, 404, a malformed reply) raises
    at once. Retries are logged to stderr, which does not wake a watcher.
    """
    failures = 0
    while True:
        try:
            return fn()
        except Exception as e:
            remaining = deadline - time.time()
            limited = rate_limit_wait(e)
            if limited is not None and remaining > 0:
                # At least 1 s: these waits are uncounted, so "Retry-After: 0" must not spin.
                pause = min(max(limited, 1.0), remaining)
                print(
                    f"rate limited; waiting {pause:.0f}s", file=sys.stderr, flush=True
                )
                time.sleep(pause)
                continue
            failures += 1
            if not transient(e) or failures >= MAX_FAILURES or remaining <= 0:
                raise
            pause = min(RETRY_PAUSE * 2 ** (failures - 1), RETRY_PAUSE_MAX, remaining)
            print(
                f"{what} failed ({failures}/{MAX_FAILURES}), retrying in {pause:.0f}s: {e}",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(pause)


# Review-bot markup is lowercase; uppercase names can be generic type parameters.
HTML_TAG = re.compile(r"</?(?:" + "|".join(HTML_TAG_NAMES) + r")(?:\s[^<>\n]*)?/?>")


def excerpt(s: str | None, limit: int = THREAD_TEXT) -> str:
    """Comment body as one line: HTML comments and tags dropped, whitespace collapsed."""
    s = re.sub(r"<!--.*?-->", " ", s or "", flags=re.DOTALL)
    # Known HTML tags only: a bare "<" ("a < b", "->") or generic-looking text
    # (Vec<String>, <think>) must not be swallowed as markup.
    s = html.unescape(HTML_TAG.sub(" ", s))
    s = " ".join(s.split())
    return s if len(s) <= limit else s[: limit - 3].rstrip() + "..."


def unresolved_threads(gh: GitHub, repo: str, num: int) -> list[dict]:
    """The PR's unresolved review threads, one GraphQL query per 100 threads."""
    owner, name = repo.split("/")
    out: list[dict] = []
    after: str | None = None
    while True:
        data = gh.graphql(
            THREADS_QUERY, {"owner": owner, "name": name, "num": num, "after": after}
        )
        pr = (data.get("repository") or {}).get("pullRequest")
        if pr is None:
            raise RuntimeError(f"{repo}#{num} not found via GraphQL")
        conn = pr["reviewThreads"]
        for t in conn["nodes"]:
            if t["isResolved"]:
                continue
            first = (t["comments"]["nodes"] or [{}])[0]
            author = first.get("author") or {}
            login = author.get("login") or "ghost"
            # GraphQL drops the "[bot]" suffix REST logins (and --ignore) carry.
            if author.get("__typename") == "Bot" and not login.endswith("[bot]"):
                login += "[bot]"
            out.append(
                {
                    "id": t["id"],
                    "login": login,
                    "path": t.get("path") or "",
                    "line": t.get("line") or t.get("originalLine"),
                    "outdated": bool(t.get("isOutdated")),
                    "text": excerpt(first.get("body")),
                    "url": first.get("url", ""),
                    # Same key as the comment's INLINE item in snapshot().
                    "key": f"i{first['databaseId']}" if first.get("databaseId") else "",
                }
            )
        if not conn["pageInfo"]["hasNextPage"]:
            return out
        after = conn["pageInfo"]["endCursor"]


def thread_line(t: dict) -> str:
    where = t["path"] + (f":{t['line']}" if t["line"] else "")
    if t["outdated"]:
        where += ", outdated"
    where = f" [{where}]" if where else ""
    return f"THREAD by {t['login']}{where}: {t['text']}  {t['url']}"


def report_threads(
    threads: list[dict],
    seen: set[str],
    ignore: set[str],
    skip_keys: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """THREAD lines for threads not in seen, adding every thread to seen.

    Threads opened by an ignored login, or whose first comment is in skip_keys
    (already reported live as INLINE), are marked seen without a line."""
    out = []
    for t in threads:
        if t["id"] in seen:
            continue
        seen.add(t["id"])
        if t["login"] in ignore or (t["key"] and t["key"] in skip_keys):
            continue
        out.append(thread_line(t))
    return out


def sweep_failed(repo: str, num: int, e: Exception, retry_in: float) -> None:
    print(
        f"thread sweep failed for {repo}#{num}, retrying in {retry_in:.0f}s: {e}",
        file=sys.stderr,
        flush=True,
    )


def ref_kind(gh: GitHub, repo: str, num: int) -> str:
    """ "pr" or "issue": the pulls endpoint 404s for an issue number."""
    try:
        gh.get(f"repos/{repo}/pulls/{num}")
        return "pr"
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    issue = gh.get(f"repos/{repo}/issues/{num}")
    if issue.get("pull_request"):
        raise RuntimeError(f"{repo}#{num} is a PR but its pulls endpoint 404s")
    return "issue"


def linked_pr_state(src: dict) -> str:
    """open / merged / closed for a PR seen as a timeline cross-reference source."""
    if (src.get("pull_request") or {}).get("merged_at"):
        return "merged"
    return src.get("state") or "unknown"


def issue_snapshot(gh: GitHub, repo: str, num: int, ignore: set[str]) -> dict:
    """An issue's comments, linked PRs and state, in snapshot()'s shape."""
    issue = gh.get(f"repos/{repo}/issues/{num}")
    items: dict[str, dict] = {}
    for c in gh.get_all(f"repos/{repo}/issues/{num}/comments"):
        login = (c.get("user") or {}).get("login", "?")
        if login in ignore:
            continue
        items[f"c{c['id']}"] = {
            "kind": "COMMENT",
            "login": login,
            "updated": c["updated_at"],
            "where": "",
            "text": excerpt(c.get("body")),
            "url": c.get("html_url", ""),
        }
    for ev in gh.get_all(f"repos/{repo}/issues/{num}/timeline"):
        src = (ev.get("source") or {}).get("issue") or {}
        if ev.get("event") != "cross-referenced" or not src.get("pull_request"):
            continue
        src_repo = (src.get("repository") or {}).get("full_name") or repo
        ref = f"{src_repo}#{src['number']}"
        actor = (ev.get("actor") or {}).get("login", "?")
        prev = items.get(f"x{ref}")
        # A PR can cross-reference the issue several times (its body, then a
        # comment). It is yours only if every reference is yours; otherwise name
        # the first one that is not, so your later mention can't hide their PR.
        mine = actor in ignore and (prev is None or prev["self"])
        if prev is not None and not prev["self"]:
            actor = prev["login"]
        items[f"x{ref}"] = {
            "kind": "LINKED-PR",
            "login": actor,
            # Your own link is no news, but its merge or close later is.
            "self": mine,
            "updated": linked_pr_state(src),
            "where": ref,
            "text": excerpt(src.get("title")),
            "url": src.get("html_url", ""),
        }
    state = issue["state"]
    if state != "open" and issue.get("state_reason"):
        state = f"{state} ({issue['state_reason']})"
    return {
        "kind": "issue",
        "state": state,
        "sha": "",
        "items": items,
        "checks": {},
        "check_ids": {},
    }


def snapshot(
    gh: GitHub, repo: str, num: int, ignore: set[str], kind: str = "pr"
) -> dict:
    if kind == "issue":
        return issue_snapshot(gh, repo, num, ignore)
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
            "text": excerpt(node.get("body")),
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

    # key -> (display name, conclusion/state, done). Check-run names are bare job
    # names, so two workflows with a `test` job would collide; key by check suite
    # (one per workflow run) plus name. The endpoint returns the latest run per
    # name, so a re-run replaces its earlier attempt under the same key.
    # key -> check-run id, to spot re-runs. Not statuses: every re-post of a
    # status (e.g. codecov on each upload) gets a new id without being a re-run.
    ids: dict[str, object] = {}
    checks: dict[str, tuple[str, str, bool]] = {}
    for c in gh.get_all(f"repos/{repo}/commits/{sha}/check-runs", key="check_runs"):
        done = c["status"] == "completed"
        suite = (c.get("check_suite") or {}).get("id", "")
        ids[f"run/{suite}/{c['name']}"] = c["id"]
        checks[f"run/{suite}/{c['name']}"] = (
            c["name"],
            (c["conclusion"] or c["status"]) if done else c["status"],
            done,
        )
    # The combined-status endpoint pages its `statuses` list (30 by default), so
    # walk every page. Only a known final state counts as finished: an unknown
    # or missing state is treated as still running, never as done.
    for s in gh.get_all(f"repos/{repo}/commits/{sha}/status", key="statuses"):
        state = s.get("state") or "unknown"
        checks[f"status/{s['context']}"] = (
            s["context"],
            state,
            state in STATUS_FINAL,
        )

    state = "merged" if pr.get("merged") else pr["state"]
    return {
        "kind": "pr",
        "state": state,
        "sha": sha[:7],
        "items": items,
        "checks": checks,
        "check_ids": ids,
    }


def names(items: list[str]) -> str:
    """The first FAIL_NAMES items, then how many more."""
    more = f" (+{len(items) - FAIL_NAMES} more)" if len(items) > FAIL_NAMES else ""
    return ", ".join(items[:FAIL_NAMES]) + more


def ci_summary(s: dict) -> str:
    done = [(n, c) for n, c, d in s["checks"].values() if d]
    bad = [f"{n}={c}" for n, c in done if c not in OK and c != "cancelled"]
    cancelled = sum(1 for _, c in done if c == "cancelled")
    pending = [n for n, _, d in s["checks"].values() if not d]
    out = f"{len(s['checks'])} checks on {s['sha']}"
    if pending:
        out += f"; running: {names(pending)}"
    if bad:
        out += f"; not ok: {names(bad)}"
    if cancelled:
        out += f"; {cancelled} cancelled"
    if not (pending or bad or cancelled):
        out += "; all ok"
    return out


def has_failure(s: dict) -> bool:
    # A cancelled check is not a failure to act on: usually a newer run replaced it.
    return any(
        d and c not in OK and c != "cancelled" for _, c, d in s["checks"].values()
    )


def all_done(s: dict) -> bool:
    return bool(s["checks"]) and all(d for _, _, d in s["checks"].values())


def events(old: dict, new: dict) -> list[str]:
    out = []
    if new["sha"] != old["sha"]:
        out.append(f"PUSH head {old['sha']} -> {new['sha']}")
    for key, it in new["items"].items():
        prev = old["items"].get(key)
        if it["kind"] == "COMMENT" and TRIGGER_RE.match(it["text"].strip()):
            continue
        if it["kind"] == "LINKED-PR":
            if prev is None and not it.get("self"):
                out.append(
                    f"LINKED-PR {it['where']} {it['updated']} by {it['login']}: "
                    f"{it['text']}  {it['url']}"
                )
            elif (prev is not None and prev["updated"] != it["updated"]) or (
                # Your own link, first seen already merged/closed: report the end.
                prev is None and it["updated"] != "open"
            ):
                out.append(
                    f"LINKED-PR {it['where']} is now {it['updated']}: "
                    f"{it['text']}  {it['url']}"
                )
            continue
        if prev is None or prev["updated"] != it["updated"]:
            verb = "new" if prev is None else "edited"
            where = f" [{it['where']}]" if it["where"] else ""
            out.append(
                f"{it['kind']} {verb} by {it['login']}{where}: {it['text']}  {it['url']}"
            )
    same_head = new["sha"] == old["sha"]
    old_ids, new_ids = old.get("check_ids", {}), new.get("check_ids", {})
    # A re-run gets a new id even when it finished between two polls.
    reran = same_head and any(
        k in old_ids and old_ids[k] != v for k, v in new_ids.items()
    )
    failed: list[str] = []
    cancelled: list[str] = []
    for key, (name, concl, done) in new["checks"].items():
        was = old["checks"].get(key) if same_head else None
        fresh = (
            was is None
            or not was[2]
            or was[1] != concl  # e.g. a status re-posted success -> failure
            or old_ids.get(key) != new_ids.get(key)
        )
        if done and concl not in OK and fresh:
            (cancelled if concl == "cancelled" else failed).append(f"{name}={concl}")
    if failed:
        shown = ", ".join(failed[:FAIL_NAMES])
        more = (
            f" (+{len(failed) - FAIL_NAMES} more)" if len(failed) > FAIL_NAMES else ""
        )
        out.append(f"CI-FAIL {shown}{more} on {new['sha']}")
    if cancelled:
        out.append(f"CI-CANCELLED {len(cancelled)} check(s) on {new['sha']}")
    # CI-DONE only once the same set of checks is complete on two polls in a row:
    # producers register late (a second workflow, a workflow_run follow-up, a
    # coverage status), so one all-complete poll can be premature. A check that
    # appears after a report re-arms it.
    same_checks = same_head and set(new["checks"]) == set(old["checks"])
    # Re-arm when the check set changes or any check is running again (a re-run of a
    # failed job keeps its key, so the set alone would not notice).
    flipped = same_head and any(
        k in old["checks"] and old["checks"][k][1] != v[1]
        for k, v in new["checks"].items()
    )
    rearm = not same_checks or not all_done(new) or reran or flipped
    new["ci_reported"] = False if rearm else old.get("ci_reported", False)
    if same_checks and all_done(new) and all_done(old) and not new["ci_reported"]:
        out.append(f"CI-DONE {ci_summary(new)}")
        new["ci_reported"] = True
    if new["state"] != old["state"]:
        noun = "issue" if new.get("kind") == "issue" else "PR"
        out.append(f"STATE {noun} is now {new['state']}")
    return out


# The verb of a COMMENT/REVIEW/INLINE line, after an optional "OWNER/REPO#N " tag.
VERB_RE = re.compile(r"^((?:\S+#\d+ )?(?:COMMENT|REVIEW|INLINE) )(new|edited) by ")
CANCELLED_RE = re.compile(r"^(.*?)CI-CANCELLED (\d+) check\(s\) on (\S+)$")
# LINKED-PR lines end in the linked PR's URL, which is shared by every watched issue
# it references and by its own successive transitions, so they are never deduped.
LINKED_RE = re.compile(r"^(?:\S+#\d+ )?LINKED-PR ")


def coalesce(lines: list[str]) -> list[str]:
    """Merge lines that repeat within one batch.

    Edits of one comment keep only the last line; CI-CANCELLED lines for one PR head
    (one per poll while a cancellation lands) become one line with the total.
    """
    last: dict[str, int] = {}
    cancelled: dict[tuple[str, str], int] = {}
    for i, line in enumerate(lines):
        if LINKED_RE.match(line):
            continue
        if m := re.search(r"\s(https://\S+)$", line):
            last[m.group(1)] = i
        elif m := CANCELLED_RE.match(line):
            key = (m.group(1), m.group(3))
            cancelled[key] = cancelled.get(key, 0) + int(m.group(2))
            last[f"cancel:{key}"] = i
    created = {
        m.group(1)
        for line in lines
        if (v := VERB_RE.match(line))
        and v.group(2) == "new"
        and (m := re.search(r"\s(https://\S+)$", line))
    }
    out = []
    for i, line in enumerate(lines):
        if LINKED_RE.match(line):
            out.append(line)
        elif m := re.search(r"\s(https://\S+)$", line):
            if last[m.group(1)] == i:
                # Created and then edited in one batch: it is still new to the reader.
                if m.group(1) in created:
                    line = VERB_RE.sub(lambda v: f"{v.group(1)}new by ", line, count=1)
                out.append(line)
        elif m := CANCELLED_RE.match(line):
            key = (m.group(1), m.group(3))
            if last[f"cancel:{key}"] == i:
                out.append(
                    f"{key[0]}CI-CANCELLED {cancelled[key]} check(s) on {key[1]}"
                )
        else:
            out.append(line)
    return out


def pushed_by(gh: GitHub, repo: str, sha: str) -> str | None:
    """Login of the head commit's committer (GitHub has no pusher on a PR).

    Fails open: unknown means the PUSH is reported."""
    try:
        commit = gh.get(f"repos/{repo}/commits/{sha}")
    except Exception:
        return None
    # Committer, not author: a rebase by someone else (GitHub's "Update branch",
    # a maintainer's force-push) keeps the author but changes the committer.
    return (commit.get("committer") or {}).get("login")


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("prs", nargs="+", help="one or more OWNER/REPO#N, PR or issue URLs")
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
        "--include-self",
        action="store_true",
        help="also report your own comments and pushes",
    )
    ap.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="LOGIN",
        help="also ignore comments by LOGIN (repeatable; codecov[bot] is always ignored)",
    )
    ap.add_argument(
        "--threads-interval",
        type=int,
        default=300,
        metavar="SECONDS",
        help="list unresolved review threads at start, then sweep for new ones this "
        "often (default 300; one GraphQL query per open PR per sweep; 0 = off)",
    )
    ap.add_argument(
        "--settle",
        type=int,
        default=10,
        metavar="SECONDS",
        help="hold lines until a poll of every PR finds nothing new, re-polling this "
        "often meanwhile, then write them as one batch (default 10; 0 = off)",
    )
    ap.add_argument(
        "--settle-max",
        type=int,
        default=60,
        metavar="SECONDS",
        help="write a held batch after this long even if events keep coming (default 60)",
    )
    a = ap.parse_args()
    deadline = time.time() + a.timeout

    refs = []
    for ref in a.prs:
        m = re.search(r"([\w.-]+/[\w.-]+)(?:#|/pull/|/issues/)(\d+)", ref)
        if not m:
            print(f"can't parse PR ref: {ref}", file=sys.stderr)
            return 1
        refs.append((m.group(1), int(m.group(2))))
    # Startup failures go to stdout too: a watcher only wakes on stdout lines.
    try:
        gh = GitHub()
    except Exception as e:
        print(f"ERROR can't get a GitHub token from `gh auth token`: {e}", flush=True)
        return 1
    ignore: set[str] = set()
    me: str | None = None
    if not a.include_self:
        try:
            login: str = with_backoff(
                lambda: gh.get("user")["login"], deadline, "reading the user"
            )
            me = login
            ignore.add(login)
        except urllib.error.HTTPError as e:
            if (
                e.code != 403
            ):  # app/installation tokens can't read /user: just don't filter
                print(f"ERROR can't read the authenticated user: {e}", flush=True)
                return 1
            print(
                "can't resolve own login (403); own comments will be reported",
                file=sys.stderr,
            )
        except Exception as e:
            print(f"ERROR can't read the authenticated user: {e}", flush=True)
            return 1
    ignore |= NOISE_BOTS | set(a.ignore)
    # Startup threads skip only bots and --ignore: an unresolved thread you
    # opened yourself still needs action (see the docstring).
    # An explicit --ignore of your own login stays ignored.
    start_ignore = ignore - ({me} - set(a.ignore)) if me else ignore
    sweeping = a.threads_interval > 0
    tag = len(refs) > 1

    state = {}
    kinds: dict[tuple[str, int], str] = {}
    # (repo, num) -> thread ids reported or deliberately skipped this run
    seen: dict[tuple[str, int], set[str]] = {}
    # (repo, num) -> INLINE keys reported live, whose threads need no THREAD line
    live_inline: dict[tuple[str, int], set[str]] = {}
    next_sweep: dict[tuple[str, int], float] = {}
    # PRs whose startup list is done; until then a sweep is the startup list.
    listed: set[tuple[str, int]] = set()
    # A failed startup list is retried sooner than the regular sweep.
    retry_in = min(a.threads_interval, 60)
    startup_threads = False
    startup_out: list[str] = []
    for repo, num in refs:
        try:
            kinds[(repo, num)] = with_backoff(
                lambda: ref_kind(gh, repo, num), deadline, f"{repo}#{num}"
            )
            cur = with_backoff(
                lambda: snapshot(gh, repo, num, ignore, kinds[(repo, num)]),
                deadline,
                f"{repo}#{num}",
            )
        except Exception as e:
            print(f"ERROR can't watch {repo}#{num}: {e}", flush=True)
            return 1
        cur["ci_reported"] = all_done(cur)  # already finished: nothing to report
        state[(repo, num)] = cur
        seen[(repo, num)] = set()
        live_inline[(repo, num)] = set()
        next_sweep[(repo, num)] = time.time() + a.threads_interval
        lines: list[str] = []
        is_pr = kinds[(repo, num)] == "pr"
        if sweeping and is_pr and cur["state"] == "open":
            try:
                threads = unresolved_threads(gh, repo, num)
                lines = report_threads(threads, seen[(repo, num)], start_ignore)
                listed.add((repo, num))
            except Exception as e:
                next_sweep[(repo, num)] = time.time() + retry_in
                sweep_failed(repo, num, e, retry_in)
        startup_threads = startup_threads or bool(lines)
        threads_note = (
            f"; {len(lines)} unresolved thread{'s' if len(lines) > 1 else ''}"
            if lines
            else ""
        )
        if is_pr:
            watch_line = (
                f"WATCH {repo}#{num} {cur['state']}; {ci_summary(cur)}; "
                f"{len(cur['items'])} comments/reviews so far{threads_note}"
            )
        else:
            linked = sum(1 for it in cur["items"].values() if it["kind"] == "LINKED-PR")
            watch_line = (
                f"WATCH {repo}#{num} issue {cur['state']}; "
                f"{len(cur['items']) - linked} comments, {linked} linked PRs so far"
            )
        if a.status:
            print(watch_line, flush=True)
            for it in cur["items"].values():
                where = (
                    f" {it['where']} {it['updated']}"
                    if it["kind"] == "LINKED-PR"
                    else ""
                )
                print(f"  {it['kind']}{where} by {it['login']}: {it['text']}")
            for line in lines:
                print(f"  {line}")
            continue
        # Quiet unless something already needs action, which must wake the watcher.
        # Every PR's startup lines go out in one write after the loop (one wake).
        if has_failure(cur) or lines:
            startup_out.append(watch_line)
        else:
            print(watch_line, file=sys.stderr, flush=True)
        if cur["state"] != "open":
            # Nothing to wait for: say so on stdout so a watch stream wakes.
            startup_out.append(f"STATE {repo}#{num} is already {cur['state']}")
        startup_out.extend(f"{repo}#{num} {line}" if tag else line for line in lines)
    if a.status:
        return 0
    if startup_out:
        print("\n".join(startup_out), flush=True)
    # --once wakes its caller by exiting; a failure or thread already on stdout is that wake.
    if a.once and (startup_threads or any(has_failure(s) for s in state.values())):
        return 0

    failures: dict[tuple[str, int], int] = {}
    held: list[str] = []
    held_since = 0.0

    def flush() -> bool:
        # One write, so an event-source tool delivers the batch as one wake.
        if not held:
            return False
        print("\n".join(coalesce(held)), flush=True)
        held.clear()
        return True

    while any(s["state"] == "open" for s in state.values()) and time.time() < deadline:
        time.sleep(a.settle if held and a.settle > 0 else a.interval)
        polled: list[str] = []
        for (repo, num), cur in state.items():
            if cur["state"] != "open":
                continue
            try:
                new = snapshot(gh, repo, num, ignore, kinds[(repo, num)])
            except Exception as e:
                limited = rate_limit_wait(e)
                if limited is not None:
                    # Shared token ran out of quota: back off until reset, not a failure.
                    pause = max(0.0, min(limited, deadline - time.time()))
                    # Don't hold a batch through the back-off; --once is done once it wrote.
                    if flush() and a.once:
                        return 0
                    print(
                        f"rate limited; waiting {pause:.0f}s",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(pause)
                    continue
                failures[(repo, num)] = failures.get((repo, num), 0) + 1
                fatal = isinstance(e, urllib.error.HTTPError) and e.code in (401, 404)
                if fatal or failures[(repo, num)] >= MAX_FAILURES:
                    # On stdout, so a watching agent is woken instead of left waiting.
                    flush()
                    print(
                        f"ERROR watch on {repo}#{num} stopped after "
                        f"{failures[(repo, num)]} failed poll(s): {e}",
                        flush=True,
                    )
                    return 1
                print(
                    f"poll failed for {repo}#{num}, retrying: {e}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            failures[(repo, num)] = 0
            state[(repo, num)] = new
            lines = events(cur, new)
            live_inline[(repo, num)] |= {
                k
                for k, it in new["items"].items()
                if it["kind"] == "INLINE" and k not in cur["items"]
            }
            if (
                sweeping
                and kinds[(repo, num)] == "pr"
                and new["state"] == "open"
                and time.time() >= next_sweep[(repo, num)]
            ):
                first = (repo, num) not in listed
                next_sweep[(repo, num)] = time.time() + a.threads_interval
                try:
                    threads = unresolved_threads(gh, repo, num)
                    lines += report_threads(
                        threads,
                        seen[(repo, num)],
                        start_ignore if first else ignore,
                        live_inline[(repo, num)],
                    )
                    listed.add((repo, num))
                except Exception as e:
                    wait = retry_in if first else a.threads_interval
                    next_sweep[(repo, num)] = time.time() + wait
                    sweep_failed(repo, num, e, wait)
            for ev in lines:
                if (
                    ev.startswith("PUSH ")
                    and me
                    and pushed_by(gh, repo, new["sha"]) == me
                ):
                    print(ev, file=sys.stderr, flush=True)  # our own push: no wake
                    continue
                polled.append(f"{repo}#{num} {ev}" if tag else ev)
        if polled and not held:
            held_since = time.time()
        held.extend(polled)
        # Settled: a whole poll found nothing new, or the batch has waited long enough.
        if held and (
            not polled or a.settle <= 0 or time.time() - held_since >= a.settle_max
        ):
            flush()
            if a.once:
                return 0
    flush()
    if any(s["state"] == "open" for s in state.values()):
        print(f"TIMEOUT after {a.timeout}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
