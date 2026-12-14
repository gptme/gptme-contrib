"""Scoped search/read use the real index and preserve normalized coordinates."""

import json
from pathlib import Path

import pytest

from gptme_sessions.session_index import (
    SessionIndexError,
    build_index,
    read_turns,
    search_index,
    source_fingerprint,
)


def transcript(root: Path, name: str, turns: list[tuple[str, str]]) -> Path:
    source = root / name / "conversation.jsonl"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("".join(json.dumps({"role": r, "content": t}) + "\n" for r, t in turns))
    return source.resolve()


def fingerprint(source: Path) -> tuple[int, int]:
    return source_fingerprint(source)


def test_scope_and_roles_filter_before_ranked_limit(tmp_path: Path) -> None:
    index = tmp_path / "index.db"
    inside = transcript(tmp_path / "in", "same-id", [("user", "needle " + "padding " * 100)])
    outside = [transcript(tmp_path / "out", f"other-{i}", [("user", "needle")]) for i in range(8)]
    hidden = transcript(tmp_path / "in", "hidden", [("system", "needle"), ("user", "different")])
    build_index(paths=[inside, hidden, *outside], path=index)
    scope = {s: fingerprint(s) for s in (inside, hidden)}
    result = search_index(
        "needle", path=index, max_results=1, sources=scope, exclude_roles=("system",)
    )
    assert [r.path for r in result.results] == [str(inside)]
    assert result.source_fingerprints == {str(inside): fingerprint(inside)}
    assert search_index("needle", path=index, sources={}).results == []


def test_scoped_exact_source_read_roundtrip_and_hidden_roles(tmp_path: Path) -> None:
    index = tmp_path / "index.db"
    inside = transcript(
        tmp_path / "in", "same-id", [("system", "hidden needle"), ("user", "needle inside")]
    )
    outside = transcript(tmp_path / "out", "same-id", [("user", "needle outside")])
    build_index(paths=[inside, outside], path=index)
    scope = {inside: fingerprint(inside)}
    result = search_index("needle", path=index, sources=scope, exclude_roles=("system",))
    citation = result.results[0].snippets[0].citation
    assert citation == f"{inside}:1"
    _, total, turns = read_turns(citation, path=index, sources=scope, exclude_roles=("system",))
    assert total == 2
    assert [(t.seq, t.text) for t in turns] == [(1, "needle inside")]
    with pytest.raises(SessionIndexError, match="scope"):
        read_turns(f"{outside}:0", path=index, sources=scope)
    with pytest.raises(SessionIndexError, match="scope"):
        read_turns("same-id:1", path=index, sources=scope)
    with pytest.raises(SessionIndexError, match="excluded"):
        read_turns(f"{inside}:0", path=index, sources=scope, exclude_roles=("system",))


def test_changed_source_or_reindex_invalidates_search_receipt(tmp_path: Path) -> None:
    index = tmp_path / "index.db"
    source = transcript(tmp_path, "session", [("user", "needle original")])
    build_index(paths=[source], path=index)
    old = {source: fingerprint(source)}
    result = search_index("needle", path=index, sources=old)
    citation = result.results[0].snippets[0].citation
    source.write_text(source.read_text() + json.dumps({"role": "user", "content": "new"}) + "\n")
    assert search_index("needle", path=index, sources=old).results == []
    with pytest.raises(SessionIndexError, match="stale"):
        read_turns(citation, path=index, sources=old)
    build_index(paths=[source], path=index)
    with pytest.raises(SessionIndexError, match="stale"):
        read_turns(citation, path=index, sources=old)
    assert search_index("needle", path=index, sources={source: fingerprint(source)}).results


def test_many_sources_do_not_expand_sql_parameters(tmp_path: Path) -> None:
    index = tmp_path / "index.db"
    source = transcript(tmp_path, "session", [("user", "needle")])
    build_index(paths=[source], path=index)
    scope = {}
    for i in range(1500):
        candidate = tmp_path / f"unindexed-{i}"
        candidate.write_text("")
        scope[candidate] = fingerprint(candidate)
    scope[source] = fingerprint(source)
    assert search_index("needle", path=index, sources=scope).results[0].path == str(source)


