"""What someone sees who uses the command line for the first time, or mistypes it."""

import builtins
import logging

import pytest

pytest.importorskip("chromadb")

from click.testing import CliRunner

from gptme_rag import cli as cli_module
from gptme_rag._install import install_hint
from gptme_rag.indexing.document import Document
from gptme_rag.indexing.document_processor import DocumentProcessor


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(cli_module, "default_persist_dir", tmp_path / "index")

    def _run(*args, **kwargs):
        if args[0] in ("search", "clean", "mcp"):
            args = (*args, "--persist-dir", str(tmp_path / "index"))
        return CliRunner().invoke(cli_module.cli, list(args), **kwargs)

    return _run


def test_status_before_the_first_index_has_no_warning(run, caplog):
    with caplog.at_level(logging.WARNING):
        result = run("status")
    assert result.exit_code == 0, result.output
    assert "Total Documents: 0" in result.output
    assert not [r for r in caplog.records if "could not be opened" in r.getMessage()]


def test_search_in_an_empty_index_says_how_to_fill_it(run):
    result = run("search", "anything")
    assert result.exit_code == 0, result.output
    assert "The index is empty" in result.output


@pytest.mark.parametrize("n", ["0", "-3"])
def test_search_refuses_a_result_count_below_one(run, n):
    result = run("search", "anything", "-n", n)
    assert result.exit_code == 2
    assert "is not in the range" in result.output


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_search_with_broken_weights_fails(run, extra):
    result = run("search", "anything", "--weights", "{bad", *extra)
    assert "Invalid weights JSON" in result.output
    assert result.exit_code == 1


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (RuntimeError("model is missing"), "Error: model is missing\n"),
        (ValueError("the key is not set"), "Error: the key is not set\n"),
        (RuntimeError(), "Error: RuntimeError()\n"),
        (KeyError("documents"), "Error: KeyError('documents')\n"),
    ],
)
def test_a_failing_search_is_one_line(run, monkeypatch, caplog, error, shown):
    def broken(*args, **kwargs):
        raise error

    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(cli_module, "Indexer", broken)
    result = run("search", "anything")
    assert result.exit_code == 1
    assert result.output.endswith(shown)


def test_a_failing_search_keeps_its_traceback_when_debugging(run, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("model is missing")

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(cli_module, "Indexer", broken)
    assert isinstance(run("search", "anything").exception, RuntimeError)


def test_index_without_a_path_is_a_usage_error(run):
    result = run("index")
    assert result.exit_code == 2
    assert "Missing argument" in result.output


def test_clean_without_an_answer_deletes_nothing(run, tmp_path):
    (tmp_path / "index").mkdir()
    result = run("clean", input="")
    assert result.exit_code == 1
    assert "Aborted!" in result.output
    assert "Error clearing" not in result.output
    assert (tmp_path / "index").is_dir()


def test_mcp_without_its_extra_says_what_to_install(run, monkeypatch):
    real_import = builtins.__import__

    def no_mcp(name, *args, **kwargs):
        if name.split(".")[0] == "mcp":
            raise ModuleNotFoundError("No module named 'mcp'", name="mcp")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_mcp)
    result = run("mcp")
    assert result.exit_code == 1
    assert install_hint("mcp") in result.output


def test_mcp_help_names_the_same_command(run):
    assert install_hint("mcp") in run("mcp", "--help").output


def test_a_file_that_is_not_utf8_is_named(tmp_path, caplog):
    path = tmp_path / "menu.txt"
    path.write_bytes("café menu\n".encode("latin-1"))
    with caplog.at_level(logging.WARNING):
        [doc] = Document.from_file(path, DocumentProcessor())
    assert doc.content == ""
    assert f"Skipping {path}: not UTF-8 text" in caplog.text
