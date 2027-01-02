"""One activity-gate run reads each comment thread from GitHub once."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "scripts" / "github" / "activity-gate.sh"
requires_flock = pytest.mark.skipif(
    shutil.which("flock") is None, reason="requires flock"
)


def _run(tmp_path: Path, body: str, *, memo_dir: bool = True) -> tuple[list[str], int]:
    """Run ``body`` with the real helper and a fake gh; return output and reads."""
    source = GATE.read_text()
    match = re.search(
        r"^fetch_issue_comments_json\(\) \{\n.*?^\}\n", source, re.S | re.M
    )
    assert match
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    calls = tmp_path / "calls"
    calls.touch()
    script = f"""set -euo pipefail
{f'PARALLEL_TMPDIR="{run_dir}"' if memo_dir else ""}
gh() {{
    echo x >> "{calls}"
    [ ! -e "{tmp_path}/down" ] || return 1
    printf '[{{"id":1,"body":"%s"}}]\\n[{{"id":2}}]\\n' "$2"
}}
{match.group(0)}
{body}
"""
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True, timeout=20
    )
    return out.stdout.splitlines(), len(calls.read_text().splitlines())


def test_repeat_read_in_one_run_is_answered_locally(tmp_path):
    # Subshells, as the checks call it.
    lines, reads = _run(
        tmp_path,
        'for _ in 1 2 3; do x=$(fetch_issue_comments_json o/r 7); echo "$x"; done',
    )
    assert reads == 1
    assert len(lines) == 3 and len(set(lines)) == 1
    assert '"id":2' in lines[0]  # both pages, flattened


def test_threads_do_not_share_an_answer(tmp_path):
    lines, reads = _run(
        tmp_path,
        "fetch_issue_comments_json o/r 7; fetch_issue_comments_json o/r 8;"
        "fetch_issue_comments_json o/q 7; fetch_issue_comments_json o-r/q 7;"
        "fetch_issue_comments_json o/r-q 7",
    )
    assert reads == 5
    assert len(set(lines)) == 5


def test_failed_read_is_retried(tmp_path):
    lines, reads = _run(
        tmp_path,
        f"touch {tmp_path}/down; fetch_issue_comments_json o/r 7 || echo failed;"
        f"rm {tmp_path}/down; fetch_issue_comments_json o/r 7",
    )
    assert reads == 2
    assert lines[0] == "failed" and '"id":1' in lines[1]


def test_memo_is_invisible_to_the_result_collector(tmp_path):
    lines, _ = _run(
        tmp_path,
        "fetch_issue_comments_json o/r 7 >/dev/null; shopt -s nullglob;"
        'for f in "$PARALLEL_TMPDIR"/*; do echo "$f"; done',
    )
    assert lines == []


def test_without_a_run_dir_every_read_goes_to_github(tmp_path):
    _, reads = _run(
        tmp_path,
        "fetch_issue_comments_json o/r 7; fetch_issue_comments_json o/r 7",
        memo_dir=False,
    )
    assert reads == 2


def test_notification_checks_do_not_see_the_repo_checks_copy(tmp_path):
    """A comment that lands mid-run must reach the check that consumes it."""
    source = GATE.read_text()
    drop = 'rm -f "$PARALLEL_TMPDIR"/.comments-*\n'
    after_repo_checks = source.index("# Collect results from all repos")
    assert after_repo_checks < source.index(drop)
    assert source.index(drop) < source.index("notif_items=$(check_notifications)")
    assert source.index(drop) < source.index("notif_count=$(check_notifications)")
    _, reads = _run(
        tmp_path,
        f"fetch_issue_comments_json o/r 7; {drop}fetch_issue_comments_json o/r 7",
    )
    assert reads == 2


def _run_with_cache(
    tmp_path: Path, body: str, *, include_reviews: bool = False
) -> tuple[list[str], int]:
    """Run ``body`` with real helpers, GH_CACHE_DIR, and a fake gh."""
    source = GATE.read_text()
    c_match = re.search(
        r"^fetch_issue_comments_json\(\) \{\n.*?^\}\n", source, re.S | re.M
    )
    assert c_match
    helpers = c_match.group(0)
    if include_reviews:
        r_match = re.search(
            r"^fetch_pr_reviews_json\(\) \{\n.*?^\}\n", source, re.S | re.M
        )
        assert r_match
        helpers += "\n" + r_match.group(0)
    cache_dir = tmp_path / "gh-cache"
    cache_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    calls.touch()
    script = f"""set -euo pipefail
