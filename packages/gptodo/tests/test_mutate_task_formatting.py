"""mutate_task must not rewrite what it did not change (gptme/gptme-contrib#2304 item 2)."""

from datetime import datetime
from pathlib import Path

import pytest
from gptodo.frontmatter_compat import frontmatter, loads as compat_loads, render_update
from gptodo.lifecycle import mutate_task

TASK = (
    "---\n"
    "state: todo\n"
    "# owner note: keep this\n"
    "created: 2026-01-01T00:00:00+00:00\n"
    "priority: low\n"
    "next_action: 'A long quoted value that wraps\n"
    "  onto a second line'\n"
    "tags:\n"
    "- infra\n"
    "- gptodo  # keep the inline comment\n"
    "---\n"
    "\n"
    "# Title\n"
    "\n"
    "Body line with trailing spaces   \n"
)


def _write(tmp_path: Path, text: str = TASK) -> Path:
    path = tmp_path / "task.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_metadata_change_keeps_order_comments_and_body(tmp_path: Path) -> None:
    path = _write(tmp_path)
    mutate_task(path, patch={"priority": "high"})
    assert path.read_text(encoding="utf-8") == TASK.replace("priority: low", "priority: high")


def test_added_key_is_appended_and_removed_key_dropped(tmp_path: Path) -> None:
    path = _write(tmp_path)
    mutate_task(path, patch={"next_action": None, "assigned_to": "bob"})
    text = path.read_text(encoding="utf-8")
    assert "next_action" not in text
    assert text.index("tags:") < text.index("assigned_to: bob")
    assert "# owner note: keep this" in text
    assert "- gptodo  # keep the inline comment" in text
    assert text.endswith("Body line with trailing spaces   \n")


def test_body_change_keeps_metadata_lines(tmp_path: Path) -> None:
    path = _write(tmp_path)
    mutate_task(path, prepare=lambda post: [("set_body", "", post.content + "\n\nMore.")])
    text = path.read_text(encoding="utf-8")
    head = TASK.split("---\n", 2)[1]
    assert text.startswith(f"---\n{head}---\n\n# Title")
    assert text.endswith("More.\n")
    assert frontmatter.loads(text).metadata == frontmatter.loads(TASK).metadata


def test_unparseable_layout_falls_back_to_ordered_dump() -> None:
    raw = '---\n"quoted key": 1\nstate: todo\n---\nbody\n'
    old = frontmatter.loads(raw)
    new = frontmatter.loads(raw)
    new.metadata["state"] = "active"
    text = render_update(raw, old, new)
    loaded = frontmatter.loads(text)
    assert list(loaded.metadata) == ["quoted key", "state"]
    assert loaded.metadata["state"] == "active"


def test_bool_and_int_are_not_treated_as_unchanged() -> None:
    raw = "---\nflag: 1\nstate: todo\n---\nbody\n"
    old = frontmatter.loads(raw)
    new = frontmatter.loads(raw)
    new.metadata["flag"] = True
    assert "flag: true" in render_update(raw, old, new)


def test_new_datetime_value_uses_iso_separator() -> None:
    raw = "---\nstate: todo\n---\nbody\n"
    old = frontmatter.loads(raw)
    new = frontmatter.loads(raw)
    new.metadata["waiting_since"] = datetime.fromisoformat("2026-11-25T04:00:00+00:00")
    assert "waiting_since: 2026-11-25T04:00:00+00:00" in render_update(raw, old, new)


HEAD = "---\nstate: todo\ncreated: 2026-01-01T00:00:00+00:00\n---"


@pytest.mark.parametrize(
    "body",
    [
        "\n    indented code\n\n- [ ] first step\n",
        "\n\t- [ ] first step\n",
        "\n\n\n# T\n\n- [ ] first step  \n\n\n",
        "\n# T\n- [ ] first step",
    ],
    ids=["indented-code", "tab-item", "trailing-blank-lines", "no-final-newline"],
)
def test_subtask_edit_changes_only_its_line(tmp_path: Path, body: str) -> None:
    path = _write(tmp_path, HEAD + body)
    mutate_task(path, [("set_subtask", "first step", "done")])
    assert path.read_text(encoding="utf-8") == HEAD + body.replace("[ ]", "[x]")


