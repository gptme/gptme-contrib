"""Tests for GUPP (work persistence) plugin."""

import json
import logging

import pytest


# We need to patch the hooks directory for tests
@pytest.fixture
def hooks_dir(tmp_path, monkeypatch):
    """Create a temporary hooks directory."""
    hooks_dir = tmp_path / "state" / "hooks"
    hooks_dir.mkdir(parents=True)

    # Patch _get_hooks_dir to return our temp dir
    from gptme_gupp.tools import gupp

    monkeypatch.setattr(gupp, "_get_hooks_dir", lambda: hooks_dir)
    return hooks_dir


def test_hook_start(hooks_dir):
    """Test creating a new hook."""
    from gptme_gupp.tools import hook_start

    result = hook_start(
        task_id="test-task",
        context_summary="Test context",
        next_action="Test action",
    )

    assert "✅ Hook created: test-task" in result
    assert (hooks_dir / "test-task.json").exists()

    # Verify hook content
    hook = json.loads((hooks_dir / "test-task.json").read_text())
    assert hook["task_id"] == "test-task"
    assert hook["context_summary"] == "Test context"
    assert hook["next_action"] == "Test action"
    assert hook["priority"] == "medium"


def test_hook_update(hooks_dir):
    """Test updating an existing hook."""
    from gptme_gupp.tools import hook_start, hook_update

    # Create hook first
    hook_start("test-task", "Initial context", "Initial action")

    # Update it
    result = hook_update(
        "test-task", current_step="Step 2", next_action="Updated action"
    )

    assert "✅ Hook updated: test-task" in result

    # Verify updates
    hook = json.loads((hooks_dir / "test-task.json").read_text())
    assert hook["current_step"] == "Step 2"
    assert hook["next_action"] == "Updated action"


def test_hook_update_not_found(hooks_dir):
    """Test updating a non-existent hook."""
    from gptme_gupp.tools import hook_update

    result = hook_update("nonexistent", current_step="Step 2")
    assert "❌ Hook not found" in result


def test_hook_complete(hooks_dir):
    """Test completing a hook."""
    from gptme_gupp.tools import hook_complete, hook_start

    hook_start("test-task", "Context", "Action")
    assert (hooks_dir / "test-task.json").exists()

    result = hook_complete("test-task")
    assert "✅ Hook completed: test-task" in result
    assert not (hooks_dir / "test-task.json").exists()


def test_hook_list(hooks_dir):
    """Test listing hooks."""
    from gptme_gupp.tools import hook_list, hook_start

    # Create multiple hooks
    hook_start("task-1", "Context 1", "Action 1", priority="high")
    hook_start("task-2", "Context 2", "Action 2", priority="low")
    hook_start("task-3", "Context 3", "Action 3", priority="medium")

    hooks = hook_list()
    assert len(hooks) == 3

    # Should be sorted by priority (high first)
    assert hooks[0]["task_id"] == "task-1"
    assert hooks[0]["priority"] == "high"


def test_hook_status_empty(hooks_dir):
    """Test status with no hooks."""
    from gptme_gupp.tools import hook_status

    result = hook_status()
    assert "No pending hooks" in result


def test_hook_status_with_hooks(hooks_dir):
    """Test status with pending hooks."""
    from gptme_gupp.tools import hook_start, hook_status

    hook_start("test-task", "Test context", "Test action", priority="high")

    result = hook_status()
    assert "Pending Work Hooks" in result
    assert "test-task" in result
    assert "high" in result


def test_hook_abandon(hooks_dir):
    """Test abandoning a hook."""
    from gptme_gupp.tools import hook_abandon, hook_start

    hook_start("test-task", "Context", "Action")

    result = hook_abandon("test-task", "No longer needed")
    assert "✅ Hook abandoned: test-task" in result
    assert not (hooks_dir / "test-task.json").exists()

    # Check archive
    archive_dir = hooks_dir / "archive"
    assert archive_dir.exists()
    archived_files = list(archive_dir.glob("test-task-*.json"))
    assert len(archived_files) == 1

    # Verify archived content
    archived = json.loads(archived_files[0].read_text())
    assert archived["abandon_reason"] == "No longer needed"


def test_hook_id_sanitization(hooks_dir):
    """Test that task IDs with special chars are sanitized."""
    from gptme_gupp.tools import hook_start

    hook_start("task/with/slashes", "Context", "Action")

    # Should create file with sanitized name
    assert (hooks_dir / "task-with-slashes.json").exists()


def test_hook_list_skips_non_dict_json(hooks_dir):
    """A corrupt non-dict JSON hook file must not crash hook_list or hook_status."""
    from gptme_gupp.tools import hook_list, hook_start, hook_status

    hook_start("valid-task", "Valid context", "Valid action")
    (hooks_dir / "corrupt-list.json").write_text("[]", encoding="utf-8")
    (hooks_dir / "corrupt-null.json").write_text("null", encoding="utf-8")
    (hooks_dir / "corrupt-bytes.json").write_bytes(b"\xff\xfe\x00\x01")

    hooks = hook_list()
    assert [h["task_id"] for h in hooks] == ["valid-task"]

    status = hook_status()
    assert "valid-task" in status


