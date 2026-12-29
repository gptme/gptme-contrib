"""Which changed Click decorators add CLI surface (gptme_review.click_surface)."""

from __future__ import annotations

import ast
from typing import Any

import pytest
from gptme_review.click_surface import adds_click_surface


def _patch(*lines: str) -> str:
    return "\n".join(["@@ -1,9 +1,9 @@", *lines])


@pytest.mark.parametrize(
    "lines",
    [
        ['-@click.command("stats")', '+@click.command("stats", help="a")'],
        ['-@click.option("--days", help="a")', '+@click.option("--days", help="b")'],
        # one line reformatted to several
        [
            '-@click.option("-d", "--days", type=int)',
            "+@click.option(",
            '+    "-d",',
            '+    "--days",',
            "+    type=int,",
            '+    help="Days (0 = all)",',
            "+)",
        ],
        # the changed first line, with the rest of the call as context
        ["-@click.option(  # old", "+@click.option(", '     "--days",', " )"],
        # an alias or a whole option taken away
        ['-@click.option("-d", "--days")', '+@click.option("--days")'],
        ['-@click.option("--a")', '-@click.option("--b")', '+@click.option("--b")'],
        # no name in the call: the function names the command
        [
            "-@click.command()",
            '+@click.command(help="a")',
            ' @click.option("--fix")',
            " def main(fix):",
        ],
        ['-@click.option("--gone")', " def main():"],
        ["+    x = 1"],
        # a change inside a multiline decorator that keeps its names
        [
            " @click.option(",
            '-    "--days", type=int,',
            '+    "--days", type=str,',
            " )",
        ],
        # one changed argument spread over several lines (a reformat)
        [
            " @click.option(",
            '-    "--days", type=int,',
            '+    "--days",',
            "+    type=int,",
            " )",
        ],
        # an environment variable that was there before
        [
            '-@click.option("--days", envvar="DAYS")',
            '+@click.option("--days", envvar="DAYS", help="b")',
        ],
        # an alias taken out of a multiline decorator
        [" @click.option(", '     "--days",', '-    "-d",', " )"],
        # a change outside the decorator that follows one
        [' @click.command("run")', "-def main():", "+def main(x):"],
        # a keyword added to, or taken from, an option whose first line is unchanged
        [" @click.option(", '     "--days",', "+    show_default=True,", " )"],
        [" @click.option(", '     "--days",', "-    show_default=True,", " )"],
        # the same, where the hunk ends before the call does
        [
            " @click.option(",
            '     "--days",',
            "+    show_default=True,",
            "     type=int,",
            '     help="Days (0 = all)",',
        ],
        # a change in the body below a complete decorator
        [" @click.command()", " def cmd():", "-    x = 1", "+    y = 2"],
        # the signature changes under a nameless command, its name doesn't
        [" @click.command()", "-def a():", "+def a(x):"],
        # the function is renamed under a command that has its own name
        [' @click.command("run")', ' @click.option("--x")', "-def a(x):", "+def b(x):"],
        # the same with an option that can't be read
        [
            ' @click.command("run")',
            " @click.option(*OPTS)",
            "-def a(x):",
            "+def b(x):",
        ],
        # the signature changes under a decorator that can't be read
        [" @click.option(*OPTS)", "-def a(x):", "+def a(x, y):"],
        # how an existing option behaves is not surface: these pass by design
        ['-@click.option("--days")', '+@click.option("--days", is_flag=True)'],
        [
            '-@click.option("--days", default=1)',
            '+@click.option("--days", default=2)',
        ],
        [
            '-@click.option("--by", type=click.Choice(["day"]))',
            '+@click.option("--by", type=click.Choice(["day", "week"]))',
        ],
        # a comment inside a decorator, or a decorator commented out
        [" @click.option(", '+    # like @click.option("-d")', '     "--days",', " )"],
        ['-@click.option("--a")', '+# @click.option("--a")'],
        # a bare decorator is the same as an empty call
        ["-@click.command()", "+@click.command", " def stats():"],
        # a docstring added below an edited option
        [
            '-@click.option("--json", help="a")',
            '+@click.option("--json", help="b")',
            " def run(json):",
            '+    """Run."""',
        ],
        # a function with a long docstring added above it (gptme/gptme#7596)
        [
            "+def parse(value):",
            '+    """Convert a value.',
            "+",
            "+    Lists are JSON.",
            '+    """',
            "+    return value",
            "+",
            ' @click.command("call")',
            " @click.option(",
            '     "--arg",',
            '-    help="a",',
            '+    help="b",',
            " )",
        ],
        # an apostrophe inside that docstring is no quote edit either
        [
            "+def parse(value):",
            '+    """Convert the user\'s value.',
            "+",
            "+    Lists are JSON.",
            '+    """',
            "+    return value",
            "+",
            ' @click.command("call")',
            " @click.option(",
            '     "--arg",',
            '-    help="a",',
            '+    help="b",',
            " )",
        ],
        # a docstring made longer above it
        [
            " def a():",
            '-    """Run."""',
            '+    """Run.',
            "+",
            "+    Twice.",
            '+    """',
            "     pass",
            '-@click.option("--json", help="a")',
            '+@click.option("--json", help="b")',
        ],
        # the same class as before
        [
            '-@click.command("stats", cls=X)',
            '+@click.command("stats", cls=X, help="a")',
        ],
    ],
)
def test_an_edited_or_removed_decorator_is_not_new(lines: list[str]) -> None:
    assert not adds_click_surface(_patch(*lines))


