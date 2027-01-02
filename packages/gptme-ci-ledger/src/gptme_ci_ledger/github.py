"""The few GitHub API reads the ledger needs, through the ``gh`` command."""

from __future__ import annotations

import fnmatch
import io
import json
import re
import subprocess
import threading
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

#: GitHub returns at most this many runs for one ``created`` range.
MAX_RESULTS = 1000
#: A pull request's artifact is written by its code, so don't unpack just anything.
#: The limit is for all reports of one run together: it can have many artifacts.
MAX_JUNIT_BYTES = 50_000_000

_RUN_FIELDS = (
    "{id, path, event, head_branch, head_sha, status, conclusion, run_attempt, "
    "created_at, updated_at, tree: .head_commit.tree_id, "
    "head_repo: .head_repository.full_name}"
)
_PRS = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 50, after: $after, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number isDraft createdAt updatedAt mergedAt headRefName
        headRepository { nameWithOwner }
        timelineItems(last: 60, itemTypes: [READY_FOR_REVIEW_EVENT, CONVERT_TO_DRAFT_EVENT]) {
          nodes {
            __typename
            ... on ReadyForReviewEvent { createdAt }
            ... on ConvertToDraftEvent { createdAt }
          }
        }
        queue: timelineItems(last: 40, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) {
          nodes {
            __typename
            ... on AddedToMergeQueueEvent { createdAt }
            ... on RemovedFromMergeQueueEvent { createdAt reason }
          }
        }
        forces: timelineItems(last: 100, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) {
          nodes { ... on HeadRefForcePushedEvent { createdAt afterCommit { oid } } }
        }
        reviews(last: 20, states: [APPROVED]) { nodes { submittedAt commit { oid } } }
      }
    }
  }
}
"""


class ApiError(RuntimeError):
    pass


class QuotaError(ApiError):
    """The account's calls for this hour are used up."""


class Allowance:
    """The calls a pass may still make. Past them a call raises QuotaError, unmade.

    Every ``gh api`` call counts, so pages, logs, artifacts and retries are all in it.
    """

    def __init__(self, calls: int) -> None:
        self.left = max(0, calls)
        self.made = 0
        self._lock = threading.Lock()

    def take(self, what: str) -> None:
        with self._lock:
            if self.left <= 0:
                raise QuotaError(
                    f"gh api {what}: this pass has made the {self.made} calls it may "
                    "make; the rest is left for others this hour"
                )
            self.left -= 1
            self.made += 1

    def limit(self, calls: int) -> None:
        """Never more than ``calls`` from now on: others may have used some meanwhile."""
        with self._lock:
            self.left = max(0, min(self.left, calls))


_allowance: Allowance | None = None


@contextmanager
def allowance(calls: int) -> Iterator[Allowance]:
    """Bound every call made inside, in any thread, to ``calls`` together.

    For one pass at a time in a process, as the CLI runs them. It is a module global
    so that the reader threads of the pass are counted too; a ``ContextVar`` would not
    reach them.
    """
    global _allowance
    previous, _allowance = _allowance, Allowance(calls)
    try:
        yield _allowance
    finally:
        _allowance = previous


def iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _gh(*args: str) -> bytes:
    if _allowance is not None:
        _allowance.take(args[0])
    try:
        result = subprocess.run(["gh", "api", *args], capture_output=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise ApiError(f"gh api {args[0]}: timed out") from exc
    if result.returncode:
        error = result.stderr.decode("utf-8", "replace").strip()[:300]
        # Newer versions of gh refuse a coloured log without this flag, older ones
        # don't know it.
        flag = "--allow-escape-sequences"
        if flag in error and flag not in args:
            return _gh(*args, flag)
        if "rate limit" in error.lower():
            raise QuotaError(f"gh api {args[0]}: {error}")
        raise ApiError(f"gh api {args[0]}: {error}")
    return result.stdout


def default_branch(repo: str) -> str:
    """The repository's default branch, not necessarily named master."""
    return _gh(f"repos/{repo}", "--jq", ".default_branch").decode().strip()


def calls_left(repo: str) -> int:
    """REST calls left this hour for reading runs and jobs.

    GitHub can count one token on two hourly counters, and ``rate_limit`` shows only
    one of them. Runs and jobs are on the other, the one this request is on too.
    """
    answer = _gh(f"repos/{repo}", "-i").decode("utf-8", "replace")
    found = re.search(r"^x-ratelimit-remaining:\s*(\d+)", answer, re.I | re.M)
    if found is None:
        raise ApiError(f"gh api repos/{repo}: no rate limit in the answer")
    return int(found[1])


def runs(repo: str, start: datetime, end: datetime) -> Iterator[dict[str, Any]]:
    """Every workflow run created in the range, halving it where GitHub cuts off."""
    base = f"repos/{repo}/actions/runs?created={iso(start)}..{iso(end)}&per_page=100"
    page = 1
    while True:
        data = json.loads(
            _gh(
                f"{base}&page={page}",
                "--jq",
                "{total: .total_count, runs: [.workflow_runs[] | " + _RUN_FIELDS + "]}",
            )
        )
        # Below a minute there is nothing left to halve.
        if data["total"] >= MAX_RESULTS and end - start > timedelta(minutes=1):
            middle = start + (end - start) / 2
            yield from runs(repo, start, middle)
            yield from runs(repo, middle, end)
            return
        yield from data["runs"]
        if len(data["runs"]) < 100:
            return
        page += 1


def run(repo: str, run_id: int) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        _gh(f"repos/{repo}/actions/runs/{run_id}", "--jq", _RUN_FIELDS)
    )
    return data


