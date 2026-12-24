"""Completion validates the projected checklist before any batch writes."""

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.frontmatter_compat import frontmatter


def make_tasks(tmp_path, monkeypatch, bodies, state="active", extra=""):
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HOOK_TASK_DONE", raising=False)
    paths = []
    for name, body in bodies.items():
        path = tasks_dir / f"{name}.md"
        path.write_text(
            f"---\nstate: {state}\ncreated: 2026-01-01T00:00:00+00:00\n"
            f"{extra}---\n# {name}\n\n{body}\n"
        )
        paths.append(path)
    return paths


@pytest.mark.parametrize("force", [False, True])
def test_pending_completion_preserves_entire_batch(tmp_path, monkeypatch, force):
    paths = make_tasks(
        tmp_path, monkeypatch, {"first": "- [x] complete", "second": "- [ ] unfinished"}
    )
    before = [path.read_bytes() for path in paths]
    args = ["edit", "first", "second", "--set", "state", "done"]
    if force:
        args.append("--force")
    result = CliRunner().invoke(cli, args)
    assert result.exit_code != 0, result.output
    assert "second" in result.output
    assert "follow-up" in result.output
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize(
    "body",
    [
        "- [x] complete",
        "- [-] dropped (declined: replaced)",
        "- [ ] ~~dropped~~ (see tasks/replacement.md)",
        "- [x] ~~dropped~~ (gptme/gptme#7)",
        "- [x] Refer to - [ ] example\nProse about - [ ] another example",
        "```markdown\n- [ ] example\n```\n- [x] complete",
        "~~~~markdown\n```\n- [ ] example\n~~~\n~~~~\n- [x] complete",
    ],
)
def test_resolved_checklist_allows_completion(tmp_path, monkeypatch, body):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": body})
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output
    assert frontmatter.load(path)["state"] == "done"


def test_completion_uses_same_edit_checklist_changes(tmp_path, monkeypatch):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": "- [ ] remaining"})
    result = CliRunner().invoke(
        cli,
        ["edit", "task", "--set", "state", "done", "--set-subtask", "remaining", "done"],
    )
    assert result.exit_code == 0, result.output
    post = frontmatter.load(path)
    assert post["state"] == "done"
    assert "- [x] remaining" in post.content


def test_recurring_completion_rejects_pending_before_reset(tmp_path, monkeypatch):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": "- [ ] remaining"}, extra="recur: 7d\n")
    before = path.read_bytes()
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code != 0, result.output
    assert path.read_bytes() == before


def test_pending_override_is_explicit(tmp_path, monkeypatch):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": "- [ ] remaining"})
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done", "--allow-pending"])
    assert result.exit_code == 0, result.output
    assert "--allow-pending" in result.output
    assert frontmatter.load(path)["state"] == "done"


@pytest.mark.parametrize("state,target", [("done", "done"), ("active", "cancelled")])
def test_legacy_done_edits_and_cancellation_remain_valid(tmp_path, monkeypatch, state, target):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": "- [ ] remaining"}, state=state)
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", target])
    assert result.exit_code == 0, result.output
    assert frontmatter.load(path)["state"] == target


def test_completion_names_skipped_items(tmp_path, monkeypatch):
    (path,) = make_tasks(
        tmp_path,
        monkeypatch,
        {"task": "- [x] complete\n- [-] wire indexing (declined: replaced by scoping)"},
    )
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output
    assert frontmatter.load(path)["state"] == "done"
    assert "marking done with 1 skipped item(s)" in result.output
    assert "wire indexing" in result.output
    assert "no follow-up link" not in result.output


@pytest.mark.parametrize(
    ("title", "accounted"),
    [
        ("split auth (file as separate task)", False),
        ("split auth (needs its own task)", False),
        ("profile the slow path (deferred: not needed for this task)", False),
        ("profile the slow path (declined)", False),
        ("split auth (declined:)", False),
        ("split auth (declined:   )", False),
        ("split auth [decided against:]", False),
        ("replace CSS color #123456 (deferred: later)", False),
        ("split auth (follow-up issue #12)", False),
        ("split auth (filed as tasks/split-auth.md)", True),
        ("split auth (follow-up issue gptme/gptme#12)", True),
        ("split auth (follow-up issue some-owner/some.repo-name#12)", True),
        ("split auth (see https://example.com/issue)", True),
        ("split auth (owned by [[split-auth]])", True),
        ("split auth (declined: superseded by scoping)", True),
        ("split auth (Decided against: superseded)", True),
        ("~~split auth~~ (declined: not worth it)", True),
    ],
)
def test_completion_requires_follow_up_or_declined(tmp_path, monkeypatch, title, accounted):
    marker = "[ ]" if title.startswith("~~") else "[-]"
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": f"- [x] complete\n- {marker} {title}"})
    before = path.read_bytes()
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    if accounted:
        assert result.exit_code == 0, result.output
        assert frontmatter.load(path)["state"] == "done"
    else:
        assert result.exit_code != 0, result.output
        assert "no follow-up link or 'declined:'" in result.output
        assert path.read_bytes() == before


