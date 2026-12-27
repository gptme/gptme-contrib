"""Local ATIF/native search experiment for gptme/gptme-contrib#3891.

Reads a private manifest of immutable native snapshots. Writes aggregates only;
the two temporary indexes, including all searchable text, stay outside git.
Uses the production FTS schema, renderer and search function. The ATIF view is
an experimental flattening, not a production importer or a source citation map.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from typing import Any

import atif  # type: ignore[import-not-found]
import gptme_session_records
import gptme_sessions
from atif.adapters import load  # type: ignore[import-not-found]
from gptme_session_records.signals import extract_usage_cc, extract_usage_codex
from gptme_sessions import session_index as index
from gptme_sessions.agy import extract_usage_agy
from gptme_sessions.trajectory import parse_trajectory
from gptme_sessions.transcript import NormalizedMessage, read_transcript

# Fixed before inspecting transcript contents: routine operator lookup topics.
QUERIES = (
    "git-safe-commit",
    '"rate limit"',
    '"context window"',
    '"tool result"',
    "subagent",
    "pytest",
    "worktree",
    '"default workspace"',
)


def atif_messages(document, *, include_reasoning=False):
    """Project visible text and tool input/output; reasoning is a separate control."""
    messages = []
    for trajectory in document.trajectories:
        for step in trajectory.steps:
            if include_reasoning:
                for part in step.content:
                    if (
                        part.type == "reasoning"
                        and part.reasoning
                        and part.reasoning.text
                    ):
                        messages.append(
                            NormalizedMessage(
                                role="assistant",
                                content=part.reasoning.text,
                                is_reasoning=True,
                            )
                        )
            text = "\n".join(
                p.text for p in step.content if p.type == "text" and p.text
            )
            if text:
                messages.append(
                    NormalizedMessage(
                        role="assistant" if step.source == "agent" else step.source,
                        content=text,
                    )
                )
            for action in step.actions:
                messages.append(
                    NormalizedMessage(
                        role="assistant",
                        content="",
                        tool_name=action.name,
                        tool_input=action.arguments,
                        tool_call_id=action.action_id,
                    )
                )
                if action.output:
                    output = "\n".join(
                        p.text for p in action.output if p.type == "text" and p.text
                    )
                    messages.append(
                        NormalizedMessage(
                            role="tool_result",
                            content=output,
                            tool_result=output,
                            tool_call_id=action.action_id,
                            is_error=bool(action.errored),
                        )
                    )
    return messages


def open_index(path):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.executescript(index._SCHEMA)
    conn.execute("INSERT INTO meta VALUES ('version', ?)", (str(index.INDEX_VERSION),))
    return conn


def add_session(conn, sample_id, harness, messages):
    cur = conn.execute(
        "INSERT INTO sessions (session_id,harness,path,turn_count) VALUES (?,?,?,?)",
        (sample_id, harness, sample_id, len(messages)),
    )
    conn.executemany(
        "INSERT INTO turn_rows (session_key,seq,role,tool_name,is_error,text)"
        " VALUES (?,?,?,?,?,?)",
        [
            (
                cur.lastrowid,
                i,
                m.role,
                m.tool_name,
                int(m.is_error),
                index.render_turn(m),
            )
            for i, m in enumerate(messages)
        ],
    )


def count_features(native, document):
    steps = [s for t in document.trajectories for s in t.steps]
    actions = [a for s in steps for a in s.actions]
    return {
        "native_reasoning_messages": sum(m.is_reasoning for m in native.messages),
        "atif_reasoning_parts": sum(
            p.type == "reasoning" for s in steps for p in s.content
        ),
        "atif_reasoning_text_parts": sum(
            p.type == "reasoning" and bool(p.reasoning and p.reasoning.text)
            for s in steps
            for p in s.content
        ),
        "native_origins": dict(Counter(m.origin for m in native.messages if m.origin)),
        "native_error_results": sum(m.is_error for m in native.messages),
        "atif_errored_actions": sum(bool(a.errored) for a in actions),
        "native_messages_with_usage": sum(m.usage is not None for m in native.messages),
        "atif_steps_with_metrics": sum(s.metrics is not None for s in steps),
        "atif_steps_with_model": sum(s.model is not None for s in steps),
        "atif_steps_with_start_time": sum(s.start_time is not None for s in steps),
        "atif_steps_with_end_time": sum(s.end_time is not None for s in steps),
        "atif_compaction_steps": sum(s.compaction is not None for s in steps),
        "atif_actions_with_approval": sum(a.approval is not None for a in actions),
        "atif_actions_with_canonical": sum(a.canonical is not None for a in actions),
        "atif_parent_trajectories": sum(
            t.trajectory.parent_trajectory_id is not None for t in document.trajectories
        ),
    }


def compare_search(native_db, atif_db, reasoning_db, native_text, atif_text, harnesses):
    rows = []
    for harness in [None, *harnesses]:
        for query in QUERIES:
            left = index.search_index(
                query, path=native_db, harness=harness, max_results=100
            )
            right = index.search_index(
                query, path=atif_db, harness=harness, max_results=100
            )
            control = index.search_index(
                query, path=reasoning_db, harness=harness, max_results=100
            )
            # A partial result is a token-level fallback, not an exact match; set
            # metrics across the two modes would count non-matches as shared.
            comparable = left.partial == right.partial
            native_ids = [r.session_id for r in left.results]
            atif_ids = [r.session_id for r in right.results]
            control_ids = {r.session_id for r in control.results}
            incompatible = 0
            citations = 0
            for result in right.results:
                for snippet in result.snippets:
                    sample_id, seq = snippet.citation.rsplit(":", 1)
                    seq = int(seq)
                    citations += 1
                    original = native_text[sample_id]
                    projected = atif_text[sample_id][seq]
                    if seq >= len(original) or original[seq] != projected:
                        incompatible += 1
            rows.append(
                {
                    "harness": harness or "all",
                    "query": query,
                    "native_sessions": len(native_ids),
                    "atif_sessions": len(atif_ids),
                    "match_mode_comparable": comparable,
                    "shared_sessions": (
                        len(set(native_ids) & set(atif_ids)) if comparable else None
                    ),
                    "native_only_sessions": (
                        len(set(native_ids) - set(atif_ids)) if comparable else None
                    ),
                    "atif_only_sessions": (
                        len(set(atif_ids) - set(native_ids)) if comparable else None
                    ),
                    "atif_reasoning_control_sessions": len(control_ids),
                    "native_only_restored_by_reasoning": (
                        len((set(native_ids) - set(atif_ids)) & control_ids)
                        if comparable and control.partial == left.partial
                        else None
                    ),
                    "same_top5_order": (
                        native_ids[:5] == atif_ids[:5] if comparable else None
                    ),
                    "native_partial": left.partial,
                    "atif_partial": right.partial,
                    "atif_citations_checked": citations,
                    "atif_citations_with_different_native_row": incompatible,
                }
            )
    return rows


def reader_provenance(module=gptme_sessions):
    source = Path(module.__file__).resolve().parent
    digest = hashlib.sha256()
    files = sorted(source.rglob("*.py"))
    for path in files:
        digest.update(str(path.relative_to(source)).encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    # A site-packages directory inside a repo must not inherit that repo's SHA.
    try:
        tracked = (
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(source),
                    "ls-files",
                    "--error-unmatch",
                    "__init__.py",
                ],
                capture_output=True,
            ).returncode
            == 0
        )
    except FileNotFoundError:
        tracked = False
    commit = None
    if tracked:
        commit = subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
        ).strip()
    return {
        "checkout_commit": commit,
        "source_sha256": digest.hexdigest(),
        "source_files": len(files),
    }


def run(manifest):
    provenance = reader_provenance()
    accounting_provenance = reader_provenance(gptme_session_records)
    manifest_rows = json.loads(manifest.read_text(encoding="utf-8"))
    identities = [(r["harness"], r["expected_sha256"]) for r in manifest_rows]
    if len(identities) != len(set(identities)):
        raise ValueError("Manifest contains duplicate harness/content snapshots")
    rows = []
    native_text = {}
    atif_text = {}
    harnesses = sorted({r["harness"] for r in manifest_rows})
    with tempfile.TemporaryDirectory(prefix="atif-search-parity-") as temp:
        native_db, atif_db = Path(temp) / "native.db", Path(temp) / "atif.db"
        reasoning_db = Path(temp) / "reasoning.db"
        left, right = open_index(native_db), open_index(atif_db)
        reasoning_index = open_index(reasoning_db)
        try:
            for item in manifest_rows:
                path = Path(item["path"])
                raw = path.read_bytes()
                digest = hashlib.sha256(raw).hexdigest()
                if digest != item["expected_sha256"]:
                    raise ValueError("Snapshot hash differs from manifest")
                sample_id = item["harness"] + "-" + digest[:16]
                started = perf_counter()
                native = read_transcript(path, data=raw)
                native_ms = round((perf_counter() - started) * 1000, 3)
                rich = read_transcript(path, data=raw, include_reasoning=True)
                started = perf_counter()
                usage = {
                    "claude-code": extract_usage_cc,
                    "codex": extract_usage_codex,
                    "antigravity-cli": extract_usage_agy,
                }[item["harness"]](parse_trajectory(path, data=raw))
                usage_ms = round((perf_counter() - started) * 1000, 3)
                findings: list[Any] = []
                started = perf_counter()
                document = load(
                    path, from_format=item["harness"], on_finding=findings.append
                )
                atif_ms = round((perf_counter() - started) * 1000, 3)
                if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                    raise ValueError("Snapshot changed while the ATIF adapter read it")
                projected = atif_messages(document)
                validation_path = Path(temp) / "validation.atif.jsonl"
                validation_path.write_bytes(atif.dumps(document))
                validation = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "atif.cli",
                        "validate",
                        "--json",
                        str(validation_path),
                    ],
                    capture_output=True,
                )
                metrics = [
                    s.metrics
                    for t in document.trajectories
                    for s in t.steps
                    if s.metrics
                ]
                metric_sums = {}
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                    "cost_usd",
                ):
                    values = [
                        getattr(m, key) for m in metrics if getattr(m, key) is not None
                    ]
                    metric_sums[key] = sum(values) if values else None
                add_session(left, sample_id, item["harness"], native.messages)
                add_session(right, sample_id, item["harness"], projected)
                add_session(
                    reasoning_index,
                    sample_id,
                    item["harness"],
                    atif_messages(document, include_reasoning=True),
                )
                native_text[sample_id] = [index.render_turn(m) for m in native.messages]
                atif_text[sample_id] = [index.render_turn(m) for m in projected]
                rows.append(
                    {
                        "harness": item["harness"],
                        "source_sha256": digest,
                        "bytes": len(raw),
                        "native_read_ms": native_ms,
                        "native_usage_ms": usage_ms,
                        "atif_read_ms": atif_ms,
                        "native_ledger_usage": usage,
                        "atif_metric_sums": metric_sums,
                        "atif_validate_exit": validation.returncode,
                        "native_index_rows": len(native.messages),
                        "native_default_reasoning_rows": sum(
                            m.is_reasoning for m in native.messages
                        ),
                        "atif_index_rows": len(projected),
                        "findings": dict(Counter(str(f.severity) for f in findings)),
                        "features": count_features(rich, document),
                    }
                )
            left.commit()
            right.commit()
            reasoning_index.commit()
            searches = compare_search(
                native_db, atif_db, reasoning_db, native_text, atif_text, harnesses
            )
        finally:
            left.close()
            right.close()
            reasoning_index.close()
    if reader_provenance()["source_sha256"] != provenance["source_sha256"]:
        raise ValueError("Reader source changed during comparison; rerun")
    if (
        reader_provenance(gptme_session_records)["source_sha256"]
        != accounting_provenance["source_sha256"]
    ):
        raise ValueError("Accounting source changed during comparison; rerun")
    return {
        "atif_version": version("atif"),
        "reader_provenance": provenance,
        "accounting_provenance": accounting_provenance,
        "index_version": index.INDEX_VERSION,
        "queries": list(QUERIES),
        "rows": rows,
        "searches": searches,
        "limits": [
            "Experimental ATIF flattening, not a production importer",
            "Native view uses the production read_transcript default; ATIF visible view excludes reasoning",
            "An ATIF-with-reasoning control distinguishes policy differences from missing content",
            "Same production FTS schema, tokenizer, renderer and search_index function",
            "Citation comparison checks row identity, not relevance or answer quality",
            "Sample is the earlier size-stratified corpus, not a random fleet sample",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        report = run(args.manifest)
    except Exception as error:
        # Parser errors can contain private record contents; never print them.
        raise SystemExit(
            f"Comparison failed ({type(error).__name__}); no report written"
        ) from None
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "samples": len(report["rows"]),
                "query_comparisons": len(report["searches"]),
            }
        )
    )


if __name__ == "__main__":
    main()