def test_scope_applies_to_partial_fallback(tmp_path: Path) -> None:
    index = tmp_path / "index.db"
    inside = transcript(tmp_path / "in", "a", [("user", "alpha")])
    outside = transcript(tmp_path / "out", "b", [("user", "alpha beta")])
    build_index(paths=[inside, outside], path=index)
    result = search_index("alpha beta", path=index, sources={inside: fingerprint(inside)})
    assert result.partial is True
    assert [r.path for r in result.results] == [str(inside)]


def test_live_change_during_search_is_not_a_valid_receipt(tmp_path: Path, monkeypatch) -> None:
    from gptme_sessions import session_index

    index = tmp_path / "index.db"
    source = transcript(tmp_path, "session", [("user", "needle original")])
    build_index(paths=[source], path=index)
    scope = {source: fingerprint(source)}
    rank = session_index._ranked_turns

    def rank_then_change(*args, **kwargs):
        rows = rank(*args, **kwargs)
        source.write_text(source.read_text() + "\n")
        return rows

    monkeypatch.setattr(session_index, "_ranked_turns", rank_then_change)
    with pytest.raises(SessionIndexError, match="stale"):
        search_index("needle", path=index, sources=scope)


def test_scoped_read_rechecks_source_after_fetch(tmp_path: Path, monkeypatch) -> None:
    from gptme_sessions import session_index

    index = tmp_path / "index.db"
    source = transcript(tmp_path, "session", [("user", "needle original")])
    build_index(paths=[source], path=index)
    scope = {source: fingerprint(source)}
    check = session_index._scope_fingerprint
    calls = 0

    def check_then_change(conn, path):
        nonlocal calls
        result = check(conn, path)
        calls += 1
        if calls == 1:
            source.write_text(source.read_text() + "\n")
        return result

    monkeypatch.setattr(session_index, "_scope_fingerprint", check_then_change)
    with pytest.raises(SessionIndexError, match="stale"):
        read_turns(f"{source}:0", path=index, sources=scope)


def test_reindex_during_read_keeps_one_database_snapshot(tmp_path: Path, monkeypatch) -> None:
    from gptme_sessions import session_index

    index = tmp_path / "index.db"
    source = transcript(tmp_path, "session", [("user", "needle original")])
    build_index(paths=[source], path=index)
    scope = {source: fingerprint(source)}
    check = session_index._scope_fingerprint
    calls = 0

    def check_then_replace(conn, path):
        nonlocal calls
        result = check(conn, path)
        calls += 1
        if calls == 1:
            # Actually replace indexed content in another WAL transaction while
            # leaving source metadata alone. A no-op build_index(paths=[]) only
            # updates metadata and cannot detect a missing read snapshot.
            import sqlite3

            with sqlite3.connect(index) as writer:
                writer.execute("UPDATE turn_rows SET text = 'replacement' WHERE seq = 0")
                writer.execute("UPDATE files SET size = size + 1")
        return result

    monkeypatch.setattr(session_index, "_scope_fingerprint", check_then_replace)
    _, total, turns = read_turns(f"{source}:0", path=index, sources=scope)
    assert total == 1 and turns[0].text == "needle original"


def test_scoped_continuation_keeps_original_seq_and_character_offset(tmp_path: Path) -> None:
    index = tmp_path / "index.db"
    source = transcript(tmp_path, "session", [("system", "hidden"), ("user", "0123456789")])
    build_index(paths=[source], path=index)
    _, total, turns = read_turns(
        f"{source}:1",
        path=index,
        sources={source: fingerprint(source)},
        exclude_roles=("system",),
        offset=4,
        max_chars=3,
    )
    assert total == 2
    assert [(t.seq, t.text, t.offset, t.total_chars) for t in turns] == [(1, "456", 4, 10)]