@pytest.mark.parametrize(
    ("body", "new"),
    [
        ("\n    indented code\n\nlast line   \n\n", "# New"),
        ("\n    indented code\n", "# New"),
        ("\n  - [ ] a\n  - [ ] b   \n", "- [ ] x\n- [ ] y"),
    ],
    ids=["shorter", "same-length", "same-length-list"],
)
def test_replaced_body_does_not_inherit_the_old_edges(tmp_path: Path, body: str, new: str) -> None:
    path = _write(tmp_path, HEAD + body)
    mutate_task(path, [("set_body", "", new)])
    assert path.read_text(encoding="utf-8") == HEAD + "\n\n" + new + "\n"


@pytest.mark.parametrize(
    "change", [("set", "priority", "high"), ("set_subtask", "first step", "done")]
)
def test_edit_keeps_crlf(tmp_path: Path, change: tuple[str, str, str]) -> None:
    raw = (HEAD + "\n\n- [ ] first step\n").replace("\n", "\r\n").encode()
    path = tmp_path / "task.md"
    path.write_bytes(raw)
    mutate_task(path, [change])
    written = path.read_bytes()
    assert written != raw
    assert written.count(b"\n") == written.count(b"\r\n") > 0


@pytest.mark.parametrize(
    "body",
    [
        "\n    indented code\n\n- [ ] first step\n",
        "\n\n\n# T\n\n- [ ] first step  \n\n\n",
    ],
    ids=["indented-code", "trailing-blank-lines"],
)
def test_fallback_loader_keeps_body_edges(body: str) -> None:
    # The fallback loader does not strip the body, unlike python-frontmatter.
    raw = HEAD + body
    old = compat_loads(raw)
    new = compat_loads(raw)
    new.content = old.content.replace("[ ]", "[x]")
    assert render_update(raw, old, new, in_place=True) == HEAD + body.replace("[ ]", "[x]")


@pytest.mark.parametrize(
    ("new", "expected"),
    [
        ("# New\n", "\n\n# New\n"),
        ("# New", "\n\n# New\n"),
        ("    code\n", "\n\n    code\n"),
        ("\n# New\n", "\n\n# New\n"),
        ("    indented code\n\nnew last\n", "\n    indented code\n\nnew last\n"),
        ("# New\n\nlast line\n", "\n\n# New\n\nlast line   \n\n"),
    ],
    ids=["newline", "no-newline", "indent", "leading-newline", "same-first", "same-last"],
)
def test_fallback_loader_replaced_body_keeps_its_own_edges(new: str, expected: str) -> None:
    raw = HEAD + "\n    indented code\n\nlast line   \n\n"
    post = compat_loads(raw)
    post.content = new
    assert render_update(raw, compat_loads(raw), post) == HEAD + expected


@pytest.mark.parametrize("loads", [frontmatter.loads, compat_loads], ids=["default", "fallback"])
def test_both_loaders_replace_a_body_alike(loads) -> None:
    raw = HEAD + "\n\n\n# Old\n\nlast line   \n\n"
    post = loads(raw)
    post.content = "\n# Old\n\nnew\n\nlast line\n"
    assert render_update(raw, loads(raw), post) == (HEAD + "\n\n\n# Old\n\nnew\n\nlast line   \n\n")


@pytest.mark.parametrize("loads", [frontmatter.loads, compat_loads], ids=["default", "fallback"])
def test_both_loaders_keep_the_indent_of_an_unchanged_first_line(loads) -> None:
    raw = HEAD + "\n    indented code\n\nlast line   \n\n"
    post = loads(raw)
    post.content = "    indented code\n\nnew last\n"
    assert render_update(raw, loads(raw), post) == HEAD + "\n    indented code\n\nnew last\n"


@pytest.mark.parametrize("loads", [frontmatter.loads, compat_loads], ids=["default", "fallback"])
def test_both_loaders_keep_the_indent_when_the_body_is_built_from_the_old_one(loads) -> None:
    raw = HEAD + "\n    indented code\n\nlast\n"
    post = loads(raw)
    post.content = post.content.rstrip() + "\n\nmore\n"
    assert render_update(raw, loads(raw), post) == HEAD + "\n    indented code\n\nlast\n\nmore\n"