source "{GATE.parent / "activity-gate-comments-cache.sh"}"
GH_CACHE_DIR="{cache_dir}"
GH_CACHE_TTL_COMMENTS=180
GH_CACHE_TTL_REVIEWS=180
ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=0
PARALLEL_TMPDIR=""
gh() {{
    echo x >> "{calls}"
    [ ! -e "{tmp_path}/down" ] || return 1
    local n
    n=$(wc -l < "{calls}")
    printf '[{{"id":%s,"body":"%s"}}]\\n' "$n" "$2"
}}
{helpers}
{body}
"""
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True, timeout=20
    )
    return out.stdout.splitlines(), len(calls.read_text().splitlines())


def test_comments_persist_across_runs_in_gh_cache_dir(tmp_path):
    lines, reads = _run_with_cache(
        tmp_path,
        f'PARALLEL_TMPDIR="{tmp_path}/r1"; mkdir -p "$PARALLEL_TMPDIR";'
        "fetch_issue_comments_json o/r 7;"
        f'PARALLEL_TMPDIR="{tmp_path}/r2"; mkdir -p "$PARALLEL_TMPDIR";'
        "fetch_issue_comments_json o/r 7",
    )
    assert reads == 1
    assert len(lines) == 2 and lines[0] == lines[1]


def test_reviews_persist_across_runs_in_gh_cache_dir(tmp_path):
    lines, reads = _run_with_cache(
        tmp_path,
        f'PARALLEL_TMPDIR="{tmp_path}/r1"; mkdir -p "$PARALLEL_TMPDIR";'
        'a=$(fetch_pr_reviews_json o/r 7); echo "$a";'
        f'PARALLEL_TMPDIR="{tmp_path}/r2"; mkdir -p "$PARALLEL_TMPDIR";'
        'b=$(fetch_pr_reviews_json o/r 7); echo "$b"',
        include_reviews=True,
    )
    assert reads == 1
    assert len(lines) == 2 and lines[0] == lines[1]


def test_comments_cache_expires_after_ttl(tmp_path, monkeypatch):
    # Model a host without GNU touch's relative-date extension.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    touch = bin_dir / "touch"
    touch.write_text('#!/bin/sh\necho "touch: unsupported date syntax" >&2\nexit 1\n')
    touch.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    cache_file = tmp_path / "gh-cache" / "comments-o__r-7.json"
    first, reads = _run_with_cache(tmp_path, "fetch_issue_comments_json o/r 7")
    assert reads == 1
    old = time.time() - 600
    os.utime(cache_file, (old, old))
    second, reads = _run_with_cache(tmp_path, "fetch_issue_comments_json o/r 7")
    assert reads == 2
    assert first != second


def test_comments_cache_bypass_for_notifications(tmp_path):
    source = GATE.read_text()
    bypass = "export ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=1\n"
    after_repo_checks = source.index("# Collect results from all repos")
    assert after_repo_checks < source.index(bypass)
    assert source.index(bypass) < source.index("notif_items=$(check_notifications)")
    lines, reads = _run_with_cache(
        tmp_path,
        "fetch_issue_comments_json o/r 7;"
        "ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=1;"
        "fetch_issue_comments_json o/r 7;"
        'a=$(fetch_pr_reviews_json o/r 7); echo "$a";'
        'b=$(fetch_pr_reviews_json o/r 7); echo "$b"',
        include_reviews=True,
    )
    assert reads == 4
    assert lines[0] != lines[1]
    assert lines[2] != lines[3]


def test_comments_cache_zero_ttl_disables_disk_cache(tmp_path):
    lines, reads = _run_with_cache(
        tmp_path,
        "GH_CACHE_TTL_COMMENTS=0;"
        "fetch_issue_comments_json o/r 7;"
        "fetch_issue_comments_json o/r 7",
    )
    assert reads == 2
    assert lines[0] != lines[1]


def test_comments_cache_does_not_cache_failed_read(tmp_path):
    lines, reads = _run_with_cache(
        tmp_path,
        f"touch {tmp_path}/down; fetch_issue_comments_json o/r 7 || echo failed;"
        f"rm {tmp_path}/down; fetch_issue_comments_json o/r 7",
    )
    assert reads == 2
    assert lines[0] == "failed" and '"id":2' in lines[1]


def test_persistent_comments_and_reviews_cache_files_are_private(tmp_path):
    _run_with_cache(
        tmp_path,
        "umask 022; fetch_issue_comments_json o/r 7; fetch_pr_reviews_json o/r 7",
        include_reviews=True,
    )
    for prefix in ("comments", "reviews"):
        cache_file = tmp_path / "gh-cache" / f"{prefix}-o__r-7.json"
        assert cache_file.stat().st_mode & 0o777 == 0o600


def test_fresh_comments_do_not_reuse_disk_backed_memo(tmp_path):
    lines, reads = _run_with_cache(
        tmp_path,
        # Seed the persistent cache, then let an ordinary check memoize it in
        # the next run before a review decision requests a fresh snapshot.
        "fetch_issue_comments_json o/r 7;"
        f'PARALLEL_TMPDIR="{tmp_path}/run"; mkdir -p "$PARALLEL_TMPDIR";'
        "fetch_issue_comments_json o/r 7;"
        "ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=1;"
        "fetch_issue_comments_json o/r 7;"
        "fetch_issue_comments_json o/r 7",
    )
    assert reads == 2
    assert lines[0] == lines[1]
    assert lines[2] == lines[3]
    assert lines[1] != lines[2]


def test_persistent_cache_harness_ignores_host_cache_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_CACHE_TTL_COMMENTS", "0")
    monkeypatch.setenv("GH_CACHE_TTL_REVIEWS", "0")
    monkeypatch.setenv("ACTIVITY_GATE_BYPASS_COMMENTS_CACHE", "1")
    _, reads = _run_with_cache(
        tmp_path,
        "fetch_issue_comments_json o/r 7; fetch_issue_comments_json o/r 7;"
        "fetch_pr_reviews_json o/r 7; fetch_pr_reviews_json o/r 7",
        include_reviews=True,
    )
    assert reads == 2


@pytest.mark.parametrize("include_reviews", [False, True])
def test_unvalidated_cache_works_without_flock(tmp_path, include_reviews):
    """Use the real fetch callers, with no memo masking a persistent cache miss."""
    fetch = "fetch_pr_reviews_json" if include_reviews else "fetch_issue_comments_json"
    lines, reads = _run_with_cache(
        tmp_path,
        "command() { "
        'if [ "$1" = "-v" ] && [ "$2" = "flock" ]; then return 1; fi; '
        'builtin command "$@"; };'
        f'a=$({fetch} o/r 7); echo "$a"; b=$({fetch} o/r 7); echo "$b"',
        include_reviews=include_reviews,
    )
    assert reads == 1
    assert len(lines) == 2 and lines[0] == lines[1]


@requires_flock
def test_updated_at_validated_comments_cache_hits_when_unchanged(tmp_path):
    lines, reads = _run_with_cache(
        tmp_path,
        f'PARALLEL_TMPDIR="{tmp_path}/r1"; mkdir -p "$PARALLEL_TMPDIR";'
        'fetch_issue_comments_json o/r 7 "2027-01-02T07:00:00Z";'
        f'PARALLEL_TMPDIR="{tmp_path}/r2"; mkdir -p "$PARALLEL_TMPDIR";'
        'fetch_issue_comments_json o/r 7 "2027-01-02T07:00:00Z"',
    )
    assert reads == 1
    assert len(lines) == 2 and lines[0] == lines[1]


@requires_flock
def test_updated_at_change_invalidates_comments_cache_within_ttl(tmp_path):
    lines, reads = _run_with_cache(
        tmp_path,
        'fetch_issue_comments_json o/r 7 "2027-01-02T07:00:00Z";'
        'fetch_issue_comments_json o/r 7 "2027-01-02T07:01:00Z";'
        'fetch_issue_comments_json o/r 7 "2027-01-02T07:01:00Z"',
    )
    assert reads == 2
    assert lines[0] != lines[1]
    assert lines[1] == lines[2]


def test_unvalidated_cache_entry_does_not_satisfy_updated_at_read(tmp_path):
    lines, reads = _run_with_cache(
        tmp_path,
        "fetch_issue_comments_json o/r 7;"
        'fetch_issue_comments_json o/r 7 "2027-01-02T07:00:00Z"',
    )
    assert reads == 2
    assert lines[0] != lines[1]


@requires_flock
def test_updated_at_sidecar_file_is_private(tmp_path):
    _run_with_cache(
        tmp_path,
        'umask 022; fetch_issue_comments_json o/r 7 "2027-01-02T07:00:00Z"',
    )
    meta_file = tmp_path / "gh-cache" / "comments-validated-o__r-7.json.updated_at"
    assert meta_file.read_text().strip() == "2027-01-02T07:00:00Z"
    assert meta_file.stat().st_mode & 0o777 == 0o600


@requires_flock
def test_sidecar_temp_failure_does_not_relabel_the_new_payload(tmp_path):
    """If the sidecar temp cannot be created, the previous updatedAt must not label the new body."""
    cache_sh = GATE.parent / "activity-gate-comments-cache.sh"
    cache_dir = tmp_path / "gh-cache"
    script = f"""set -euo pipefail