def test_unaccounted_skip_refusal_preserves_batch(tmp_path, monkeypatch):
    paths = make_tasks(
        tmp_path,
        monkeypatch,
        {"ok": "- [x] complete", "dropped": "- [x] a\n- [-] b (deferred: later)"},
    )
    before = [path.read_bytes() for path in paths]
    result = CliRunner().invoke(cli, ["edit", "ok", "dropped", "--set", "state", "done"])
    assert result.exit_code != 0, result.output
    assert "dropped" in result.output
    assert [path.read_bytes() for path in paths] == before


def test_allow_pending_overrides_unaccounted_skip(tmp_path, monkeypatch):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": "- [x] a\n- [-] b [/x] (deferred: later)"})
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done", "--allow-pending"])
    assert result.exit_code == 0, result.output
    assert frontmatter.load(path)["state"] == "done"
    assert "--allow-pending" in result.output
    assert "[/x]" in result.output
    assert "no follow-up link" in result.output


def test_completion_escapes_brackets_in_skipped_titles(tmp_path, monkeypatch):
    make_tasks(
        tmp_path,
        monkeypatch,
        {"task": "- [x] complete\n- [-] split auth [/bar] see [[owner-task]] (deferred)"},
    )
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output
    assert "[/bar]" in result.output
    assert "[[owner-task]]" in result.output


def test_completion_without_skips_prints_no_skip_warning(tmp_path, monkeypatch):
    make_tasks(tmp_path, monkeypatch, {"task": "- [x] complete"})
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output
    assert "skipped item" not in result.output


def test_check_done_unresolved_lists_offenders_only(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    monkeypatch.chdir(tmp_path)
    bodies = {
        "clean": ("done", "- [x] a"),
        "skipped": ("done", "- [x] a\n- [-] b (file as separate task)"),
        "open-done": ("done", "- [x] a\n- [ ] b"),
        "active-open": ("active", "- [ ] b"),
    }
    for name, (state, body) in bodies.items():
        (tasks_dir / f"{name}.md").write_text(
            f"---\nstate: {state}\ncreated: 2026-01-01T00:00:00+00:00\n---\n# {name}\n\n{body}\n"
        )
    result = CliRunner().invoke(cli, ["check", "--done-unresolved"])
    assert result.exit_code == 0, result.output
    assert "skipped" in result.output and "open-done" in result.output
    assert "clean" not in result.output
    assert "active-open" not in result.output
    assert "2 done task(s)" in result.output


def test_recurring_task_skips_need_no_follow_up(tmp_path, monkeypatch):
    (path,) = make_tasks(
        tmp_path,
        monkeypatch,
        {"task": "- [x] a\n- [-] b (not needed this cycle)"},
        extra="recur: 7d\n",
    )
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output


def test_cron_recurring_task_skips_need_follow_up(tmp_path, monkeypatch):
    # A cron recur stays in done (no reset), so an unowned skip is dropped work
    # and the gate applies (gptme-contrib#3072).
    (path,) = make_tasks(
        tmp_path,
        monkeypatch,
        {"task": "- [x] a\n- [-] b (not needed this cycle)"},
        extra="recur: '0 9 * * 1'\n",
    )
    before = path.read_bytes()
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code != 0, result.output
    assert path.read_bytes() == before


@pytest.mark.parametrize("adding_recurrence", [False, True])
@pytest.mark.parametrize("state_first", [False, True])
def test_skip_gate_uses_resulting_recurrence(tmp_path, monkeypatch, adding_recurrence, state_first):
    (path,) = make_tasks(
        tmp_path,
        monkeypatch,
        {"task": "- [x] a\n- [-] b (deferred: later)"},
        extra="" if adding_recurrence else "recur: 7d\n",
    )
    before = path.read_bytes()
    recur_edit = ["--set", "recur", "7d" if adding_recurrence else "none"]
    state_edit = ["--set", "state", "done"]
    edits = state_edit + recur_edit if state_first else recur_edit + state_edit
    result = CliRunner().invoke(cli, ["edit", "task", *edits])
    if adding_recurrence:
        assert result.exit_code == 0, result.output
        post = frontmatter.load(path)
        assert post["state"] == "waiting"
        assert post["recur"] == "7d"
        assert "- [-] b (deferred: later)" in post.content
    else:
        assert result.exit_code != 0, result.output
        assert "no follow-up link or 'declined:'" in result.output
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    "target", ["./split-auth.md", "split-auth.md", "archive/split-auth.md#plan"]
)
def test_skip_accepts_relative_markdown_follow_up(tmp_path, monkeypatch, target):
    (path,) = make_tasks(
        tmp_path,
        monkeypatch,
        {"task": f"- [-] split auth (see [follow-up]({target}))"},
    )
    owner = path.parent / target.split("#")[0]
    owner.parent.mkdir(parents=True, exist_ok=True)
    owner.write_text("---\nstate: backlog\ncreated: 2026-01-01T00:00:00+00:00\n---\n# Split auth\n")
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output
    assert frontmatter.load(path)["state"] == "done"


