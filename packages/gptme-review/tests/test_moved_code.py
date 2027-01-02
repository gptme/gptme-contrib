"""Which new gptme/cli files only hold moved code (gptme_review.moved_code)."""

from __future__ import annotations

from typing import Any

import pytest
from gptme_review.moved_code import is_moved_cli_code

NEW = "gptme/cli/logdir.py"
HEADER = [
    '"""Find the folder a conversation is kept in."""',
    "",
    "from __future__ import annotations",
    "",
    "import logging",
    "from typing import TYPE_CHECKING",
    "",
    "if TYPE_CHECKING:",
    "    from pathlib import Path",
    "",
    "logger = logging.getLogger(__name__)",
    "",
    "",
]
HINT = [
    "def _format_resume_hint(name: str) -> str:",
    '    """Shown at exit."""',
    "",
    '    return f"gptme --name {shlex.quote(name)}"',
]
CACHED = ["@lru_cache", "def get_logdir(name: str) -> str:", "    return name"]


def _added(lines: list[str], **changes: Any) -> dict[str, Any]:
    patch = "\n".join([f"@@ -0,0 +1,{len(lines)} @@", *("+" + x for x in lines)])
    entry = {"path": NEW, "status": "added", "additions": len(lines), "patch": patch}
    return {**entry, **changes}


def _source(
    *lines: str, path: str = "gptme/cli/main.py", status: str = "modified"
) -> dict[str, Any]:
    patch = "\n".join(["@@ -1887,101 +1895,3 @@", *lines])
    return {"path": path, "status": status, "additions": 0, "patch": patch}


def _removed(*blocks: list[str]) -> list[str]:
    return ["-" + line for block in blocks for line in block]


def test_moved_functions_with_a_new_header() -> None:
    """The shape of gptme/gptme#8336, in another order than before."""
    shapes = [
        _added([*HEADER, *CACHED, "", "", "# Exit", *HINT]),
        _source(" x = 1", *_removed(HINT, [""], CACHED)),
    ]
    assert is_moved_cli_code(NEW, shapes)


def test_a_blank_line_git_shows_as_unchanged_does_not_split_a_block() -> None:
    lines = _removed(HINT)
    lines[2] = " "
    assert is_moved_cli_code(NEW, [_added(HINT), _source(*lines)])


def test_a_split_up_deleted_file_counts_as_the_source() -> None:
    source = _source(*_removed(HINT), path="gptme/cli/old.py", status="removed")
    assert is_moved_cli_code(NEW, [_added(HINT), source])


@pytest.mark.parametrize(
    "extra",
    [
        ["def new() -> None: ..."],
        ["main.add_command(get_logdir)"],
        ["import os; os.abort()"],
        ["if TYPE_CHECKING:", "    import a", "else:", "    run()"],
        HINT,  # a second copy
    ],
)
def test_anything_new_beside_the_moved_code(extra: list[str]) -> None:
    shapes = [_added([*HEADER, *HINT, *extra]), _source(*_removed(HINT))]
    assert not is_moved_cli_code(NEW, shapes)


@pytest.mark.parametrize(
    "lines",
    [
        [*HINT[:3], '    return f"gptme -n {name}"'],  # edited on the way
        ["@main.command()", *HINT],  # a decorator that was not there
        HEADER,  # holds no moved code at all
        ["def broken(:"],
    ],
)
def test_a_file_that_is_not_the_moved_code(lines: list[str]) -> None:
    assert not is_moved_cli_code(NEW, [_added(lines), _source(*_removed(HINT))])


def test_lines_from_two_places_are_not_one_block() -> None:
    lines = _removed(HINT)
    lines.insert(1, " unchanged = 1")
    assert not is_moved_cli_code(NEW, [_added(HINT), _source(*lines)])


def test_code_from_outside_the_cli_is_new_there() -> None:
    source = _source(*_removed(HINT), path="gptme/util/names.py")
    assert not is_moved_cli_code(NEW, [_added(HINT), source])


@pytest.mark.parametrize("changes", [{"patch": None}, {"additions": 99}])
def test_a_file_that_was_not_read_in_full(changes: dict[str, Any]) -> None:
    shapes = [_added(HINT, **changes), _source(*_removed(HINT))]
    assert not is_moved_cli_code(NEW, shapes)


def test_a_carriage_return_cannot_shift_the_line_numbers() -> None:
    """Python ends a line at a lone one, a patch does not."""
    lines = ['"""Text.' + "\r" * 9 + '"""', "@main.command()", "def new(): ..."]
    assert not is_moved_cli_code(NEW, [_added(lines), _source(*_removed(HINT))])


TEXT = ["def text() -> str:", '    return """one', "", 'two"""']
TEXT_NO_BLANK = ["def text() -> str:", '    return """one', 'two"""']


