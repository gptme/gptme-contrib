"""Bad input to the CLI gets one clear line and changes nothing."""

import pytest
from gptme_coordination.cli import main


@pytest.mark.parametrize(
    "argv",
    [
        ["work-claim", "ann", ""],
        ["work-claim", "", "task:one"],
        ["work-claim", "ann", "  "],
        ["work-submit", ""],
        ["send", "", "hello"],
        ["send", "ann", "hello", "--to", ""],
        ["work-list", "--agent", ""],
        ["fact-publish", "", "value"],
        ["fact-query", ""],
        ["queue-ingest", "pr_update", "github", ""],
    ],
)
def test_a_blank_id_is_refused(tmp_path, capsys, argv):
    """An unset shell variable used to claim the key "", which blocks everyone else with one."""
    db = tmp_path / "coord.db"

    with pytest.raises(SystemExit) as exc:
        main(["--db", str(db), *argv])

    assert exc.value.code == 2
    assert "must not be empty" in capsys.readouterr().err
    assert not db.exists()


def test_a_payload_that_is_not_json_is_refused(tmp_path, capsys):
    db = tmp_path / "coord.db"

    with pytest.raises(SystemExit) as exc:
        main(["--db", str(db), "queue-ingest", "a", "b", "c", "--payload", "{bad"])

    assert exc.value.code == 2
    assert "is not valid JSON" in capsys.readouterr().err


@pytest.mark.parametrize("payload", ["", '{"a": 1}'])
def test_a_valid_or_blank_payload_still_works(tmp_path, capsys, payload):
    db = tmp_path / "coord.db"

    assert (
        main(["--db", str(db), "queue-ingest", "a", "b", "c", "--payload", payload])
        == 0
    )
    assert "ingested event" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["status"], ["inbox", "ann"], ["fact-query", "k"]])
def test_a_db_that_cannot_be_used_is_named(tmp_path, capsys, argv):
    not_a_folder = tmp_path / "file"
    not_a_folder.write_text("x")
    not_a_db = tmp_path / "note.db"
    not_a_db.write_text("this is a text file, not a database\n" * 50)

    for db in (not_a_folder / "coord.db", not_a_db):
        assert main(["--db", str(db), *argv]) == 2
        captured = capsys.readouterr()
        assert f"cannot use the coordination DB {db}" in captured.err
        assert captured.out == ""
