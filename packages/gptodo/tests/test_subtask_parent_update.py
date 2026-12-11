"""`gptodo subtask` updates the parent's spawned_tasks without corrupting it (#3067)."""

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
    parent = setup(tmp_path, monkeypatch, "spawned_tasks: [child-a, child-b]\n")
    assert subtask("child-c").exit_code == 0
    assert meta(parent)["spawned_tasks"] == ["child-a", "child-b", "child-c"]
    assert meta(parent)["coordination_mode"] == "parallel"


def test_new_parent_records_each_created_child_once(tmp_path, monkeypatch):
    parent = setup(tmp_path, monkeypatch, "", children=())
    assert subtask("one", "two").exit_code == 0
    spawned = meta(parent)["spawned_tasks"]
    assert len(spawned) == 2
    assert all((tmp_path / "tasks" / f"{name}.md").exists() for name in spawned)