@pytest.mark.parametrize(
    ("body", "accounted"),
    [
        # A wrapped item's reason on a continuation line still accounts for it.
        (
            "- [-] Expose the executed arguments a policy needs,\n"
            "      only via private helpers. (declined: no named consumer)",
            True,
        ),
        ("- [-] split auth into its own lane\n  owned by tasks/split-auth.md", True),
        ("> - [-] split auth into its own lane\n>   (declined: superseded)", True),
        # Text after the item ends does not count: a blank line, a dedent,
        # or a nested list item starts something else.
        ("- [-] split auth (deferred)\n\n  declined: superseded", False),
        ("- [-] split auth (deferred)\ndeclined: superseded", False),
        ("- [-] split auth (deferred)\n  - [x] sub-item (declined: other)", False),
        ("- [-] split auth (deferred)\n  - option A (declined: not chosen)", False),
        ("- [-] split auth (deferred)\n  + option A (declined: not chosen)", False),
        ("- [-] split auth (deferred)\n  * option A (declined: not chosen)", False),
        ("- [-] split auth (deferred)\n  1. option A (see tasks/option-a.md)", False),
        ("- [-] split auth (deferred)\n  1) option A (see tasks/option-a.md)", False),
        ("- [-] split auth (deferred)\n  -\toption A (declined: not chosen)", False),
        ("- [-] split auth (deferred)\n  -\n  owned by tasks/option-a.md", False),
        ("- [-] split auth (deferred)\n  +\n  declined: other", False),
        ("- [-] split auth (deferred)\n  *\n  declined: other", False),
        ("- [-] split auth (deferred)\n  1.\n  declined: other", False),
        ("- [-] split auth (deferred)\n  1)\n  declined: other", False),
        (
            "- [-] split auth (deferred)\n  - option A\n    (declined: not chosen)",
            False,
        ),
    ],
)
def test_skip_reason_on_continuation_line(tmp_path, monkeypatch, body, accounted):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": f"- [x] complete\n{body}"})
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    if accounted:
        assert result.exit_code == 0, result.output
        assert frontmatter.load(path)["state"] == "done"
    else:
        assert result.exit_code != 0, result.output
        assert "no follow-up link or 'declined:'" in result.output


@pytest.mark.parametrize(
    "body",
    [
        "- [x] complete\n* [ ] unfinished",
        "- [x] complete\n+ [ ] unfinished",
        "```bash``` is the shell.\n- [x] complete\n- [ ] unfinished",
    ],
)
def test_hidden_pending_checkbox_blocks_completion(tmp_path, monkeypatch, body):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": body})
    before = path.read_bytes()
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code != 0, result.output
    assert "unresolved checkbox" in result.output
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "body",
    [
        "- [x] complete\n* [-] dropped (deferred: later)",
        "```bash``` is the shell.\n- [x] complete\n- [-] dropped (deferred: later)",
    ],
)
def test_hidden_unowned_skip_blocks_completion(tmp_path, monkeypatch, body):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": body})
    before = path.read_bytes()
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code != 0, result.output
    assert "dropped" in result.output
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "body,expected",
    [
        # Blockquoted checklist item (#3077).
        ("> - [x] first step\n> - [ ] ship release", "> - [x] ship release"),
        # Skipped item toggled back to done (#3077).
        ("- [x] first step\n- [-] ship release (dropped)", "- [x] ship release"),
        # Strikethrough skipped item toggled back to done.
        ("- [x] first step\n- [ ] ~~ship release~~ (dropped)", "- [x] ship release"),
    ],
)
def test_same_edit_subtask_done_projects_every_checkbox_form(tmp_path, monkeypatch, body, expected):
    """The done gate previews the same toggle mutate_task writes, so one combined
    edit agrees with the same change split into two edits."""
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": body})
    result = CliRunner().invoke(
        cli,
        ["edit", "task", "--set-subtask", "ship release", "done", "--set", "state", "done"],
    )
    assert result.exit_code == 0, result.output
    post = frontmatter.load(path)
    assert post["state"] == "done"
    assert expected in post.content


