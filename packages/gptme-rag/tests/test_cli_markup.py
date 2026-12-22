"""Document text, paths and errors must not be parsed as Rich markup."""

import logging
from io import StringIO
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from rich.console import Console

from gptme_rag import cli as cli_module
from gptme_rag.cli import SearchOutputFormatter
from gptme_rag.indexing.document import Document


def _formatter(raw: bool = False) -> tuple[SearchOutputFormatter, StringIO]:
    out = StringIO()
    return SearchOutputFormatter(Console(file=out, width=200), raw=raw), out


@pytest.mark.parametrize(
    "content",
    [
        "closing [/usr] tag",
        "keep [bold]this[/bold] literal",
        "keep :smile: literal",
        "\tindented\tcolumn",
        "word " * 25 + "end",
        "x" * 120,
    ],
)
def test_raw_content_is_printed_verbatim(content: str) -> None:
    out = StringIO()
    formatter = SearchOutputFormatter(Console(file=out, width=80), raw=True)
    formatter.print_content(content, Document(content=content, metadata={}, doc_id="1"))
    assert out.getvalue() == content + "\n"


def test_source_path_brackets_are_kept() -> None:
    formatter, out = _formatter()
    formatter.print_document_header(0, "app/[id]/page.tsx")
    assert "1. app/[id]/page.tsx" in out.getvalue()


@pytest.mark.parametrize(
    "error_msg",
    ["cannot read [/data/notes]", "cannot read ./notes:fire:"],
)
def test_index_error_with_brackets_is_reported(error_msg: str, tmp_path, monkeypatch) -> None:
    def fail(*args, **kwargs):
        raise RuntimeError(error_msg)

    out = StringIO()
    monkeypatch.setattr(cli_module, "Indexer", fail)
    monkeypatch.setattr(cli_module, "console", Console(file=out, width=200))

    result = CliRunner().invoke(
        cli_module.cli, ["index", str(tmp_path), "--persist-dir", str(tmp_path / "db")]
    )

    assert result.exit_code == 1
    assert error_msg in out.getvalue()


@pytest.mark.parametrize("name", ["x[/y]", "app/[id]", "notes:fire:"])
@pytest.mark.parametrize(
    ("command", "message"),
    [("index", "Processing directory: "), ("watch", "Performing initial indexing of ")],
)
def test_directory_brackets_are_kept(
    command: str, message: str, name: str, tmp_path, monkeypatch
) -> None:
    out = StringIO()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TERM", "xterm")  # a dumb terminal never draws the status
    (tmp_path / name).mkdir(parents=True)
    monkeypatch.setattr(cli_module, "Indexer", MagicMock())
    # Ctrl+C as soon as the watcher starts
    watcher = MagicMock()
    watcher.return_value.__enter__.side_effect = KeyboardInterrupt
    monkeypatch.setattr(cli_module, "FileWatcher", watcher)
    monkeypatch.setattr(
        cli_module, "console", Console(file=out, width=200, force_terminal=True, color_system=None)
    )

    result = CliRunner().invoke(cli_module.cli, [command, name, "--persist-dir", "db"])

    assert result.exit_code == 0, result.exception
    assert message + name in out.getvalue()


def test_search_captured_warning_keeps_emoji_literal(tmp_path, monkeypatch) -> None:
    warning_msg = "persist dir ./notes:fire: uses mismatched model"

    def warn_and_return_empty(*args, **kwargs):
        logging.getLogger("gptme_rag").warning(warning_msg)
        indexer = MagicMock()
        indexer.search.return_value = ([], [], None)
        return indexer

    out = StringIO()
    monkeypatch.setattr(cli_module, "Indexer", warn_and_return_empty)
    monkeypatch.setattr(cli_module, "console", Console(file=out, width=200))

    result = CliRunner().invoke(
        cli_module.cli, ["search", "query", "--persist-dir", str(tmp_path / "db")]
    )

    assert result.exit_code == 0, result.exception
    assert warning_msg in out.getvalue()
