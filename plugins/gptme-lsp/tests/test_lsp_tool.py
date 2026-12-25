"""Tests for the LSP tool."""
# mypy: ignore-errors
# Tests use runtime sys.path manipulation which mypy can't resolve

import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Add plugin source to path once at module load
_plugin_src = str(Path(__file__).parent.parent / "src")
if _plugin_src not in sys.path:
    sys.path.insert(0, _plugin_src)

# Now imports can happen at module level (path setup required first)
from gptme_lsp.hooks import register  # noqa: E402
from gptme_lsp.lsp_client import LSPServer, TextEdit, WorkspaceEdit  # noqa: E402
from gptme_lsp.tools import tool  # noqa: E402
from gptme_lsp.tools.lsp_tool import (  # noqa: E402
    _get_workspace,
    _split_target,
    execute,
)


def test_tool_spec():
    """Test that the tool spec is correctly defined."""
    assert tool.name == "lsp"
    assert "lsp" in tool.desc.lower() or "language server" in tool.desc.lower()
    assert tool.execute is not None


def test_get_workspace_git_repo(tmp_path):
    """Test workspace detection in a git repo."""
    # Create a git repo
    subprocess.run(["git", "init"], cwd=tmp_path, capture_output=True)

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout=str(tmp_path) + "\n")
        result = _get_workspace()
        assert result is not None


def test_server_availability():
    """Test LSP server availability check."""
    # This test checks if LSP server detection works
    # The result depends on system state - just ensure it doesn't crash
    from gptme_lsp.lsp_client import KNOWN_SERVERS

    assert isinstance(KNOWN_SERVERS, dict)
    assert "python" in KNOWN_SERVERS


def test_execute_status():
    """Test the status action."""
    result = execute(
        code="",
        args=["status"],
        kwargs={},
        confirm=lambda x: True,  # Mock confirm function
    )

    assert result is not None
    assert "LSP Status" in result.content


def test_execute_no_args():
    """Test execution with no arguments shows usage."""
    result = execute(
        code="",
        args=[],
        kwargs={},
        confirm=lambda x: True,
    )

    assert result is not None
    assert "Usage" in result.content


def test_execute_unknown_action():
    """Test execution with unknown action."""
    result = execute(
        code="",
        args=["unknown"],
        kwargs={},
        confirm=lambda x: True,
    )

    assert result is not None
    assert "Unknown action" in result.content


def test_execute_rename_previews_workspace_edit(tmp_path):
    """Test rename action formats LSP workspace edit previews."""
    test_file = tmp_path / "module.py"
    test_file.write_text("def old_name():\n    return old_name()\n")
    edit = TextEdit(
        file=test_file,
        start_line=1,
        start_column=5,
        end_line=1,
        end_column=13,
        new_text="new_name",
    )

    with patch("gptme_lsp.tools.lsp_tool._get_workspace", return_value=tmp_path):
        with patch(
            "gptme_lsp.tools.lsp_tool._get_lsp_rename",
            return_value=WorkspaceEdit([edit]),
        ) as mock_rename:
            result = execute(
                code="",
                args=["rename", f"{test_file}:1:5", "new_name"],
                kwargs={},
                confirm=lambda x: True,
            )

    assert result is not None
    assert "Rename to 'new_name'" in result.content
    assert "1 edit(s) in 1 file(s)" in result.content
    assert "**module.py**" in result.content
    assert "Line 1:5-1:13" in result.content
    mock_rename.assert_called_once_with(test_file, 1, 5, "new_name", tmp_path)


def test_execute_diagnostics_missing_file(tmp_path):
    """Test diagnostics with missing file."""
    result = execute(
        code="",
        args=["diagnostics", str(tmp_path / "nonexistent.py")],
        kwargs={},
        confirm=lambda x: True,
    )

    assert result is not None
    assert "not found" in result.content.lower()


def test_execute_diagnostics_unsupported_type(tmp_path):
    """Test diagnostics with unsupported file type."""
    # Create a file with unsupported extension
    test_file = tmp_path / "test.xyz"
    test_file.write_text("test content")

    result = execute(
        code="",
        args=["diagnostics", str(test_file)],
        kwargs={},
        confirm=lambda x: True,
    )

    assert result is not None
    assert "Unsupported" in result.content