def test_a_blank_line_inside_a_string_is_part_of_the_code() -> None:
    """A blank line dropped from, or added to, a string changes what it returns."""
    assert is_moved_cli_code(NEW, [_added(TEXT), _source(*_removed(TEXT))])
    assert not is_moved_cli_code(NEW, [_added(TEXT_NO_BLANK), _source(*_removed(TEXT))])
    assert not is_moved_cli_code(NEW, [_added(TEXT), _source(*_removed(TEXT_NO_BLANK))])


def test_a_blank_line_git_shows_inside_a_string_is_still_part_of_it() -> None:
    """An unchanged blank line is visible as context, so it still has to match."""
    lines = _removed(TEXT)
    lines[2] = " "
    assert is_moved_cli_code(NEW, [_added(TEXT), _source(*lines)])
    assert not is_moved_cli_code(NEW, [_added(TEXT_NO_BLANK), _source(*lines)])


def test_code_inside_a_removed_string_is_not_code_that_moved() -> None:
    """A docstring example shown in main.py is not the function it looks like."""
    inside = _source(' EXAMPLE = """', *_removed(HINT), ' """')
    whole = _source(*_removed(['EXAMPLE = """', *HINT, '"""']))
    prose = _source(
        " This is an example of a helper.",
        *_removed(HINT),
        " It returns a shell command.",
    )
    further = _source(
        ' EXAMPLE = """',
        " prose before the sample",
        *_removed(HINT),
        " prose after the sample",
        ' """',
    )
    assert not is_moved_cli_code(NEW, [_added(HINT), inside])
    assert not is_moved_cli_code(NEW, [_added(HINT), whole])
    assert not is_moved_cli_code(NEW, [_added(HINT), prose])
    assert not is_moved_cli_code(NEW, [_added(HINT), further])


def test_the_tail_of_the_function_above_does_not_hide_a_move() -> None:
    """gptme#8336's hunk starts at the indented end of goodbye_handler."""
    lines = [
        "                print_exit_stats()",
        "            except Exception:",
        '                """Done."""',
        *_removed(HINT),
    ]
    assert is_moved_cli_code(NEW, [_added(HINT), _source(*lines)])


def test_an_open_quote_above_the_cut_hides_what_follows() -> None:
    """Dropping the indented lines must not drop a string those lines opened."""
    lines = ['     notes = """', *_removed(HINT), " x = 1"]
    assert not is_moved_cli_code(NEW, [_added(HINT), _source(*lines)])


def test_the_next_function_s_unfinished_docstring_does_not_hide_the_move() -> None:
    """Three lines of context can end inside the next function's docstring."""
    for tail in (
        [" def next_helper():", '     """Explain', "     more"],
        [" def next_helper():", '     """', "     Explain more"],
    ):
        lines = [*_removed(HINT), *tail]
        assert is_moved_cli_code(NEW, [_added(HINT), _source(*lines)])


def test_a_comment_mentioning_quotes_does_not_hide_the_move() -> None:
    lines = ['     # Match """ delimiters', *_removed(HINT)]
    assert is_moved_cli_code(NEW, [_added(HINT), _source(*lines)])


def test_prose_or_a_closing_quote_after_the_cut_is_kept() -> None:
    """Those lines are what show the cut was not a statement of its own."""
    prose = _source(*_removed(HINT), " It returns a shell command.")
    closer = _source(" x = 1", " y = 2", " z = 3", *_removed(HINT), ' """')
    assert not is_moved_cli_code(NEW, [_added(HINT), prose])
    assert not is_moved_cli_code(NEW, [_added(HINT), closer])


def test_blank_lines_around_a_cut_carry_no_lexical_state() -> None:
    """Three blanks on each side leave the quotes outside the hunk."""
    lines = [" ", " ", " ", *_removed(HINT), " ", " ", " "]
    assert not is_moved_cli_code(NEW, [_added(HINT), _source(*lines)])


def test_a_column_zero_comment_above_the_cut_does_not_hide_the_move() -> None:
    lines = [" # explanation", "     return value", " ", *_removed(HINT)]
    assert is_moved_cli_code(NEW, [_added(HINT), _source(*lines)])


def test_a_wrapped_signature_after_the_cut_does_not_hide_the_move() -> None:
    lines = [
        *_removed(HINT),
        " def next_helper(",
        "     name: str,",
        " ) -> None:",
    ]
    assert is_moved_cli_code(NEW, [_added(HINT), _source(*lines)])


def test_a_slice_of_a_bigger_removed_statement_is_not_a_move() -> None:
    body = _removed(["def outer() -> None:", "    x = 1", "    return None"])
    assert not is_moved_cli_code(NEW, [_added(["x = 1"]), _source(*body)])