@pytest.mark.parametrize(
    "lines",
    [
        ['+@click.option("--no-verify", is_flag=True)'],
        ['-@click.command("stats")', '+@click.command("usage")'],
        ['-@click.option("--days")', '+@click.option("--weeks")'],
        ['-@click.option("--days")', '+@click.option("-d", "--days")'],
        ['-@click.option("--color")', '+@click.option("--color/--no-color")'],
        # commented out before, so it was no surface
        ['-# @click.option("--secret")', '+@click.option("--secret")'],
        ['-    #@click.command("deploy")', '+    @click.command("deploy")'],
        # the same with a string around it
        [
            '-"""',
            '-@click.option("--secret")',
            '-"""',
            '+@click.option("--secret")',
            ' @click.command("run")',
            " def run(secret):",
        ],
        # another string in the hunk doesn't make up for it
        [
            '-"""',
            '-@click.option("--json", help="a")',
            '-"""',
            '+@click.option("--json", help="b")',
            " def run(json):",
            '+    """Run."""',
        ],
        # a string that began in an earlier run of changed lines is gone
        [
            '-"""',
            " x = 1",
            '-@click.option("--json", help="a")',
            '+@click.option("--json", help="b")',
            " x = 2",
            '-"""',
        ],
        [
            "-'''\"\"\"",
            " x = 1",
            '-@click.option("--json", help="a")',
            '+@click.option("--json", help="b")',
        ],
        # a line whose own triple quotes are text in a literal still opens a string
        [
            '-s = \'"""\' + """',
            " x = 1",
            '-@click.option("--secret", help="a")',
            '+@click.option("--secret", help="b")',
            " y = 2",
            '-"""',
        ],
        # the string began above the hunk and ends below the decorator
        [
            " x = 1",
            '-@click.option("--secret", help="a")',
            '+@click.option("--secret", help="b")',
            " def run(secret):",
            "     pass",
            '-"""',
        ],
        # a quote in a comment is not a string end
        [
            '-# """',
            '-"""',
            " x = 1",
            '-@click.option("--secret", help="a")',
            '+@click.option("--secret", help="b")',
            " y = 2",
            '-"""',
        ],
        # one kind of quotes may be text inside the other
        [
            "-'''",
            '-"""',
            "-'''",
            '-"""',
            " x = 1",
            '-@click.option("--json", help="a")',
            '+@click.option("--json", help="b")',
        ],
        # one removal accounts for one addition
        ['-@click.option("--json")', '+@click.option("--json")']
        + ['+@click.option("--json")'],
        # moved to another command
        [
            '-@click.option("--json")',
            " def a(): ...",
            '+@click.option("--json")',
            " def b(json): ...",
        ],
        # a hidden option shown to users
        [
            '-@click.option("--debug", hidden=True)',
            '+@click.option("--debug")',
        ],
        # a command is not an option
        ['-@click.option("stats")', '+@click.command("stats")'],
        # the function that names the command is renamed, or not in the hunk
        ["-@click.command()", "-def a():", "+@click.command()", "+def b():"],
        ["-@click.command()", '+@click.command(help="a")'],
        # the same rename with the decorator lines unchanged
        [" @click.command()", "-def a():", "+def b():"],
        [" @click.command()", ' @click.option("--x")', "-def a(x):", "+def b(x):"],
        # the command decorator is above the hunk, so it may be nameless
        [' @click.option("--x")', "-def a(x):", "+def b(x):"],
        # the same where the decorator left in the hunk can't be read
        [' @click.option("--x", **COMMON)', "-def a(x):", "+def b(x):"],
        [" @click.option(*OPTS)", "-def a(x):", "+def b(x):"],
        [" @click.command(**KW)", "-def a(x):", "+def b(x):"],
        # the name can't be read
        ["-@click.option(NAME)", "+@click.option(NAME, is_flag=True)"],
        ['-@click.option("--a", *X)', '+@click.option("--a", *Y)'],
        ["-@click.option(", "+@click.option(  # x"],
        # a rename inside a multiline decorator, whose @click. line is context
        [
            " @click.option(",
            '-    "--days",',
            '+    "--weeks",',
            "     type=int,",
            " )",
        ],
        # a new alias inside a multiline decorator
        [" @click.option(", '     "--days",', '+    "-d",', " )"],
        # a parenthesis in a string or a comment does not end the call
        [
            " @click.option(",
            '     "--days",  # was :)',
            '     help="smile :)",',
            "+    hidden=False,",
            " )",
        ],
        [" @click.option(", "     # :)", '+    "-d",', '     "--days",', " )"],
        # an option moved to another command in one run of changed lines
        [
            '-@click.option("--json")',
            "-def a(json):",
            "+def a():",
            "+    pass",
            '+@click.option("--json")',
            "+def b(json):",
        ],
        # a new alias, where the hunk ends before the call does
        [" @click.option(", '+    "-d",', '     "--days",', "     type=int,"],
        # the scan passes a decorator that closed before the changed line
        [
            " @click.option(",
            '     "--days",',
            '     @click.option("--x")',
            '+    "-d",',
            " )",
        ],
        # the multiline decorator itself is replaced around a changed argument
        [
            "-@click.option(",
            '-    "--days",',
            "+@click.option(",
            '+    "--weeks",',
            " )",
        ],
        # keywords that add an option, an alias or a variable under the same name
        ['-@click.command("stats")', '+@click.command("stats", params=[DAYS])'],
        [
            '-@click.command("stats")',
            '+@click.command("stats", context_settings={"help_option_names": ["-h"]})',
        ],
        [" @click.option(", '     "--days",', '+    envvar="GPTME_DAYS",', " )"],
        ['-@click.command("s")', '+@click.command("s", aliases=["st"])'],
        # a class can add parameters (gptme/gptme#7093)
        ['-@click.command("stats")', '+@click.command("stats", cls=X)'],
        ['-@click.command("stats")', '+@click.command("stats", X)'],
        ['-@click.option("--days")', '+@click.option("--days", cls=X)'],
        # a bare decorator is named by its function
        ['-@click.command("stats")', "+@click.command", " def cmd_stats():"],
        ["+@click.command", "+def cmd_stats():"],
        [" @click.command", "-def a():", "+def b():"],
        ['-@click.command("stats")', '+@click.command ("usage")'],
        # --help itself
        [
            '-@click.command("stats", add_help_option=False)',
            '+@click.command("stats", add_help_option=True)',
        ],
        # a new name on a line whose comment mentions a decorator
        [
            " @click.option(",
            '     "--days",',
            '+    "--secret",  # like @click.option(',
            " )",
        ],
        # another decorator named in a string
        [
            '-@click.option("--days", help="@click.command(")',
            '+@click.option("--days", "--secret", help="@click.command(")',
        ],
        # a named command put on another function
        [
            '-@click.command("stats")',
            "-def a():",
            "-    pass",
            '+@click.command("stats")',
            ' @click.option("--x")',
            " def b(x):",
        ],
        # the decorator's result is called, so the names are not its own
        ['-@click.option("--a")', '+@click.option("--a")(more)'],
        # git doesn't end a line at a form feed
        [
            '-@click.option("--days",',
            '+@click.option("--days",\x0c "--secret",',
            '     help="a")',
        ],
    ],
)
def test_new_renamed_moved_or_unreadable_is_new(lines: list[str]) -> None:
    assert adds_click_surface(_patch(*lines))