def jobs(repo: str, run_id: int, *, latest: bool = False) -> list[dict[str, Any]]:
    """Every attempt, or GitHub's latest execution of each distinct job."""
    found: list[dict[str, Any]] = []
    filter_ = "latest" if latest else "all"
    page = 1
    while True:
        batch = json.loads(
            _gh(
                f"repos/{repo}/actions/runs/{run_id}/jobs?filter={filter_}&per_page=100&page={page}",
                "--jq",
                "[.jobs[] | {id, name, conclusion, created_at, started_at, "
                "completed_at, runner_name, run_attempt, labels}]",
            )
        )
        found += batch
        if len(batch) < 100:
            return found
        page += 1


def workflow_blob(repo: str, workflow: str, commit: str) -> str | None:
    """Which version of the workflow file that commit has; None when that is unknown.

    GitHub's own workflows have no file, a commit of the merge queue can be gone, and the
    token may not read contents. It only explains the other numbers, so it must never
    cost a run its test times, which can't be read a day later. A QuotaError does drop
    the run's read, so ask for this before downloading anything that can expire.
    """
    path = f"repos/{repo}/contents/.github/workflows/{workflow}?ref={commit}"
    try:
        return _gh(path, "--jq", ".sha").decode().strip()
    except QuotaError:
        # A call the pass could not make is not an answer. Swallowing it would let the
        # caller store the run as read, with the blob unknown for good.
        raise
    except ApiError:
        return None


def file_text(repo: str, path: str, commit: str) -> str | None:
    """The file as that commit has it; None when the commit has no such file.

    A commit that can't be read raises ApiError: that says nothing about the file.
    """
    try:
        raw = _gh(
            f"repos/{repo}/contents/{quote(path)}?ref={commit}",
            "-H",
            "Accept: application/vnd.github.raw",
        )
    except QuotaError:
        raise
    except ApiError as exc:
        # A missing commit is a 404 too, but says "No commit found for the ref".
        if str(exc).endswith(": gh: Not Found (HTTP 404)"):
            return None
        raise
    return raw.decode("utf-8", "replace")


def pull_requests(repo: str, since: datetime) -> Iterator[dict[str, Any]]:
    """Pull requests touched since then, with the times they were drafts."""
    owner, name = repo.split("/")
    after: list[str] = []
    while True:
        data = json.loads(
            _gh(
                "graphql",
                "-f",
                f"query={_PRS}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                *after,
            )
        )["data"]["repository"]["pullRequests"]
        for node in data["nodes"]:
            if parse_time(node["updatedAt"]) < since:
                return
            yield node
        if not data["pageInfo"]["hasNextPage"]:
            return
        after = ["-f", f"after={data['pageInfo']['endCursor']}"]


#: A file the repository has not got, as ``gh`` words it. Not the bare number: the
#: quota error says how many calls the pass made, and 404 of them is not a 404 file.
_NOT_FOUND = re.compile(r"HTTP ?404\b")