def test_excluded_roles_cannot_leak_through_summary_or_touched_filter(tmp_path: Path) -> None:
    index = tmp_path / "index.db"
    source = transcript(
        tmp_path, "session", [("user", "secret request.py"), ("assistant", "needle answer")]
    )
    build_index(paths=[source], path=index)
    scope = {source: fingerprint(source)}
    result = search_index("needle", path=index, sources=scope, exclude_roles=("user",))
    assert result.results and "secret" not in (result.results[0].summary or "")
    assert not search_index(
        "needle",
        path=index,
        sources=scope,
        exclude_roles=("user",),
        file_path="request.py",
    ).results


def test_noncanonical_scope_is_rejected(tmp_path: Path) -> None:
    index = tmp_path / "index.db"
    source = transcript(tmp_path, "session", [("user", "needle")])
    build_index(paths=[source], path=index)
    alias = tmp_path / "alias.jsonl"
    alias.symlink_to(source)
    with pytest.raises(SessionIndexError, match="canonical"):
        search_index("needle", path=index, sources={alias: fingerprint(source)})


def test_source_replaced_by_symlink_during_read_is_stale(tmp_path: Path, monkeypatch) -> None:
    from gptme_sessions import session_index

    index = tmp_path / "index.db"
    source = transcript(tmp_path, "session", [("user", "needle")])
    other = tmp_path / "outside.jsonl"
    other.write_bytes(source.read_bytes())
    import os

    os.utime(other, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
    scope = {source: fingerprint(source)}
    build_index(paths=[source], path=index)
    check = session_index._scope_fingerprint
    calls = 0

    def check_then_symlink(conn, path):
        nonlocal calls
        result = check(conn, path)
        calls += 1
        if calls == 1:
            source.unlink()
            source.symlink_to(other)
        return result

    monkeypatch.setattr(session_index, "_scope_fingerprint", check_then_symlink)
    with pytest.raises(SessionIndexError, match="stale"):
        read_turns(f"{source}:0", path=index, sources=scope)


def test_public_fingerprint_includes_native_companion(tmp_path: Path) -> None:
    from gptme_sessions import session_index

    source = tmp_path / "brain" / "session" / ".system_generated" / "logs" / "transcript.jsonl"
    source.parent.mkdir(parents=True)
    event = {
        "step_index": 0,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-12-06T10:00:00Z",
        "content": "remainder",
    }
    source.write_text(json.dumps(event) + "\n")
    source.with_name("transcript_full.jsonl").write_text(json.dumps(event) + "\n")
    index = tmp_path / "index.db"
    build_index(paths=[source], path=index)
    expected = session_index.source_fingerprint(source)
    assert expected[0] == source.stat().st_size * 2
    result = search_index("remainder", path=index, sources={source: expected})
    assert result.source_fingerprints == {str(source): expected}
    citation = result.results[0].snippets[0].citation
    assert read_turns(citation, path=index, sources={source: expected})[2]
    full = source.with_name("transcript_full.jsonl")
    full.write_text(full.read_text() + "\n")
    assert session_index.source_fingerprint(source) != expected
    assert search_index("remainder", path=index, sources={source: expected}).results == []
    with pytest.raises(SessionIndexError, match="stale"):
        read_turns(citation, path=index, sources={source: expected})


def test_scoped_read_only_inspects_cited_source(tmp_path: Path, monkeypatch) -> None:
    from gptme_sessions import session_index

    source = transcript(tmp_path, "session", [("user", "needle")])
    unrelated = transcript(tmp_path, "unrelated", [("user", "other")])
    index = tmp_path / "index.db"
    build_index(paths=[source, unrelated], path=index)
    scope = {s: fingerprint(s) for s in (source, unrelated)}
    check = session_index._source_fingerprint

    def check_only_cited(path):
        assert path == source, "citation read inspected an unrelated source"
        return check(path)

    monkeypatch.setattr(session_index, "_source_fingerprint", check_only_cited)
    assert read_turns(f"{source}:0", path=index, sources=scope)[2][0].text == "needle"