def test_same_edit_subtask_todo_counts_as_pending(tmp_path, monkeypatch):
    """Unticking an item in the completing edit would write a done task with a
    pending checkbox, so the preview must count it as pending."""
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": "- [x] first step\n- [x] ship release"})
    before = path.read_bytes()
    result = CliRunner().invoke(
        cli,
        ["edit", "task", "--set-subtask", "ship release", "todo", "--set", "state", "done"],
    )
    assert result.exit_code != 0, result.output
    assert "unresolved checkbox" in result.output
    assert path.read_bytes() == before


@pytest.mark.parametrize("bullet", ["*", "+", "1.", "2)", "> *", "  +", "2. -"])
@pytest.mark.parametrize("box", ["[ ]", "[-]", "[SKIP]", "🏃"])
def test_set_subtask_ticks_every_bullet_the_gate_counts(tmp_path, monkeypatch, bullet, box):
    """The done gate refuses these items, so ``--set-subtask`` must be able to tick them."""
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": f"{bullet} {box} ship release"})
    result = CliRunner().invoke(
        cli,
        ["edit", "task", "--set-subtask", "ship release", "done", "--set", "state", "done"],
    )
    assert result.exit_code == 0, result.output
    post = frontmatter.load(path)
    assert post["state"] == "done"
    assert f"{bullet} [x] ship release" in post.content


@pytest.mark.parametrize(
    ("line", "selector", "expected"),
    [
        ("- [SKIP] support foo()", "support", "- [x] support foo()"),
        ("- [SKIP] port helper (v2)", "port helper", "- [x] port helper (v2)"),
        ("- [-] port helper (deferred: see (issue #5))", "port helper", "- [x] port helper"),
    ],
)
def test_set_subtask_strips_a_reason_only_from_the_dash_skip_marker(
    tmp_path, monkeypatch, line, selector, expected
):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": line})
    result = CliRunner().invoke(cli, ["edit", "task", "--set-subtask", selector, "done"])
    assert result.exit_code == 0, result.output
    assert frontmatter.load(path).content.splitlines()[-1] == expected


def test_set_subtask_toggles_only_the_leading_checkbox(tmp_path, monkeypatch):
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": "* [ ] document the - [ ] ~~old~~ form"})
    result = CliRunner().invoke(cli, ["edit", "task", "--set-subtask", "document", "done"])
    assert result.exit_code == 0, result.output
    assert "* [x] document the - [ ] ~~old~~ form" in frontmatter.load(path).content


def test_fenced_example_is_not_a_subtask_anywhere(tmp_path, monkeypatch):
    """The gate ignores fenced examples, so the listings must not report them as open."""
    make_tasks(tmp_path, monkeypatch, {"task": "- [x] real work\n\n```\n- [ ] example item\n```"})
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output

    unresolved = CliRunner().invoke(cli, ["check", "--done-unresolved"])
    assert unresolved.exit_code == 0, unresolved.output
    assert "No done tasks with open or skipped items" in unresolved.output
    listed = CliRunner().invoke(cli, ["list", "--json"])
    assert '"total": 1' in listed.output, listed.output


def test_unicode_line_separator_does_not_create_a_checkbox(tmp_path, monkeypatch):
    """``\\u2028`` (pasted from a browser) is not a newline to ``--set-subtask``, so the gate must not count it."""
    make_tasks(tmp_path, monkeypatch, {"task": "- [x] real\nnotes\u2028- [ ] ship release"})
    listed = CliRunner().invoke(cli, ["list", "--json"])
    assert '"total": 1' in listed.output, listed.output
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output


