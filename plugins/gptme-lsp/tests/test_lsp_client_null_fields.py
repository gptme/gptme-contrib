"""Regression tests for null (None) optional fields in LSP server payloads."""
# mypy: ignore-errors

import sys
from pathlib import Path

_plugin_src = str(Path(__file__).parent.parent / "src")
if _plugin_src not in sys.path:
    sys.path.insert(0, _plugin_src)

from gptme_lsp.lsp_client import (  # noqa: E402
    Diagnostic,
    LSPServer,
)


def _make_server(tmp_path: Path) -> LSPServer:
    return LSPServer(name="dummy", command=["dummy-lsp"], workspace=tmp_path)


def test_handle_notification_null_params(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    server._handle_notification(
        {"method": "textDocument/publishDiagnostics", "params": None}
    )
    assert server._diagnostics == {"": []}


def test_handle_notification_null_diagnostics(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    uri = (tmp_path / "mod.py").as_uri()
    server._handle_notification(
        {
            "method": "textDocument/publishDiagnostics",
            "params": {"uri": uri, "diagnostics": None},
        }
    )
    assert server._diagnostics[uri] == []


def test_parse_signature_help_null_parameters(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    info = server._parse_signature_help(
        {
            "signatures": [{"label": "foo()", "parameters": None}],
            "activeSignature": 0,
        }
    )
    assert info is not None
    assert len(info.signatures) == 1
    assert info.signatures[0].label == "foo()"
    assert info.signatures[0].parameters == []


def test_parse_signature_help_null_active_signature(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    info = server._parse_signature_help(
        {
            "signatures": [{"label": "foo()", "parameters": []}],
            "activeSignature": None,
        }
    )
    assert info is not None
    assert info.active_signature == 0
    assert str(info) == "foo()"


def test_parse_workspace_edit_null_changes(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    uri = (tmp_path / "mod.py").as_uri()
    edit = server._parse_workspace_edit(
        {
            "changes": None,
            "documentChanges": [
                {
                    "textDocument": {"uri": uri, "version": 1},
                    "edits": [
                        {
                            "range": {
                                "start": {"line": 0, "character": 0},
                                "end": {"line": 0, "character": 3},
                            },
                            "newText": "bar",
                        }
                    ],
                }
            ],
        }
    )
    assert edit is not None
    assert len(edit.edits) == 1
    assert edit.edits[0].new_text == "bar"


def test_parse_workspace_edit_null_document_changes(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    uri = (tmp_path / "mod.py").as_uri()
    edit = server._parse_workspace_edit(
        {
            "changes": {
                uri: [
                    {
                        "range": {
                            "start": {"line": 0, "character": 0},
                            "end": {"line": 0, "character": 3},
                        },
                        "newText": "baz",
                    }
                ]
            },
            "documentChanges": None,
        }
    )
    assert edit is not None
    assert len(edit.edits) == 1
    assert edit.edits[0].new_text == "baz"


def test_parse_code_actions_null_diagnostics(tmp_path: Path) -> None:
    server = _make_server(tmp_path)
    diags = [
        Diagnostic(
            file=tmp_path / "mod.py",
            line=1,
            column=1,
            severity="error",
            message="undefined name",
        )
    ]
    actions = server._parse_code_actions(
        [
            {"title": "Fix it", "kind": "quickfix", "diagnostics": None},
            {"title": "No diags key", "kind": "quickfix"},
            {"title": "Empty diags", "kind": "quickfix", "diagnostics": []},
        ],
        diags,
    )
    assert len(actions) == 3
    assert actions[0].title == "Fix it"
    assert actions[0].diagnostics is None
    assert actions[1].diagnostics is None
    assert actions[2].diagnostics == []