@pytest.mark.skipif(
    shutil.which("pyright") is None,
    reason="pyright not installed",
)
def test_execute_diagnostics_python_file(tmp_path):
    """Test diagnostics on a Python file (requires pyright)."""
    # Create a Python file with an error
    test_file = tmp_path / "test_errors.py"
    test_file.write_text('x: int = "not an int"  # type error\n')

    result = execute(
        code="",
        args=["diagnostics", str(test_file)],
        kwargs={},
        confirm=lambda x: True,
    )

    assert result is not None
    assert "Diagnostics" in result.content


def test_register_attaches_post_edit_hooks(tmp_path):
    """register() must target a HookType that exists in gptme.

    gptme's plugin loader logs and swallows exceptions from register(), so a
    wrong enum member silently disables the post-save diagnostics hook.
    """
    from gptme.hooks import (
        HookRegistry,
        HookType,
        get_registry,
        set_registry,
        trigger_hook,
    )

    old = get_registry()
    registry = HookRegistry()
    set_registry(registry)
    try:
        register()
        names = [h.name for h in registry.get_hooks(HookType.FILE_SAVE_POST)]
        assert names == ["lsp.post_save_diagnostics"]
        names = [h.name for h in registry.get_hooks(HookType.FILE_PATCH_POST)]
        assert names == ["lsp.post_patch_diagnostics"]

        # Dispatch with the kwargs gptme's save and patch tools pass. The
        # diagnostics call is stubbed so no language server starts. A yielded
        # sentinel proves the hook ran: gptme drops kwargs a hook does not
        # declare, but a required parameter the tool does not pass raises a
        # TypeError that the dispatcher swallows, leaving an empty result.
        saved = tmp_path / "mod.py"
        saved.write_text("x = 1\n")
        with patch(
            "gptme_lsp.hooks.post_save._get_quick_lsp_diagnostics",
            return_value="SENTINEL-DIAG",
        ) as diag:
            for hook_type, created in (
                (HookType.FILE_SAVE_POST, True),
                (HookType.FILE_PATCH_POST, False),
            ):
                msgs = list(
                    trigger_hook(
                        hook_type,
                        log=None,
                        workspace=None,
                        path=saved,
                        content="x = 1\n",
                        created=created,
                    )
                    or []
                )
                assert len(msgs) == 1, (hook_type, msgs)
                assert "SENTINEL-DIAG" in msgs[0].content
                assert "`lsp diagnostics mod.py`" in msgs[0].content
        assert diag.call_count == 2
    finally:
        set_registry(old)


def test_tools_module_exists():
    """Test that tools module can be imported."""
    # Just test that tool spec is exported
    assert tool is not None
    assert tool.name == "lsp"


def test_tool_has_command():
    """Test that the tool has the /lsp command registered."""
    assert "lsp" in tool.commands
    assert callable(tool.commands["lsp"])


def test_lsp_command_returns_generator():
    """Test that the lsp command returns a generator."""
    from unittest.mock import MagicMock

    from gptme.commands.base import CommandContext
    from gptme_lsp.tools.lsp_tool import _lsp_command

    # A real CommandContext: a MagicMock hid that it has no `confirm`, so the
    # handler crashed with AttributeError on every /lsp call.
    ctx = CommandContext(args=["status"], full_args="status", manager=MagicMock())

    # Call the command and ensure it's a generator
    result = _lsp_command(ctx)
    import types

    assert isinstance(result, types.GeneratorType)

    # Consume the generator
    messages = list(result)
    assert len(messages) == 1
    assert "LSP Status" in messages[0].content


