"""Reading only the end of a trajectory (gptme/gptme-contrib#3328)."""

import json

import pytest

from gptme_sessions.trajectory import parse_trajectory_tail, read_trajectory_tail


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}\n{"b": 2}\n', [{"a": 1}, {"b": 2}]),
        ('ut mid-record"}\n{"b": 2}\n', [{"b": 2}]),
        ('{"a": 1}\n\n  \n{"b": 2}', [{"a": 1}, {"b": 2}]),
        ('{"a": 1}\nTraceback (most recent call last):\n', None),
        ('{"a": 1}\n{"cut": "o', None),
        ('{"a": 1}\n[1, 2]\n', None),
        ("42\n", None),
        ("status 402 Payment Required", None),
        ("", None),
        ("\n \n", None),
    ],
)
def test_tail_is_a_trajectory_or_nothing(text, expected):
    assert parse_trajectory_tail(text) == expected


@pytest.mark.parametrize("block_size", [1, 7, 64, 4096])
@pytest.mark.parametrize("newline_at_end", [True, False])
def test_tail_read_returns_whole_last_records(tmp_path, block_size, newline_at_end):
    rows = [{"n": n, "text": "å" * n} for n in range(40)]
    path = tmp_path / "conversation.jsonl"
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    path.write_text(body + "\n" * newline_at_end, encoding="utf-8")

    records = read_trajectory_tail(path, block_size=block_size)

    assert records
    assert records == rows[-len(records) :]


def test_tail_read_leaves_the_start_of_a_long_file_alone(tmp_path):
    path = tmp_path / "conversation.jsonl"
    path.write_text("not json\n" * 5000 + '{"last": 1}\n' * 1000, encoding="utf-8")
    records = read_trajectory_tail(path)
    assert records is not None
    assert 0 < len(records) < 1000


def test_empty_and_missing_files(tmp_path):
    path = tmp_path / "conversation.jsonl"
    path.touch()
    assert read_trajectory_tail(path) is None
    with pytest.raises(FileNotFoundError):
        read_trajectory_tail(tmp_path / "gone.jsonl")


@pytest.mark.parametrize("block_size", [0, -1])
def test_block_size_must_be_positive(tmp_path, block_size):
    path = tmp_path / "conversation.jsonl"
    path.write_text('{"a": 1}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="block_size"):
        read_trajectory_tail(path, block_size=block_size)