def test_hook_list_handles_null_and_non_string_sort_fields(hooks_dir):
    """Hooks with null/non-string updated_at or unhashable priority must not crash sorting."""
    from gptme_gupp.tools import hook_list, hook_start

    hook_start("valid-task", "Context", "Action", priority="high")
    (hooks_dir / "bad-fields.json").write_text(
        json.dumps(
            {
                "task_id": "bad-fields",
                "updated_at": None,
                "priority": ["high"],
            }
        ),
        encoding="utf-8",
    )
    (hooks_dir / "int-updated.json").write_text(
        json.dumps(
            {
                "task_id": "int-updated",
                "updated_at": 12345,
                "priority": None,
            }
        ),
        encoding="utf-8",
    )

    hooks = hook_list()
    assert len(hooks) == 3
    assert hooks[0]["task_id"] == "valid-task"


def test_hook_status_handles_non_string_context_summary(hooks_dir):
    """A non-string context_summary must not crash hook_status when slicing."""
    from gptme_gupp.tools import hook_status

    (hooks_dir / "non-str-ctx.json").write_text(
        json.dumps(
            {
                "task_id": "non-str-ctx",
                "context_summary": 12345,
                "next_action": "Continue",
                "priority": "medium",
                "updated_at": "",
            }
        ),
        encoding="utf-8",
    )

    status = hook_status()
    assert "non-str-ctx" in status
    assert "12345" in status


@pytest.mark.parametrize("payload", ["{bad json", "[]", "null"])
def test_hook_update_handles_corrupt_and_non_dict_json(hooks_dir, payload):
    """hook_update returns an error instead of crashing on corrupt/non-dict JSON."""
    from gptme_gupp.tools import hook_update

    (hooks_dir / "broken.json").write_text(payload, encoding="utf-8")

    result = hook_update("broken", current_step="Step 2")
    assert "❌" in result


@pytest.mark.parametrize(
    "hook_data",
    [
        {"task_id": "bad-partials", "partial_results": None},
        {"task_id": "bad-partials"},
    ],
)
def test_hook_update_handles_non_list_partial_results(hooks_dir, caplog, hook_data):
    """hook_update handles null or missing partial_results without TypeError or warning."""
    from gptme_gupp.tools import hook_update

    (hooks_dir / "bad-partials.json").write_text(
        json.dumps(hook_data),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="gptme_gupp.tools.gupp"):
        result = hook_update("bad-partials", partial_results=["item-1"])

    assert "✅ Hook updated: bad-partials" in result
    saved = json.loads((hooks_dir / "bad-partials.json").read_text(encoding="utf-8"))
    assert saved["partial_results"] == ["item-1"]
    assert not caplog.records


@pytest.mark.parametrize(
    "existing",
    [{"tests": "passing"}, "step 1 done", 0, False, "", {}],
)
def test_hook_update_preserves_non_list_partial_results(hooks_dir, caplog, existing):
    """hook_update wraps non-null non-list partial_results instead of dropping data."""
    from gptme_gupp.tools import hook_update

    (hooks_dir / "non-list-partials.json").write_text(
        json.dumps({"task_id": "non-list-partials", "partial_results": existing}),
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="gptme_gupp.tools.gupp"):
        result = hook_update("non-list-partials", partial_results=["item-1"])

    assert "✅ Hook updated: non-list-partials" in result
    saved = json.loads(
        (hooks_dir / "non-list-partials.json").read_text(encoding="utf-8")
    )
    assert saved["partial_results"] == [existing, "item-1"]
    assert any("partial_results" in record.message for record in caplog.records)


def test_hook_update_appends_to_list_partial_results(hooks_dir, caplog):
    """hook_update appends to existing list partial_results without warning."""
    from gptme_gupp.tools import hook_start, hook_update

    hook_start("list-partials", "Context", "Action")
    hook_update("list-partials", partial_results=["item-0"])

    with caplog.at_level(logging.WARNING, logger="gptme_gupp.tools.gupp"):
        result = hook_update("list-partials", partial_results=["item-1"])

    assert "✅ Hook updated: list-partials" in result
    saved = json.loads((hooks_dir / "list-partials.json").read_text(encoding="utf-8"))
    assert saved["partial_results"] == ["item-0", "item-1"]
    assert not caplog.records


@pytest.mark.parametrize("payload", ["{bad json", "[]", "null"])
def test_hook_abandon_handles_corrupt_and_non_dict_json(hooks_dir, payload):
    """hook_abandon returns an error instead of crashing on corrupt/non-dict JSON."""
    from gptme_gupp.tools import hook_abandon

    (hooks_dir / "broken.json").write_text(payload, encoding="utf-8")

    result = hook_abandon("broken", "No longer needed")
    assert "❌" in result