@pytest.mark.parametrize("quote", ['"""', "'''"])
@pytest.mark.parametrize("sign", ["+", "-"])
@pytest.mark.parametrize(
    "context_kind", ["other-quote", "comment", "literal", "escape"]
)
def test_context_quotes_between_changed_runs_are_not_ignored(
    quote: str, sign: str, context_kind: str
) -> None:
    other = "'''" if quote == '"""' else '"""'
    context = {
        "other-quote": other,
        "comment": f"# {quote}",
        "literal": f"s = {other[0]}{quote}{other[0]} + {quote}",
        "escape": f"\\{quote}",
    }[context_kind]
    # Use the review's hunk through the public patch classifier, including the
    # unchanged line between the two runs that move string boundaries.
    closing_sign = (
        sign if context_kind == "other-quote" else ("-" if sign == "+" else "+")
    )
    patch = _patch(
        sign + quote,
        " " + context,
        closing_sign + quote,
        " x = 1",
        '-@click.option("--secret", help="a")',
        '+@click.option("--secret", help="b")',
    )
    assert adds_click_surface(patch)


def test_context_quotes_alone_do_not_make_a_help_edit_new() -> None:
    patch = _patch(
        " # \"\"\" and ''' are examples",
        '-@click.option("--days", help="a")',
        '+@click.option("--days", help="b")',
    )
    assert not adds_click_surface(patch)


