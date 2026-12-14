import pytest
from click.testing import CliRunner

from gptme_wisdom import parse_book_text
from gptme_wisdom.cli import main

TEXT = "# C\n" + " ".join(f"w{i}" for i in range(3000))


@pytest.mark.parametrize(("target", "overlap"), [(200, 200), (200, 300), (3, 2)])
def test_overlap_not_smaller_than_target_is_rejected(target, overlap):
    with pytest.raises(ValueError, match="overlap_tokens"):
        parse_book_text(
            TEXT, source="s", title="t", url="", target_tokens=target, overlap_tokens=overlap
        )


def test_valid_overlap_still_chunks():
    docs = parse_book_text(
        TEXT, source="s", title="t", url="", target_tokens=200, overlap_tokens=100
    )
    assert 1 < len(docs) < 100


def test_cli_rejects_overlap_as_usage_error(tmp_path):
    book = tmp_path / "book.md"
    book.write_text(TEXT)
    result = CliRunner().invoke(
        main,
        [
            "--db",
            str(tmp_path / "w.db"),
            "ingest",
            "--file",
            str(book),
            "--source",
            "s",
            "--title",
            "t",
            "--target-tokens",
            "200",
            "--overlap-tokens",
            "200",
        ],
    )
    assert result.exit_code == 2
    assert "--overlap-tokens" in result.output
    assert "must be smaller than target_tokens" in result.output