def budget(repo: str) -> float | None:
    """``runner_minutes_per_merged_pr`` from the repository's own budget file."""
    try:
        raw = _gh(
            f"repos/{repo}/contents/.github/ci-budget.json",
            "-H",
            "Accept: application/vnd.github.raw+json",
        )
    except QuotaError:
        # A call the pass could not make is not a missing file. Read as one, it would
        # drop the stored budget and let the reads after it fail one by one.
        raise
    except ApiError as exc:
        if _NOT_FOUND.search(str(exc)):
            return None
        raise
    try:
        return float(json.loads(raw)["runner_minutes_per_merged_pr"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ApiError(f"{repo}: .github/ci-budget.json is not valid: {exc!r}") from exc


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_FAILED = (
    # pytest summary, vitest, playwright
    re.compile(r"(?:^|\s)FAILED (\S+?\.py::[^\s\[]+(?:\[.*?\](?= - |$))?)"),
    re.compile(r"\sFAIL\s+(?:\|[^|]*\| )?(\S+\.(?:test|spec)\.[jt]sx?(?: > .+)?)$"),
    re.compile(r"\s\d+\) (\[[^\]]+\] › \S+?\.[jt]sx?):\d+:\d+( › .+?)\s*─*$"),
)


def failed_tests(log: str) -> set[str]:
    """The names of the tests a job log reports as failed."""
    found = set()
    for line in log.splitlines():
        line = _ANSI.sub("", line).rstrip()
        for pattern in _FAILED:
            if match := pattern.search(line):
                found.add("".join(match.groups()).strip()[:200])
                break
    return found


def job_failures(repo: str, job_id: int) -> set[str]:
    log = _gh(f"repos/{repo}/actions/jobs/{job_id}/logs")
    return failed_tests(log.decode("utf-8", "replace"))


def junit_times(xml: bytes) -> dict[str, float]:
    """Seconds per test, keyed ``module::Class::test`` with a dotted module."""
    times: dict[str, float] = {}
    for case in ET.fromstring(xml).iter("testcase"):
        # A skipped test did not run: it is no evidence that it passed.
        if case.find("skipped") is not None:
            continue
        parts = case.get("classname", "").split(".")
        # The module is the last part that names a test file; classes follow it.
        cut = max(
            (
                i
                for i, part in enumerate(parts)
                if part.startswith("test_") or part.endswith("_test")
            ),
            default=len(parts) - 1,
        )
        name = "::".join(
            [".".join(parts[: cut + 1]), *parts[cut + 1 :], case.get("name", "")]
        )
        times[name] = times.get(name, 0.0) + float(case.get("time") or 0)
    return times


def _junit_reports(blob: bytes, limit: int) -> Iterator[bytes]:
    """The XML files in an artifact. Its name was matched already; any may be a report.

    ``limit`` is how many bytes the run may still unpack.
    """
    unpacked = 0
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for entry in archive.infolist():
            if (
                entry.filename.endswith(".xml")
                and entry.file_size <= MAX_JUNIT_BYTES
                # What GitHub's artifacts use, and what read(size) really bounds.
                and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            ):
                unpacked += entry.file_size
                if unpacked > limit:
                    raise zipfile.BadZipFile(
                        f"the run's reports unpack to more than {MAX_JUNIT_BYTES} bytes"
                    )
                with archive.open(entry) as file:
                    yield file.read(MAX_JUNIT_BYTES)


def junit_artifacts(
    repo: str, run_id: int, patterns: tuple[str, ...]
) -> dict[str, dict[str, float] | None]:
    """Seconds per test for each junit artifact of the run; None for an expired one."""
    listed: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = json.loads(
            _gh(
                f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100&page={page}",
                "--jq",
                "[.artifacts[] | {id, name, expired}]",
            )
        )
        listed += batch
        if len(batch) < 100:
            break
        page += 1
    found: dict[str, dict[str, float] | None] = {}
    left = MAX_JUNIT_BYTES
    for artifact in listed:
        if not any(fnmatch.fnmatch(artifact["name"], pattern) for pattern in patterns):
            continue
        if artifact["expired"]:
            found.setdefault(artifact["name"], None)
            continue
        # A run that was started again can list one name twice.
        times = found.get(artifact["name"]) or {}
        blob = _gh(f"repos/{repo}/actions/artifacts/{artifact['id']}/zip")
        try:
            for report in _junit_reports(blob, left):
                left -= len(report)
                for test, seconds in junit_times(report).items():
                    times[test] = times.get(test, 0.0) + seconds
        except (
            zipfile.BadZipFile,
            zlib.error,
            EOFError,
            RuntimeError,
            ET.ParseError,  # a report cut off with its job
            ValueError,  # a time that is not a number
        ) as exc:
            raise ApiError(
                f"{repo}: artifact {artifact['name']} of run {run_id} "
                f"can't be read: {exc}"
            ) from exc
        found[artifact["name"]] = times
    return found


def all_times(reports: dict[str, dict[str, float] | None]) -> dict[str, float]:
    """Seconds per test over all reports of a run."""
    times: dict[str, float] = {}
    for report in reports.values():
        for test, seconds in (report or {}).items():
            times[test] = times.get(test, 0.0) + seconds
    return times


def run_test_times(
    repo: str, run_id: int, patterns: tuple[str, ...]
) -> dict[str, float]:
    """Seconds per test from the run's junit artifacts; empty when they are gone."""
    return all_times(junit_artifacts(repo, run_id, patterns))
