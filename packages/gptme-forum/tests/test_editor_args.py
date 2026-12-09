"""$EDITOR values with arguments (gptme/gptme-contrib#2995)."""

import click
import pytest
from gptme_forum import cli


def test_edit_body_editor_with_args(tmp_path, monkeypatch):
    ed = tmp_path / "ed.sh"
    ed.write_text('#!/bin/sh\nshift\necho "hello body" >> "$1"\n')
    ed.chmod(0o755)
    monkeypatch.setenv("EDITOR", f"{ed} --wait")
    assert "hello body" in cli._edit_body("# T\n\n")


def test_edit_body_editor_path_with_space(tmp_path, monkeypatch):
    d = tmp_path / "my editors"
    d.mkdir()
    ed = d / "ed.sh"
    ed.write_text('#!/bin/sh\necho "spaced body" >> "$1"\n')
    ed.chmod(0o755)
    monkeypatch.setenv("EDITOR", f"'{ed}'")
    assert "spaced body" in cli._edit_body("# T\n\n")


def test_edit_body_missing_editor_is_clean_error(monkeypatch):
    monkeypatch.setenv("EDITOR", "definitely-not-an-editor-2995 --wait")
    with pytest.raises(click.ClickException, match="definitely-not-an-editor-2995"):
        cli._edit_body("# T\n\n")