@pytest.mark.parametrize(
    "lines",
    [
        # Deleting the quotes around a commented-out command makes it live; the
        # command itself is only context.
        [" x = 1", '-"""', ' @click.command("stats")', " def stats(): pass", '-"""'],
        # The same with a co-edited option before or after the quote runs.
        [
            '-@click.option("--days", help="a")',
            '+@click.option("--days", help="b")',
            " def days(): pass",
            '-"""',
            ' @click.command("hidden")',
            " def hidden(): pass",
            '-"""',
        ],
        [
            '-"""',
            ' @click.option("--secret", help="a")',
            " def hidden(): pass",
            '-"""',
            " x = 1",
            '-@click.option("--days", help="a")',
            '+@click.option("--days", help="b")',
        ],
        # A hunk that cuts a string off at its end moved one whose mate is outside.
        ['-"""', ' @click.option("--secret", help="a")', " def hidden(): pass"],
        # Single quotes work the same way.
        ["-'''", ' @click.command("stats")', " def stats(): pass", "-'''"],
        # Even triple-quote counts on unclear changed lines can still unquote a command.
        [
            '-s = \'"""\' + """',
            ' @click.command("stats")',
            " def stats(): pass",
            '-""" + \'"""\'',
        ],
        # Both quote kinds on a changed line can also open/close with even total count.
        [
            "-\"\"\" '''",
            ' @click.command("stats")',
            " def stats(): pass",
            "-\"\"\" '''",
        ],
    ],
)
def test_unquoting_a_context_decorator_is_new(lines: list[str]) -> None:
    assert adds_click_surface(_patch(*lines))