def test_initialize_includes_workspace_folders():
    """Regression: initialize must send workspaceFolders for full-workspace indexing.

    Without workspaceFolders, pyright runs in open-files-only mode and rename/
    references silently under-report cross-file edits (only the target file is
    indexed instead of the whole project).
    """
    from gptme_lsp.lsp_client import LSPServer

    server = LSPServer(
        name="test",
        command=["true"],
        workspace=Path("/tmp/workspace-folders-test"),
    )
    sent = {}

    def fake_send_request(method, params):
        sent[method] = params
        # Return a truthy result so _initialize proceeds
        return {"capabilities": {}}

    with patch.object(server, "_send_request", side_effect=fake_send_request):
        server._initialize()

    init_params = sent.get("initialize", {})
    assert "workspaceFolders" in init_params
    folders = init_params["workspaceFolders"]
    assert isinstance(folders, list) and len(folders) == 1
    assert folders[0]["uri"] == Path("/tmp/workspace-folders-test").as_uri()
    assert folders[0]["name"] == "workspace-folders-test"
    # LSP spec: clients must advertise workspace.workspaceFolders for servers
    # to enable workspace-folder-aware indexing (not just send the folder list).
    caps = init_params.get("capabilities", {})
    assert caps.get("workspace", {}).get("workspaceFolders") is True


def test_diagnostics_formats_without_info(tmp_path):
    """Regression: diagnostics must not crash when no info-level diagnostics exist.

    The `header` variable was previously nested inside `if info_count:`, so when a
    file had only errors/warnings (info_count == 0) it was never assigned and the
    formatter raised UnboundLocalError.
    """
    from gptme_lsp.lsp_client import Diagnostic
    from gptme_lsp.tools import lsp_tool

    test_file = tmp_path / "module.py"
    test_file.write_text("def foo():\n    pass\n")

    diagnostics = [
        Diagnostic(
            file=test_file,
            line=1,
            column=1,
            severity="error",
            message="expected expression",
        ),
        Diagnostic(
            file=test_file,
            line=2,
            column=5,
            severity="warning",
            message="unused variable",
        ),
    ]
    fake_server = MagicMock()
    fake_server.get_diagnostics.return_value = diagnostics

    with (
        patch.object(lsp_tool, "_get_or_start_server", return_value=fake_server),
        patch.object(lsp_tool, "_get_workspace", return_value=tmp_path),
    ):
        result = lsp_tool._get_lsp_diagnostics(test_file, tmp_path)

    assert result is not None
    assert "Found 1 error(s), 1 warning(s)" in result
    assert "Line 1: expected expression" in result
    assert "Line 2: unused variable" in result


def test_execute_called_like_gptme_dispatch():
    """gptme calls ``tool.execute(content, args, kwargs)`` with no confirm arg."""
    result = execute(None, ["status"], None)
    assert "Usage: lsp" not in result.content


def test_execute_native_kwargs():
    """A native tool call passes the declared parameters as kwargs, args is None."""
    native = execute(None, None, {"action": "status"})
    markdown = execute(None, ["status"], None)
    assert native.content == markdown.content


@pytest.mark.parametrize("target", ["my dir/notes.txt", '"my dir/notes.txt"'])
def test_execute_native_target_with_spaces(tmp_path, target):
    """A path containing spaces stays one argument, quoted or not."""
    (tmp_path / "my dir").mkdir()
    (tmp_path / "my dir" / "notes.txt").write_text("x")

    with patch("gptme_lsp.tools.lsp_tool._get_workspace", return_value=tmp_path):
        result = execute(None, None, {"action": "diagnostics", "target": target})

    assert result.content.startswith("Unsupported file type: .txt")


@pytest.mark.parametrize(
    "target", ["my dir/a.py:1:5 new_name", '"my dir/a.py:1:5" new_name']
)
def test_execute_native_rename_path_with_spaces(tmp_path, target):
    """rename still separates the new name from a position containing spaces."""
    (tmp_path / "my dir").mkdir()
    file = tmp_path / "my dir" / "a.py"
    file.write_text("x = 1\n")

    with (
        patch("gptme_lsp.tools.lsp_tool._get_workspace", return_value=tmp_path),
        patch("gptme_lsp.tools.lsp_tool._get_lsp_rename", return_value=None) as rename,
    ):
        execute(None, None, {"action": "rename", "target": target})

    rename.assert_called_once_with(file, 1, 5, "new_name", tmp_path)