def test_unicode_line_separator_does_not_create_a_skipped_item(tmp_path, monkeypatch):
    """A ``[-]`` after ``\\u2028`` is not a line to ``--set-subtask``, so the gate must not demand a follow-up for it."""
    make_tasks(
        tmp_path, monkeypatch, {"task": "- [x] real\nnotes\u2028- [-] dropped (deferred: later)"}
    )
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output


def test_checkbox_nested_in_a_numbered_item_blocks_completion(tmp_path, monkeypatch):
    """GitHub renders ``2. - [ ] step`` as a checkbox, so an open one is open work."""
    make_tasks(tmp_path, monkeypatch, {"task": "1. - [x] first\n2. - [ ] second"})
    listed = CliRunner().invoke(cli, ["list", "--json"])
    assert '"total": 2' in listed.output, listed.output
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code != 0
    assert "1 unresolved checkbox" in result.output


def test_recurring_task_reopens_a_checkbox_nested_in_a_numbered_item(tmp_path, monkeypatch):
    (path,) = make_tasks(
        tmp_path, monkeypatch, {"task": "1. - [x] first\n2. - [x] second"}, extra="recur: 7d\n"
    )
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output
    assert "1. - [ ] first\n2. - [ ] second" in frontmatter.load(path).content


def test_set_subtask_ignores_a_fenced_copy_of_the_item(tmp_path, monkeypatch):
    fenced = "```\n- [ ] ship release\n```"
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": f"{fenced}\n\n- [ ] ship release"})
    args = ["edit", "task", "--set-subtask", "ship release", "done"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert f"{fenced}\n\n- [x] ship release" in frontmatter.load(path).content


# A fence left open in a list item ends with the item, as GitHub renders it
# (gptme/gptme-contrib#3842): every checklist reader must see the item after it.
UNCLOSED_FENCE_IN_ITEM = "- item\n  ```\n  code\n\n"


def test_set_subtask_finds_an_item_after_a_fence_left_open_in_a_list_item(tmp_path, monkeypatch):
    body = f"{UNCLOSED_FENCE_IN_ITEM}- [ ] ship release"
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": body})
    result = CliRunner().invoke(cli, ["edit", "task", "--set-subtask", "ship release", "done"])
    assert result.exit_code == 0, result.output
    assert f"{UNCLOSED_FENCE_IN_ITEM}- [x] ship release" in frontmatter.load(path).content


def test_gate_and_list_count_an_item_after_a_fence_left_open_in_a_list_item(tmp_path, monkeypatch):
    make_tasks(tmp_path, monkeypatch, {"task": f"{UNCLOSED_FENCE_IN_ITEM}- [ ] ship release"})
    listed = CliRunner().invoke(cli, ["list", "--json"])
    assert '"total": 1' in listed.output, listed.output
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code != 0
    assert "1 unresolved checkbox" in result.output


def test_gate_asks_for_a_follow_up_on_a_skip_after_a_fence_left_open(tmp_path, monkeypatch):
    make_tasks(tmp_path, monkeypatch, {"task": f"{UNCLOSED_FENCE_IN_ITEM}- [-] ship release"})
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code != 0
    assert "follow-up" in result.output


def test_recurring_reset_reopens_the_item_the_listing_counts(tmp_path, monkeypatch):
    body = f"{UNCLOSED_FENCE_IN_ITEM}- [x] ship release"
    (path,) = make_tasks(tmp_path, monkeypatch, {"task": body}, extra="recur: 7d\n")
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output
    assert f"{UNCLOSED_FENCE_IN_ITEM}- [ ] ship release" in frontmatter.load(path).content
    listed = CliRunner().invoke(cli, ["list", "--json"])
    assert '"total": 1' in listed.output, listed.output
    assert '"completed": 0' in listed.output, listed.output


def test_fence_opened_on_a_list_marker_line_hides_its_example(tmp_path, monkeypatch):
    """``- ```` opens a fence inside the item, so its ``- [ ]`` is an example."""
    body = "- ```\n  - [ ] example\n  ```\n- [x] real work"
    make_tasks(tmp_path, monkeypatch, {"task": body})
    listed = CliRunner().invoke(cli, ["list", "--json"])
    assert '"total": 1' in listed.output, listed.output
    result = CliRunner().invoke(cli, ["edit", "task", "--set", "state", "done"])
    assert result.exit_code == 0, result.output