def test_unquoting_text_with_no_decorator_in_it_is_not_new() -> None:
    patch = _patch(
        '-"""',
        " text",
        '-"""',
        " def stats(): pass",
    )
    assert not adds_click_surface(patch)


def test_a_docstring_added_near_a_decorator_in_a_mixed_quote_hunk_is_not_new() -> None:
    # Both quote kinds in the hunk make its quotes unclear, but no string moved.
    patch = _patch(
        " # \"\"\" and ''' are examples",
        ' @click.option("--x")',
        " def f(x):",
        '+    """Doc."""',
    )
    assert not adds_click_surface(patch)


@pytest.mark.parametrize(
    "lines",
    [
        # A triple-quoted value that opens and closes on its own line.
        [
            ' @click.command("run")',
            " def run():",
            '-    x = {"k": 1}',
            '+    x = {"k": """v"""}',
        ],
        # Text in a docstring that would look like a string or a comment in code.
        [
            '-    """Don\'t run."""',
            '+    """See #12."""',
            " ",
            ' @click.command("run")',
            " def run(): pass",
        ],
        # The same when the hunk begins inside a string.
        [
            " It doesn't matter.",
            ' """',
            "-X = 1",
            '+X = """v"""',
            ' @click.command("run")',
            " def run(): pass",
        ],
    ],
)
def test_strings_that_end_before_a_context_decorator_expose_nothing(
    lines: list[str],
) -> None:
    assert not adds_click_surface(_patch(*lines))


def test_moving_the_end_of_a_string_that_began_above_exposes_a_decorator() -> None:
    patch = _patch(
        " It doesn't matter.",
        '+"""',
        ' @click.command("run")',
        " def run(): pass",
        '-"""',
    )
    assert adds_click_surface(patch)


def test_every_possible_start_of_the_hunk_is_tried() -> None:
    # Read as code, the first line opens a string that hides the change. The hunk
    # really begins inside a double-quoted one, which now ends above the command.
    patch = _patch(
        " '''",
        '+"""',
        ' @click.command("run")',
        " def run(): pass",
        '-"""',
    )
    assert adds_click_surface(patch)


def test_hunks_are_separate() -> None:
    patch = _patch('-@click.option("--a")') + "\n" + _patch('+@click.option("--a")')
    assert adds_click_surface(patch)


@pytest.mark.parametrize("patch", [None, ""])
def test_no_patch_adds_nothing(patch: str | None) -> None:
    assert not adds_click_surface(patch)


def test_unrelated_command_below_does_not_mask_renamed_function() -> None:
    patch = (
        "@@ -1,7 +1,7 @@\n"
        ' @click.option("--x")\n'
        "-def a(x):\n"
        "+def b(x):\n"
        "     pass\n"
        " \n"
        ' @click.command("other")\n'
        " def other():\n"
    )
    assert adds_click_surface(patch)


@pytest.mark.parametrize("error", [RecursionError, MemoryError])
def test_a_decorator_the_parser_fails_on_is_new(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr("gptme_review.click_surface._parse", fail)
    assert adds_click_surface(_patch('-@click.option("--a")', '+@click.option("--a")'))


def test_deeply_nested_decorator_is_new() -> None:
    deep = "-" * 200_000 + "1"
    patch = _patch('-@click.option("--a")', f'+@click.option("--a", default={deep})')
    assert adds_click_surface(patch)


def test_a_call_too_long_to_read_is_new() -> None:
    long = [" @click.option(", '     "--days",', *["     # note"] * 100]
    assert adds_click_surface(_patch(*long, "+    show_default=True,", " )"))


def test_unclosed_calls_are_not_parsed_to_the_end_of_the_hunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    parse = ast.parse

    def count(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return parse(*args, **kwargs)

    monkeypatch.setattr("gptme_review.click_surface.ast.parse", count)
    prose = [' @click.option("--x" is prose'] * 5
    assert adds_click_surface(_patch(*prose, *["+    x = 1"] * 1000))
    assert calls < 1000  # one parse per line of the hunk and decorator: 10,000
