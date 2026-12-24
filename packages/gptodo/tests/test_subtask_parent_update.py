"""`gptodo subtask` updates the parent's spawned_tasks without corrupting it (#3067)."""

import pytest
import yaml
from click.testing import CliRunner

from gptodo.cli import cli

HEAD = "---\nstate: active\ncreated: 2026-01-01\npriority: high\n"
TAIL = "assigned_to: bob\n---\n# Parent\n\nbody\n"


def setup(tmp_path, monkeypatch, spawned: str, children=("child-a", "child-b")):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.chdir(tmp_path)
    parent = tasks / "parent.md"
    parent.write_text(HEAD + spawned + TAIL)
    for child in children:
        (tasks / f"{child}.md").write_text(
            f"---\nstate: todo\ncreated: 2026-01-01\nspawned_from: parent\n---\n# {child}\n"
        )
    return parent


def subtask(*names):
    args = ["subtask", "parent"]
    for name in names:
        args += ["-n", name]
    return CliRunner().invoke(cli, args, catch_exceptions=False)


def meta(path):
    return yaml.safe_load(path.read_text().split("---")[1])


def test_block_list_keeps_existing_children_and_other_keys(tmp_path, monkeypatch):
    parent = setup(tmp_path, monkeypatch, "spawned_tasks:\n- child-a\n- child-b\n")
    result = subtask("child-c")
    assert result.exit_code == 0, result.output
    after = meta(parent)
    assert after["spawned_tasks"] == ["child-a", "child-b", "child-c"]
    assert after["priority"] == "high"
    assert after["assigned_to"] == "bob"
    assert parent.read_text().endswith("# Parent\n\nbody\n")


def test_indented_block_list_is_not_folded_into_previous_key(tmp_path, monkeypatch):
    parent = setup(tmp_path, monkeypatch, "spawned_tasks:\n  - child-a\n  - child-b\n")
    assert subtask("child-c").exit_code == 0
    after = meta(parent)
    assert after["priority"] == "high"
    assert after["spawned_tasks"] == ["child-a", "child-b", "child-c"]


def test_flow_list_still_merges_without_duplicates(tmp_path, monkeypatch):
    # child-c is already referenced, but its file is missing and will be created.
    parent = setup(tmp_path, monkeypatch, "spawned_tasks: [child-a, child-b, child-c]\n")
    assert subtask("child-c").exit_code == 0
    assert meta(parent)["spawned_tasks"] == ["child-a", "child-b", "child-c"]
    assert meta(parent)["coordination_mode"] == "parallel"


@pytest.mark.parametrize("failure", ["invalid-yaml", "missing-parent", "invalid-shape", "refused"])
def test_parent_update_failure_reports_retained_children(tmp_path, monkeypatch, failure):
    from gptodo import lifecycle

    parent = setup(tmp_path, monkeypatch, "")
    mutate_task = lifecycle.mutate_task

    def fail_update(path, **kwargs):
        # Simulate the parent changing after load_tasks but before the locked read.
        if failure == "invalid-yaml":
            parent.write_text("---\nspawned_tasks: [\n---\n# Parent\n")
        elif failure == "missing-parent":
            parent.unlink()
        elif failure == "invalid-shape":
            parent.write_text(HEAD + "spawned_tasks: 42\n" + TAIL)
        else:
            raise lifecycle.TransitionError("parent update refused")
        return mutate_task(path, **kwargs)

    monkeypatch.setattr(lifecycle, "mutate_task", fail_update)
    result = subtask("child-c", "child-d")
    assert result.exit_code == 1, result.output
    assert "Could not update parent parent" in result.output
    assert "retained" in result.output
    assert "--mode parallel" in result.output
    assert "child-c" in result.output and "child-d" in result.output
    assert "Traceback" not in result.output
    assert "Created 2 subtasks from" not in result.output
    for name in ("child-c", "child-d"):
        assert meta(parent.parent / f"{name}.md")["spawned_from"] == "parent"


def test_new_parent_records_each_created_child_once(tmp_path, monkeypatch):
    parent = setup(tmp_path, monkeypatch, "", children=())
    assert subtask("one", "two").exit_code == 0
    spawned = meta(parent)["spawned_tasks"]
    assert len(spawned) == 2
    assert all((tmp_path / "tasks" / f"{name}.md").exists() for name in spawned)


def test_rerun_links_children_left_by_an_interrupted_run(tmp_path, monkeypatch):
    from gptodo import lifecycle

    parent = setup(tmp_path, monkeypatch, "", children=())
    with monkeypatch.context() as patch:

        def killed(*args, **kwargs):
            raise KeyboardInterrupt

        patch.setattr(lifecycle, "mutate_task", killed)
        assert subtask("one", "two").exit_code != 0
    assert "spawned_tasks" not in meta(parent)
    child = (parent.parent / "one.md").read_text()

    result = subtask("one", "two", "three")

    assert result.exit_code == 0, result.output
    assert "Added existing subtasks to parent: one, two" in result.output
    assert meta(parent)["spawned_tasks"] == ["one", "two", "three"]
    assert (parent.parent / "one.md").read_text() == child


def test_rerun_with_nothing_to_repair_leaves_the_parent_alone(tmp_path, monkeypatch):
    spawned = "spawned_tasks: [child-a, child-b]\ncoordination_mode: sequential\n"
    parent = setup(tmp_path, monkeypatch, spawned)
    before = parent.read_text()

    result = subtask("child-a", "child-b")

    assert "No subtasks created" in result.output
    assert parent.read_text() == before


@pytest.mark.parametrize("owner", ["", "spawned_from: other\n"])
def test_existing_task_of_another_parent_is_not_linked(tmp_path, monkeypatch, owner):
    parent = setup(tmp_path, monkeypatch, "", children=())
    (parent.parent / "taken.md").write_text(f"---\nstate: todo\n{owner}---\n# taken\n")
    before = parent.read_text()

    result = subtask("taken")

    assert "No subtasks created" in result.output
    assert parent.read_text() == before