source "{cache_sh}"
GH_CACHE_DIR="{cache_dir}"
_activity_gate_cache_write comments o/r 7 180 'OLD' 'U-old'
mktemp() {{
    case "$1" in
        *.updated_at.*) return 1 ;;
    esac
    command mktemp "$@"
}}
_activity_gate_cache_write comments o/r 7 180 'NEW' 'U-new'
if got=$(_activity_gate_cache_read comments o/r 7 180 "" 'U-old'); then
    printf '%s\\n' "$got"
else
    echo MISS-OLD
fi
if got=$(_activity_gate_cache_read comments o/r 7 180 "" 'U-new'); then
    printf '%s\\n' "$got"
else
    echo MISS-NEW
fi
"""
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True, timeout=20
    )
    assert out.stdout.splitlines() == ["OLD", "MISS-NEW"]


@requires_flock
def test_overlapping_cache_writes_keep_payload_with_its_updated_at(tmp_path):
    """Two writers must not leave one payload labelled with the other's updatedAt."""
    cache_sh = GATE.parent / "activity-gate-comments-cache.sh"
    cache_dir = tmp_path / "gh-cache"
    script = f"""set -euo pipefail
source "{cache_sh}"
GH_CACHE_DIR="{cache_dir}"
GH_CACHE_LOCK_TIMEOUT=5
cache_file="{cache_dir}/comments-validated-o__r-7.json"
order="{tmp_path}/order"
: > "$order"
mv() {{
    local dest=$2
    if [ "$dest" = "$cache_file" ]; then
        command mv "$1" "$2"
        echo "$BASHPID" >> "$order"
        sleep 0.2
        return
    fi
    if [ "$dest" = "${{cache_file}}.updated_at" ]; then
        local first
        first=$(head -n 1 "$order" 2>/dev/null || true)
        if [ -n "$first" ] && [ "$BASHPID" = "$first" ]; then
            sleep 0.3
        fi
        command mv "$1" "$2"
        return
    fi
    command mv "$@"
}}
_activity_gate_cache_write comments o/r 7 180 'PA' 'UA' &
_activity_gate_cache_write comments o/r 7 180 'PB' 'UB' &
wait
body=$(cat "$cache_file")
label=$(cat "${{cache_file}}.updated_at")
printf 'body=%s label=%s\\n' "$body" "$label"
"""
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True, timeout=20
    )
    line = out.stdout.strip()
    assert line in {"body=PA label=UA", "body=PB label=UB"}, line


