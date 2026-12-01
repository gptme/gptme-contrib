"""A stale in-memory copy must not undo another writer's field updates."""

from pathlib import Path

from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore


def _store(tmp_path: Path) -> SessionStore:
    store = SessionStore(sessions_dir=tmp_path)
    store.append(SessionRecord(session_id="a", model="m1"))
    store.append(SessionRecord(session_id="b", model="m1"))
    return store


def _grade(store: SessionStore, session_id: str, grade: float) -> None:
    """A second writer updating one row between another's load and rewrite."""
    records = store.load_all()
    next(r for r in records if r.session_id == session_id).trajectory_grade = grade
    store.rewrite(records)


def _by_id(store: SessionStore) -> dict[str, SessionRecord]:
    return {r.session_id: r for r in store.load_all()}


def test_unchanged_rows_keep_another_writers_update(tmp_path):
    store = _store(tmp_path)
    stale = store.load_all()
    _grade(store, "a", 0.7)
    next(r for r in stale if r.session_id == "b").model = "m2"

    store.rewrite(stale)

    rows = _by_id(store)
    assert rows["a"].trajectory_grade == 0.7
    assert rows["b"].model == "m2"


def test_changes_to_different_fields_of_one_row_both_survive(tmp_path):
    store = _store(tmp_path)
    stale = store.load_all()
    _grade(store, "a", 0.7)
    next(r for r in stale if r.session_id == "a").model = "m2"

    store.rewrite(stale)
    # A second rewrite from the same objects must not resurrect the stale grade.
    store.rewrite(stale)

    row = _by_id(store)["a"]
    assert (row.model, row.trajectory_grade) == ("m2", 0.7)


def test_caller_wins_a_field_both_changed(tmp_path):
    store = _store(tmp_path)
    stale = store.load_all()
    _grade(store, "a", 0.7)
    next(r for r in stale if r.session_id == "a").trajectory_grade = 0.2

    store.rewrite(stale)

    assert _by_id(store)["a"].trajectory_grade == 0.2


def test_appended_object_does_not_undo_a_later_update(tmp_path):
    store = SessionStore(sessions_dir=tmp_path)
    appended = SessionRecord(session_id="a", model="m1")
    store.append(appended)
    _grade(store, "a", 0.7)
    appended.model = "m2"

    store.rewrite([appended])

    row = _by_id(store)["a"]
    assert (row.model, row.trajectory_grade) == ("m2", 0.7)


def test_different_keys_of_a_dict_field_both_survive(tmp_path):
    store = SessionStore(sessions_dir=tmp_path)
    store.append(SessionRecord(session_id="a", grades={"productivity": 0.5}))
    stale = store.load_all()
    other = store.load_all()
    other[0].grades["alignment"] = 0.9
    store.rewrite(other)
    stale[0].grades["harm"] = 0.1
    del stale[0].grades["productivity"]

    store.rewrite(stale)

    assert _by_id(store)["a"].grades == {"alignment": 0.9, "harm": 0.1}