@pytest.mark.parametrize(
    "action,target,expected",
    [
        ("format", '"my dir/a.py" 2 tabs', ["my dir/a.py", "2", "tabs"]),
        ("hints", r"src\a.py 1:9", [r"src\a.py", "1:9"]),
        ("hints", "it's.py 1:9", ["it's.py", "1:9"]),
        ("hints", "my dir/a.py 1:9", ["my dir/a.py", "1:9"]),
        ("format", "my dir/a.py 2 tabs", ["my dir/a.py", "2", "tabs"]),
        ("actions", "my dir/a.py:1:5", ["my dir/a.py:1:5"]),
    ],
)
def test_split_target_multiple_arguments(action, target, expected):
    assert _split_target(action, target) == expected


@pytest.mark.parametrize(
    "target,end",
    [
        ("a.py:1:5 3:10", (3, 10)),
        ("my dir/a.py:1:5 3:10", (3, 10)),
        ('"my dir/a.py:1:5" 3:10', (3, 10)),
        ("my dir/a.py:1:5", (1, 5)),
    ],
)
def test_execute_native_actions_range(tmp_path, target, end):
    """actions still separates the optional end position of a range."""
    (tmp_path / "my dir").mkdir()
    for name in ("a.py", "my dir/a.py"):
        (tmp_path / name).write_text("x = 1\n")

    with (
        patch("gptme_lsp.tools.lsp_tool._get_workspace", return_value=tmp_path),
        patch("gptme_lsp.tools.lsp_tool._get_or_start_server") as server,
    ):
        server.return_value.get_diagnostics.return_value = []
        server.return_value.get_code_actions.return_value = []
        execute(None, None, {"action": "actions", "target": target})

    call = server.return_value.get_code_actions.call_args
    assert call is not None
    assert call.args[1:5] == (1, 5, *end)


@pytest.mark.parametrize("name", ["a.py", "my dir/a.py"])
def test_execute_native_tokens_range(tmp_path, name):
    file = tmp_path / name
    file.parent.mkdir(exist_ok=True)
    file.write_text("x = 1\n")
    with (
        patch("gptme_lsp.tools.lsp_tool._get_workspace", return_value=tmp_path),
        patch("gptme_lsp.tools.lsp_tool.LSPManager") as manager,
    ):
        manager.return_value.get_semantic_tokens.return_value = []
        result = execute(None, None, {"action": "tokens", "target": f"{name} 1:9"})
    assert result.content == "No semantic tokens found for a.py"
    assert manager.return_value.get_semantic_tokens.call_args.args[0] == file


@pytest.mark.parametrize(
    "block",
    [
        "diagnostics missing.py",
        "\n  diagnostics missing.py  \n",
        "lsp diagnostics missing.py",
        "LSP diagnostics missing.py",
    ],
)
def test_block_body_is_the_command(block):
    """```lsp blocks, as the README writes them, put the command in the body."""
    result = execute(block, [], None)
    assert "File not found" in result.content
    assert "missing.py" in result.content


def test_block_body_runs_each_line():
    result = execute("diagnostics one.py\ndiagnostics two.py", [], None)
    assert "one.py" in result.content
    assert "two.py" in result.content


def test_open_any_file_skips_an_unreadable_file(tmp_path):
    (tmp_path / "a.py").write_bytes(b"\xff\xfe bad")
    (tmp_path / "b.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py", "b.py"], check=True)
    server = LSPServer(name="pyright-langserver", command=[], workspace=tmp_path)
    with patch.object(server, "_send_notification") as notify:
        server.open_any_file(["*.py"])
    assert notify.call_args.args[1]["textDocument"]["uri"].endswith("/b.py")


@pytest.mark.parametrize(
    "response,expected",
    [
        ({"result": []}, []),
        ({"result": None}, []),  # rust-analyzer, for a formatted file
        ({"error": {"code": -32601, "message": "Unhandled method"}}, None),
    ],
)
def test_format_tells_no_edits_from_no_formatter(tmp_path, response, expected):
    source = tmp_path / "main.go"
    source.write_text("package main\n", encoding="utf-8")
    server = LSPServer(name="gopls", command=[], workspace=tmp_path)
    server._initialized = True
    server.process = MagicMock()

    def reply(message):
        if "id" in message:
            server._responses[message["id"]] = response

    with patch.object(server, "_write_message", side_effect=reply):
        assert server.format_document(source) == expected