@requires_flock
def test_lock_timeout_does_not_publish_a_new_pair(tmp_path):
    """A writer that cannot take the lock leaves the previous pair in place."""
    cache_sh = GATE.parent / "activity-gate-comments-cache.sh"
    cache_dir = tmp_path / "gh-cache"
    script = f"""set -euo pipefail
source "{cache_sh}"
GH_CACHE_DIR="{cache_dir}"
_activity_gate_cache_write comments o/r 7 180 'OLD' 'U-old'
cache_file="{cache_dir}/comments-validated-o__r-7.json"
ready="{tmp_path}/held"
flock -x "$cache_file.lock" bash -c 'echo held > "{tmp_path}/held"; sleep 2' &
holder=$!
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    [ -f "$ready" ] && break
    sleep 0.05
done
[ -f "$ready" ]
GH_CACHE_LOCK_TIMEOUT=0
_activity_gate_cache_write comments o/r 7 180 'NEW' 'U-new' || true
kill "$holder" 2>/dev/null || true
wait "$holder" 2>/dev/null || true
GH_CACHE_LOCK_TIMEOUT=30
if got=$(_activity_gate_cache_read comments o/r 7 180 "" 'U-old'); then
    printf '%s\\n' "$got"
else
    echo MISS-OLD
fi
if got=$(_activity_gate_cache_read comments o/r 7 180 "" 'U-new'); then
    printf '%s\\n' "$got"
else
    echo MISS-NEW
fi
"""
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True, timeout=20
    )
    assert out.stdout.splitlines() == ["OLD", "MISS-NEW"]


@requires_flock
def test_missing_flock_does_not_publish_a_new_pair(tmp_path):
    """Without flock the two renames are not atomic, so the write must not publish."""
    cache_sh = GATE.parent / "activity-gate-comments-cache.sh"
    cache_dir = tmp_path / "gh-cache"
    script = f"""set -euo pipefail
source "{cache_sh}"
GH_CACHE_DIR="{cache_dir}"
_activity_gate_cache_write comments o/r 7 180 'OLD' 'U-old'
command() {{
    if [ "$1" = "-v" ] && [ "$2" = "flock" ]; then
        return 1
    fi
    builtin command "$@"
}}
_activity_gate_cache_write comments o/r 7 180 'NEW' 'U-new' || true
unset -f command
if got=$(_activity_gate_cache_read comments o/r 7 180 "" 'U-old'); then
    printf '%s\\n' "$got"
else
    echo MISS-OLD
fi
if got=$(_activity_gate_cache_read comments o/r 7 180 "" 'U-new'); then
    printf '%s\\n' "$got"
else
    echo MISS-NEW
fi
"""
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True, timeout=20
    )
    assert out.stdout.splitlines() == ["OLD", "MISS-NEW"]


@requires_flock
def test_unvalidated_write_does_not_replace_validated_payload(tmp_path):
    """The two caller variants cannot relabel each other's body."""
    lines, reads = _run_with_cache(
        tmp_path,
        'fetch_issue_comments_json o/r 7 "U-old";'
        "fetch_issue_comments_json o/r 7;"
        'fetch_issue_comments_json o/r 7 "U-old"',
    )
    assert reads == 2
    assert lines[0] == lines[2] and lines[0] != lines[1]


def test_missing_flock_validated_fetch_stays_live(tmp_path):
    lines, reads = _run_with_cache(
        tmp_path,
        "command() { "
        'if [ "$1" = "-v" ] && [ "$2" = "flock" ]; then return 1; fi; '
        'builtin command "$@"; };'
        'fetch_issue_comments_json o/r 7 "U-old";'
        'fetch_issue_comments_json o/r 7 "U-old"',
    )
    assert reads == 2
    assert lines[0] != lines[1]
    assert not list((tmp_path / "gh-cache").glob("*.json*"))
